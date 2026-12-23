import json
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import dataset
import get_data
from dblp import fetch

DBLP, OWN = "https://dblp.org/rdf/schema#", "https://ir.webis.de/"
TYPE = "<http://www.w3.org/1999/02/22-rdf-syntax-ns#type>"
NOW = datetime(2026, 12, 23, tzinfo=timezone.utc)
VENUE = "<https://dblp.org/streams/conf/x>"


def paper(name: str, title: str, *authors: str) -> list[str]:
    """A paper with one signature per author."""
    lines = [f'<https://dblp.org/rec/{name}> <{DBLP}title> "{title}" .']
    for i, author in enumerate(authors, 1):
        signature = f"<{OWN}kg/signature/{name}/a{i}>"
        lines += [f"<https://dblp.org/rec/{name}> <{DBLP}hasSignature> {signature} .",
                  f"{signature} <{DBLP}signatureCreator> <https://dblp.org/pid/{author}> ."]
    return lines


def year(name: str, value: int) -> str:
    return f'<https://dblp.org/rec/{name}> <{OWN}kg#yearOfConference> "{value}" .'


class WithData(unittest.TestCase):
    def setUp(self):
        self.data = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.data)

    def write(self, name: str, lines: list[str]):
        file = self.data / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("\n".join(lines) + "\n")

    def patch(self, name: str, lines: list[str], imported_at: datetime, **details):
        self.write(f"patches/{name}.nt", lines)
        self.write(f"patches/{name}.meta.json",
                   [json.dumps({"timestamp": imported_at.isoformat(), "details": details})])

    def indexed(self) -> list[str]:
        folder = self.data / "input"
        folder.mkdir()
        dataset.write_index_input(self.data, folder)
        lines = {line for f in folder.glob("*.nt") for line in f.read_text().splitlines()}
        shutil.rmtree(folder)
        return sorted(lines)


class NewestVersion(WithData):
    def test_newer_version_replaces_the_older_one_completely(self):
        old, new = paper("A", "Old", "hui", "li", "wei"), paper("A", "New", "hui-0033", "li")
        other = paper("B", "Other", "li")
        for venues_at, imported_at, venues, imported in ((NOW, NOW + timedelta(1), old, new),
                                                         (NOW + timedelta(1), NOW, new, old)):
            self.write("chunks/publications_x.nt", venues + other)
            dataset.write_fetch(self.data / "chunks", venues_at, {})
            self.patch("p", imported, imported_at)
            self.assertEqual(self.indexed(), sorted(new + other))

    def test_own_additions_stay(self):
        custom = f"{OWN}anthology/venues/workshops+w"
        additions = [f"{VENUE} {TYPE} <{OWN}kg#Workshop> .", f"<{custom}> {TYPE} <{OWN}kg#Workshop> .",
                     f"<https://dblp.org/rec/A> <{DBLP}publishedInStream> <{custom}> ."]
        new = paper("A", "New") + [f'{VENUE} <{DBLP}title> "X" .']
        self.write("chunks/publications_x.nt", new)
        dataset.write_fetch(self.data / "chunks", NOW, {})
        self.patch("p", paper("A", "Old") + [f'{VENUE} <{DBLP}title> "Old" .'] + additions, NOW - timedelta(1))
        self.assertEqual(self.indexed(), sorted(new + additions))

    def test_year_of_conference(self):
        self.write("chunks/publications_x.nt", paper("A", "X 2024") + [year("A", 2024)] + paper("B", "No year"))
        dataset.write_fetch(self.data / "chunks", NOW, {})
        self.patch("p", paper("A", "X 2023") + [year("A", 2023), year("B", 2020)], NOW - timedelta(1))
        self.assertEqual(self.indexed(), sorted(paper("A", "X 2024") + paper("B", "No year")
                                                + [year("A", 2024), year("B", 2020)]))

    def test_chunks_from_before_fetch_json(self):
        self.write("chunks/publications_x.nt", paper("A", "Old"))
        self.patch("p", paper("A", "New"), datetime.now(timezone.utc) + timedelta(1))
        self.assertEqual(self.indexed(), paper("A", "New"))


