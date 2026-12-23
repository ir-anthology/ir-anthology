import io
import time
import unittest
from unittest import mock

import get_citations


class Answer(io.BytesIO):
    headers = {}


class RequestsPerSecond(unittest.TestCase):
    def test_all_workers_together_stay_below_the_limit(self):
        for key, constant in ("key", "REQUESTS_PER_SECOND"), ("", "REQUESTS_PER_SECOND_KEYLESS"):
            sent = []

            def urlopen(*_, **__):
                sent.append(time.monotonic())
                return Answer(b"{}")

            with mock.patch.object(get_citations, constant, 50), mock.patch("urllib.request.urlopen", urlopen), \
                    mock.patch.object(get_citations, "log"):
                openalex = get_citations.OpenAlex(key, workers=16)
                openalex.map(lambda i: openalex.get({"i": i}), range(26), "test")
            self.assertEqual(len(sent), 26)
            self.assertGreaterEqual(max(sent) - min(sent), 0.48, constant)  # 25 intervals of 1/50 s


if __name__ == "__main__":
    unittest.main()
