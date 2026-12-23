# IR Anthology — Database

QLever SPARQL triplestore seeded with a curated subset of the DBLP knowledge graph, covering Information Retrieval journals, conferences, and workshops. A small manager process runs QLever, owns all data files, and offers an internal HTTP API for imports, data refreshes and citation updates.

## Tech stack

| Concern | Tool |
|---|---|
| SPARQL engine | QLever (`adfreiburg/qlever`) |
| Manager | FastAPI (`manager/`), dependencies in `requirements.txt` |
| Ports | 7016 SPARQL (QLever), 7017 manager API (internal) |
| Index format | N-Triples (`.nt`) |
| Data source | `sparql.dblp.org` — paginated CONSTRUCT queries |
| Index | `data/index/<time>/anthology` (manager), `data/test` (`qlever` CLI) |
| CLI tooling | `qlever` (from `packages.qlever.dev`) |

## Project structure

```
database/
├── Dockerfile                          adfreiburg/qlever base + Python venv; entrypoint: run_qlever.sh
├── run_qlever.sh                       entrypoint: start the manager (default), or only fetch data (arg "true")
├── manager/                            main process of the container: runs QLever, HTTP API on port 7017
│   ├── main.py                         API endpoints; what refresh, citation update and start do
│   ├── qlever.py                       build the index; start, watch, replace, stop and warm up qlever-server
│   ├── patches.py                      admin imports: save, list, undo
│   └── jobs.py                         long tasks in the background, one at a time
├── dblp/                               all access to sparql.dblp.org
│   ├── fetch.py                        what to fetch for a stream, person, publication, custom workshop
│   ├── queries.py                      the SPARQL queries
│   ├── client.py                       paging, retries, checks
│   └── signatures.py                   names for author/editor signatures (see "Signatures")
├── dataset.py                          which files and which version of the data get indexed (see "Imports and undo")
├── get_data.py                         fetches all streams and imports, runs the enrichment steps
├── tests/                              python3 -m unittest discover -t . -s tests
├── requirements.txt                    Python packages of the image
├── Qleverfile                          configuration of the qlever CLI
├── core_rankings.tsv                   CORE ranks of the venues, matched to DBLP streams (see "CORE rankings")
├── core_rankings_to_nt.sh              enrichment: core_rankings.tsv → data/rankings/core_rankings.nt
├── ICORE2026.csv                       CORE conference list as exported from portal.core.edu.au (source of the TSV)
├── CORE2020_journals.csv               CORE journal list (last edition; journal ranking ended 2022)
├── get_citations.py                    enrichment: OpenAlex citation counts + IR-internal citation links → data/citations/
├── streams.txt                         38 DBLP stream URIs (journals + conferences)
├── workshop_streams.txt                45 DBLP workshop stream URIs
├── warmup/                             warm-up queries pinned at startup (generated, not committed)
└── data/                               all data (not committed; a volume in production)
    ├── index/                          QLever index, rebuilt at every start (~100 MB)
    ├── chunks/                         result of the last refresh: venues, imports/ and fetch.json (get_data.py)
    ├── rankings/                       core_rankings.nt, generated from core_rankings.tsv
    ├── citations/                      openalex.nt + title-match cache (get_citations.py)
    └── patches/                        imports from the admin panel as they were made (.nt + .meta.json)
```

## Configuration

### Qleverfile (local dev)

The `Qleverfile` in this directory drives the `qlever` CLI:

| Section | Key | Value |
|---|---|---|
| `[data]` | `NAME` | `data/test` (index file prefix) |
| `[data]` | `GET_DATA_CMD` | `python3 get_data.py` |
| `[server]` | `PORT` | `7016` |
| `[server]` | `ACCESS_TOKEN` | `1234` (dev default — set `SPARQL_ACCESS_TOKEN=1234` in env) |
| `[server]` | `MEMORY_FOR_QUERIES` | `10G` |
| `[server]` | `CACHE_MAX_SIZE` | `5G` |
| `[server]` | `TIMEOUT` | `30s` |
| `[runtime]` | `SYSTEM` | `native` (uses the locally installed `qlever-server` binary) |