class Enrichments(WithData):
    def test_only_for_what_exists(self):
        def citations(name: str, *cited: str) -> list[str]:
            pub, count = f"<https://dblp.org/rec/{name}>", f"<{OWN}kg/citation-count/openalex/{name}>"
            return [f"{pub} {dataset.CITATION_COUNT} {count} .", f"{count} {TYPE} <http://x/Count> .",
                    *(f"{pub} {dataset.CITES} <https://dblp.org/rec/{c}> ." for c in cited)]

        self.write("chunks/publications_x.nt", paper("A", "A") + paper("B", "B"))
        dataset.write_fetch(self.data / "chunks", NOW, {})
        self.write("citations/openalex.nt", citations("A", "B", "GONE") + citations("GONE", "A"))
        self.write("rankings/core.nt", [f'{VENUE} <{OWN}kg#coreRank> "A" .'])
        self.assertEqual(self.indexed(), sorted(paper("A", "A") + paper("B", "B") + citations("A", "B")))


class Refresh(WithData):
    """get_data.fetch_all() with a DBLP that only knows one venue."""

    def refresh(self, venue: list[str], imports: dict[str, list[str]]) -> dict[str, str]:
        def imported(_, details):
            self.requested.append(details)
            return {"publications": imports[details["iri"]]} if imports[details["iri"]] else {}

        self.requested = []
        new = self.data / ".chunks-new"
        new.mkdir()
        with mock.patch.object(fetch, "stream", lambda *_, **__: {"publications": venue}), \
                mock.patch.object(fetch, "imported", imported), mock.patch("builtins.print"):
            get_data.fetch_all([("https://dblp.org/streams/conf/x", False)], self.data, new, 2)
        get_data.swap_in(self.data)
        return dataset.read_fetch(self.data / "chunks")[1]

    def test_states(self):
        custom = [f"<https://dblp.org/rec/A> <{DBLP}publishedInStream> <{OWN}anthology/venues/workshops+w> ."]
        venue = paper("A", "New") + paper("B", "New")
        imports = {"covered": paper("A", "New"), "partly": paper("A", "New") + paper("C", "New"),
                   "own": paper("A", "New") + custom, "gone": []}
        for name in imports:
            self.patch(name, paper("A", "Old") + paper(f"old-{name}", "Old"), NOW, type="publication", iri=name)
        self.write("patches/unknown.nt", paper("D", "Old"))
        states = self.refresh(venue, imports)
        self.assertEqual(states, {"covered.nt": "covered", "partly.nt": "active", "own.nt": "active",
                                  "gone.nt": "not_found"})
        self.assertEqual(self.indexed(), sorted(venue + paper("C", "New") + custom + paper("D", "Old")))
        self.assertEqual(dataset.active_imports(self.data), ["own.nt", "partly.nt", "unknown.nt"])

        (self.data / "patches/partly.nt").unlink()  # undone: the copy in chunks/imports doesn't count
        self.assertEqual(self.indexed(), sorted(venue + custom + paper("D", "Old")))
        # The venue lost a paper: the import is needed again.
        states = self.refresh(paper("B", "New"), imports)
        self.assertEqual(states["covered.nt"], "active")

    def test_listed_conference_is_no_workshop(self):
        self.patch("p", paper("A", "Old"), NOW, type="workshop", iri="https://dblp.org/streams/conf/x")
        self.refresh(paper("A", "A"), {"https://dblp.org/streams/conf/x": paper("A", "A")})
        self.assertEqual(self.requested[0]["type"], "conference")

    def test_failed_import_stops_the_refresh(self):
        self.patch("p", paper("A", "Old"), NOW, type="publication", iri="https://dblp.org/rec/A")
        with mock.patch.object(fetch, "stream", lambda *_, **__: {"publications": paper("A", "A")}), \
                mock.patch.object(fetch, "imported", side_effect=fetch.UnknownSignature("broken")), \
                mock.patch("builtins.print"), self.assertRaisesRegex(Exception, "import publication .*rec/A"):
            (self.data / ".chunks-new").mkdir()
            get_data.fetch_all([("s", False)], self.data, self.data / ".chunks-new", 1)


if __name__ == "__main__":
    unittest.main()
