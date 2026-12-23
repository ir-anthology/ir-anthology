"""What to fetch from DBLP for each kind of import.

Every function returns {part: N-Triples lines}. The parts only matter to get_data.py,
which writes one file per part; `merge()` turns them into one sorted list.
"""
import re
import urllib.parse

from . import queries
from .client import DblpClient
from .signatures import UnknownSignature, name_signatures

DBLP = "https://dblp.org/rdf/schema#"
BIBTEX = "http://purl.org/net/nknouf/ns/bibtex#"
EX = "https://ir.webis.de/kg#"
RDF_TYPE = "http://www.w3.org/1999/02/22-rdf-syntax-ns#type"
CUSTOM_WORKSHOP = "https://ir.webis.de/anthology/venues/workshops+"

Parts = dict[str, list[str]]

_TITLE = re.compile(rf'^(<[^>]+>) <{re.escape(DBLP)}title> "(.*)"[^"]*$')
_LAST_YEAR = re.compile(r".*([12][0-9]{3})", re.DOTALL)
_ILLEGAL_IN_IRI = re.compile(r'[\x00-\x20<>"{}|^`\\/%]')


def merge(parts: Parts) -> list[str]:
    return sorted({line for lines in parts.values() for line in lines})


def year_in_title(title: str) -> str | None:
    """The year of a conference, from the title of its proceedings: the last number that
    looks like a year. DBLP's yearOfPublication can be a year later than the event."""
    m = _LAST_YEAR.match(title)
    return m.group(1) if m else None


def stream(client: DblpClient, iri: str, year: int | None = None, workshop: bool = False) -> Parts:
    """A journal, conference or workshop: everything, or only one year.

    For one year, conferences are selected by their proceedings (year in the title),
    streams without matching proceedings, e.g. journals, by year of publication."""
    if year is None:
        scope = queries.in_stream(iri)
    else:
        found = [row["proceedings"]
                 for row in client.select(queries.proceedings_of_stream(iri), f"proceedings of {iri}")
                 if year_in_title(row["title"]) == str(year)]
        scope = queries.in_proceedings(found) if found else queries.in_stream_and_year(iri, year)

    description = _describe(client, "node", queries.node(iri), iri)
    if workshop and description:
        description.append(f"<{iri}> <{RDF_TYPE}> <{EX}Workshop> .")
    parts = _publications(client, scope, iri, **{"workshop" if workshop else "stream": description})
    parts["yearOfConference"] = _years_of_conference(parts["publications"])
    return parts


def person(client: DblpClient, iri: str) -> Parts:
    """A person and all their publications, also those outside the anthology's venues."""
    return _publications(client, queries.by_person(iri), iri,
                         person=_describe(client, "node", queries.node(iri), iri))


def publication(client: DblpClient, iri: str) -> Parts:
    return _publications(client, queries.one_publication(iri), iri)


def custom_workshop_iri(abbreviation: str) -> str:
    return CUSTOM_WORKSHOP + _ILLEGAL_IN_IRI.sub(
        lambda m: urllib.parse.quote(m.group(), safe=""), abbreviation.lower())


def custom_workshop_title(abbreviation: str, title: str) -> str:
    return f"{title} ({abbreviation})"


def custom_workshop(client: DblpClient, abbreviation: str, title: str, proceedings: list[str]) -> Parts:
    """A workshop without a DBLP stream: creates a stream and puts the given proceedings
    and their papers into it."""
    iri = custom_workshop_iri(abbreviation)
    parts = _publications(client, queries.in_proceedings(proceedings), f"workshop {abbreviation}")
    if not parts["publications"]:
        return {}
    years = _years_of_conference(parts["publications"])
    found = {line.split(" ", 1)[0] for line in parts["publications"]}
    undated = found - {line.split(" ", 1)[0] for line in years}
    for p in proceedings:  # no year in the title: use the one in DBLP's key, if any
        m = re.search(r"[12][0-9]{3}", p)
        if m and f"<{p}>" in undated:
            years.append(f'<{p}> <{EX}yearOfConference> "{m.group()}" .')
    parts["yearOfConference"] = years
    parts["workshop"] = [
        f"<{iri}> <{RDF_TYPE}> <{EX}Workshop> .",
        f'<{iri}> <{DBLP}primaryStreamTitle> "{queries.escape(custom_workshop_title(abbreviation, title))}" .',
        *(f"{pub} <{DBLP}publishedInStream> <{iri}> ." for pub in sorted(found)),
    ]
    return parts


def imported(client: DblpClient, details: dict) -> Parts:
    """Fetch what an import from the admin panel asked for: `details` as stored with the
    patch, i.e. the fields of manager.main.Import or CustomWorkshop. {} if DBLP has no
    publications for it."""
    if "proc_iris" in details:
        parts = custom_workshop(client, details["abbreviation"], details["title"], details["proc_iris"])
    elif details["type"] == "person":
        parts = person(client, details["iri"])
    elif details["type"] == "publication":
        parts = publication(client, details["iri"])
    else:
        parts = stream(client, details["iri"], details.get("year"), workshop=details["type"] == "workshop")
    return parts if parts.get("publications") else {}


def find_proceedings(client: DblpClient, title: str, abbreviation: str, year: int | None) -> list[dict]:
    """Candidates for a custom workshop: [{"proc": IRI, "title": ..., "year": ...}]."""
    result = []
    for row in client.select(queries.proceedings_by_title(title, abbreviation), "proceedings search"):
        found = year_in_title(row["title"])
        if found and (year is None or found == str(year)):
            result.append({"proc": row["proceedings"], "title": row["title"], "year": found})
    return result


# ---------------------------------------------------------------- shared by all imports

def _describe(client: DblpClient, variable: str, selection: str, what: str) -> list[str]:
    return client.construct(queries.describe(variable, selection), f"{variable} of {what}")


def _publications(client: DblpClient, scope: str, what: str, **more: list[str]) -> Parts:
    """The publications in `scope` with their authors, editors and signatures, plus the
    already fetched parts in `more`. No blank nodes are left in the result."""
    for attempt in (1, 2):
        parts = {
            **more,
            "publications": _describe(client, "pub", scope, what),
            "authors": _describe(client, "author", f"{scope} ?pub dblp:authoredBy ?author .", what),
            "editors": _describe(client, "editor", f"{scope} ?pub dblp:editedBy ?editor .", what),
            "signatures": _describe(client, "signature", f"{scope} ?pub dblp:hasSignature ?signature .", what),
        }
        try:
            return name_signatures(parts)
        except UnknownSignature as e:
            if attempt == 2:
                raise UnknownSignature(f"{what}: DBLP's data changed during the fetch ({e})") from e
    raise AssertionError("unreachable")


def _years_of_conference(publications: list[str]) -> list[str]:
    volumes = {line.split(" ", 1)[0] for line in publications
               if line.endswith(f" <{DBLP}bibtexType> <{BIBTEX}Proceedings> .")}
    years = []
    for line in publications:
        m = _TITLE.match(line)
        if m and m.group(1) in volumes and (year := year_in_title(m.group(2))):
            years.append(f'{m.group(1)} <{EX}yearOfConference> "{year}" .')
    return years
