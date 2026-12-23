#!/usr/bin/env python3
"""Fetch the IR Anthology's subset of DBLP and run the enrichment steps.

Started by the manager for `POST /refresh`, by `qlever get-data` (GET_DATA_CMD in the
Qleverfile), and so also by `run_qlever.sh true`. By hand, from the database/ directory:

    DATA_PATH=data python3 get_data.py [--workers N] [--skip-citations]

1. Fetches every stream in streams.txt and workshop_streams.txt from sparql.dblp.org
   (package dblp/) into DATA_PATH/.chunks-new, one N-Triples file per stream and part
   (publications, authors, editors, signatures, stream or workshop, yearOfConference).
   Then it fetches every import from the admin panel again, so all data has the same age,
   and notes which imports the streams cover by now (see dataset.py).
2. Replaces DATA_PATH/chunks with it, but only if everything succeeded. A failed fetch
   leaves the previous chunks untouched, and chunks of removed streams don't linger. (The
   leading dot keeps the unfinished folder out of the Qleverfile's data/*/*.nt.)
3. Enrichment from the files on disk: core_rankings_to_nt.sh (CORE ranks; a failure fails
   the run) and get_citations.py (OpenAlex; a failure only warns, previous citations stay).
4. Prints the number of distinct triples.

With --fetch-only it stops after step 1. The manager uses that and does the rest itself,
because it has to undo step 2 if the new index turns out to be broken.
"""
import argparse
import os
import re
import shutil
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import dataset

HERE = Path(__file__).resolve().parent
STREAMS = HERE / "streams.txt"  # journals and conferences
WORKSHOP_STREAMS = HERE / "workshop_streams.txt"


# ---------------------------------------------------------------- replacing the chunks
# Also used by the manager, which can go back to the previous chunks. shutil.move instead of
# Path.rename: Docker can't rename a folder that is part of the image, move() then copies.

def swap_in(data_path: Path) -> None:
    """Put the fetched chunks in place and keep the previous ones in .chunks-old."""
    chunks, new, old = (data_path / name for name in ("chunks", ".chunks-new", ".chunks-old"))
    shutil.rmtree(old, ignore_errors=True)
    if chunks.exists():
        shutil.move(chunks, old)
    shutil.move(new, chunks)


def swap_back(data_path: Path) -> None:
    """Undo swap_in()."""
    chunks, new, old = (data_path / name for name in ("chunks", ".chunks-new", ".chunks-old"))
    if old.exists():
        shutil.rmtree(new, ignore_errors=True)
        if chunks.exists():
            shutil.move(chunks, new)
        shutil.move(old, chunks)
        shutil.rmtree(new, ignore_errors=True)


def recover(data_path: Path) -> None:
    """Repair a swap that was interrupted between its two renames."""
    if not (data_path / "chunks").exists():
        swap_back(data_path)


def discard_previous(data_path: Path) -> None:
    shutil.rmtree(data_path / ".chunks-old", ignore_errors=True)


# ---------------------------------------------------------------- fetching

def read_streams(path: Path) -> list[str]:
    """Stream URIs, one per line; blank lines and surrounding whitespace are ignored."""
    return [s for s in (line.strip() for line in path.read_text(encoding="utf-8").splitlines()) if s]


def fetch_all(streams: list[tuple[str, bool]], data_path: Path, out: Path, workers: int) -> None:
    """Fetch all (stream, is workshop) pairs and then all imports in DATA_PATH/patches into
    `out`. The first error stops everything."""
    from dblp import DblpError, fetch
    from dblp.client import DblpClient

    client = DblpClient()
    started_at = datetime.now(timezone.utc)
    conferences = {stream for stream, workshop in streams if not workshop}
    in_streams: set[str] = set()
    states: dict[str, str] = {}
    lock = threading.Lock()

    def fetch_stream(stream: str, workshop: bool) -> None:
        parts = fetch.stream(client, stream, workshop=workshop)
        if not parts["publications"]:
            print(f"WARNING: DBLP has no publications for {stream}", flush=True)
        name = re.sub(r"[^A-Za-z0-9]", "_", stream)
        for part, lines in parts.items():
            if lines:
                write_lines(out / f"{part}_{name}.nt", lines)
        found = dataset.contents(line for lines in parts.values() for line in lines)
        with lock:
            in_streams.update(found)

    def fetch_import(name: str, details: dict) -> None:
        if details.get("type") == "workshop" and details["iri"] in conferences:
            details = {**details, "type": "conference"}  # streams.txt decides what it is
        try:
            lines = fetch.merge(fetch.imported(client, details))
        except DblpError as e:
            raise DblpError(f"import {label(details)}: {e}. If this happens again, undo the import") from e
        if not lines:
            states[name] = dataset.NOT_FOUND
            print(f"WARNING: DBLP has no data any more for the import {label(details)}, "
                  "so it is no longer shown", flush=True)
        elif dataset.contents(lines) <= in_streams:
            states[name] = dataset.COVERED
            print(f"covered by the streams: {label(details)}", flush=True)
        else:
            states[name] = dataset.ACTIVE
            write_lines(out / "imports" / name, lines)

    run_all([(f"{'workshop' if workshop else 'stream'} {stream}", fetch_stream, stream, workshop)
             for stream, workshop in streams], workers)
    imports = []  # listed only now, to include those made in the meantime
    for patch in dataset.patches(data_path):
        if details := dataset.read_meta(patch).get("details"):
            imports.append((f"import {label(details)}", fetch_import, patch.name, details))
        else:
            print(f"WARNING: nothing says what {patch.name} is an import of, so it keeps its old data", flush=True)
    (out / "imports").mkdir()
    run_all(imports, workers)
    dataset.write_fetch(out, started_at, states)


