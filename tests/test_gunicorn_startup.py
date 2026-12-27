"""Startup refuses a missing or short SKYFARER_SECRET_KEY before any worker
forks (#60). Runs gunicorn for real with TLS off; no database needed.
Run with: python -m unittest discover tests"""
import os
import subprocess
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _start(key):
    env = {k: v for k, v in os.environ.items() if k != "SKYFARER_SECRET_KEY"}
    env["SKYFARER_TLS"] = "off"
    if key is not None:
        env["SKYFARER_SECRET_KEY"] = key
    return subprocess.run(
        [sys.executable, "-m", "gunicorn", "--config", "gunicorn.conf.py",
         "-b", "127.0.0.1:18998", "wsgi:app"],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=30)


class StartupRefusesBadKey(unittest.TestCase):
    def test_unset_key_exits_once_with_the_message(self):
        result = _start(None)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("SKYFARER_SECRET_KEY is not set", result.stdout + result.stderr)
        self.assertNotIn("Booting worker", result.stdout + result.stderr)

    def test_short_key_exits_once_with_the_message(self):
        result = _start("short")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("SKYFARER_SECRET_KEY is too short", result.stdout + result.stderr)
        self.assertNotIn("Booting worker", result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
