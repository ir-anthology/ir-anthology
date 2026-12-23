import email.message
import io
import json
import shutil
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
from pathlib import Path
from unittest import mock

import get_citations

DBLP, BIBTEX = "https://dblp.org/rdf/schema#", "http://purl.org/net/nknouf/ns/bibtex#"


def headers(**values) -> email.message.Message:
    result = email.message.Message()
    for name, value in values.items():
        result[name.replace("_", "-")] = str(value)
    return result


class Answer(io.BytesIO):
    def __init__(self, body: dict, **values):
        super().__init__(json.dumps(body).encode())
        self.headers = headers(**values)


def refusal(reason: str | None, retry_after: float, status: int = 429) -> urllib.error.HTTPError:
    body = {"message": f"refused: {reason}"} | ({"reason": reason} if reason else {})
    return urllib.error.HTTPError("", status, "Too Many Requests", headers(Retry_After=retry_after),
                                  io.BytesIO(json.dumps(body).encode()))


class WithoutNetwork(unittest.TestCase):
    def setUp(self):
        self.log = []
        for target in (mock.patch("urllib.request.urlopen", lambda request, **_: self.answer(request)),
                       mock.patch.object(get_citations, "log", self.log.append),
                       mock.patch.object(get_citations, "REQUESTS_PER_SECOND", 1000)):
            target.start()
            self.addCleanup(target.stop)


class Requests(WithoutNetwork):
    def test_all_workers_together_stay_below_the_limit(self):
        for key, constant in ("key", "REQUESTS_PER_SECOND"), ("", "REQUESTS_PER_SECOND_KEYLESS"):
            sent = []

            def answer(_):
                sent.append(time.monotonic())
                return Answer({})

            self.answer = answer
            with mock.patch.object(get_citations, constant, 50):
                openalex = get_citations.OpenAlex(key, workers=16)
                openalex.map(lambda i: openalex.get({"i": i}), range(26), "test")
            self.assertEqual(len(sent), 26)
            self.assertGreaterEqual(max(sent) - min(sent), 0.48, constant)  # 25 intervals of 1/50 s

    def test_new_account_waits_for_its_pace(self):
        lock, state = threading.Lock(), {"window": 0.0, "sent": 0, "refused": 0}

        def answer(_):  # 4 requests per 0.1 s, i.e. far more refusals in total than MAX_FAILURES
            with lock:
                now = time.monotonic()
                if now - state["window"] >= 0.1:
                    state.update(window=now, sent=0)
                if state["sent"] == 4:
                    state["refused"] += 1
                    raise refusal("first_dollar", 0.1)
                state["sent"] += 1
            return Answer({})

        self.answer = answer
        openalex = get_citations.OpenAlex("key", workers=8)
        self.assertEqual(len(openalex.map(lambda i: openalex.get({"i": i}), range(60), "test")), 60)
        self.assertGreater(state["refused"], get_citations.MAX_FAILURES)

    def test_failure_ends_the_waiting_of_the_others(self):
        def answer(request):
            raise refusal("daily_budget", 5) if "i=3" in request.full_url else refusal("first_dollar", 600)

        self.answer = answer
        openalex = get_citations.OpenAlex("key", workers=8)
        started = time.monotonic()
        with mock.patch.object(openalex, "_pause_all", lambda *_: openalex._wait(600)), \
                self.assertRaises(get_citations.BudgetExhausted):
            openalex.map(lambda i: openalex.get({"i": i}), range(8), "test")
        self.assertLess(time.monotonic() - started, 5)


class WholeRun(WithoutNetwork):
    """Two papers with a DOI, three without."""

    def setUp(self):
        super().setUp()
        self.data = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.data)
        lines = []
        for i in range(5):
            paper = f"<https://dblp.org/rec/{i}>"
            lines += [f"{paper} <{DBLP}bibtexType> <{BIBTEX}Article> .", f'{paper} <{DBLP}title> "Paper number {i}" .']
            if i < 2:
                lines.append(f"{paper} <{DBLP}doi> <https://doi.org/10.1/{i}> .")
        (self.data / "chunks").mkdir()
        (self.data / "chunks/publications_x.nt").write_text("\n".join(lines) + "\n")
        self.refuse_search, self.remaining = None, 1

    def answer(self, request):
        query = urllib.parse.parse_qs(urllib.parse.urlparse(request.full_url).query)["filter"][0]
        field, value = query.split(":", 1)
        if field == "title.search":
            if self.refuse_search:
                raise self.refuse_search()
            number = value.split(",")[0][-1]
            return Answer({"results": [{"id": f"https://openalex.org/W{number}", "display_name": f"Paper number {number}"}]})
        ids = [v[-1] for v in value.split("|")]
        return Answer({"results": [{"id": f"https://openalex.org/W{i}", "doi": f"https://doi.org/10.1/{i}",
                                    "cited_by_count": 7} for i in ids]}, X_RateLimit_Remaining_USD=self.remaining)

    def run_script(self) -> tuple[int, int]:
        """Exit code and number of papers with a citation count."""
        with mock.patch("sys.argv", ["get_citations.py", "--data-path", str(self.data)]), \
                mock.patch.dict("os.environ", OPENALEX_API_KEY="key"):
            code = get_citations.main()
        file = self.data / "citations/openalex.nt"
        return code, file.read_text().count("#citationCount>") if file.exists() else 0

    def test_everything_works(self):
        self.assertEqual(self.run_script(), (0, 5))

    def test_doi_matches_survive_a_failed_title_search(self):
        for self.refuse_search in lambda: refusal("daily_budget", 5), lambda: refusal(None, 30000):
            self.assertEqual(self.run_script(), (0, 2))
        with mock.patch.object(get_citations, "MAX_FAILURES", 1):
            self.refuse_search = lambda: refusal(None, 0, status=503)
            self.assertEqual(self.run_script(), (0, 2))

    def test_title_search_leaves_money_for_the_last_step(self):
        self.remaining = 0.0075  # enough for one search, the rest is needed to look up the matches
        self.assertEqual(self.run_script(), (0, 3))


if __name__ == "__main__":
    unittest.main()
