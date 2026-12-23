from fastapi import FastAPI, HTTPException, Query, Request, Depends
from fastapi.middleware.cors import CORSMiddleware
from typing import Annotated
from pydantic import BaseModel
import sparqlTemplates
import bibtex as bibtex_helper
import auth_utils
import httpx
import os
from contextlib import asynccontextmanager
from urllib.parse import quote

SPARQL_ENDPOINT = os.environ.get("SPARQL_ENDPOINT", "https://database-ir-anthology.srv.webis.de/")
# The API of the database container that changes data (see ../database/README.md).
MANAGER_URL = os.environ.get("MANAGER_URL", "https://database-ir-anthology.srv.webis.de/api").rstrip("/")
# Only the manager needs it, plain queries don't. Must be the same as in the database container.
SPARQL_ACCESS_TOKEN = os.environ.get("SPARQL_ACCESS_TOKEN", "")

@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.client = httpx.AsyncClient(timeout=60.0)
    yield
    await app.state.client.aclose()

def get_client(request: Request) -> httpx.AsyncClient:
    return request.app.state.client

def get_uri_from_id(ir_id: str) -> str:
    """HTTP boundary for sparqlTemplates.get_uri_from_id, which raises ValueError."""
    try:
        return sparqlTemplates.get_uri_from_id(ir_id)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc

app = FastAPI(lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[],
    allow_origin_regex=r"https://.*\.webis\.de|http://localhost(:\d+)?",
    allow_methods=["GET", "POST", "DELETE"],
    allow_headers=["*"],
)

class TableParams(BaseModel):
    sort_by: str | None = None  # None -> each endpoint's default_sort applies
    order: str | None = "DESC"
    page: int | None = 1
    limit: int | None = 50

async def _run_table_page(template: str, params: TableParams, request: Request, client: httpx.AsyncClient, allowed_sorts: set[str], sort_aliases: dict[str, str] | None = None, sort_orders: dict[str, str] | None = None) -> tuple[list, list, str]:
    """Run one page query of a per-entity table template; returns (vars, bindings, filters).

    Sorting policy lives in the frontend — it always sends explicit sort params.
    allowed_sorts must list the variables the template projects; it guards against
    sort values that would produce an invalid SPARQL query.
    """
    extra = {
        k: v for k, v in request.query_params.items()
        if k not in params.model_dump().keys()
    }
    filters = sparqlTemplates.build_filters(extra)
    query = sparqlTemplates.compose_table_query(
        template,
        filters=filters,
        order=sparqlTemplates.parse_order(params.sort_by, params.order, allowed_sorts, sort_aliases, sort_orders),
        limit=params.limit,
        offset=(params.page - 1) * params.limit,
    )
    data = await sparql_post(query, client)
    return data["head"]["vars"], data["results"]["bindings"], filters

async def _merge_year_counts(entity: str, years_template: str, filters: str, bindings: list, client: httpx.AsyncClient):
    """Merge a ?Years binding into each page row via a seeded per-year count query (see build_year_seed)."""
    seed = sparqlTemplates.build_year_seed(entity, bindings)
    if seed is None:
        return
    years_query = years_template.replace('$SEED', seed).replace('$FILTERS', filters)
    years_data = await sparql_post(years_query, client)
    years_by_uri = {r["URI"]["value"]: r["Years"] for r in years_data["results"]["bindings"]}
    for b in bindings:
        uri = b.get("URI", {}).get("value")
        if uri in years_by_uri:
            b["Years"] = years_by_uri[uri]

async def _entity_table(entity: str, params: TableParams, request: Request, client: httpx.AsyncClient) -> dict:
    """Run one entity table end to end from its TableSpec in sparqlTemplates.TABLES."""
    spec = sparqlTemplates.TABLES[entity]
    vars_, bindings, filters = await _run_table_page(
        spec.template, params, request, client, spec.allowed_sorts, spec.sort_aliases, spec.sort_orders)
    if spec.year_counts_template is None:
        return {"vars": vars_, "bindings": bindings}
    await _merge_year_counts(entity, spec.year_counts_template, filters, bindings, client)
    return {"vars": vars_ + ["Years"], "bindings": bindings}

@app.get("/api/table/authors")
async def read_table_authors(params: Annotated[TableParams, Query()], client: httpx.AsyncClient = Depends(get_client), *, request: Request):
    return await _entity_table("Author", params, request, client)

@app.get("/api/table/venues")
async def read_table_venues(params: Annotated[TableParams, Query()], client: httpx.AsyncClient = Depends(get_client), *, request: Request):
    return await _entity_table("Venue", params, request, client)

