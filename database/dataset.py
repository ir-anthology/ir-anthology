"""Which of the files in DATA_PATH get indexed, and which version of the data counts.

The data has different ages: the venues in streams.txt and workshop_streams.txt are from
the last refresh, and each import from the admin panel is from the day it was made. DBLP
corrects its data in between, so the same paper can exist in an old and a new version.
Indexing both would mix them, e.g. list an author twice. Hence three rules:

1. The newest version wins. We always fetch *all* triples of a publication (with its
   signatures), person or venue, so a newer version replaces the older one completely.
2. Our own additions (type ex:Workshop, custom workshops) are not part of DBLP's version
   and stay, whichever file they are in.
3. CORE ranks and citations are only kept for publications and venues that exist.

A refresh also fetches every import again, so afterwards everything has the same age. It
keeps these copies together with the venues and writes down what became of each import:

    patches/<name>.nt, .meta.json   an import as it was made, and what was requested
    chunks/*.nt                     the venues
    chunks/imports/<name>.nt        the imports, fetched again
    chunks/fetch.json               {"fetched_at": time, "imports": {"<name>.nt": state}}

State: "active"     has data that the venues don't have, so it gets indexed
       "covered"    the venues contain all of it, so it is left out
       "not_found"  DBLP has nothing for it any more, so there is nothing to index
Imports missing in fetch.json were made after the refresh; their own file counts.
"""
import json
from collections.abc import Iterable
from datetime import datetime, timezone
from pathlib import Path

from dblp.signatures import HAS_SIGNATURE, SIGNATURE, publication_of

OWN = "https://ir.webis.de/"
YEAR_OF_CONFERENCE = f"<{OWN}kg#yearOfConference>"
CITES = "<http://purl.org/spar/cito/cites>"
CITATION_COUNT = "<http://purl.org/spar/c4o/hasGlobalCitationFrequency>"

ACTIVE, COVERED, NOT_FOUND = "active", "covered", "not_found"


# ---------------------------------------------------------------- the last refresh

def write_fetch(chunks: Path, fetched_at: datetime, imports: dict[str, str]) -> None:
    (chunks / "fetch.json").write_text(json.dumps(
        {"fetched_at": fetched_at.isoformat(), "imports": imports}, indent=2), encoding="utf-8")


def read_fetch(chunks: Path) -> tuple[datetime, dict[str, str]]:
    """When the venues were fetched, and the states of the imports made before that."""
    try:
        fetch = json.loads((chunks / "fetch.json").read_text(encoding="utf-8"))
        return datetime.fromisoformat(fetch["fetched_at"]), fetch["imports"]
    except FileNotFoundError:  # fetched before this file existed
        times = [_modified(f) for f in chunks.glob("*.nt")]
        return max(times, default=datetime.fromtimestamp(0, timezone.utc)), {}


def read_meta(patch: Path) -> dict:
    """What was imported when and by whom; {} for a patch without this information."""
    try:
        return json.loads(patch.with_name(f"{patch.stem}.meta.json").read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}


def _modified(file: Path) -> datetime:
    return datetime.fromtimestamp(file.stat().st_mtime, timezone.utc)


# ---------------------------------------------------------------- files

def patches(data_path: Path) -> list[Path]:
    return sorted((data_path / "patches").glob("*.nt"))


def active_imports(data_path: Path) -> list[str]:
    """Names of the patches that belong in the index."""
    _, states = read_fetch(data_path / "chunks")
    return [p.name for p in patches(data_path) if states.get(p.name, ACTIVE) == ACTIVE]


def versions(data_path: Path, chunks: Path | None = None) -> list[list[Path]]:
    """The files with DBLP data, oldest first. Files of the same age are in one list."""
    chunks = chunks or data_path / "chunks"
    refreshed_at, states = read_fetch(chunks)
    by_time = {refreshed_at: sorted(chunks.glob("*.nt"))}
    for patch in patches(data_path):
        state = states.get(patch.name)
        if state == ACTIVE:
            by_time[refreshed_at].append(chunks / "imports" / patch.name)
        elif state is None:
            by_time.setdefault(_imported_at(patch), []).append(patch)
    return [by_time[time] for time in sorted(by_time)]


def _imported_at(patch: Path) -> datetime:
    try:
        time = datetime.fromisoformat(read_meta(patch)["timestamp"])
        return time if time.tzinfo else time.replace(tzinfo=timezone.utc)
    except (KeyError, ValueError, TypeError):
        return _modified(patch)


# ---------------------------------------------------------------- triples

def versioned_node(line: str) -> str | None:
    """Whose version this triple belongs to, or None for one of our own additions."""
    subject, _, rest = line.partition(" ")
    if OWN not in line:
        return subject
    if subject.startswith(f"<{SIGNATURE}"):
        return publication_of(subject)
    predicate = rest.partition(" ")[0]
    if predicate == HAS_SIGNATURE:
        return subject
    if predicate == YEAR_OF_CONFERENCE:
        # Taken from the title, or for custom workshops from the key: a newer version
        # without a year doesn't replace it.
        return f"{subject} {YEAR_OF_CONFERENCE}"
    return None


def contents(lines: Iterable[str]) -> set[str]:
    """What the lines contribute: the nodes they describe, and our own additions. An
    import is covered if the venues' contents, fetched at the same time, include its."""
    return {versioned_node(line) or line for line in lines}


# ---------------------------------------------------------------- index input

def write_index_input(data_path: Path, folder: Path) -> list[str]:
    """Put everything to be indexed into `folder` as *.nt files, following the rules above.
    Files that are used completely are only linked. Returns the names of the imports."""
    imports = active_imports(data_path)
    newer: set[str | None] = set()  # nodes for which we already have the newest version
    n = 0
    for files in reversed(versions(data_path)):
        described = set()
        for file in files:
            n += 1
            kept, complete = [], True
            with open(file, encoding="utf-8") as lines:
                for line in lines:
                    node = versioned_node(line)
                    if node is not None and node in newer:
                        complete = False
                    else:
                        described.add(node)
                        kept.append(line)
            _put(folder / f"{n:04}_{file.name}", file, None if complete else kept)
        newer |= described
    for file in sorted([*data_path.glob("rankings/*.nt"), *data_path.glob("citations/*.nt")]):
        n += 1
        _put(folder / f"{n:04}_{file.name}", file, _about(newer, file))
    return imports


def _put(target: Path, source: Path, lines: list[str] | None) -> None:
    if lines is None:
        target.symlink_to(source.resolve())
    else:
        target.write_text("".join(lines), encoding="utf-8")


def _about(nodes: set[str | None], file: Path) -> list[str]:
    """The lines about `nodes`, including the citation counts that belong to them."""
    kept, counts = [], set()
    with open(file, encoding="utf-8") as lines:
        for line in lines:
            subject, predicate, value = (line.split(" ", 2) + ["", ""])[:3]
            value = value.removesuffix("\n").removesuffix(" .")
            if subject not in nodes and subject not in counts:
                continue
            if predicate == CITES and value not in nodes:
                continue
            if predicate == CITATION_COUNT:
                counts.add(value)  # get_citations.py writes its triples after this one
            kept.append(line)
    return kept
