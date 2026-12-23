"""HTTP API of the database container. Interactive documentation: http://localhost:7017/docs

For the backend only, not for the public: the backend checks who is an admin, and calls
this API with the SPARQL access token as bearer token.
"""
import json
import os
import secrets
import sys
import threading
from collections.abc import Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field

import dataset
import get_data
from dblp import DblpError, fetch
from dblp.client import DblpClient

from .jobs import Job, JobFailed, JobRunner, JobRunning
from .patches import PatchStore
from .qlever import Qlever


class Manager:
    """Everything that lives as long as the process."""

    def __init__(self, data_path: Path, token: str, port: int, trial_port: int):
        self.data_path = data_path
        self.token = token
        self.qlever = Qlever(data_path, port, trial_port, token, on_crash=self.crash)
        self.patches = PatchStore(data_path)
        self.jobs = JobRunner(data_path, on_end=self.update_index)
        self.dblp = DblpClient.interactive()
        self.built_with: list[str] = []  # imports in the index that was built last
        self.crashed = False
        self.shut_down = lambda: None  # set by __main__

    def crash(self, reason: str) -> None:
        """End the process with an error, so that Docker or Kubernetes restarts both."""
        print(f"manager: {reason}, shutting down", flush=True)
        self.crashed = True
        self.shut_down()

    def boot(self) -> None:
        """Always index at the start: it takes seconds, and files may have changed."""
        try:
            get_data.recover(self.data_path)
            try:
                if n := self.patches.name_old_signatures():
                    print(f"manager: converted {n} old patches, originals in patches/.originals", flush=True)
            except OSError as e:  # they can be indexed as they are
                print(f"manager: WARNING: could not convert the old patches: {e}", flush=True)
            previous = self.qlever.latest_index()
            try:
                self.qlever.start(self.build_index(lambda line: print(line, flush=True)))
            except Exception as e:
                if previous is None:
                    raise
                print(f"manager: {e}. Serving the previous index instead", flush=True)
                self.qlever.start(previous)
        except Exception as e:
            self.crash(f"start failed: {e}")

    # ------------------------------------------------------------ index

    def build_index(self, log: Callable[[str], None]) -> Path:
        # Set before anything can fail, else update_index() would retry forever.
        self.built_with = dataset.active_imports(self.data_path)
        return self.qlever.build_index(self._write_input, log)

    def _write_input(self, folder: Path) -> None:
        with self.patches.lock:
            self.built_with = dataset.write_index_input(self.data_path, folder)
        (folder.parent / "imports.json").write_text(json.dumps(self.built_with), encoding="utf-8")

    def imports_in_index(self) -> list[str]:
        """Names of the imports that the index being served contains."""
        try:
            return json.loads((self.qlever.index / "imports.json").read_text(encoding="utf-8"))
        except (FileNotFoundError, TypeError):  # no index yet, or one from an older version
            return []

    def update_index(self) -> None:
        """Re-index if imports were added or undone since the last index was built. Called
        after each of them, and after every job, for those that came too late for it."""
        if dataset.active_imports(self.data_path) == self.built_with:
            return
        try:
            # force: undoing a large import may well remove many publications.
            self.jobs.start("reindex", lambda job: self.reindex(job, force=True))
        except JobRunning:
            pass  # this is called again at its end

    # ------------------------------------------------------------ jobs

    def refresh(self, job: Job, force: bool) -> None:
        job.begin("Fetching from DBLP")
        if job.run(sys.executable, "get_data.py", "--fetch-only"):
            raise JobFailed("fetching from DBLP failed, the data is unchanged")
        job.begin("Updating the CORE rankings")
        if job.run("./core_rankings_to_nt.sh"):
            raise JobFailed("updating the CORE rankings failed")
        job.begin("Updating the citations")
        if job.run(sys.executable, "get_citations.py", "--chunks", str(self.data_path / ".chunks-new")):
            job.warn("the citations could not be updated, the previous ones are kept")
        get_data.swap_in(self.data_path)
        try:
            self.reindex(job, force)
        except Exception:
            get_data.swap_back(self.data_path)
            self.built_with = self.imports_in_index()
            job.log("went back to the previous DBLP data")
            raise
        get_data.discard_previous(self.data_path)

    def update_citations(self, job: Job, force: bool) -> None:
        job.begin("Updating the citations")
        if job.run(sys.executable, "get_citations.py"):
            raise JobFailed("updating the citations failed, the previous ones are kept")
        self.reindex(job, force)

    def reindex(self, job: Job, force: bool) -> None:
        job.begin("Building the index")
        index = self.build_index(job.log)
        job.begin("Restarting QLever")
        self.qlever.replace_index(index, force, job.log)


