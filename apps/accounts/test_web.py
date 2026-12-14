"""Tests du lien avec le site web : CORS limité et IP réelle transmise par le serveur Nuxt."""

from django.test import RequestFactory, SimpleTestCase, override_settings

from config.dev_cors import origin_allowed
from config.web_proxy import TrustedWebProxyMiddleware


class CorsTests(SimpleTestCase):
    @override_settings(DEBUG=False, CORS_ALLOWED_ORIGINS=["https://meldrama.com"])
    def test_only_listed_origins_in_production(self):
        self.assertTrue(origin_allowed("https://meldrama.com"))
        self.assertFalse(origin_allowed("https://evil.example"))
        self.assertFalse(origin_allowed("http://localhost:3000"))
        self.assertFalse(origin_allowed(""))

    @override_settings(DEBUG=True, CORS_ALLOWED_ORIGINS=[])
    def test_localhost_in_development(self):
        self.assertTrue(origin_allowed("http://localhost:3000"))


class WebProxyTests(SimpleTestCase):
    def run_mw(self, headers):
        request = RequestFactory().get("/", REMOTE_ADDR="10.0.0.5", **headers)
        TrustedWebProxyMiddleware(lambda r: r)(request)
        return request

    @override_settings(WEB_PROXY_SECRET="s3cret-partage")
    def test_valid_secret_uses_visitor_ip(self):
        r = self.run_mw({"HTTP_X_MELDRAMA_CLIENT_IP": "41.202.10.7", "HTTP_X_MELDRAMA_PROXY_KEY": "s3cret-partage"})
        self.assertEqual(r.META["REMOTE_ADDR"], "41.202.10.7")

    @override_settings(WEB_PROXY_SECRET="s3cret-partage")
    def test_wrong_secret_ignored(self):
        r = self.run_mw({"HTTP_X_MELDRAMA_CLIENT_IP": "1.2.3.4", "HTTP_X_MELDRAMA_PROXY_KEY": "faux"})
        self.assertEqual(r.META["REMOTE_ADDR"], "10.0.0.5")
        self.assertNotIn("HTTP_X_MELDRAMA_CLIENT_IP", r.META)

    @override_settings(WEB_PROXY_SECRET="")
    def test_disabled_without_secret(self):
        r = self.run_mw({"HTTP_X_MELDRAMA_CLIENT_IP": "1.2.3.4", "HTTP_X_MELDRAMA_PROXY_KEY": ""})
        self.assertEqual(r.META["REMOTE_ADDR"], "10.0.0.5")

    @override_settings(WEB_PROXY_SECRET="s3cret-partage")
    def test_invalid_ip_ignored(self):
        r = self.run_mw({"HTTP_X_MELDRAMA_CLIENT_IP": "pas-une-ip", "HTTP_X_MELDRAMA_PROXY_KEY": "s3cret-partage"})
        self.assertEqual(r.META["REMOTE_ADDR"], "10.0.0.5")
