#!/usr/bin/env python3
"""Fetch citation counts and IR-internal citation links from OpenAlex.

Reads the DBLP data already on disk (no database, no DBLP access) and writes
N-Triples next to it, so the next `qlever index` picks them up like data/rankings:

    in:  $DATA_PATH/chunks/publications_*.nt, chunks/signatures_*.nt, and the imports
         from the admin panel (dataset.py says which files count)
    out: $DATA_PATH/citations/openalex.nt
         $DATA_PATH/citations/openalex_title_matches.tsv   (cache, see below)

Matching, recorded per publication in ex:openAlexMatch:
  "doi"    DOI lookup, 50 DOIs per request (1 credit = $0.0001 each).
  "title"  For papers without a DOI (mostly CLEF, TREC, ISMIR, NTCIR): title search
           within +-1 year, accepted only if the normalised titles are identical and
           the author lists share a name. A search costs 10 credits ($0.001), so this
           phase is capped by --title-budget-usd and its results, hits and misses,
           are cached; each run searches only papers not searched before and refreshes
           the counts of earlier hits by ID (cheap). A full first pass over ~16.6k
           papers costs about $16.6, or fills up over several runs at the default cap.

A publication without a match gets no citation triples: unknown, not zero.

Output vocabulary (ex: = https://ir.webis.de/kg#):
  <pub> ex:openAlexWork <https://openalex.org/W...> ; ex:openAlexMatch "doi"|"title" ;
        ex:citationCount N ;                                 # shortcut for sorting
        ex:openAlexReferenceCount N ;                        # 0 = reference list unknown
        c4o:hasGlobalCitationFrequency <obs> .
  <obs> a c4o:GlobalCitationCount ; c4o:hasGlobalCountValue N ;
        c4o:hasGlobalCountSource <https://openalex.org/> ; c4o:hasGlobalCountDate "YYYY-MM-DD" .
  <pub> cito:cites <pub2> .                                  # both in the IR Anthology

The links come from OpenAlex's referenced_works of the citing paper, so a paper whose
reference list OpenAlex lacks has no outgoing links: "cites nothing" and "references
unknown" would look the same without ex:openAlexReferenceCount (the length of that
list): 0 means OpenAlex has no references for the paper. A "cited by" list from these
links is a lower bound.

The file is replaced atomically, and only after every request succeeded: a failed run
(network, exhausted daily budget) exits non-zero and leaves the previous file in place.

    OPENALEX_API_KEY=... python3 get_citations.py [--title-budget-usd 0.5]

Uses only the standard library.
"""
import argparse
import datetime
import json
import os
import re
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import dataset

API = "https://api.openalex.org/works"
USER_AGENT = "ir-anthology-citations (+https://ir.webis.de)"
DBLP = "https://dblp.org/rdf/schema#"
BIBTEX = "http://purl.org/net/nknouf/ns/bibtex#"
EX = "https://ir.webis.de/kg#"
C4O = "http://purl.org/spar/c4o/"
CITO = "http://purl.org/spar/cito/"
XSD = "http://www.w3.org/2001/XMLSchema#"
RDF_TYPE = "http://www.w3.org/1999/02/22-rdf-syntax-ns#type"
DBLP_REC = "https://dblp.org/rec/"
OBS_BASE = "https://ir.webis.de/kg/citation-count/openalex/"
BATCH = 50  # OpenAlex accepts up to 50 values in one OR filter.
PAPER_TYPES = {"Article", "Inproceedings"}
# OpenAlex allows 30 requests per second with a free key and 10 per IP address without one.
# Stay below that, because its clock and ours don't count the same second. The stricter
# limits (boolean and semantic searches, long filters on topics) don't apply to our requests.
REQUESTS_PER_SECOND = 25
REQUESTS_PER_SECOND_KEYLESS = 8
TITLE_SEARCH_USD = 0.001
LOOKUP_USD = 0.0001  # one request with up to BATCH DOIs or work IDs
MAX_FAILURES = 6  # of one request
LONGEST_WAIT = 900  # seconds; if OpenAlex asks for more, today's budget is gone


def log(msg):
    print(f"get_citations: {msg}", file=sys.stderr, flush=True)


class BudgetExhausted(Exception):
    """No more requests today."""


class RequestFailed(Exception):
    """OpenAlex didn't answer a request, not even after several attempts."""


class Stopped(Exception):
    """Another request has failed, so this one isn't needed any more."""


# ---------------------------------------------------------------- N-Triples input

