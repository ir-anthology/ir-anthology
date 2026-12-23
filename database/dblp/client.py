"""HTTP access to DBLP's public SPARQL endpoint."""
import re
import time

import httpx

from . import DblpError

ENDPOINT = "https://sparql.dblp.org/sparql"
PAGE = 100_000
USER_AGENT = "ir-anthology (+https://ir.webis.de)"

# One N-Triples line as sparql.dblp.org writes it (bare integers included, e.g. for
# dblp:signatureOrdinal). Checked against all 5.8M lines of the 2026-06-24 data.
TRIPLE = re.compile(
    r'^(<[^>]*>|_:[A-Za-z0-9_.-]+) <[^>]*> '
    r'(<[^>]*>|_:[A-Za-z0-9_.-]+|"(?:[^"\\]|\\.)*"(?:\^\^<[^>]*>|@[A-Za-z][A-Za-z0-9-]*)?|[0-9]+) \.$')


class DblpClient:
    """Synchronous and thread-safe. The defaults suit the unattended full fetch: be
    patient, retry often. For a request someone is waiting for, use `interactive()`."""

    def __init__(self, attempts: int = 6, retry_delay: float = 10, read_timeout: float | None = None):
        self.attempts = attempts
        self.retry_delay = retry_delay
        self.http = httpx.Client(
            timeout=httpx.Timeout(connect=60, read=read_timeout, write=60, pool=None),
            headers={"User-Agent": USER_AGENT})

    @classmethod
    def interactive(cls) -> "DblpClient":
        return cls(attempts=3, retry_delay=2, read_timeout=60)

    def construct(self, query: str, what: str) -> list[str]:
        """All triples of a CONSTRUCT query without LIMIT/OFFSET, as N-Triples lines.
        Fetched page by page until a page comes back empty; needs an ORDER BY."""
        lines: list[str] = []
        offset = 0
        while True:
            text = self._post(f"{query}\nLIMIT {PAGE} OFFSET {offset}",
                              "application/n-triples", f"{what}, offset {offset}").text
            page = [line for line in text.splitlines() if line]
            if not page:
                return lines
            for line in page:
                if not TRIPLE.match(line):
                    raise DblpError(f"{what}: DBLP's answer is not N-Triples: {line[:200]!r}")
            lines += page
            offset += PAGE

    def select(self, query: str, what: str) -> list[dict[str, str]]:
        """Rows of a SELECT query as {variable: value}."""
        r = self._post(query, "application/sparql-results+json", what)
        try:
            return [{var: cell["value"] for var, cell in row.items()}
                    for row in r.json()["results"]["bindings"]]
        except (ValueError, KeyError, TypeError) as e:
            raise DblpError(f"{what}: DBLP's answer is not a SPARQL result: {r.text[:200]!r}") from e

    def _post(self, query: str, accept: str, what: str) -> httpx.Response:
        error = ""
        for attempt in range(1, self.attempts + 1):
            try:
                # POST: queries that list many proceedings are too long for a URL.
                r = self.http.post(ENDPOINT, data={"query": query}, headers={"Accept": accept})
                if r.status_code == 200:
                    return r
                error = f"HTTP {r.status_code}: {r.text[:200]!r}"
                if r.status_code != 429 and r.status_code < 500:
                    break  # the query itself is wrong: retrying won't help
            except httpx.TransportError as e:
                error = f"{type(e).__name__}: {e}"
            if attempt < self.attempts:
                time.sleep(self.retry_delay)
        raise DblpError(f"{what}: {error}")
