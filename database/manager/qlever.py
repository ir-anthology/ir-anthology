"""Building the QLever index and running qlever-server as a child process.

Standard library only: scripts/check_readme_flags.py imports server_command().
"""
import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
INDEX_NAME = "anthology"
UNFINISHED = ".unfinished"

# Explained one by one in ../README.md ("Server flags"); check_readme_flags.py compares.
SERVER_FLAGS = ["-j", "24", "-m", "50G", "-c", "25G", "-e", "1G", "-k", "500000", "-s", "60s",
                "--no-metrics-log", "--enable-metrics"]

COUNT_PUBLICATIONS = ("SELECT (COUNT(DISTINCT ?p) AS ?n) WHERE "
                      "{ ?p <https://dblp.org/rdf/schema#title> ?title }")
# A new index with fewer publications than this share of the current one is refused.
MIN_SHARE = 0.9

# QLever chooses between equally cheap query plans at random, and each plan has its own
# cache entries. One request pins only the plan it happened to get; the rarer plan came up
# in 27% of requests or more, so 20 repeats miss it in fewer than 1 start in 500.
WARMUP_REPEATS = 20


class QleverError(Exception):
    pass


class TooFewPublications(QleverError):
    """The new index looks incomplete; force=true accepts it anyway."""


def server_command(index: str, port: int, token: str) -> list[str]:
    return ["qlever-server", "-i", index, "-p", str(port), *SERVER_FLAGS, "-a", token]