@app.get("/api/table/years")
async def read_table_years(params: Annotated[TableParams, Query()], client: httpx.AsyncClient = Depends(get_client), *, request: Request):
    return await _entity_table("Year", params, request, client)

@app.get("/api/table/publications")
async def read_table_publications(params: Annotated[TableParams, Query()], client: httpx.AsyncClient = Depends(get_client), *, request: Request):
    return await _entity_table("Publication", params, request, client)

@app.get("/api/stats")
async def read_stats(client: httpx.AsyncClient = Depends(get_client)):
    """Totals for the landing page, keyed like the frontend's ENTITY_ENDPOINTS: each
    count is the number of rows of that entity's unfiltered table (see STATS_TEMPLATE)."""
    data = await sparql_post(sparqlTemplates.STATS_TEMPLATE, client)
    row = data["results"]["bindings"][0]
    return {
        "counts": {
            "Publication": int(row["Publications"]["value"]),
            "Venue": int(row["Venues"]["value"]),
            "Author": int(row["Authors"]["value"]),
            "Year": int(row["Years"]["value"]),
        },
        "first_year": int(row["FirstYear"]["value"]),
    }

@app.get("/api/conferences")
async def read_conferences_overview(client: httpx.AsyncClient = Depends(get_client)):
    query = sparqlTemplates.ANTHOLOGY_CONFERENCES_QUERY_TEMPLATE
    data = await sparql_post(query, client)
    return {"vars": data["head"]["vars"], "bindings": data["results"]["bindings"]}

@app.get("/api/conferences/{id}")
async def read_conference(id: str, client: httpx.AsyncClient = Depends(get_client)):
    query = sparqlTemplates.VENUE_PROCEEDINGS_TEMPLATE.replace('$VENUE_URI', get_uri_from_id(id))
    data = await sparql_post(query, client)
    return {"vars": data["head"]["vars"], "bindings": data["results"]["bindings"]}

@app.get("/api/conferences/{id}/{year}/inproceedings")
async def read_conference_year_inproceedings(id: str, year: int, client: httpx.AsyncClient = Depends(get_client)):
    query = sparqlTemplates.INPROCEEDINGS_FROM_PROCEEDINGS_TEMPLATE.replace('$VENUE_ID', get_uri_from_id(id)).replace('$YEAR', str(year))
    data = await sparql_post(query, client)
    return {"vars": data["head"]["vars"], "bindings": data["results"]["bindings"]}

@app.get("/api/conferences/{id}/{year}/proceedings")
async def read_conference_year_proceedings(id: str, year: int, client: httpx.AsyncClient = Depends(get_client)):
    query = sparqlTemplates.VENUE_YEAR_PROCEEDINGS_QUERY_TEMPLATE.replace('$VENUE_ID', get_uri_from_id(id)).replace('$YEAR', str(year))
    data = await sparql_post(query, client)
    return {"vars": data["head"]["vars"], "bindings": data["results"]["bindings"]}

@app.get("/api/conferences/{id}/{year}/loose")
async def read_conference_year_loose(id: str, year: int, client: httpx.AsyncClient = Depends(get_client)):
    query = (sparqlTemplates.CONFERENCE_LOOSE_PAPERS_TEMPLATE
             .replace('$VENUE_ID', get_uri_from_id(id))
             .replace('$YEAR', str(year)))
    data = await sparql_post(query, client)
    return {"vars": data["head"]["vars"], "bindings": data["results"]["bindings"]}

@app.get("/api/workshops")
async def read_workshops_overview(client: httpx.AsyncClient = Depends(get_client)):
    query = sparqlTemplates.ANTHOLOGY_WORKSHOPS_QUERY_TEMPLATE
    data = await sparql_post(query, client)
    return {"vars": data["head"]["vars"], "bindings": data["results"]["bindings"]}

@app.get("/api/workshops/proceedings")
async def read_workshops_proceedings(client: httpx.AsyncClient = Depends(get_client)):
    query = sparqlTemplates.WORKSHOPS_PROCEEDINGS_TEMPLATE
    data = await sparql_post(query, client)
    return {"vars": data["head"]["vars"], "bindings": data["results"]["bindings"]}

