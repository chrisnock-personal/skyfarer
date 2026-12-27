"""GH #58: SNMP receivers, the SNMP base OID and webhook URLs that can never
send are refused when they are saved. Run with: python -m unittest discover tests"""
import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import notifiers  # noqa: E402


def hook(url):
    return notifiers.Webhook(id=1, name="h", url=url)


class SnmpReceivers(unittest.TestCase):
    def test_bad_receivers_are_refused(self):
        for target in ("192.0.2.5:99999", "192.0.2.5:0", "192.0.2.5:-1", "bad host", "192.0.2.5:abc"):
            with self.subTest(target=target):
                self.assertIsNotNone(notifiers.snmp_target_problem(target))

    def test_good_receivers_pass(self):
        for target in ("192.0.2.5", "192.0.2.5:162", "trap.example.com:10162"):
            with self.subTest(target=target):
                self.assertIsNone(notifiers.snmp_target_problem(target))


class SnmpBaseOid(unittest.TestCase):
    def test_config_errors_refuse_a_bad_base_oid(self):
        with mock.patch.object(notifiers, "SNMP_TRAP_TARGETS", []), \
                mock.patch.object(notifiers, "SNMP_BASE_OID", "not-an-oid"):
            self.assertTrue(any("base OID" in e for e in notifiers.config_errors()))
        with mock.patch.object(notifiers, "SNMP_TRAP_TARGETS", []), \
                mock.patch.object(notifiers, "SNMP_BASE_OID", "1.3.6.1.3.77701"):
            self.assertFalse(any("base OID" in e for e in notifiers.config_errors()))


class WebhookUrls(unittest.TestCase):
    def test_urls_that_cannot_send_are_refused(self):
        for url in ("http://:abc", "http://192.0.2.5:99999/x", "http://192.0.2.5:0/x"):
            with self.subTest(url=url):
                self.assertTrue(notifiers.webhook_errors(hook(url)))

    def test_good_url_passes(self):
        self.assertEqual([e for e in notifiers.webhook_errors(hook("https://hooks.example.com:8443/x"))
                          if "URL" in e], [])


if __name__ == "__main__":
    unittest.main()