TRIPLE = re.compile(r'^(<[^>]*>|_:\S+)\s+<([^>]*)>\s+(.*?)\s*\.\s*$')
LITERAL = re.compile(r'^"((?:[^"\\]|\\.)*)"')
ESCAPE = re.compile(r'\\(u[0-9A-Fa-f]{4}|U[0-9A-Fa-f]{8}|.)')
SIMPLE_ESCAPES = {"t": "\t", "n": "\n", "r": "\r", "b": "\b", "f": "\f"}


def unescape(s):
    def repl(m):
        e = m.group(1)
        if len(e) > 1:  # \uXXXX or \UXXXXXXXX
            return chr(int(e[1:], 16))
        return SIMPLE_ESCAPES.get(e, e)
    return ESCAPE.sub(repl, s)


def literal(obj):
    m = LITERAL.match(obj)
    return unescape(m.group(1)) if m else None


def read_dblp(data_path, chunks):
    """Publications (type, DOIs, title, year) and author names from the fetched files."""
    files = [f for same_age in dataset.versions(data_path, chunks) for f in same_age  # newest last
             if f.parent != chunks or f.name.startswith(("publications_", "signatures_"))]
    if not any(f.name.startswith("publications_") for f in files):
        sys.exit(f"get_citations: no {chunks}/publications_*.nt — run get_data.py first")
    kind, title, year = {}, {}, {}
    dois = defaultdict(set)
    sig_pub, sig_name = {}, {}
    for f in files:
        try:
            fh = open(f, encoding="utf-8")
        except FileNotFoundError:
            continue  # an import that was undone just now
        with fh:
            for line in fh:
                m = TRIPLE.match(line)
                if not m:
                    continue
                s, p, o = m.groups()
                if not p.startswith(DBLP):
                    continue
                p = p[len(DBLP):]
                if p == "bibtexType":
                    kind[s] = o.strip("<>").rsplit("#", 1)[-1]
                elif p == "doi" and o.startswith("<https://doi.org/"):
                    dois[s].add(o[len("<https://doi.org/"):-1].lower())
                elif p == "title":
                    title[s] = literal(o)
                elif p == "yearOfPublication":
                    y = literal(o)
                    if y and y.isdigit():
                        year[s] = int(y)
                elif p == "signaturePublication":
                    sig_pub[s] = o
                elif p == "signatureDblpName":
                    sig_name[s] = literal(o)
    names = defaultdict(list)
    for sig, pub in sig_pub.items():
        if sig in sig_name:
            names[pub].append(sig_name[sig])
    return kind, dois, title, year, names


# ---------------------------------------------------------------- matching helpers

def norm(s):
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c))
    return " ".join(re.findall(r"[a-z0-9]+", s.lower()))


def name_tokens(names):
    """All name parts, minus DBLP homonym suffixes ("Wei Wang 0001") and initials.
    Token sets rather than surnames, because name order differs between sources."""
    return {t for n in names for t in norm(n).split() if len(t) > 1 and not t.isdigit()}


# ---------------------------------------------------------------- OpenAlex client

