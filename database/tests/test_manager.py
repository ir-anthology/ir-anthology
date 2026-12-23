"""Tests with a tiny database. They need `qlever` and `qlever-server` on the PATH, and
no network."""
import http.client
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

import get_data

HERE = Path(__file__).resolve().parents[1]
TITLE = "<https://dblp.org/rdf/schema#title>"
PAPERS = [f'<https://dblp.org/rec/{i}> {TITLE} "Paper {i}" .' for i in range(10)]


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class SwapChunks(unittest.TestCase):
    def setUp(self):
        self.data = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.data)
        for folder, text in ("chunks", "old"), (".chunks-new", "new"):
            (self.data / folder).mkdir()
            (self.data / folder / "a.nt").write_text(text)

    def content(self) -> str:
        return (self.data / "chunks" / "a.nt").read_text()

    def test_swap_in_and_back(self):
        get_data.swap_in(self.data)
        self.assertEqual(self.content(), "new")
        get_data.swap_back(self.data)
        self.assertEqual(self.content(), "old")
        self.assertEqual([p.name for p in self.data.iterdir()], ["chunks"])

    def test_folder_that_docker_cannot_rename(self):
        with mock.patch("os.rename", side_effect=OSError(18, "Invalid cross-device link")):
            get_data.swap_in(self.data)
        self.assertEqual(self.content(), "new")

    def test_recover_from_an_interrupted_swap(self):
        (self.data / "chunks").rename(self.data / ".chunks-old")
        get_data.recover(self.data)
        self.assertEqual(self.content(), "old")


