import unittest

from dblp import fetch
from dblp.client import DblpError
from dblp.signatures import has_blank_nodes, name_signatures

DBLP, REC = "https://dblp.org/rdf/schema#", "https://dblp.org/rec/conf/x/A1"
TYPE = "<http://www.w3.org/1999/02/22-rdf-syntax-ns#type>"
INT = "^^<http://www.w3.org/2001/XMLSchema#integer>"


def signature(node: str, kind: str, position: int) -> list[str]:
    return [f"<{REC}> <{DBLP}hasSignature> {node} .",
            f"{node} {TYPE} <{DBLP}{kind}Signature> .",
            f'{node} <{DBLP}signatureOrdinal> "{position}"{INT} .',
            f"{node} <{DBLP}signaturePublication> <{REC}> ."]


class Signatures(unittest.TestCase):
    def test_names_depend_only_on_paper_role_and_position(self):
        one = {"signatures": signature("_:bn1", "Author", 1) + signature("_:bn2", "Editor", 1)}
        two = {"signatures": signature("_:bn77", "Editor", 1) + signature("_:bn9", "Author", 1)}
        named = name_signatures(one)["signatures"]
        self.assertFalse(has_blank_nodes(named))
        self.assertEqual(sorted(named), sorted(name_signatures(two)["signatures"]))
        for name in ("a1", "e1"):
            self.assertIn(f"<https://ir.webis.de/kg/signature/conf/x/A1/{name}>", "\n".join(named))

    def test_missing_signature(self):
        parts = {"publications": [f"<{REC}> <{DBLP}hasSignature> _:b5 ."]}
        with self.assertRaises(DblpError):
            name_signatures(parts)
        self.assertEqual(name_signatures(parts, strict=False)["publications"], [])

    def test_pointers_to_other_blank_nodes_are_dropped(self):
        parts = {"publications": [f"<{REC}> <http://purl.org/spar/datacite/hasIdentifier> _:b5 ."]}
        self.assertEqual(name_signatures(parts)["publications"], [])


class Years(unittest.TestCase):
    def test_last_year_in_the_title_counts(self):
        for title, year in [("SIGIR 2020, Virtual Event", "2020"), ("CLEF 2000 Workshop, 2001", "2001"),
                            ("No year here", None)]:
            self.assertEqual(fetch.year_in_title(title), year, title)


if __name__ == "__main__":
    unittest.main()