class Qlever:
    def __init__(self, data_path: Path, port: int, trial_port: int, token: str,
                 on_crash: Callable[[str], None]):
        self.data_path = data_path
        self.index_root = data_path / "index"
        self.port = port
        self.trial_port = trial_port
        self.token = token
        self.on_crash = on_crash
        self.index: Path | None = None  # folder of the index being served
        self._process: subprocess.Popen | None = None
        self._ended_by_us: set[subprocess.Popen] = set()
        self._shutting_down = False

    # ------------------------------------------------------------ index

    def build_index(self, write_input: Callable[[Path], None], log: Callable[[str], None]) -> Path:
        """Build an index in a new folder; the current one is not touched. `write_input`
        gets an empty folder and has to put the *.nt files to be indexed into it."""
        if not any(self.data_path.glob("chunks/*.nt")):
            raise QleverError(f"no DBLP data in {self.data_path}/chunks, fetch it first "
                              "with `./run_qlever.sh true` or `python3 get_data.py`")
        done = self.index_root / datetime.now(timezone.utc).strftime("%Y-%m-%dT%H-%M-%S-%f")
        folder = done.with_name(done.name + UNFINISHED)
        files = folder / "input"
        files.mkdir(parents=True)
        try:
            write_input(files)
            self._run_qlever_index(folder, files, log)
        except BaseException:
            shutil.rmtree(folder, ignore_errors=True)
            raise
        shutil.rmtree(files)
        return folder.rename(done)

    def _run_qlever_index(self, folder: Path, files: Path, log: Callable[[str], None]) -> None:
        # The qlever CLI only accepts relative paths. It takes the remaining settings from
        # the Qleverfile.
        files = f"{os.path.relpath(files, HERE)}/*.nt"
        command = ["qlever", "index", "--name", os.path.relpath(folder / INDEX_NAME, HERE),
                   "--input-files", files, "--cat-input-files", f"cat {files}"]
        with subprocess.Popen(command, cwd=HERE, text=True, errors="replace",
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as p:
            for line in p.stdout:
                if line := re.sub(r"\x1b\[[0-9;]*m", "", line).strip():
                    log(line)
        if p.returncode or not list(folder.glob(f"{INDEX_NAME}.index.pso")):
            raise QleverError("building the index failed, see the log")

    def latest_index(self) -> Path | None:
        """The newest complete index on disk, from this or an earlier run."""
        return max((f for f in self.index_root.glob("*/") if not f.name.endswith(UNFINISHED)), default=None)

    def _remove_other_indexes(self) -> None:
        for folder in self.index_root.glob("*/"):
            if folder != self.index:
                shutil.rmtree(folder, ignore_errors=True)

    # ------------------------------------------------------------ server

    def start(self, index: Path) -> None:
        """Serve `index` and wait until it answers."""
        self._process = self._spawn(index, self.port)
        try:
            self._wait_until_ready(self._process, self.port)
        except QleverError:
            self._terminate(self._process)
            raise
        self.index = index
        self._remove_other_indexes()
        threading.Thread(target=self._watch, args=(self._process,), daemon=True).start()
        threading.Thread(target=self._warm_up, args=(self._process,), daemon=True).start()

    def replace_index(self, new: Path, force: bool, log: Callable[[str], None]) -> None:
        """Check `new` on a spare port, then serve it instead of the current index. If it
        is broken or lost many publications (unless `force`), the current one stays."""
        try:
            self._check(new, force, log)
        except QleverError:
            shutil.rmtree(new, ignore_errors=True)
            raise
        current = self.index
        started = time.monotonic()
        self._terminate(self._process)
        try:
            self.start(new)
        except QleverError as e:
            log(f"the new index doesn't start, going back to the previous one: {e}")
            try:
                self.start(current)
            except QleverError as fatal:
                self.on_crash(f"the previous index doesn't start either: {fatal}")
            raise
        log(f"QLever serves the new index, interruption {time.monotonic() - started:.1f} s")

    def stop(self) -> None:
        self._shutting_down = True
        self._terminate(self._process)

    def is_ready(self) -> bool:
        return self.index is not None and self._answers(self.port)

    def _check(self, index: Path, force: bool, log: Callable[[str], None]) -> None:
        trial = self._spawn(index, self.trial_port)
        try:
            self._wait_until_ready(trial, self.trial_port)
            new, current = (self._count_publications(port) for port in (self.trial_port, self.port))
        finally:
            self._terminate(trial)
        log(f"new index: {new:,} publications, current: {current:,}")
        if new < current * MIN_SHARE and not force:
            raise TooFewPublications(f"the new index has only {new:,} publications, the current "
                                     f"one {current:,}, so it was not accepted")

    def _spawn(self, index: Path, port: int) -> subprocess.Popen:
        if self._shutting_down:
            raise QleverError("shutting down")
        return subprocess.Popen(server_command(str(index / INDEX_NAME), port, self.token), cwd=HERE)

    def _wait_until_ready(self, process: subprocess.Popen, port: int, timeout: float = 300) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise QleverError(f"qlever-server exited with code {process.returncode}")
            if self._answers(port):
                return
            time.sleep(0.2)
        raise QleverError(f"qlever-server didn't answer within {timeout:.0f} s")

    def _terminate(self, process: subprocess.Popen | None) -> None:
        if process is None or process.poll() is not None:
            return
        self._ended_by_us.add(process)
        process.terminate()
        try:
            process.wait(timeout=20)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()

    def _watch(self, process: subprocess.Popen) -> None:
        """Report it if qlever-server ends although we neither stopped nor replaced it."""
        code = process.wait()
        if process in self._ended_by_us:
            self._ended_by_us.discard(process)
        else:
            self.on_crash(f"qlever-server exited with code {code}")

    def _warm_up(self, process: subprocess.Popen) -> None:
        """Pin the landing pages' queries in the cache, so the first visitor after a start
        doesn't wait for them (up to 37 s for the publications table). The files are
        generated by backend/scripts/gen_warmup_queries.py: don't edit them, the cache
        only helps if they match the backend's queries exactly."""
        for file in sorted((HERE / "warmup").glob("*.rq")):
            query = file.read_text(encoding="utf-8")
            for _ in range(WARMUP_REPEATS):
                if process.poll() is not None:
                    return
                try:
                    self._post_form(self.port, {"query": query, "send": "0", "pin-subresults": "true",
                                                "pin-result": "true", "access-token": self.token}, 120)
                except QleverError as e:
                    if process in self._ended_by_us:
                        return
                    print(f"warm-up {file.name}: {e}", flush=True)
                    break

    # ------------------------------------------------------------ requests to QLever

    def _answers(self, port: int) -> bool:
        try:
            self._post_form(port, {"cmd": "stats"}, 5)
            return True
        except QleverError:
            return False

    def _count_publications(self, port: int) -> int:
        answer = self._post_form(port, {"query": COUNT_PUBLICATIONS}, 120)
        return int(json.loads(answer)["results"]["bindings"][0]["n"]["value"])

    @staticmethod
    def _post_form(port: int, fields: dict[str, str], timeout: float) -> bytes:
        request = urllib.request.Request(
            f"http://127.0.0.1:{port}/", data=urllib.parse.urlencode(fields).encode(),
            headers={"Accept": "application/sparql-results+json"})  # urllib adds the content type
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.read()
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")
            try:
                detail = json.loads(detail)["exception"]
            except (ValueError, KeyError, TypeError):
                pass
            raise QleverError(f"QLever answered HTTP {e.code}: {str(detail)[:300]}") from e
        except OSError as e:
            raise QleverError(f"QLever is not reachable: {e}") from e