# ---------------------------------------------------------------- app

@asynccontextmanager
async def lifespan(app: FastAPI):
    manager: Manager = app.state.manager
    # In the background, so that /health answers during the start.
    threading.Thread(target=manager.boot, daemon=True).start()
    yield
    manager.jobs.stop()
    manager.qlever.stop()


app = FastAPI(title="IR Anthology database manager", description=__doc__, lifespan=lifespan, root_path="/api")


@app.exception_handler(DblpError)
def dblp_error(_: Request, e: DblpError) -> JSONResponse:
    return JSONResponse({"detail": f"DBLP: {e}"}, status_code=502)


@app.exception_handler(JobRunning)
def job_running(_: Request, e: JobRunning) -> JSONResponse:
    return JSONResponse({"detail": str(e)}, status_code=409)


def get_manager(request: Request) -> Manager:
    return request.app.state.manager


Db = Annotated[Manager, Depends(get_manager)]


def check_token(db: Db, given: Annotated[HTTPAuthorizationCredentials, Depends(HTTPBearer())]) -> None:
    if not secrets.compare_digest(given.credentials.encode(), db.token.encode()):
        raise HTTPException(403, "Wrong access token")


def check_ready(db: Db) -> None:
    if db.qlever.index is None:
        raise HTTPException(503, "The database is still starting")


Protected = [Depends(check_token)]
ProtectedAndReady = [Depends(check_token), Depends(check_ready)]

# ---------------------------------------------------------------- models

# What SPARQL allows between < and >. Keeps anything else out of the queries.
Iri = Annotated[str, Field(pattern=r'^https?://[^\x00-\x20<>"{}|^`\\]+$')]
Year = Annotated[int, Field(ge=1900, le=2100)]


class User(BaseModel):
    """The admin who started an import, for the list of patches."""
    name: str = ""
    email: str = ""


class Import(BaseModel):
    type: Literal["journal", "conference", "workshop", "person", "publication"]
    iri: Iri
    year: Year | None = Field(None, description="Only this year. Ignored for persons and publications.")
    user: User = User()


class CustomWorkshop(BaseModel):
    abbreviation: str = Field(min_length=1)
    title: str = Field(min_length=1)
    year: Year | None = None
    proc_iris: list[Iri] = Field(min_length=1, description="Proceedings, from GET /proceedings")
    user: User = User()


class ImportResult(BaseModel):
    """The import is saved. A job that makes it visible starts by itself."""
    filename: str
    triples: int


class Patch(BaseModel):
    filename: str
    state: Literal["visible", "pending", "covered", "not_found"] = Field(
        description="pending: saved, but not in the index yet. covered: the venues from the last "
                    "refresh contain all of it, so it can be undone without a loss. not_found: DBLP "
                    "had nothing for it at the last refresh, so it isn't shown any more")
    timestamp: str | None = None
    user_name: str | None = None
    user_email: str | None = None
    action: str | None = None
    details: dict | None = None
    triples: int | None = None


class RemovedPatch(BaseModel):
    """The import is deleted. A job that removes its data from the index starts by itself."""
    filename: str


class Proceedings(BaseModel):
    proc: str
    title: str
    year: str


class JobState(BaseModel):
    kind: str
    status: Literal["running", "succeeded", "failed"]
    step: str
    started_at: str
    finished_at: str | None
    error: str | None
    needs_force: bool = Field(description="true: it only failed because the new index has far "
                              "fewer publications; force=true accepts that")
    warnings: list[str]
    log: list[str]


class Health(BaseModel):
    ready: bool
    job: str | None = Field(description="kind of the running job")


# ---------------------------------------------------------------- endpoints

@app.get("/health")
def health(db: Db, response: Response) -> Health:
    """200 if QLever answers, else 503, e.g. during the start. Needs no token."""
    ready = db.qlever.is_ready()
    response.status_code = 200 if ready else 503
    job = db.jobs.current
    return Health(ready=ready, job=job.kind if job and job.status == "running" else None)


