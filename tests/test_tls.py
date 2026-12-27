"""HTTPS by default: certificate generation, the upload page and the server
config. No database, network or real certificate files outside a temp dir.
Run with: python -m unittest discover tests"""
import io
import os
import runpy
import ssl
import sys
import tempfile
from pathlib import Path
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import admin  # noqa: E402
import dashboard  # noqa: E402
import tls  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@contextmanager
def no_db():
    yield mock.MagicMock()


def cert_pair(days=825, not_before=None):
    return tls.make_self_signed(days=days, not_before=not_before)


class Enabled(unittest.TestCase):
    def test_tls_is_on_by_default(self):
        with mock.patch.dict(os.environ, {"SKYFARER_TLS": "on"}):
            self.assertTrue(tls.enabled())
        with mock.patch.dict(os.environ, {"SKYFARER_TLS": ""}):
            self.assertTrue(tls.enabled())

    def test_explicit_off_values(self):
        for value in ("off", "OFF", "false", "0", "no"):
            with self.subTest(value=value), mock.patch.dict(os.environ, {"SKYFARER_TLS": value}):
                self.assertFalse(tls.enabled())


class CertificateFiles(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        patch = mock.patch.object(tls, "CERT_DIR", self.directory.name)
        patch.start()
        self.addCleanup(patch.stop)
        reload_patch = mock.patch.object(tls, "reload")
        reload_patch.start()
        self.addCleanup(reload_patch.stop)

    def test_ensure_makes_one_pair_with_safe_modes_and_is_idempotent(self):
        with mock.patch.dict(os.environ, {"SKYFARER_TLS_NAMES": "skyfarer.example.com,192.0.2.10"}):
            self.assertTrue(tls.ensure())
            first = Path(tls.cert_path()).read_bytes()
            self.assertFalse(tls.ensure())
            self.assertEqual(Path(tls.cert_path()).read_bytes(), first)
        self.assertEqual(oct(os.stat(tls.key_path()).st_mode)[-3:], "600")
        self.assertEqual(oct(os.stat(tls.cert_path()).st_mode)[-3:], "644")
        info = tls.describe()
        self.assertTrue(info["self_signed"])
        self.assertIn("skyfarer.example.com", info["names"])
        self.assertIn("192.0.2.10", info["names"])
        self.assertIn("localhost", info["names"])
        self.assertIn("127.0.0.1", info["names"])
        self.assertGreater(info["days_left"], 700)
        self.assertEqual(len(info["fingerprint"].split(":")), 32)

    def test_check_accepts_a_valid_pair_and_reports_bad_input(self):
        cert, key = cert_pair()
        self.assertIsNone(tls.check(cert, key))
        self.assertIn("isn't a PEM certificate", tls.check(b"junk", key))
        other, _ = cert_pair()
        self.assertIn("doesn't match", tls.check(cert, tls.make_self_signed()[1]))
        self.assertIn("doesn't match", tls.check(other, key))

    def test_check_refuses_an_expired_certificate(self):
        old = datetime.now(timezone.utc) - timedelta(days=10)
        cert, key = cert_pair(days=1, not_before=old)
        self.assertIn("expired", tls.check(cert, key))

    def test_check_accepts_a_chain_after_the_leaf(self):
        leaf, key = cert_pair()
        intermediate, _ = cert_pair()
        self.assertIsNone(tls.check(leaf + b"\n" + intermediate, key))
        self.assertEqual(tls.describe(leaf + b"\n" + intermediate)["chain"], 2)

    def test_install_keeps_the_old_pair_and_can_restore_it(self):
        first_cert, first_key = cert_pair()
        tls.install(first_cert, first_key)
        second_cert, second_key = cert_pair()
        tls.install(second_cert, second_key)
        self.assertTrue(tls.has_previous())
        self.assertEqual(Path(tls.cert_path() + ".previous").read_bytes(), first_cert)
        self.assertEqual(Path(tls.cert_path()).read_bytes(), second_cert)
        self.assertTrue(tls.restore_previous())
        self.assertEqual(Path(tls.cert_path()).read_bytes(), first_cert)
        self.assertEqual(Path(tls.key_path()).read_bytes(), first_key)
        # The pair we just retired is kept, so the restore can be undone.
        self.assertEqual(Path(tls.cert_path() + ".previous").read_bytes(), second_cert)
        self.assertTrue(tls.restore_previous())
        self.assertEqual(Path(tls.cert_path()).read_bytes(), second_cert)

    def test_regenerate_makes_a_fresh_self_signed_pair(self):
        tls.install(*cert_pair())
        before = Path(tls.cert_path()).read_bytes()
        tls.regenerate_self_signed()
        after = Path(tls.cert_path()).read_bytes()
        self.assertNotEqual(before, after)
        self.assertTrue(tls.describe()["self_signed"])


class ServerConfig(unittest.TestCase):
    def config(self, **env):
        # gunicorn.conf.py refuses to load without a key (#60); give it a test key.
        env = {"SKYFARER_SECRET_KEY": "test-only-key-0123456789", **env}
        with mock.patch.dict(os.environ, env):
            return runpy.run_path(os.path.join(ROOT, "gunicorn.conf.py"))

    def test_https_is_the_default(self):
        config = self.config(SKYFARER_TLS="on")
        self.assertEqual(config["bind"], ["0.0.0.0:8443"])
        self.assertEqual(config["certfile"], tls.cert_path())
        self.assertEqual(config["keyfile"], tls.key_path())
        context = config["ssl_context"](None, lambda: mock.MagicMock())
        self.assertEqual(context.minimum_version, ssl.TLSVersion.TLSv1_2)

    def test_opt_out_serves_plain_http_without_certificate_files(self):
        config = self.config(SKYFARER_TLS="off")
        self.assertEqual(config["bind"], ["0.0.0.0:8080"])
        self.assertNotIn("certfile", config)
        self.assertNotIn("keyfile", config)


class Deployment(unittest.TestCase):
    def test_compose_publishes_https_and_mounts_the_cert_volume(self):
        with open(os.path.join(ROOT, "docker-compose.yml"), encoding="utf-8") as handle:
            compose = handle.read()
        self.assertIn('"${DASHBOARD_EXPOSE:-127.0.0.1:8443}:8443"', compose)
        self.assertIn("- certs:/certs:z", compose)
        self.assertIn('entrypoint: ["./entrypoint.sh"]', compose)

    def test_image_exposes_https_and_runs_unprivileged(self):
        with open(os.path.join(ROOT, "Dockerfile"), encoding="utf-8") as handle:
            dockerfile = handle.read()
        self.assertIn("EXPOSE 8443", dockerfile)
        self.assertIn("USER skyfarer", dockerfile)
        self.assertIn("chown skyfarer /certs", dockerfile)
        # The COPY list is explicit: new server files must be named here.
        for name in ("tls.py", "gunicorn.conf.py", "entrypoint.sh"):
            self.assertIn(name, dockerfile, name)


class TlsSettingsPage(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        dashboard.app.secret_key = "test-only"
        self.client = dashboard.app.test_client()
        self.patches = [
            mock.patch.object(tls, "CERT_DIR", self.directory.name),
            mock.patch.object(tls, "reload"),
            mock.patch.object(admin, "_bootstrapped", [True]),
            mock.patch.object(admin.db, "get_conn", side_effect=no_db),
            mock.patch.object(admin.settings, "bootstrap"),
            mock.patch.object(admin.settings, "apply"),
            mock.patch.object(admin.settings, "user_count", return_value=2),
            mock.patch.object(admin.settings, "user", return_value={
                "id": 1, "email": "admin@example.test", "name": "Admin", "role": "admin",
                "kind": "human"}),
        ]
        for patch in self.patches:
            patch.start()
            self.addCleanup(patch.stop)
        with self.client.session_transaction() as session:
            session["uid"] = 1
            session["csrf"] = "test-csrf"
        cert, key = cert_pair()
        self.cert, self.key = cert.decode(), key.decode()
        tls.install(cert, key)

    def test_page_shows_the_current_certificate_and_upload_form(self):
        response = self.client.get("/settings/tls")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"TLS certificate", response.data)
        self.assertIn(b"Current certificate", response.data)
        self.assertIn(b"Self-signed", response.data)
        self.assertIn(b"Check and install", response.data)

    def test_bad_upload_is_refused_without_replacing_the_certificate(self):
        before = Path(tls.cert_path()).read_bytes()
        response = self.client.post("/settings/tls", data={
            "csrf": "test-csrf", "cert_text": "not a certificate", "key_text": self.key})
        self.assertEqual(response.status_code, 400)
        self.assertIn(b"PEM certificate", response.data)
        self.assertEqual(Path(tls.cert_path()).read_bytes(), before)

    def test_uploaded_pem_is_installed(self):
        response = self.client.post("/settings/tls", data={
            "csrf": "test-csrf", "cert_text": self.cert, "key_text": self.key})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/settings/tls")
        self.assertTrue(tls.has_previous())

    def test_file_upload_is_accepted(self):
        response = self.client.post("/settings/tls", data={
            "csrf": "test-csrf",
            "cert": (io.BytesIO(self.cert.encode()), "cert.pem"),
            "key": (io.BytesIO(self.key.encode()), "key.pem")},
            content_type="multipart/form-data")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(tls.describe()["self_signed"], True)

    def test_restore_and_regenerate_actions(self):
        response = self.client.post("/settings/tls", data={
            "csrf": "test-csrf", "self_signed": "1"})
        self.assertEqual(response.status_code, 302)
        response = self.client.post("/settings/tls", data={
            "csrf": "test-csrf", "restore": "1"})
        self.assertEqual(response.status_code, 302)

    def test_upload_is_refused_when_tls_is_off(self):
        with mock.patch.dict(os.environ, {"SKYFARER_TLS": "off"}):
            response = self.client.post("/settings/tls", data={
                "csrf": "test-csrf", "cert_text": self.cert, "key_text": self.key})
        self.assertEqual(response.status_code, 400)
        self.assertIn(b"switched off", response.data)


if __name__ == "__main__":
    unittest.main()
