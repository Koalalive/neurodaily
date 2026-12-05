"""Regression tests for the authenticated HTTP entry point."""
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from fastapi.testclient import TestClient

from neurodaily.cli import _run_serve, build_parser
from neurodaily.web_security import BODY_LIMIT
from neurodaily.webapp import create_app


class WebSecurityTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.config = Path(folder.name, "config.json")
        self.password = "disposable-workspace-test-password"
        app = create_app(str(self.config), web_password=self.password,
                         allowed_hosts={"research.example.test"}, public_origin="https://research.example.test")
        self.client = TestClient(app, base_url="http://research.example.test")
        self.credentials = ("neurodaily", self.password)
        self.origin = {"Origin": "https://research.example.test"}

    def test_all_routes_require_credentials_on_protected_listener(self):
        for path in ("/docs", "/api/config", "/api/history", "/api/push"):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 401)
                self.assertTrue(response.headers["WWW-Authenticate"].startswith("Basic "))
        self.assertEqual(self.client.post("/api/ui/preferences", json={"language": "en"}).status_code, 401)
        authorized = self.client.get("/api/config", auth=self.credentials)
        self.assertEqual(authorized.status_code, 200)
        self.assertEqual(authorized.headers["Cache-Control"], "no-store")
        self.assertEqual(self.client.get("/api/config", auth=self.credentials,
                                         headers={"Host": "unlisted.example.test"}).status_code, 400)

    def test_configured_https_origin_can_write_through_proxy(self):
        for origin in ("http://research.example.test", "https://research.example.test:8443"):
            result = self.client.post("/api/ui/preferences", auth=self.credentials,
                                      json={"language": "en"}, headers={"Origin": origin})
            self.assertEqual(result.status_code, 403)
        result = self.client.post("/api/ui/preferences", auth=self.credentials,
                                  json={"language": "en"}, headers=self.origin)
        self.assertEqual(result.status_code, 200)

    def test_request_size_limit_checks_declared_and_streamed_bytes(self):
        with patch("neurodaily.app_settings.import_settings") as save:
            for content in (b"x" * (BODY_LIMIT + 1), iter((b"x" * BODY_LIMIT, b"y"))):
                result = self.client.post("/api/app-settings/import", auth=self.credentials, content=content)
                self.assertEqual(result.status_code, 413)
            save.assert_not_called()

    def test_provider_probes_are_rate_limited_and_recover_after_the_window(self):
        with (patch("neurodaily.ai_summary.test_connection", return_value={"ok": True}) as probe,
              patch("neurodaily.web_security.monotonic", return_value=100) as time):
            for _ in range(6):
                result = self.client.post("/api/ai/test", auth=self.credentials, json={})
                self.assertEqual(result.status_code, 200)
            limited = self.client.post("/api/ai/test", auth=self.credentials, json={})
            self.assertEqual(limited.status_code, 429)
            self.assertEqual(limited.headers["Retry-After"], "60")
            self.assertEqual(probe.call_count, 6)
            time.return_value = 161
            self.assertEqual(self.client.post("/api/ai/test", auth=self.credentials, json={}).status_code, 200)

    def test_non_loopback_serve_requires_an_operator_password_before_creating_app(self):
        args = build_parser().parse_args(["serve", "--host", "0.0.0.0"])
        with (patch.dict("os.environ", {"NEURODAILY_WEB_PASSWORD": ""}),
              patch("neurodaily.webapp.create_app") as create_app, redirect_stderr(StringIO()) as output):
            self.assertEqual(_run_serve(args, self.config, []), 1)
        self.assertIn("NEURODAILY_WEB_PASSWORD", output.getvalue())
        create_app.assert_not_called()

    def test_non_loopback_serve_requires_https_by_default(self):
        args = build_parser().parse_args(["serve", "--host", "0.0.0.0"])
        with (patch.dict("os.environ", {"NEURODAILY_WEB_PASSWORD": self.password,
                                        "NEURODAILY_WEB_ORIGIN": "", "NEURODAILY_WEB_LOCAL_PROXY": ""}),
              patch("neurodaily.webapp.create_app") as create_app, redirect_stderr(StringIO()) as output):
            self.assertEqual(_run_serve(args, self.config, []), 1)
        self.assertIn("HTTPS", output.getvalue())
        create_app.assert_not_called()