@app.get("/api/workshops/{year}/inproceedings")
async def read_workshops_year_inproceedings(year: int, client: httpx.AsyncClient = Depends(get_client)):
    query = sparqlTemplates.WORKSHOPS_INPROCEEDINGS_FROM_PROCEEDINGS_TEMPLATE.replace('$YEAR', str(year))
    data = await sparql_post(query, client)
    return {"vars": data["head"]["vars"], "bindings": data["results"]["bindings"]}

@app.get("/api/workshops/{year}/proceedings")
async def read_workshops_year_proceedings(year: int, client: httpx.AsyncClient = Depends(get_client)):
    query = sparqlTemplates.WORKSHOPS_YEAR_PROCEEDINGS_QUERY_TEMPLATE.replace('$YEAR', str(year))
    data = await sparql_post(query, client)
    return {"vars": data["head"]["vars"], "bindings": data["results"]["bindings"]}

@app.get("/api/workshops/{year}/loose")
async def read_workshops_year_loose(year: int, client: httpx.AsyncClient = Depends(get_client)):
    query = sparqlTemplates.WORKSHOPS_LOOSE_PAPERS_TEMPLATE.replace('$YEAR', str(year))
    data = await sparql_post(query, client)
    return {"vars": data["head"]["vars"], "bindings": data["results"]["bindings"]}

@app.get("/api/journals")
async def read_journals_overview(client: httpx.AsyncClient = Depends(get_client)):
    query = sparqlTemplates.ANTHOLOGY_JOURNALS_QUERY_TEMPLATE
    data = await sparql_post(query, client)
    return {"vars": data["head"]["vars"], "bindings": data["results"]["bindings"]}

@app.get("/api/journals/{id}")
async def read_journal(id: str, client: httpx.AsyncClient = Depends(get_client)):
    query = sparqlTemplates.JOURNAL_OVERVIEW_TEMPLATE.replace('$JOURNAL', get_uri_from_id(id))
    data = await sparql_post(query, client)
    return {"vars": data["head"]["vars"], "bindings": data["results"]["bindings"]}

@app.get("/api/journals/{id}/{year}")
async def read_journal_year(id: str, year: int, client: httpx.AsyncClient = Depends(get_client)):
    query = sparqlTemplates.JOURNAL_YEAR_TEMPLATE.replace('$JOURNAL', get_uri_from_id(id)).replace('$YEAR', str(year))
    data = await sparql_post(query, client)
    return {"vars": data["head"]["vars"], "bindings": data["results"]["bindings"]}

@app.get("/api/people")
async def read_people(client: httpx.AsyncClient = Depends(get_client)):
    query = sparqlTemplates.PEOPLE_TEMPLATE
    data = await sparql_post(query, client)
    return {"vars": data["head"]["vars"], "bindings": data["results"]["bindings"]}

@app.get("/api/people/{id}")
async def read_person(id: str, client: httpx.AsyncClient = Depends(get_client)):
    query = sparqlTemplates.PERSON_TEMPLATE.replace('$AUTHOR', get_uri_from_id(id))
    data = await sparql_post(query, client)
    return {"vars": data["head"]["vars"], "bindings": data["results"]["bindings"]}

@app.get("/api/publications")
async def read_publications(client: httpx.AsyncClient = Depends(get_client)):
    query = sparqlTemplates.PUBLICATIONS_TEMPLATE
    data = await sparql_post(query, client)
    return {"vars": data["head"]["vars"], "bindings": data["results"]["bindings"]}

@app.get("/api/publications/{id}")
async def read_publication(id: str, client: httpx.AsyncClient = Depends(get_client)):
    query = sparqlTemplates.BIB_PUBLICATION_TEMPLATE.replace('$PUBLICATION', get_uri_from_id(id))
    data = await sparql_post(query, client)
    vars_ = data["head"]["vars"]
    bindings = data["results"]["bindings"]
    flat = bibtex_helper.bindings_to_dict(vars_, bindings)
    return {"vars": vars_, "bindings": bindings, "bibtex": bibtex_helper.create_bibtex(flat)}

# ---------------------------------------------------------------- admin
# The backend checks that the user is an admin and passes the request on. The work itself
# (DBLP, patch files, re-indexing) happens in the database container.

class ImportRequest(BaseModel):
    iri: str
    type: str   # "journal" | "conference" | "workshop" | "person" | "publication"
    year: int | None = None


class CustomWorkshopPreviewRequest(BaseModel):
    abbreviation: str
    title: str
    year: int | None = None


class CustomWorkshopRequest(CustomWorkshopPreviewRequest):
    proc_iris: list[str]