### Server flags

The manager starts `qlever-server` with its own flags (`SERVER_FLAGS` in `manager/qlever.py`);
the `[server]` section of the Qleverfile only applies to `qlever start`. This table is checked
against the code in CI (`scripts/check_readme_flags.py`). `qlever-server --help` has the
authoritative description of each flag.

| Flag | Value | Meaning |
|---|---|---|
| `-i` | `data/index/<time>/anthology` | Index basename (required) |
| `-p` | `7016` | Port HTTP requests are served on |
| `-m` | `50G` | Limit on total memory for query processing **and** caching — the cache is counted inside this, so `-c` must stay below it |
| `-c` | `25G` | Max memory for all cache entries, pinned and not (`qlever-server`'s own default is `30G`; lowered to sit under `-m`) |
| `-e` | `1G` | Max size of a single cache entry (default is `5G`). Larger results are not cached **unless pinned** |
| `-k` | `500000` | Max number of cache entries (`qlever-server`'s own default is `1000`). Raised because entry count, not size, was evicting the cache: a single table request creates 15–39 entries, so 1000 was exhausted by roughly 25 filtered searches while using under 2% of the memory budget |
| `-s` | `60s` | Default query timeout (Qleverfile's native-dev default is `30s` — the two are independent, not a typo) |
| `-j` | `24` | Max number of queries processed simultaneously |
| `-a` | `$SPARQL_ACCESS_TOKEN` | Access token for restricted API calls |
| `--no-metrics-log` | — | Disables the per-query JSONL log (`data/test.metrics-log.jsonl`) that `qlever-server` otherwise writes **by default** — it is never rotated and had reached 7.1 GB in production. Unrelated to `--enable-metrics` below |
| `--enable-metrics` | — | Exposes a Prometheus `/metrics` endpoint on the main server port; reading it requires a valid access token. Serves in-memory counters only — it does not write the JSONL log above |

After each start the manager sends the queries in `warmup/*.rq` and pins their results in the
cache, so the landing pages are fast for the first visitor. Those files are **generated, never
committed**: the image build renders them from `backend/sparqlTemplates.py` with
`backend/scripts/gen_warmup_queries.py`, so they match the queries the backend sends. Each is
sent 20 times: QLever picks between equal-cost plans at random per request, each plan has its
own cache entries, and a single request would pin only one of them.

### Environment variables

| Variable | Purpose |
|---|---|
| `SPARQL_ACCESS_TOKEN` | Required. Protects SPARQL updates and the manager API; the backend needs the same value. `1234` locally (matches `ACCESS_TOKEN` in the Qleverfile), a secret in production. |
| `DATA_PATH` | Directory for all data. Defaults to `./data`; `/app/data` in the image. Must be writable and, in production, a volume: refreshed data and patches live only there. |
| `SPARQL_PORT`, `MANAGER_PORT`, `TRIAL_PORT` | Ports of QLever (default `7016`), the manager API (`7017`) and the short trial start of a new index (`7018`, only used inside the container). |
| `OPENALEX_API_KEY` | OpenAlex API key for `get_citations.py` (free, \$1/day budget). Needed for refreshes and citation updates. Without it the shared keyless budget (\$0.10/day per IP) is too small and the citation step fails, keeping the previous citations. |
| `OPENALEX_TITLE_BUDGET_USD` | Max spend on new OpenAlex title searches per run (default `0.5`; `0` disables them). See [Citations](#citations-openalex). |

## Commands

All commands must be run from the `database/` directory so the `Qleverfile` is discovered automatically.

```sh
# Install the qlever CLI (done automatically in the devcontainer via PostCreate.sh)
pip install qlever   # or: apt install qlever (packages.qlever.dev)

# First time — fetch data from sparql.dblp.org and build the index:
qlever get-data     # runs get_data.py; writes chunks to data/chunks/ (~2 min)
qlever index        # builds the QLever index from data/**/*.nt

# Every time — start the server on localhost:7016:
qlever start        # uses Qleverfile settings

# Other useful commands:
qlever stop         # stop the running server
qlever status       # check if the server is running
qlever log          # tail the server log
```

Run the manager instead of `qlever index` + `qlever start` to work on imports, undo or
refreshes. It builds the index itself and uses the same port 7016, so stop `qlever` first:

```sh
python3 -m manager                               # SPARQL on 7016, API docs on http://localhost:7017/docs
python3 -m unittest discover -t . -s tests       # tests, with their own tiny database
```

```sh
# Docker
docker build -t ir-anthology-database .
docker run -v ir-anthology-data:/app/data ir-anthology-database true       # first time: fetch the data, then exit
docker run -v ir-anthology-data:/app/data -p 7016:7016 -p 127.0.0.1:7017:7017 \
  -e SPARQL_ACCESS_TOKEN=your_secret -e OPENALEX_API_KEY=your_key \
  ir-anthology-database
```

The entrypoint has two modes:

- **Default**: the manager indexes the data on disk (a few seconds), starts QLever and warms it up. It never contacts DBLP by itself, so a restart after a crash is fast.
- **`true`**: only fetches data from DBLP and exits. Needed once for an empty volume. Later, use the refresh in the admin panel instead, which also re-indexes. Don't run both at the same time.

## Manager

The manager is the container's main process and QLever its child:

- If QLever crashes, the manager exits with code 1, so that Docker or Kubernetes restarts the container.
- On a stop signal it stops QLever cleanly. (As main process, QLever would ignore the signal and be killed after the grace period.)
- Only one manager may run per `DATA_PATH`, so run one replica, and stop the old container before starting the new one (`strategy: Recreate` in Kubernetes).

### API

Port 7017 is for the backend only and must not be public. The backend checks who is an admin; the manager only checks the token (`Authorization: Bearer $SPARQL_ACCESS_TOKEN`). Interactive documentation is at `/docs`.

| Endpoint | Purpose |
|---|---|
| `GET /health` | 200 if QLever answers, else 503. No token. Use it as **readiness** probe, not as liveness probe: it is also 503 during the start and for a moment while a new index is put in place |
| `POST /imports` | Import a journal, conference, workshop, person or publication from DBLP; visible after about 15 seconds |
| `GET /proceedings`, `POST /imports/custom-workshop` | Find proceedings, and make a workshop out of them that is not a stream in DBLP |
| `GET /patches`, `DELETE /patches/{filename}` | List and undo imports |
| `POST /refresh` | Job: fetch all venues and imports from DBLP again, update CORE rankings and citations, re-index (~2 min plus the citations) |
| `POST /citations` | Job: update the citations, re-index |
| `POST /reindex` | Job: index the files on disk again, e.g. after changing them by hand |
| `GET /jobs/current` | State, warnings and log of the running or last job |

Jobs run one at a time (a second one gets 409). Imports and undos start a re-index by themselves; if a job is already running, it follows after that one. Everything else is started by hand; nothing is scheduled.

### How new data goes live

The new index is built next to the current one and started on a spare port as a test. Only if it answers and has at least 90% of the current number of publications, QLever is restarted with it (interruption well under a second plus an empty cache until the warm-up is through). Otherwise the current index stays, and a refresh also puts the previous DBLP data back. `force=true` skips the 90% check ("Run again and accept fewer publications" in the admin panel); the re-index after an import or undo always does. During the test start QLever runs twice, which needs some extra memory.

If the index can't be built at a container start, the manager serves the previous one and says so in the log.

### Imports and undo

An import is saved as `data/patches/<time>_<name>.nt`, with who imported what in the `.meta.json` next to it. Undo deletes both. After either, the manager builds a new index, so the change is visible after about 15 seconds. The running database is never edited directly: that would also empty QLever's cache, and the landing pages would need up to 10 s again.

DBLP corrects its data all the time, so the venues from the last refresh and a later import can contain different versions of the same paper. If both were indexed, a paper could for example list an author twice. `dataset.py` therefore puts together what gets indexed:

1. **The newest version wins.** Every fetch gets all triples of a publication (with its signatures), person or venue, so the newest version replaces older ones completely.
2. **Our own additions stay**, whichever version wins: `ex:Workshop` and the links of custom workshops.
3. **Citations and CORE ranks** are only kept for publications and venues that exist, so none are left over from an undone import.

A refresh fetches the imports again together with the venues, so that they don't become outdated, and compares the two. The result is stored in `data/chunks/fetch.json`, and `GET /patches` and the admin panel show it:

| State | Meaning |
|---|---|
| `visible` | In the index |
| `pending` | Saved, but not in the index yet |
| `covered` | The venues contain everything the import has, e.g. "SIGIR 2026" after the first refresh that found it. It is not indexed separately and can be deleted. It isn't deleted automatically, and is used again if a later refresh finds that the venues no longer contain it (e.g. because the stream was removed from `streams.txt`) |
| `not_found` | DBLP has no publications for it any more, so there is nothing to index. The refresh also shows a warning |

If one import can't be fetched because of an error, the whole refresh fails and names it; the data stays as it was. Patches without a `.meta.json` can't be fetched again and keep their data, with a warning.

Two imports are refused because they would mix things up: a venue from `streams.txt` as a workshop (it would move to the workshops pages), and a custom workshop whose abbreviation is already used with another title.

## Data fetch pipeline

`get_data.py` fetches every stream in `streams.txt` (38) and `workshop_streams.txt` (45), then every import again. It is run by `POST /refresh`, `run_qlever.sh true` and `qlever get-data`, and needs `httpx` (`requirements.txt`; locally it comes with `fastapi[standard]`).

1. For each stream it runs these queries (`dblp/queries.py`), the same ones that imports use:

| Part | What it contains |
|---|---|
| `publications` | All publications of the stream |
| `authors`, `editors` | Everything DBLP has about their authors and editors |
| `signatures` | The ordered links between publications and authors/editors |
| `stream` or `workshop` | The stream itself (label, type, homepage, …); workshops also get `rdf:type ex:Workshop`, so the backend can tell them from conferences |
| `yearOfConference` | `<proceedings> ex:yearOfConference "2023"`: the last year in the title of the proceedings, because DBLP's `yearOfPublication` can differ from the year of the conference |

2. Results are fetched in pages of 100,000 triples until a page is empty. HTTP errors are retried (6 attempts, 10 s apart) and then fail the run, as does a page that is not N-Triples. A stream without publications only gives a warning. `--workers N` fetches N streams in parallel (default 1; `sparql.dblp.org` is a shared public service).

3. Everything goes to `DATA_PATH/.chunks-new/` first and replaces `DATA_PATH/chunks/` only when every request succeeded. A failed fetch leaves the previous data untouched, and data of removed streams doesn't linger.

4. The enrichment steps read only the fetched files and write their own `data/<name>/*.nt`: `core_rankings_to_nt.sh` (see [CORE rankings](#core-rankings)) and `get_citations.py` (see [Citations](#citations-openalex)). A failed citation step only gives a warning; the previous citations stay. `--skip-citations` skips it (e.g. without an OpenAlex key).

The manager indexes `chunks/`, `rankings/`, `citations/` and `patches/` as described in [Imports and undo](#imports-and-undo). `qlever index` knows nothing about these rules and simply indexes everything matching `data/*/*.nt`; use the manager if there are patches.

### Signatures

DBLP publishes signatures as blank nodes, whose labels change with every fetch, so the same signature from two fetches would be in the index twice. `dblp/signatures.py` therefore gives each one a fixed name from publication, role and position, e.g. `<https://ir.webis.de/kg/signature/conf/adcs/Brkic02/a1>` (`a` author, `e` editor). Two consequences:

- `datacite:hasIdentifier` triples are **deliberately dropped**. They point to blank nodes that were never fetched, so they led nowhere (371,130 distinct triples in the June 2026 data). The identifiers themselves are still there as `dblp:doi`, `dblp:orcid`, `owl:sameAs`, `dblp:webpage` etc. This is one of several differences from DBLP, all listed in [`../backend/SCHEMA.md`](../backend/SCHEMA.md#differences-from-dblps-own-data).
- Data fetched before this change keeps its blank nodes until the next refresh. Old patches are converted when the manager starts, with the originals in `data/patches/.originals/`.

## Citations (OpenAlex)

`get_citations.py` (Python stdlib only) matches every publication to an OpenAlex work and writes `data/citations/openalex.nt`:

1. **DOI** — 50 DOIs per request, ~1,300 requests (≈ \$0.13); about 82% of publications have a DOI.
2. **Title** — for papers without a DOI or whose DOI OpenAlex lacks (~16.6k, mostly CLEF, TREC, ISMIR, NTCIR): title search within ±1 year; accepted only if the normalised titles are identical and the author lists share a name. A search costs \$0.001, so this phase is capped by `OPENALEX_TITLE_BUDGET_USD` (default \$0.50 = 500 searches per run) and its results, hits and misses, are cached in `data/citations/openalex_title_matches.tsv`. Each run searches only papers not searched before; a full first pass costs ≈ \$16.6 or fills up over several runs. `--retry-misses` searches earlier misses again.
3. **Refresh** — current counts for all cached title matches, by OpenAlex ID (cheap).

Requests run in parallel (`--workers`, default 8), together at most 25 per second with an API key and 8 without, which is below OpenAlex's limits of 30 and 10. These count per key, so don't run the script twice at the same time. A **new OpenAlex account** may also spend its first \$1 only at \$0.10 per 5 minutes. The script then waits and continues, so the first run or two can take 30 minutes or more; the log says so. If the title search has to stop early (budget used up, OpenAlex not answering), the DOI matches are still written and the remaining titles follow in later runs. The output file is replaced only after a fully successful run; on failure (network, exhausted budget) the script exits non-zero and the previous file stays. A publication without a match has no citation triples — unknown, not zero. `cito:cites` links exist only between two anthology publications and only from papers whose reference list OpenAlex has (missing for some works; `ex:openAlexReferenceCount` = 0 marks them), so a "cited by" list built from them is a lower bound and much shorter than `ex:citationCount`. The vocabulary is in [`../backend/SCHEMA.md`](../backend/SCHEMA.md).

To update only the citations, use "Update citations" in the admin panel (`POST /citations`), or by hand, followed by a re-index:

```sh
DATA_PATH=data OPENALEX_API_KEY=... python3 get_citations.py
```

## RDF vocabulary

For the full vocabulary reference and query idioms (written for an LLM agent to use
before writing SPARQL against this store), see
[`../backend/SCHEMA.md`](../backend/SCHEMA.md). Summary:

The triplestore uses the DBLP vocabulary plus a small IR Anthology extension:

| Prefix | IRI | Used for |
|---|---|---|
| `dblp:` | `https://dblp.org/rdf/schema#` | Publication, creator, stream, signature properties |
| `bibtex:` | `http://purl.org/net/nknouf/ns/bibtex#` | `bibtex:Article`, `bibtex:Inproceedings`, `bibtex:Proceedings` entry types |
| `ex:` | `https://ir.webis.de/kg#` | `ex:Workshop` type, `ex:yearOfConference`, `ex:coreRank`, `ex:coreRankEdition`, citation shortcuts |
| `c4o:` | `http://purl.org/spar/c4o/` | Dated citation-count observations (source + date) |
| `cito:` | `http://purl.org/spar/cito/` | `cito:cites` between two IR Anthology publications |

Key properties used by the backend:

| Property | Meaning |
|---|---|
| `dblp:publishedInStream` | Links a publication to its venue stream |
| `dblp:bibtexType` | Entry type (`bibtex:Article`, etc.) |
| `dblp:yearOfPublication` | Publication year (from DBLP) |
| `ex:yearOfConference` | Actual conference year (injected at import; preferred over `yearOfPublication`) |
| `dblp:hasSignature` | Links a publication to a `dblp:Signature` node |
| `dblp:signatureOrdinal` | Author order within a publication |
| `dblp:signatureDblpName` | Author display name at time of publication |
| `ex:Workshop` | Stream type for workshop venues |
| `ex:coreRank` | CORE rank of a stream, verbatim from the CORE list (`"A*"`, `"B"`, `"Australasian B"`, …) |
| `ex:coreRankEdition` | CORE list the rank comes from (`"ICORE2026"`, `"CORE2020"`) |
| `ex:citationCount` | OpenAlex citation count (`xsd:integer`); absent = not matched, not zero |
| `ex:openAlexReferenceCount` | Length of the paper's OpenAlex reference list; `0` = references unknown |
| `cito:cites` | Citation between two publications that are both in the IR Anthology |

## Covered streams

### Journals (12)

FTIR, IJIRR, IJMIR, IPM, IR Journal, JASIST, SIGIR Forum, TISMIR, TIST, TOIS, TWEB, WWW Journal

### Conferences (26)

ADCS, AIRS, CCIR, CERI/CORIA, CHIIR, CIKM, CIVR, CLEF, DESIRES, ECIR, FDIA, FIRE, HCIR, ICTIR, IRFC, ISMIR, IIIX, MIR, NTCIR, RIAO, SIGIR, SPIRE, TREC, WSDM, WWW

### Workshops (45)

IR-adjacent workshops co-located with the conferences above. The full list is in `workshop_streams.txt`. New workshops can be added either by appending a DBLP stream URI to that file (for recurring workshops) or via the backend admin panel's custom workshop import (for one-off proceedings).

## CORE rankings

`core_rankings.tsv` holds the CORE rank of every venue in `streams.txt` that the CORE
lists contain: 10 conferences (ICORE2026) and 7 journals (CORE2020 — CORE stopped
ranking journals in 2022, so that list is final). Columns: dblp stream URI, CORE id,
CORE acronym, CORE title, edition, rank. The rank is copied verbatim, so it can be
something other than A\*/A/B/C (`Australasian B`, `Unranked`, `Survey/review`).

The TSV was matched once by hand-checked rules and is edited by hand from now on:
journals by ISSN (dblp's `dblp:issn` vs. the ISSN columns of the journal list),
conferences by acronym (the trailing `(...)` of the dblp title vs. the CORE acronym)
with the titles compared to rule out acronym collisions. Workshops are not ranked by
CORE and are deliberately absent — `conf/icdar2` (an ACM workshop) would otherwise
collide with the IEEE ICDAR conference. Venues missing from the TSV are not in either
CORE list.

**Update only the rankings** (no DBLP re-download): edit the TSV and run
`./core_rankings_to_nt.sh` with `DATA_PATH` set to the live data folder (or copy the
generated `data/rankings/core_rankings.nt` there), then `POST /reindex` or restart the
container. A data refresh does it as well.

## Adding or updating streams

**To add a recurring venue:** append its DBLP stream URI to `streams.txt` (conference/journal) or `workshop_streams.txt` (workshop), deploy the new image, then refresh the data.

**To add a one-off workshop, a single year, a person or a publication:** use the imports in the admin panel. They are visible after about 15 seconds, are kept up to date by every refresh, and stay until they are undone.

**To get new papers of the existing streams:** "Refresh data" in the admin panel. Locally without the manager: `qlever get-data && qlever index --overwrite-existing`.