class OpenAlex:
    """Thread-safe: requests run in parallel because a single one can take seconds
    (measured ~8 s without a key)."""

    def __init__(self, api_key, workers):
        self.api_key = api_key
        self.workers = workers
        self.spent = 0.0
        self.remaining = None  # USD left today plus prepaid, from the last response header
        self._lock = threading.Lock()
        self._stop = threading.Event()  # ends all waiting, set when map() gives up
        self._interval = 1 / (REQUESTS_PER_SECOND if api_key else REQUESTS_PER_SECOND_KEYLESS)
        self._next_turn = 0.0

    def _wait_for_turn(self):
        """Spread the requests evenly, so all workers together stay below the limit."""
        with self._lock:
            turn = max(time.monotonic(), self._next_turn)
            self._next_turn = turn + self._interval
        self._wait(turn - time.monotonic())

    def _wait(self, seconds):
        if self._stop.wait(max(0, seconds)):
            raise Stopped

    def _pause_all(self, seconds, why):
        """No worker sends anything for this time."""
        with self._lock:
            until = time.monotonic() + seconds
            if until > self._next_turn + 1:  # else another worker has just said the same
                log(f"  waiting {seconds:.0f} s: {why}")
            self._next_turn = max(self._next_turn, until)

    def get(self, params):
        params = dict(params)
        if self.api_key:
            params["api_key"] = self.api_key
        url = API + "?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        failures = 0
        while True:
            self._wait_for_turn()  # retries count as well
            try:
                with urllib.request.urlopen(req, timeout=120) as r:
                    self._account(r.headers)
                    return json.load(r)
            except urllib.error.HTTPError as e:
                self._account(e.headers)
                if e.code != 429 and e.code < 500:
                    raise  # 4xx other than rate limiting: the request itself is wrong
                error, reason, retry_after = self._refusal(e)
                if reason == "daily_budget" or retry_after > LONGEST_WAIT:
                    raise BudgetExhausted(error) from e
                if reason == "first_dollar":
                    # A new account may spend its first $1 only at $0.10 per 5 minutes.
                    # That is no failure: go on as soon as OpenAlex allows it.
                    self._pause_all(retry_after or 60, error)
                    continue
            except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
                error, retry_after = str(e), 0
            failures += 1
            if failures == MAX_FAILURES:
                raise RequestFailed(f"OpenAlex request failed {failures} times: {error}")
            self._wait(max(retry_after, 2 ** failures))

    @staticmethod
    def _refusal(e):
        """What OpenAlex says about an HTTP error: message, reason, seconds to wait. See
        https://help.openalex.org/api/errors/#rate-limit-exceeded"""
        try:
            body = json.loads(e.read())
        except (ValueError, OSError):
            body = {}
        if not isinstance(body, dict):
            body = {}
        try:
            retry_after = float(e.headers.get("retry-after") or body.get("retryAfter") or 0)
        except (AttributeError, TypeError, ValueError):
            retry_after = 0
        return f"HTTP {e.code}, {body.get('message') or e.reason}", body.get("reason"), retry_after

    def _account(self, headers):
        if headers is None:
            return
        cost = headers.get("x-ratelimit-cost-usd")
        rem = headers.get("x-ratelimit-remaining-usd")
        prepaid = headers.get("x-ratelimit-prepaid-remaining-usd")
        with self._lock:
            if cost:
                self.spent += float(cost)
            if rem:
                self.remaining = float(rem) + float(prepaid or 0)

    def map(self, fn, items, label):
        """fn over items in parallel; results in input order. On the first exception,
        requests not yet sent are cancelled, running ones finish, and the exception
        is re-raised with `.partial` = {index: result} of every request that succeeded
        (so paid-for title searches are not lost)."""
        self._stop.clear()
        with ThreadPoolExecutor(self.workers) as pool:
            futures = [pool.submit(fn, item) for item in items]
            try:
                for n, fut in enumerate(as_completed(futures), 1):
                    fut.result()  # raises the worker's exception, if any
                    if n % 1000 == 0:
                        log(f"  {label}: {n}/{len(items)}")
            except BaseException as e:
                self._stop.set()
                pool.shutdown(wait=True, cancel_futures=True)
                e.partial = {i: f.result() for i, f in enumerate(futures)
                             if f.done() and not f.cancelled() and f.exception() is None}
                raise
        log(f"  {label}: {len(items)}/{len(items)}")
        return [f.result() for f in futures]

    def works_by(self, field, values, select):
        """Works whose `field` is one of `values`, 50 per request. A batch rejected
        with HTTP 400 (one malformed value) is split until the bad value is isolated
        and skipped, instead of failing the whole run."""
        def fetch(chunk):
            try:
                j = self.get({"filter": f"{field}:" + "|".join(chunk),
                              "per-page": 200, "select": select})
            except urllib.error.HTTPError as e:
                if e.code != 400:
                    raise
                if len(chunk) == 1:
                    log(f"skipped {field} {chunk[0]!r}: OpenAlex rejected it (HTTP 400)")
                    return []
                half = len(chunk) // 2
                return fetch(chunk[:half]) + fetch(chunk[half:])
            return j.get("results", [])

        chunks = [values[i:i + BATCH] for i in range(0, len(values), BATCH)]
        return [w for ws in self.map(fetch, chunks, f"{field} batches") for w in ws]


def short_id(url):
    return url.rsplit("/", 1)[-1] if url else None


# ---------------------------------------------------------------- title-match cache

def load_cache(path):
    cache = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines()[1:]:
            pub, work, date = (line.split("\t") + ["", ""])[:3]
            if pub:
                cache[pub] = (work, date)
    return cache


def save_cache(path, cache):
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write("publication\topenalex_work\tsearched\n")
        for pub in sorted(cache):
            work, date = cache[pub]
            fh.write(f"{pub}\t{work}\t{date}\n")
    os.replace(tmp, path)