async def call_manager(client: httpx.AsyncClient, method: str, path: str, **kwargs):
    """Call the database manager and return its JSON answer. Its errors are passed on."""
    try:
        response = await client.request(
            method, MANAGER_URL + path,
            headers={"Authorization": f"Bearer {SPARQL_ACCESS_TOKEN}"},
            # Imports wait for DBLP.
            timeout=httpx.Timeout(10, read=600),
            **kwargs,
        )
    except httpx.TimeoutException as exc:
        raise HTTPException(504, "The database manager didn't answer in time") from exc
    except httpx.HTTPError as exc:
        raise HTTPException(502, f"The database manager is not reachable at {MANAGER_URL}") from exc
    if response.is_success:
        return response.json()
    if response.status_code in (401, 403):  # our fault, not the user's: don't look like a login problem
        raise HTTPException(502, "The database manager refused the backend's SPARQL_ACCESS_TOKEN")
    try:
        detail = response.json()["detail"]
    except (ValueError, KeyError, TypeError):
        detail = f"The database manager answered HTTP {response.status_code}"
    if isinstance(detail, list):  # FastAPI's validation errors
        detail = "Invalid value for " + ", ".join(str(error["loc"][-1]) for error in detail)
    raise HTTPException(response.status_code, detail)


def user_info(user: dict) -> dict:
    """Stored with each patch, so the admin page can show who imported what."""
    return {"name": user.get("name") or "", "email": user.get("email") or ""}


@app.post("/api/admin/import")
async def import_from_dblp(
    body: ImportRequest,
    user: dict = Depends(auth_utils.require_admin),
    client: httpx.AsyncClient = Depends(get_client),
):
    return await call_manager(client, "POST", "/imports", json={**body.model_dump(), "user": user_info(user)})


@app.post("/api/admin/workshop/custom/preview")
async def preview_custom_workshop(
    body: CustomWorkshopPreviewRequest,
    _user: dict = Depends(auth_utils.require_admin),
    client: httpx.AsyncClient = Depends(get_client),
) -> dict:
    params = body.model_dump(exclude_none=True)
    return {"proceedings": await call_manager(client, "GET", "/proceedings", params=params)}


@app.post("/api/admin/workshop/custom")
async def add_custom_workshop(
    body: CustomWorkshopRequest,
    user: dict = Depends(auth_utils.require_admin),
    client: httpx.AsyncClient = Depends(get_client),
):
    if not body.proc_iris:
        raise HTTPException(400, "No proceedings selected")
    return await call_manager(client, "POST", "/imports/custom-workshop",
                              json={**body.model_dump(), "user": user_info(user)})


@app.get("/api/admin/patches")
async def get_patches(
    _user: dict = Depends(auth_utils.require_admin),
    client: httpx.AsyncClient = Depends(get_client),
):
    return {"patches": await call_manager(client, "GET", "/patches")}


@app.delete("/api/admin/patches/{filename}")
async def delete_patch(
    filename: str,
    _user: dict = Depends(auth_utils.require_admin),
    client: httpx.AsyncClient = Depends(get_client),
):
    return await call_manager(client, "DELETE", f"/patches/{quote(filename, safe='')}")


@app.post("/api/admin/refresh", status_code=202)
async def refresh_data(
    force: bool = False,
    _user: dict = Depends(auth_utils.require_admin),
    client: httpx.AsyncClient = Depends(get_client),
):
    """Start fetching all data from DBLP again; follow it with /api/admin/jobs/current."""
    return await call_manager(client, "POST", "/refresh", params={"force": force})


@app.post("/api/admin/citations", status_code=202)
async def update_citations(
    force: bool = False,
    _user: dict = Depends(auth_utils.require_admin),
    client: httpx.AsyncClient = Depends(get_client),
):
    """Start updating the citations from OpenAlex; follow it with /api/admin/jobs/current."""
    return await call_manager(client, "POST", "/citations", params={"force": force})


@app.get("/api/admin/jobs/current")
async def get_current_job(
    _user: dict = Depends(auth_utils.require_admin),
    client: httpx.AsyncClient = Depends(get_client),
):
    """The running job, or the last one, or null if there was none since the start."""
    return {"job": await call_manager(client, "GET", "/jobs/current")}


async def sparql_post(query: str, client: httpx.AsyncClient) -> dict:
    response = await client.post(
        SPARQL_ENDPOINT,
        headers={
            "Accept": "application/sparql-results+json",
            "Content-Type": "application/sparql-query",
        },
        content=query,
    )
    if not response.is_success:
        raise HTTPException(response.status_code, "Could not get resource from database")
    return response.json()
