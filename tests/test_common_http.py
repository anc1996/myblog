from django.test import RequestFactory, SimpleTestCase, override_settings

from common.http import get_client_ip, no_store_json, parse_bool_flag


class CommonHttpTests(SimpleTestCase):
    def test_no_store_json_defaults_and_extra_headers(self):
        response = no_store_json(
            {"message": "中文"},
            status=202,
            extra_headers={"Pragma": "no-cache", "Vary": "Cookie"},
        )

        self.assertEqual(response.status_code, 202)
        self.assertEqual(response["Cache-Control"], "no-store")
        self.assertEqual(response["Pragma"], "no-cache")
        self.assertEqual(response["Vary"], "Cookie")
        self.assertIn("中文", response.content.decode("utf-8"))

    def test_no_store_json_allows_callers_to_preserve_a_stricter_existing_policy(self):
        response = no_store_json(
            {"ok": True},
            extra_headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"},
        )

        self.assertEqual(response["Cache-Control"], "no-store, no-cache, must-revalidate, max-age=0")

    @override_settings(TRUSTED_PROXIES=["127.0.0.1", "192.168.20.5"])
    def test_get_client_ip_only_trusts_forwarded_for_from_a_trusted_peer(self):
        factory = RequestFactory()
        trusted = factory.get(
            "/",
            REMOTE_ADDR="192.168.20.5",
            HTTP_X_FORWARDED_FOR="198.51.100.42, 192.168.20.5",
        )
        untrusted = factory.get(
            "/",
            REMOTE_ADDR="198.51.100.10",
            HTTP_X_FORWARDED_FOR="203.0.113.7",
        )

        self.assertEqual(get_client_ip(trusted), "198.51.100.42")
        self.assertEqual(get_client_ip(untrusted), "198.51.100.10")

    def test_parse_bool_flag_preserves_explicit_values_and_default_for_unknown_values(self):
        self.assertTrue(parse_bool_flag("YES"))
        self.assertFalse(parse_bool_flag("off"))
        self.assertTrue(parse_bool_flag("", default=True))
        self.assertFalse(parse_bool_flag("unexpected"))
        self.assertTrue(parse_bool_flag("unexpected", default=True))
        self.assertFalse(parse_bool_flag(0, default=True))
        self.assertTrue(parse_bool_flag(1))
        self.assertFalse(parse_bool_flag(2))
        self.assertTrue(parse_bool_flag(2, default=True))