def run_all(tasks: list[tuple], workers: int) -> None:
    """Run (label, function, *arguments) tasks in parallel. The first error stops the rest."""
    numbers = iter(range(1, len(tasks) + 1))

    def run(name, function, *arguments):
        print(f"[{next(numbers)}/{len(tasks)}] {name}", flush=True)
        function(*arguments)

    with ThreadPoolExecutor(max(1, workers)) as pool:
        futures = [pool.submit(run, *task) for task in tasks]
        try:
            for future in futures:
                future.result()
        except BaseException:
            pool.shutdown(wait=True, cancel_futures=True)  # don't start the rest
            raise


def label(details: dict) -> str:
    """Short description of an import, e.g. "conference https://... 2026"."""
    what = [details.get("type") or "custom workshop", details.get("iri") or details.get("abbreviation"),
            details.get("year")]
    return " ".join(str(w) for w in what if w)


def write_lines(file: Path, lines: list[str]) -> None:
    file.write_text("\n".join(lines) + "\n", encoding="utf-8")


def count_triples(data_path: Path) -> int:
    """Distinct lines in all files; `sort` spills to disk, so they needn't fit in memory."""
    files = [str(f) for age in dataset.versions(data_path) for f in age]
    files += [str(f) for folder in ("rankings", "citations") for f in data_path.glob(f"{folder}/*.nt")]
    if not files:
        return 0
    with subprocess.Popen(["sort", "-u", *files], stdout=subprocess.PIPE,
                          env={**os.environ, "LC_ALL": "C"}) as p:
        n = sum(1 for _ in p.stdout)
    if p.returncode:
        raise RuntimeError(f"sort exited with {p.returncode}")
    return n


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--data-path", type=Path, default=Path(os.environ.get("DATA_PATH", "data")))
    ap.add_argument("--streams", type=Path, default=STREAMS)
    ap.add_argument("--workshop-streams", type=Path, default=WORKSHOP_STREAMS)
    ap.add_argument("--workers", type=int, default=1,
                    help="streams fetched in parallel (default 1; keep it small, "
                         "sparql.dblp.org is a shared public service)")
    ap.add_argument("--fetch-only", action="store_true",
                    help="only fetch into DATA_PATH/.chunks-new (used by the manager)")
    ap.add_argument("--skip-citations", action="store_true",
                    help="don't run get_citations.py (e.g. without an OpenAlex key)")
    args = ap.parse_args()

    from dblp import DblpError

    data_path = args.data_path.resolve()
    staging = data_path / ".chunks-new"
    shutil.rmtree(staging, ignore_errors=True)  # left over from a failed run
    staging.mkdir(parents=True)
    streams = ([(s, False) for s in read_streams(args.streams)]
               + [(s, True) for s in read_streams(args.workshop_streams)])
    try:
        fetch_all(streams, data_path, staging, args.workers)
    except DblpError as e:
        print(f"FAILED: {e}\n{data_path}/chunks is unchanged; partial fetch in {staging}", flush=True)
        return 1
    print(f"Fetched {len(streams)} streams and all imports", flush=True)
    if args.fetch_only:
        return 0
    swap_in(data_path)
    discard_previous(data_path)

    env = {**os.environ, "DATA_PATH": str(data_path)}
    subprocess.run(["./core_rankings_to_nt.sh"], cwd=HERE, env=env, check=True)
    if args.skip_citations:
        print("Skipping citations; previous ones (if any) stay", flush=True)
    elif subprocess.run([sys.executable, "get_citations.py"], cwd=HERE, env=env).returncode:
        print(f"WARNING: get_citations.py failed; previous {data_path}/citations (if any) stay", flush=True)

    print(f"Done. {count_triples(data_path)} triples total.", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
