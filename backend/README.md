# IR Anthology — Backend

FastAPI REST API that translates HTTP requests into SPARQL queries against a QLever triplestore, and passes the requests of the GitLab-authenticated admin panel on to the database's manager.

## Tech stack

| Concern | Tool |
|---|---|
| Framework | FastAPI (`fastapi[standard]`) |
| Language | Python 3.14 |
| Server | Uvicorn (bundled with `fastapi[standard]`) |
| HTTP client | `httpx` — async, shared `AsyncClient` on `app.state` |
| Data validation | Pydantic v2 |
| Data access | Raw SPARQL — no ORM |
| Auth | GitLab OAuth2 token introspection (`/oauth/userinfo`) |
| Dependencies | `pip install -r requirements.txt` (pinned: `fastapi[standard]`, `httpx`, `pydantic`) |

## Project structure

```
backend/
├── Dockerfile           python:3.14.5-trixie; entrypoint: fastapi run main.py; port 8000
├── requirements.txt     pinned direct dependencies (fastapi[standard], httpx, pydantic)
├── main.py              all route handlers, shared httpx client, SPARQL helpers, Pydantic models
├── auth_utils.py        require_admin dependency — GitLab userinfo check per request
├── sparqlTemplates.py   all SPARQL query templates
└── bibtex.py            BibTeX key derivation, Unicode escaping, entry formatting
```

## Configuration

### Environment variables

| Variable | Default | Purpose |
|---|---|---|
| `SPARQL_ENDPOINT` | `https://database-ir-anthology.srv.webis.de/` | Where queries go. Set it to `http://localhost:7016/` for a local database |
| `MANAGER_URL` | `http://localhost:7017` | The database's manager API (see [`../database/README.md`](../database/README.md#manager)). **Must be set in production**; only the admin endpoints use it |
| `SPARQL_ACCESS_TOKEN` | `""` | Sent to the manager. Must be the same as in the database container; plain queries don't need it |

The backend stores nothing on disk and needs no volume.

### Hardcoded constants

These must be changed in source:

| Constant | File | Value |
|---|---|---|
| `GITLAB_URL` | `auth_utils.py` | `https://git.webis.de` |
| `ADMIN_GROUP` | `auth_utils.py` | `auth/auth-webis-admin` |

### CORS

Allowed origins (regex): `https://.*\.webis\.de` and `http://localhost(:\d+)?`. Methods: GET, POST, DELETE. Note `127.0.0.1` does not match the `localhost` pattern — a browser client must use `localhost`, not `127.0.0.1`, to avoid CORS errors.

## Commands

```sh
pip install -r requirements.txt

fastapi dev main.py     # development — auto-reload, port 8000
fastapi run main.py     # production
```

```sh
# Docker
docker build -t ir-anthology-backend .
docker run -p 8000:8000 \
  -e SPARQL_ACCESS_TOKEN=your_token \
  -e MANAGER_URL=http://database:7017 \
  ir-anthology-backend
```

Interactive API docs are available at `http://localhost:8000/docs` when running.

## API endpoints

### ID encoding

Path segments labelled `{id}` are DBLP URIs with `/` replaced by `+` (see `get_uri_from_id()` in `main.py`). So `/api/conferences/journals+tois` maps to `https://dblp.org/journals/tois`. The reconstructed URI is validated against SPARQL's IRIREF grammar and rejected with 400 if it contains a character that isn't legal inside `<...>` (this is also what stops the path segment from being used to inject SPARQL).

### Public endpoints

**Tables** — four separate endpoints, one per entity, sharing the same paging/sort/filter query params (see below). Each merges in a `Years` column (a `"<year>@@<count>, ..."`-encoded string, see `decodeYearCounts()` in the frontend) except `/api/table/years` itself.

