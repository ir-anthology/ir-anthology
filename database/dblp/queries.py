"""All queries we send to DBLP.

Every import works the same way: a *scope* selects publications (as ?pub), and
`describe()` fetches all triples of those publications, their authors, their editors or
their signatures. A new kind of import only needs a new scope.

Queries have no LIMIT/OFFSET; DblpClient.construct() adds them page by page. IRIs are
spliced in as they are, so callers must pass checked ones (see manager.main.Iri).
"""

PREFIXES = """PREFIX dblp: <https://dblp.org/rdf/schema#>
PREFIX bibtex: <http://purl.org/net/nknouf/ns/bibtex#>"""


def describe(variable: str, selection: str) -> str:
    """All triples of the nodes that `selection` binds to ?`variable`."""
    return f"""{PREFIXES}
CONSTRUCT {{ ?{variable} ?p ?o }}
WHERE {{
  {{ SELECT DISTINCT ?{variable} WHERE {{ {selection} }} }}
  ?{variable} ?p ?o .
}}
ORDER BY ?{variable} ?p ?o"""


def node(iri: str) -> str:
    """Selection of one known node, e.g. a stream or a person: describe("node", node(iri))."""
    return f"VALUES ?node {{ <{iri}> }}"


# ---------------------------------------------------------------- scopes: bind ?pub

def in_stream(stream: str) -> str:
    return f"?pub dblp:publishedInStream <{stream}> ."


def in_stream_and_year(stream: str, year: int) -> str:
    return (f"?pub dblp:publishedInStream <{stream}> ; dblp:yearOfPublication ?year . "
            f'FILTER(STR(?year) = "{year}")')


def in_proceedings(proceedings: list[str]) -> str:
    """The proceedings volumes themselves and every paper in them."""
    values = " ".join(f"<{iri}>" for iri in proceedings)
    return (f"{{ VALUES ?pub {{ {values} }} }} UNION "
            f"{{ VALUES ?proceedings {{ {values} }} ?pub dblp:publishedAsPartOf ?proceedings . }}")


def by_person(person: str) -> str:
    return f"{{ ?pub dblp:authoredBy <{person}> }} UNION {{ ?pub dblp:editedBy <{person}> }}"


def one_publication(publication: str) -> str:
    return f"VALUES ?pub {{ <{publication}> }}"


# ---------------------------------------------------------------- finding proceedings

def proceedings_of_stream(stream: str) -> str:
    return f"""{PREFIXES}
SELECT DISTINCT ?proceedings ?title WHERE {{
  ?proceedings dblp:publishedInStream <{stream}> ;
               dblp:bibtexType bibtex:Proceedings ;
               dblp:title ?title .
}}"""


def proceedings_by_title(title: str, abbreviation: str) -> str:
    """Proceedings whose title contains the abbreviation or the full title as a word."""
    a, t = escape(abbreviation), escape(title)
    contains = " || ".join(f'CONTAINS(?title, "{s}")'
                           for s in (f" {a} ", f" {a}@", f" {a},", f" {t} ", f" {t},"))
    return f"""{PREFIXES}
SELECT DISTINCT ?proceedings ?title WHERE {{
  ?proceedings dblp:bibtexType bibtex:Proceedings ;
               dblp:title ?title .
  FILTER({contains})
}}"""


def escape(text: str) -> str:
    """Escape text for a "..." literal in SPARQL and N-Triples."""
    for char, escaped in (("\\", "\\\\"), ('"', '\\"'), ("\n", "\\n"), ("\r", "\\r"), ("\t", "\\t")):
        text = text.replace(char, escaped)
    return text
