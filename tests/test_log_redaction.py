"""GH #52: the calendar feed token is not written to the request logs (no database needed)."""
import io
import logging
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import log_redact  # noqa: E402

TOKEN = "cal_Ab3-xyz_9"


class LogRedactionTests(unittest.TestCase):
    def _logged(self, msg, *args):
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        logger = logging.getLogger("test.redaction")
        logger.handlers = [handler]
        logger.propagate = False
        logger.setLevel(logging.INFO)
        logger.filters = []
        logger.addFilter(log_redact.RedactFilter())
        logger.info(msg, *args)
        handler.flush()
        return stream.getvalue()

    def test_request_line_is_redacted(self):
        out = self._logged(f"GET /calendar/{TOKEN}.ics HTTP/1.1")
        self.assertNotIn(TOKEN, out)
        self.assertIn("/calendar/[link hidden]", out)

    def test_access_log_dict_args_are_redacted(self):
        out = self._logged('%(U)s "%(r)s"', {"U": f"/calendar/{TOKEN}.ics", "r": f"GET /calendar/{TOKEN}.ics HTTP/1.1"})
        self.assertNotIn(TOKEN, out)
        self.assertEqual(out.strip(), '/calendar/[link hidden] "GET /calendar/[link hidden] HTTP/1.1"')

    def test_positional_args_are_redacted(self):
        out = self._logged("path %s", f"/calendar/{TOKEN}.ics")
        self.assertNotIn(TOKEN, out)

    def test_other_paths_are_left_alone(self):
        out = self._logged("GET /api/v1/status?x=1")
        self.assertIn("/api/v1/status?x=1", out)

    def test_install_adds_the_filter_once(self):
        name = "test.redaction.install"
        log_redact.install(name)
        log_redact.install(name)
        self.assertEqual(sum(isinstance(f, log_redact.RedactFilter) for f in logging.getLogger(name).filters), 1)


if __name__ == "__main__":
    unittest.main()