| Method | Path | SPARQL template(s) | Key response vars |
|---|---|---|---|
| GET | `/api/table/authors` | `AUTHOR_TABLE_TEMPLATE` + `AUTHOR_YEAR_COUNTS_TEMPLATE` | `Entity`, `URI`, `Publications`, `Venues`, `Years` |
| GET | `/api/table/venues` | `VENUE_TABLE_TEMPLATE` + `VENUE_YEAR_COUNTS_TEMPLATE` | `Entity`, `URI`, `Publications`, `Authors`, `VenueType`, `Years` |
| GET | `/api/table/years` | `YEARS_TABLE_TEMPLATE` | `Entity`, `URI`, `Publications`, `Venues`, `Authors` |
| GET | `/api/table/publications` | `PUBLICATION_TABLE_TEMPLATE` | `Entity`, `URI`, `Year`, `Venue`, `VenueURI`, `Authors`, `authors`, `authorIds` |

**Table query parameters** (all four endpoints):

| Param | Default | Description |
|---|---|---|
| `sort_by` | entity-specific (see `entityDefaultSort` on the frontend) | Variable name to sort by; falls back to `Entity ASC` if invalid |
| `order` | entity-specific | `ASC` or `DESC` |
| `page` | `1` | 1-based page number |
| `limit` | `50` | Results per page |
| `filter_<key>` | — | Becomes `FILTER(CONTAINS(LCASE(?<key>_label), LCASE("value")))`. `<key>` must match `^[A-Za-z][A-Za-z0-9]*$` (validated to keep it safe to splice into a SPARQL variable name — see `_SAFE_FILTER_KEY` in `main.py`); it only has any effect if a `?<key>_label` variable is actually bound in `_ENTITY_TABLE_BODY` (today: `Author`, `Venue`, `Publication`, `Year`). Comma-separated values within one key are OR-ed. |

**Everything else:**

| Method | Path | SPARQL template | Key response vars |
|---|---|---|---|
| GET | `/api/conferences` | `ANTHOLOGY_CONFERENCES_QUERY_TEMPLATE` | `stream`, `venue_label`, `year`, `type` |
| GET | `/api/conferences/{id}` | `VENUE_PROCEEDINGS_TEMPLATE` | `year`, `title`, `streamTitle`, `pub`, `type`, `proc` |
| GET | `/api/conferences/{id}/{year}/inproceedings` | `INPROCEEDINGS_FROM_PROCEEDINGS_TEMPLATE` | `title`, `doi`, `book`, `pub`, `authors`, `authorIds` |
| GET | `/api/conferences/{id}/{year}/proceedings` | `VENUE_YEAR_PROCEEDINGS_QUERY_TEMPLATE` | `title`, `doi`, `pub`, `streamTitle` |
| GET | `/api/conferences/{id}/{year}/loose` | `CONFERENCE_LOOSE_PAPERS_TEMPLATE` | `title`, `doi`, `pub`, `streamTitle`, `authors`, `authorIds` |
| GET | `/api/workshops` | `ANTHOLOGY_WORKSHOPS_QUERY_TEMPLATE` | `stream`, `venue_label`, `year`, `type` |
| GET | `/api/workshops/proceedings` | `WORKSHOPS_PROCEEDINGS_TEMPLATE` | `year`, `title`, `streamTitle`, `pub`, `type`, `proc` |
| GET | `/api/workshops/{year}/inproceedings` | `WORKSHOPS_INPROCEEDINGS_FROM_PROCEEDINGS_TEMPLATE` | `title`, `doi`, `book`, `pub`, `authors`, `authorIds` |
| GET | `/api/workshops/{year}/proceedings` | `WORKSHOPS_YEAR_PROCEEDINGS_QUERY_TEMPLATE` | `title`, `doi`, `pub`, `streamTitle` |
| GET | `/api/workshops/{year}/loose` | `WORKSHOPS_LOOSE_PAPERS_TEMPLATE` | `title`, `doi`, `pub`, `authors`, `authorIds` |
| GET | `/api/journals` | `ANTHOLOGY_JOURNALS_QUERY_TEMPLATE` | `stream`, `venue_label`, `year`, `type` |
| GET | `/api/journals/{id}` | `JOURNAL_OVERVIEW_TEMPLATE` | `year`, `volume`, `number`, `journalTitle`, `count` |
| GET | `/api/journals/{id}/{year}` | `JOURNAL_YEAR_TEMPLATE` | `title`, `journalTitle`, `volume`, `number`, `doi`, `pub`, `authors`, `authorIds` |
| GET | `/api/people` | `PEOPLE_TEMPLATE` | `person`, `name` |
| GET | `/api/people/{id}` | `PERSON_TEMPLATE` | `title`, `year`, `doi`, `pub`, `name`, `book`, `booktitle`, `streamTitle`, `stream`, `authors`, `authorIds`, … |
| GET | `/api/publications` | `PUBLICATIONS_TEMPLATE` | `pub`, `title` |
| GET | `/api/publications/{id}` | `BIB_PUBLICATION_TEMPLATE` | `title`, `booktitle`, `pages`, `publisher`, `doi`, `url`, `year`, `book`, `pub`, `stream`, `streamTitle`, `volume`, `number`, `isbn`, `bibtexType`, `authors`, `authorIds`, `editors`, `editorIds`, … + `"bibtex"` string |