def title_search(oa, title, year, names):
    """OpenAlex work ID for this paper, '' if none is a safe match."""
    words = norm(title)
    if len(words.split()) < 2:
        return ""  # empty (e.g. non-Latin script) or too generic to match safely
    flt = f"title.search:{words}"
    if year:
        flt += f",publication_year:{year - 1}-{year + 1}"
    j = oa.get({"filter": flt, "per-page": 10,
                "select": "id,display_name,publication_year,authorships,cited_by_count"})
    ours = name_tokens(names)
    best = None
    for w in j.get("results", []):
        if norm(w.get("display_name")) != words:
            continue
        theirs = name_tokens(a.get("author", {}).get("display_name") for a in w.get("authorships", []))
        if ours and theirs and not ours & theirs:
            continue
        # Duplicates (preprint + published version) share a title: keep the most cited.
        if best is None or (w.get("cited_by_count") or 0) > (best.get("cited_by_count") or 0):
            best = w
    return short_id(best["id"]) if best else ""


# ---------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--data-path", type=Path, default=Path(os.environ.get("DATA_PATH", "data")))
    ap.add_argument("--chunks", type=Path, help="default: DATA_PATH/chunks (the manager passes "
                    "the freshly fetched ones, which are not in place yet)")
    ap.add_argument("--out-dir", type=Path, help="default: DATA_PATH/citations")
    ap.add_argument("--title-budget-usd", type=float,
                    default=float(os.environ.get("OPENALEX_TITLE_BUDGET_USD", "0.5")),
                    help="max spend on new title searches this run (default 0.5, "
                         "env OPENALEX_TITLE_BUDGET_USD; 0 disables title search)")
    ap.add_argument("--retry-misses", action="store_true",
                    help="search again for papers whose earlier title search found nothing")
    ap.add_argument("--workers", type=int, default=8, help="parallel requests (default 8); together they stay below OpenAlex's "
                         "limit per second")
    ap.add_argument("--limit", type=int, help="only the first N publications (for testing)")
    args = ap.parse_args()

    out_dir = args.out_dir or args.data_path / "citations"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_file = out_dir / "openalex.nt"
    cache_file = out_dir / "openalex_title_matches.tsv"
    today = datetime.date.today().isoformat()

    api_key = os.environ.get("OPENALEX_API_KEY", "").strip()
    if not api_key:
        log("WARNING: OPENALEX_API_KEY not set; the keyless daily budget ($0.10, shared per IP) "
            "is not enough for a full run")
    oa = OpenAlex(api_key, args.workers)

    kind, dois, title, year, names = read_dblp(args.data_path, args.chunks or args.data_path / "chunks")
    pubs = sorted(p for p, k in kind.items() if k in PAPER_TYPES | {"Proceedings"})
    if args.limit:
        pubs = pubs[:args.limit]
    log(f"{len(pubs)} publications, {sum(1 for p in pubs if dois.get(p))} with DOI")

    pub_work = {}   # pub -> (work id, method)
    works = {}      # work id -> (cited_by_count, referenced work ids)
    select = "id,doi,cited_by_count,referenced_works"

    def keep(w):
        works[short_id(w["id"])] = (w.get("cited_by_count") or 0,
                                   [short_id(r) for r in w.get("referenced_works") or []])

    try:
        # 1. DOIs. DOIs with "," or "|" would break OpenAlex's filter syntax (none today).
        doi_pubs = defaultdict(set)
        for p in pubs:
            for d in dois.get(p, ()):
                if "," not in d and "|" not in d:
                    doi_pubs[d].add(p)
        log(f"phase 1: {len(doi_pubs)} DOIs")
        for w in oa.works_by("doi", sorted(doi_pubs), select):
            d = (w.get("doi") or "").lower().removeprefix("https://doi.org/")
            if d in doi_pubs:
                keep(w)
                for p in doi_pubs[d]:
                    pub_work[p] = (short_id(w["id"]), "doi")

        # 2. Title search for papers that phase 1 did not match (budgeted, cached).
        cache = load_cache(cache_file)
        todo = [p for p in pubs
                if kind[p] in PAPER_TYPES and p not in pub_work and title.get(p)
                and (p not in cache or (args.retry_misses and not cache[p][0]))]
        budget = args.title_budget_usd
        if oa.remaining is not None:
            # Leave enough for phase 3, which looks up all matches, also those found now.
            # Without it the run would fail at the very end.
            matches = sum(1 for work, _ in cache.values() if work) + budget / TITLE_SEARCH_USD
            reserve = (matches / BATCH + 50) * LOOKUP_USD
            budget = max(0, min(budget, oa.remaining - reserve))
        batch = todo[:int(budget / TITLE_SEARCH_USD + 1e-9)]
        log(f"phase 2: {len(todo)} papers without a match to search by title; {len(batch)} fit "
            f"the budget of ${args.title_budget_usd:.2f}"
            + (f" and what is left today (${oa.remaining:.2f})" if budget < args.title_budget_usd else ""))

        def search(p):
            try:
                return title_search(oa, title[p], year.get(p), names.get(p, []))
            except urllib.error.HTTPError as e:
                if e.code != 400:
                    raise
                log(f"  title search rejected (HTTP 400) for {p}; recorded as no match")
                return ""

        try:
            found = dict(enumerate(oa.map(search, batch, "title searches")))
        except (BudgetExhausted, RequestFailed) as e:
            log(f"  stopping the title search, the rest follows in later runs: {e}")
            found = e.partial
        except BaseException as e:
            found = getattr(e, "partial", {})
            raise  # e.g. stopped by the manager: keep what was paid for
        finally:
            for i, work in (found or {}).items():
                cache[batch[i]] = (work, today)
            save_cache(cache_file, cache)
        left = len(todo) - len(found)
        log(f"  searched {len(found)}" + (f", {left} left for later runs" if left else ""))

        # 3. Current counts for all title matches, including earlier runs', by ID.
        title_pubs = defaultdict(set)
        for p in pubs:
            if p not in pub_work and cache.get(p, ("",))[0]:
                title_pubs[cache[p][0]].add(p)
        log(f"phase 3: {len(title_pubs)} title-matched works")
        for w in oa.works_by("openalex", sorted(title_pubs), select):
            wid = short_id(w["id"])
            keep(w)
            for p in title_pubs.get(wid, ()):
                pub_work[p] = (wid, "title")
        gone = [wid for wid in title_pubs if wid not in works]
        if gone:  # merged or deleted in OpenAlex: search these papers again next run
            for wid in gone:
                for p in title_pubs[wid]:
                    cache.pop(p, None)
            save_cache(cache_file, cache)
            log(f"  {len(gone)} cached works no longer exist; their papers will be searched again")
    except (BudgetExhausted, RequestFailed) as e:
        log(f"FAILED: {e}; {out_file} left unchanged (spent ${oa.spent:.4f})")
        return 1

    # 4. Triples.
    xint = f"^^<{XSD}integer>"
    work_pubs = defaultdict(set)
    for p, (wid, _) in pub_work.items():
        work_pubs[wid].add(p)
    n_cites = 0
    tmp = out_file.with_name(out_file.name + ".tmp")  # not *.nt: never indexed half-written
    with open(tmp, "w", encoding="utf-8") as fh:
        for p in sorted(pub_work):
            wid, method = pub_work[p]
            count, refs = works[wid]
            iri = p.strip("<>")
            obs = OBS_BASE + (iri[len(DBLP_REC):] if iri.startswith(DBLP_REC)
                              else urllib.parse.quote(iri, safe=""))
            fh.write(f"{p} <{EX}openAlexWork> <https://openalex.org/{wid}> .\n")
            fh.write(f'{p} <{EX}openAlexMatch> "{method}" .\n')
            fh.write(f'{p} <{EX}citationCount> "{count}"{xint} .\n')
            fh.write(f'{p} <{EX}openAlexReferenceCount> "{len(refs)}"{xint} .\n')
            fh.write(f"{p} <{C4O}hasGlobalCitationFrequency> <{obs}> .\n")
            fh.write(f"<{obs}> <{RDF_TYPE}> <{C4O}GlobalCitationCount> .\n")
            fh.write(f'<{obs}> <{C4O}hasGlobalCountValue> "{count}"{xint} .\n')
            fh.write(f"<{obs}> <{C4O}hasGlobalCountSource> <https://openalex.org/> .\n")
            fh.write(f'<{obs}> <{C4O}hasGlobalCountDate> "{today}"^^<{XSD}date> .\n')
            for cited in sorted({q for r in refs for q in work_pubs.get(r, ())} - {p}):
                fh.write(f"{p} <{CITO}cites> {cited} .\n")
                n_cites += 1
    os.replace(tmp, out_file)

    papers = [p for p in pubs if kind[p] in PAPER_TYPES]
    by = defaultdict(int)
    for p in papers:
        if p in pub_work:
            by[pub_work[p][1]] += 1
    matched = by["doi"] + by["title"]
    log(f"matched {matched}/{len(papers)} papers ({100 * matched / max(len(papers), 1):.1f}%: "
        f"doi {by['doi']}, title {by['title']}) and "
        f"{sum(1 for p in pub_work if kind[p] == 'Proceedings')} proceedings volumes; "
        f"{n_cites} IR-internal citation links; spent ${oa.spent:.4f} -> {out_file}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
