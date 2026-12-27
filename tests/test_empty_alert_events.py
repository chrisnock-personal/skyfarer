"""GH #55: an empty alert-event selection must not silently fall back to the
default events. Run with: python -m unittest discover tests"""
import os
import sys
import unittest
from unittest import mock

from flask import Flask

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import admin  # noqa: E402


class EmptyAlertEvents(unittest.TestCase):
    def test_unticking_every_event_is_refused_and_nothing_is_saved(self):
        app = Flask(__name__)
        app.config.update(TESTING=True, SECRET_KEY="test-only")
        with mock.patch.object(admin, "channels", return_value="errors") as channels, \
                mock.patch.object(admin.settings, "save") as save, \
                app.test_request_context("/settings/rules", method="POST",
                                         data={"NOTIFY_MAX_AGE_HOURS": "24", "NOTIFY_RETRY_HOURS": "24"}):
            self.assertEqual(admin.rules(), "errors")
        errors = channels.call_args.kwargs["errors"]
        self.assertEqual(len(errors), 1)
        self.assertIn("Tick at least one", errors[0])
        save.assert_not_called()

    def test_one_ticked_event_still_saves(self):
        app = Flask(__name__)
        app.config.update(TESTING=True, SECRET_KEY="test-only")
        with mock.patch.object(admin, "channels", return_value="errors"), \
                mock.patch.object(admin, "_changes", return_value={}) as changes, \
                mock.patch.object(admin.settings, "load", return_value={}), \
                mock.patch.object(admin.db, "get_conn") as get_conn, \
                mock.patch.object(admin, "_saved_message"), \
                mock.patch.object(admin, "url_for", return_value="/x"), \
                mock.patch.object(admin.settings, "save", return_value=[]) as save, \
                app.test_request_context("/settings/rules", method="POST",
                                         data={"events": ["resolved"], "NOTIFY_MAX_AGE_HOURS": "24",
                                               "NOTIFY_RETRY_HOURS": "24"}):
            admin.rules()
        proposed = changes.call_args.args[1]
        self.assertEqual(proposed["NOTIFY_EVENTS"], "resolved")
        save.assert_called_once()


if __name__ == "__main__":
    unittest.main()
