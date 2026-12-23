"""Long tasks in the background, one at a time."""
import os
import signal
import subprocess
import threading
from collections import deque
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

from .qlever import TooFewPublications

HERE = Path(__file__).resolve().parents[1]
LOG_LINES = 200


class JobRunning(Exception):
    pass


class JobFailed(Exception):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Job:
    """State of one job. The status is "running", "succeeded" or "failed"."""

    def __init__(self, kind: str, data_path: Path):
        self.kind = kind
        self.status = "running"
        self.step = "starting"
        self.started_at = _now()
        self.finished_at: str | None = None
        self.error: str | None = None
        self.needs_force = False
        self.warnings: list[str] = []
        self._log: deque[str] = deque(maxlen=LOG_LINES)
        self._data_path = data_path
        self._child: subprocess.Popen | None = None

    def begin(self, step: str) -> None:
        self.step = step
        self.log(f"== {step}")

    def log(self, line: str) -> None:
        self._log.append(line)
        print(f"[{self.kind}] {line}", flush=True)

    def warn(self, message: str) -> None:
        self.warnings.append(message)
        self.log(f"WARNING: {message}")

    def run(self, *command: str) -> int:
        """Run a command in database/ and add its output to the log; returns its exit code.
        Lines starting with "WARNING: " also end up in the job's warnings."""
        env = {**os.environ, "DATA_PATH": str(self._data_path), "PYTHONUNBUFFERED": "1"}
        with subprocess.Popen(command, cwd=HERE, env=env, text=True, errors="replace",
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as self._child:
            for line in self._child.stdout:
                line = line.rstrip()
                if line.startswith("WARNING: "):
                    self.warn(line.removeprefix("WARNING: "))
                elif line:
                    self.log(line)
        return self._child.returncode

    def cancel(self) -> None:
        """Interrupt the running command; get_citations.py then saves its paid searches."""
        if self._child and self._child.poll() is None:
            self._child.send_signal(signal.SIGINT)
            try:
                self._child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._child.kill()

    def state(self) -> dict:
        return {"kind": self.kind, "status": self.status, "step": self.step,
                "started_at": self.started_at, "finished_at": self.finished_at,
                "error": self.error, "needs_force": self.needs_force, "warnings": list(self.warnings), "log": list(self._log)}


class JobRunner:
    def __init__(self, data_path: Path, on_end: Callable[[], None] = lambda: None):
        self.data_path = data_path
        self.on_end = on_end  # called after each job, when the next one can start
        self.current: Job | None = None  # the running job, or else the last one
        self._lock = threading.Lock()
        self._stopped = False

    def start(self, kind: str, work: Callable[[Job], None]) -> Job:
        with self._lock:
            if self._stopped:
                raise JobRunning("the database is shutting down")
            if self.current and self.current.status == "running":
                raise JobRunning(f"a {self.current.kind} job is already running")
            job = self.current = Job(kind, self.data_path)
        threading.Thread(target=self._run, args=(job, work), daemon=True).start()
        return job

    def stop(self) -> None:
        with self._lock:
            self._stopped = True
        if self.current:
            self.current.cancel()

    def _run(self, job: Job, work: Callable[[Job], None]) -> None:
        try:
            work(job)
            status = "succeeded"
        except Exception as e:  # whatever it is, it belongs in the job's state
            job.error = str(e) or type(e).__name__
            job.needs_force = isinstance(e, TooFewPublications)
            job.log(f"FAILED: {job.error}")
            status = "failed"
        job.finished_at = _now()
        job.status = status  # last: tells readers and start() that it is done
        self.on_end()