@unittest.skipUnless(shutil.which("qlever-server") and shutil.which("qlever"), "QLever is not installed")
class RunningManager(unittest.TestCase):
    def setUp(self):
        self.data = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.data)
        for folder in "chunks", "patches":
            (self.data / folder).mkdir()
        self.write("chunks/publications.nt", PAPERS)
        self.sparql, self.port = free_port(), free_port()
        self.start()

    def start(self):
        env = {**os.environ, "DATA_PATH": str(self.data), "SPARQL_ACCESS_TOKEN": "secret",
               "SPARQL_PORT": str(self.sparql), "MANAGER_PORT": str(self.port), "TRIAL_PORT": str(free_port())}
        self.process = subprocess.Popen([sys.executable, "-m", "manager"], cwd=HERE, env=env,
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(self.stop)
        self.wait_for(lambda: self.call("GET", "/health")[0] == 200)

    def stop(self):
        if self.process.poll() is None:
            self.process.terminate()
        self.process.wait(timeout=20)

    def wait_for(self, condition):
        for _ in range(300):
            try:
                if condition():
                    return
            except OSError:
                pass
            self.assertIsNone(self.process.poll(), "the manager exited")
            time.sleep(0.1)
        self.fail("timeout")

    def write(self, name: str, lines: list[str]):
        (self.data / name).write_text("\n".join(lines) + "\n")

    def call(self, method: str, path: str, body: dict | None = None, token: str = "secret"):
        with closing(http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)) as connection:
            connection.request(method, path, json.dumps(body) if body else None,
                               {"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
            response = connection.getresponse()
            return response.status, json.loads(response.read())

    def titles(self) -> list[str]:
        with closing(http.client.HTTPConnection("127.0.0.1", self.sparql, timeout=30)) as connection:
            connection.request("POST", "/", f"SELECT ?t WHERE {{ ?p {TITLE} ?t }} ORDER BY ?t",
                               {"Content-Type": "application/sparql-query", "Accept": "text/csv"})
            return connection.getresponse().read().decode().split("\n")[1:-1]

    def run_job(self, path: str) -> dict:
        status, _ = self.call("POST", path)
        self.assertEqual(status, 202)
        self.wait_for(lambda: self.call("GET", "/jobs/current")[1]["status"] != "running")
        return self.call("GET", "/jobs/current")[1]

    def test_wrong_token(self):
        self.assertEqual(self.call("GET", "/patches", token="wrong")[0], 403)

    def states(self) -> dict[str, str]:
        return {p["filename"]: p["state"] for p in self.call("GET", "/patches")[1]}

    def test_import_and_undo(self):
        self.write("patches/one.nt", PAPERS[:3] + [f'<https://dblp.org/rec/new> {TITLE} "New" .'])
        self.assertEqual(self.states(), {"one.nt": "pending"})
        self.assertEqual(self.run_job("/reindex")["status"], "succeeded")
        self.assertEqual(self.states(), {"one.nt": "visible"})
        self.assertEqual(len(self.titles()), 11)
        self.assertEqual(self.call("DELETE", "/patches/one.nt"), (200, {"filename": "one.nt"}))
        self.wait_for(lambda: self.call("GET", "/jobs/current")[1]["status"] != "running")
        self.assertEqual(self.titles(), [f"Paper {i}" for i in range(10)])
        self.assertEqual(self.call("DELETE", "/patches/one.nt")[0], 404)

    def test_undo_of_most_publications(self):
        self.write("patches/big.nt", [f'<https://dblp.org/rec/x{i}> {TITLE} "X" .' for i in range(90)])
        self.run_job("/reindex")
        self.call("DELETE", "/patches/big.nt")
        self.wait_for(lambda: self.call("GET", "/jobs/current")[1]["status"] == "succeeded")
        self.assertEqual(len(self.titles()), 10)

    def test_covered_import(self):
        self.write("patches/one.nt", [f'<https://dblp.org/rec/0> {TITLE} "Old title" .'])
        self.write("chunks/fetch.json", [json.dumps(
            {"fetched_at": "2026-12-23T10:00:00+00:00", "imports": {"one.nt": "covered"}})])
        self.run_job("/reindex")
        self.assertEqual(self.states(), {"one.nt": "covered"})
        self.assertEqual(len(self.titles()), 10)

    def test_imports_that_would_mix_things_up(self):
        conference = get_data.read_streams(get_data.STREAMS)[-1]
        self.assertEqual(self.call("POST", "/imports", {"type": "workshop", "iri": conference})[0], 409)
        self.write("patches/w.nt", PAPERS[:1])
        self.write("patches/w.meta.json", [json.dumps(
            {"details": {"abbreviation": "DIR", "title": "Dutch-Belgian Workshop", "proc_iris": []}})])
        for abbreviation, title in ("dir", "Dutch-Belgian Workshop"), ("DIR", "Something else"):
            status, answer = self.call("POST", "/imports/custom-workshop", {
                "abbreviation": abbreviation, "title": title, "proc_iris": ["https://dblp.org/rec/conf/x/2020"]})
            self.assertEqual(status, 409)
            self.assertIn("Dutch-Belgian Workshop (DIR)", answer["detail"])

    def test_new_index_with_too_few_publications(self):
        self.write("chunks/publications.nt", PAPERS[:5])
        job = self.run_job("/reindex")
        self.assertEqual((job["status"], job["needs_force"]), ("failed", True))
        self.assertEqual(len(self.titles()), 10)
        self.assertEqual(self.run_job("/reindex?force=true")["status"], "succeeded")
        self.assertEqual(len(self.titles()), 5)

    def test_broken_file(self):
        self.write("patches/broken.nt", ["not n-triples"])
        self.assertEqual(self.run_job("/reindex")["status"], "failed")
        self.assertEqual(len(self.titles()), 10)
        self.stop()
        self.start()  # falls back to the index of the previous run
        self.assertEqual(len(self.titles()), 10)

    def test_ends_with_an_error_if_qlever_crashes(self):
        qlever = subprocess.run(["pgrep", "-P", str(self.process.pid), "qlever-server"],
                                capture_output=True, text=True).stdout
        os.kill(int(qlever), signal.SIGKILL)
        self.assertEqual(self.process.wait(timeout=20), 1)


if __name__ == "__main__":
    unittest.main()
