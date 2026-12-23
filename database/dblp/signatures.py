"""Stable names for DBLP's author and editor signatures.

A signature links a publication to one author or editor and stores the position in the
author list. DBLP publishes signatures as blank nodes ("_:bn26569573"), i.e. without a
name. The labels change with every fetch, which breaks two things for us:

  * Data from two fetches, e.g. a venue and an import, ends up in the index twice.
  * A signature on its own doesn't show whose it is, but a newer version of a publication
    has to replace the older one together with its signatures (see ../dataset.py).

So each signature gets a name built from its publication, role and position, which
together are unique (checked for all 276,574 signatures of the 2026-06-24 data):

    <https://ir.webis.de/kg/signature/conf/adcs/Brkic02/a1>    a = author, e = editor
"""
import re
import urllib.parse

from . import DblpError

DBLP = "https://dblp.org/rdf/schema#"
RECORD = "https://dblp.org/rec/"
SIGNATURE = "https://ir.webis.de/kg/signature/"
HAS_SIGNATURE = f"<{DBLP}hasSignature>"

_BLANK_SUBJECT = re.compile(r"^(_:[A-Za-z0-9_.-]+) <([^>]*)> (.*) \.$")
_BLANK_OBJECT = re.compile(r"^(\S+ (<[^>]*>)) (_:[A-Za-z0-9_.-]+) \.$")


class UnknownSignature(DblpError):
    """A publication points to a signature that is missing from the same fetch."""


def _key(publication: str) -> str:
    return publication[len(RECORD):] if publication.startswith(RECORD) else urllib.parse.quote(publication, safe="")


def publication_of(signature: str) -> str:
    """The publication (as "<IRI>") that a signature with a name from here belongs to."""
    key = signature.strip("<>")[len(SIGNATURE):].rsplit("/", 1)[0]
    return f"<{RECORD}{key}>" if "%3A%2F%2F" not in key else f"<{urllib.parse.unquote(key)}>"


def has_blank_nodes(lines) -> bool:
    return any(line.startswith("_:") or _BLANK_OBJECT.match(line) for line in lines)


def name_signatures(parts: dict[str, list[str]], strict: bool = True) -> dict[str, list[str]]:
    """Replace all blank nodes in `parts` (N-Triples lines, any grouping).

    All parts must come from the same fetch, because the labels are only valid there.
    Pointers to other blank nodes (datacite:hasIdentifier) are deliberately dropped: we
    never fetch those nodes, so the pointer leads nowhere, and the identifiers are also
    there as dblp:doi, dblp:orcid, owl:sameAs, dblp:webpage etc. This is a difference from
    DBLP's own data; all of them are listed in backend/SCHEMA.md.

    A signature that is referenced but missing means DBLP changed its data during the
    fetch: strict raises UnknownSignature, otherwise the reference is dropped.
    """
    publication, role, position = {}, {}, {}
    for lines in parts.values():
        for line in lines:
            m = _BLANK_SUBJECT.match(line)
            if not m:
                continue
            label, predicate, value = m.groups()
            if predicate == f"{DBLP}signaturePublication":
                publication[label] = value.strip("<>")
            elif predicate == f"{DBLP}signatureOrdinal":
                position[label] = re.sub(r'^"(\d+)".*$', r"\1", value)
            elif value == f"<{DBLP}AuthorSignature>":
                role[label] = "a"
            elif value == f"<{DBLP}EditorSignature>":
                role[label] = "e"

    names: dict[str, str] = {}
    for label, pub in publication.items():
        if label in role and label in position:
            names[label] = f"<{SIGNATURE}{_key(pub)}/{role[label]}{position[label]}>"

    def rename(line: str) -> str | None:
        if line.startswith("_:"):
            label, rest = line.split(" ", 1)
            if label not in names:
                if strict:
                    raise UnknownSignature(f"incomplete signature {label}")
                return None
            line = f"{names[label]} {rest}"
        m = _BLANK_OBJECT.match(line)
        if not m:
            return line
        start, predicate, label = m.groups()
        if label in names:
            return f"{start} {names[label]} ."
        if strict and predicate == HAS_SIGNATURE:
            raise UnknownSignature(f"{start.split(' ')[0]} points to the missing signature {label}")
        return None

    return {part: [new for new in map(rename, lines) if new is not None]
            for part, lines in parts.items()}