@app.get("/proceedings", dependencies=Protected)
def find_proceedings(db: Db, title: Annotated[str, Query(min_length=1)],
                     abbreviation: Annotated[str, Query(min_length=1)],
                     year: Annotated[Year | None, Query()] = None) -> list[Proceedings]:
    """Search DBLP for proceedings that could belong to a custom workshop."""
    return fetch.find_proceedings(db.dblp, title, abbreviation, year)


@app.post("/imports", dependencies=ProtectedAndReady)
def add_import(db: Db, body: Import) -> ImportResult:
    """Fetch one stream, person or publication from DBLP and save it as a patch. A job then
    adds it to the index, which takes about 15 seconds; see GET /jobs/current."""
    if body.type == "workshop" and body.iri in get_data.read_streams(get_data.STREAMS):
        raise HTTPException(409, "This is one of the anthology's journals and conferences, so it can't be "
                                 "imported as a workshop. Please use the import for journals and conferences")
    name = body.iri.rstrip("/").rsplit("/", 1)[-1]
    return _import(db, name, body.year, body.user, action="import",
                   details={"type": body.type, "iri": body.iri, "year": body.year})


@app.post("/imports/custom-workshop", dependencies=ProtectedAndReady)
def add_custom_workshop(db: Db, body: CustomWorkshop) -> ImportResult:
    """Create a workshop that is not a stream in DBLP from the given proceedings. The same
    abbreviation and title again add proceedings to an existing one."""
    if other := db.patches.other_workshop_title(body.abbreviation, body.title):
        raise HTTPException(409, f"The abbreviation is already used by '{other}'. Please choose another "
                                 "one, or use exactly the same title and abbreviation to add to that workshop")
    return _import(db, f"custom-workshop-{body.abbreviation}", body.year, body.user,
                   action="custom_workshop", details=body.model_dump(exclude={"user"}))


def _import(db: Manager, name: str, year: int | None, user: User, action: str, details: dict) -> dict:
    lines = fetch.merge(fetch.imported(db.dblp, details))
    if not lines:
        raise HTTPException(404, "DBLP has no publications for this. Please check the IRI and the year")
    result = db.patches.add(f"{name}-{year}" if year else name, lines, {
        "user_name": user.name, "user_email": user.email, "action": action, "details": details})
    db.update_index()
    return result


@app.get("/patches", dependencies=Protected)
def list_patches(db: Db) -> list[Patch]:
    """All imports so far, oldest first."""
    return db.patches.list(db.imports_in_index())


@app.delete("/patches/{filename}", dependencies=ProtectedAndReady)
def remove_patch(db: Db, filename: str) -> RemovedPatch:
    """Undo an import. A job then removes its data from the index, except what the venues
    or other imports also contain."""
    try:
        db.patches.remove(filename)
    except FileNotFoundError as e:
        raise HTTPException(404, f"There is no patch '{filename}'") from e
    db.update_index()
    return RemovedPatch(filename=filename)


Force = Annotated[bool, Query(description="Also accept an index with far fewer publications")]


@app.post("/refresh", status_code=202, dependencies=ProtectedAndReady)
def refresh(db: Db, force: Force = False) -> JobState:
    """Fetch all venues and imports from DBLP again, update CORE rankings and citations,
    re-index and restart QLever. Runs in the background, see GET /jobs/current. If something goes
    wrong, the current data stays."""
    return db.jobs.start("refresh", lambda job: db.refresh(job, force)).state()


@app.post("/citations", status_code=202, dependencies=ProtectedAndReady)
def update_citations(db: Db, force: Force = False) -> JobState:
    """Update the citations from OpenAlex, re-index and restart QLever (background)."""
    return db.jobs.start("citations", lambda job: db.update_citations(job, force)).state()


@app.post("/reindex", status_code=202, dependencies=ProtectedAndReady)
def reindex(db: Db, force: Force = False) -> JobState:
    """Re-index the existing files and restart QLever (background)."""
    return db.jobs.start("reindex", lambda job: db.reindex(job, force)).state()


@app.get("/jobs/current", dependencies=Protected)
def current_job(db: Db) -> JobState | None:
    """The running job, or the last one since the start, or null."""
    return db.jobs.current.state() if db.jobs.current else None
