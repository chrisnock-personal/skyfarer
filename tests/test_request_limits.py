"""Dashboard request limits, exercised before any sign-in or database work."""
import contextlib
import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import admin  # noqa: E402
import dashboard  # noqa: E402
import db  # noqa: E402
import settings  # noqa: E402


class RequestLimits(unittest.TestCase):
    def test_anonymous_oversized_post_is_refused_before_form_parsing(self):
        dashboard.app.config.update(TESTING=True, SECRET_KEY="test-secret")
        body = b"csrf=token&email=" + b"x" * dashboard.app.config["MAX_CONTENT_LENGTH"]
        with mock.patch.object(db, "get_conn") as get_conn:
            response = dashboard.app.test_client().post(
                "/login", data=body, content_type="application/x-www-form-urlencoded")
        self.assertEqual(response.status_code, 413)
        get_conn.assert_not_called()

    def test_login_throttle_bucket_uses_an_email_of_at_most_254_characters(self):
        dashboard.app.config.update(TESTING=True, SECRET_KEY="test-secret")
        conn = object()
        email = "Person@Example.test" + "x" * 300
        with mock.patch.object(db, "get_conn", side_effect=lambda: contextlib.nullcontext(conn)), \
                mock.patch.object(admin, "_ensure_bootstrapped"), \
                mock.patch.object(settings, "apply"), \
                mock.patch.object(settings, "user_count", return_value=1), \
                mock.patch.object(settings, "user", return_value=None), \
                mock.patch.object(settings, "check_login", return_value=None), \
                mock.patch.object(db, "lock_login") as lock, \
                mock.patch.object(db, "login_failures", return_value=0), \
                mock.patch.object(db, "login_failed"):
            client = dashboard.app.test_client()
            with client.session_transaction() as session:
                session["csrf"] = "token"
            response = client.post("/login", data={
                "csrf": "token", "email": email, "password": "wrong"})
        self.assertEqual(response.status_code, 200)
        bucket = lock.call_args.args[1]
        self.assertEqual(bucket, "127.0.0.1|" + email.lower()[:254])
        self.assertLessEqual(len(bucket.split("|", 1)[1]), 254)


if __name__ == "__main__":
    unittest.main()