`/api/publications/{id}` is the only endpoint that adds a non-SPARQL field: the response includes a `"bibtex"` key containing the generated BibTeX entry string (see [BibTeX generation](#bibtex-generation)).

### Admin endpoints

All admin endpoints require `Authorization: Bearer <token>` where the token is a valid GitLab OAuth2 access token for a member of the admin group.

The backend only checks the user and passes the request on to the database's manager, whose errors it passes back. Additionally: 502 if the manager is not reachable or refuses the token, 504 if it doesn't answer in time, 503 while the database is starting.

#### GET /api/admin/patches

Returns all saved patch files with audit metadata.

```json
{
  "patches": [
    {
      "filename": "2024-01-15T10-30-00Z_sigir-2023.nt",
      "timestamp": "2024-01-15T10:30:00+00:00",
      "user_name": "Jane Doe",
      "user_email": "jane@example.com",
      "action": "import",
      "details": { "type": "conference", "iri": "https://dblp.org/...", "year": 2023 },
      "triples": 4521,
      "state": "visible"
    }
  ]
}
```

| `state` | Meaning |
|---|---|
| `visible` | In the index |
| `pending` | Saved, but not in the index yet (about 15 seconds, or until the running job is done) |
| `covered` | The venues from the last refresh contain all of it, so the import isn't needed any more |
| `not_found` | DBLP had nothing for it at the last refresh, so it isn't shown any more |

#### DELETE /api/admin/patches/{filename}

Undoes an import: deletes the patch and starts a job (`reindex`) that removes its data from the index, except what the venues or other imports also contain (such as authors who have further publications).

Response: `{ "filename": "..." }`. 404 if the patch doesn't exist.

#### POST /api/admin/import

Fetches data from DBLP, saves it and starts a job (`reindex`) that makes it visible, which takes about 15 seconds. Follow it with `GET /api/admin/jobs/current`. If another job is running, it starts after that one.

```json
{ "iri": "https://dblp.org/streams/conf/sigir", "type": "conference", "year": 2023 }
```

`type` must be one of: `journal`, `conference`, `workshop`, `person`, `publication`. `year` is optional (ignored for `person` and `publication`).

Response: `{ "filename": "...", "triples": 4521 }`

404 if DBLP has no publications for it, 409 for a `workshop` import of a venue in `database/streams.txt` (it would turn the conference into a workshop), 422 for an invalid IRI, type or year.

#### POST /api/admin/workshop/custom/preview

Searches DBLP for proceedings matching the given title/abbreviation and returns candidates without writing anything.

```json
{ "abbreviation": "DESIRES", "title": "Designing Information Retrieval Evaluation Studies", "year": 2021 }
```

Response: `{ "proceedings": [{ "proc": "https://dblp.org/...", "title": "...", "year": "2021" }] }`

#### POST /api/admin/workshop/custom

Creates a custom workshop stream from a specific set of proceedings IRIs (obtained from the preview endpoint).

```json
{
  "abbreviation": "DESIRES",
  "title": "Designing Information Retrieval Evaluation Studies",
  "year": 2021,
  "proc_iris": ["https://dblp.org/rec/conf/desires/2021"]
}
```

Response: `{ "filename": "...", "triples": 312 }`, visible after the `reindex` job as above. 409 if another custom workshop with a different title already uses the abbreviation.

Creates a synthetic stream at `https://ir.webis.de/anthology/venues/workshops+<abbreviation_lower>`, links the provided proceedings to it, and fetches all papers, authors, and signatures from DBLP.

#### POST /api/admin/refresh, POST /api/admin/citations

Start a job that fetches all data from DBLP again (including CORE rankings and citations), or only updates the citations from OpenAlex. Both re-index afterwards. They answer 202 with the state of the job, or 409 if a job is already running. If something fails, the current data stays. `?force=true` accepts new data even if it has less than 90% of the current publications.

#### GET /api/admin/jobs/current

The running job, or the last one, or `null` if there was none since the database started.

```json
{
  "job": {
    "kind": "refresh", "status": "running", "step": "Fetching from DBLP",
    "started_at": "2026-12-23T09:30:41+00:00", "finished_at": null,
    "error": null, "needs_force": false, "warnings": [], "log": ["== Fetching from DBLP", "…"]
  }
}
```

`status` is `running`, `succeeded` or `failed`. `needs_force` is `true` if the job only failed because of the 90% check.

## SPARQL query patterns

### Read queries

All reads use `main.py`'s `sparql_post` helper:

```python
await client.post(
    SPARQL_ENDPOINT,
    headers={"Content-Type": "application/sparql-query", "Accept": "application/sparql-results+json"},
    content=query,
)
```

**Key vocabulary:**
- `dblp:publishedInStream` — links a publication to its venue stream
- `dblp:bibtexType` — `bibtex:Proceedings`, `bibtex:Inproceedings`, `bibtex:Article`
- `ex:yearOfConference` — custom triple injected at import time (conference year can differ from publication year); queries use `COALESCE(?eventYear, ?pubYear)` to prefer it over `dblp:yearOfPublication`
- `dblp:hasSignature` → `dblp:signatureOrdinal` + `dblp:signatureDblpName` — used for ordered author lists

**Author ordering:** a `GROUP_CONCAT` packs all authors into a single string with `"<ordinal>@@<name>"` entries (comma-separated). `bibtex.py`'s `decode_ordered()` unpacks and re-sorts by ordinal. The same encoding is used for `authorIds`.

**`/api/table` filter injection:** `filter_<key>=value` query params become `FILTER(CONTAINS(LCASE(?label), LCASE("value")))` SPARQL clauses. Multiple values for the same key are OR-ed; multiple keys are AND-ed. The combined string is interpolated into `$FILTERS`, which appears in `_ENTITY_TABLE_BODY` (shared by `AUTHOR_TABLE_TEMPLATE`, `VENUE_TABLE_TEMPLATE`, and `YEARS_TABLE_TEMPLATE`) as well as `PUBLICATION_TABLE_TEMPLATE`.

**For the full RDF vocabulary and query idioms** (workshop-stream collapse, ordinal-encoded author lists, the `ex:yearOfConference`/`dblp:yearOfEvent` distinction, etc.) **see [`SCHEMA.md`](./SCHEMA.md)** — written for an LLM agent to use before writing new SPARQL against this store.

### Writes

The backend never writes to the database itself. `call_manager()` in `main.py` passes admin requests on to the manager.

## Authentication

No session, no JWT. Every request to an admin endpoint makes a live call to GitLab:

1. Bearer token extracted from `Authorization` header
2. `GET https://git.webis.de/oauth/userinfo` called with that token
3. Non-200 response → HTTP 401 "Invalid or expired token"
4. `groups` array in the response does not contain `auth/auth-webis-admin` → HTTP 403
5. Full userinfo dict (with `name`, `email`) returned to the handler; name and email are stored with each import

## Imports

Fetching from DBLP, storing and undoing imports, and re-indexing is done by the database container, see [`../database/README.md`](../database/README.md#imports-and-undo).

`person` imports are **not** filtered by venue: they add every publication DBLP has for that person, regardless of whether it's IR-relevant, and so can add publications from streams this anthology doesn't otherwise track.

## BibTeX generation

`bibtex.py` generates a BibTeX entry string for each publication requested via `/api/publications/{id}`. The entry type (`@inproceedings`, `@proceedings`, `@article`) is determined by `dblp:bibtexType`. The citation key is derived from first-author last name + year + first non-stopword title word. Unicode characters are escaped to LaTeX sequences using `BIBTEX_CHAR_MAP`. Trailing dots are stripped from `title` and `booktitle` fields.
