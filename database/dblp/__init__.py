"""Everything that talks to DBLP: queries, HTTP, and turning the answers into N-Triples.

    client.py       HTTP access to sparql.dblp.org (retries, paging, response checks)
    queries.py      all SPARQL queries
    fetch.py        what to fetch for a stream, person, publication or custom workshop
    signatures.py   stable names for DBLP's unnamed author signatures

Used by ../get_data.py (all streams) and ../manager (single imports from the admin panel).
"""


class DblpError(Exception):
    """DBLP is unreachable, or its answer is unusable."""
