import unittest
import os
from stat import S_IMODE
from pathlib import Path
import socket
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx

from neurodaily.security import (allow_fake_ip_for_host, external_url, public_addresses, read_private_text,
                                  trusted_fake_ip_host, validate_http_url, validate_label, within)
from neurodaily.sources.http import _SourceTransport


class SecurityGuardTests(unittest.TestCase):
    def test_report_links_require_http_without_credentials(self):
        unsafe = ("javascript:void(0)", "data:text/plain,fixture", "//example.test",
                  "https://user:pass@example.test", "https://example.test:0", "https://example.test/\titem")
        for url in unsafe:
            with self.subTest(url=url):
                self.assertEqual(external_url(url), "")
        self.assertEqual(external_url("https://example.test/p?q=one&x=two"),
                         "https://example.test/p?q=one&x=two")

    def test_private_and_local_sources_are_blocked(self):
        for url in ("http://127.0.0.1:8080/feed", "http://localhost/feed",
                    "http://10.0.0.8/feed", "http://169.254.169.254/latest"):
            with self.subTest(url=url):
                with self.assertRaises(ValueError):
                    validate_http_url(url, resolve=False)
        self.assertEqual(validate_http_url("https://example.test/feed", resolve=False),
                         "https://example.test/feed")

    def test_public_https_hosts_allow_fake_ip(self):
        def fake_dns(host, port, **kwargs):
            address = "198.18.0.157" if host == "www.nature.com" else "198.18.0.160"
            return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", (address, port))]

        self.assertTrue(trusted_fake_ip_host("www.nature.com"))
        self.assertFalse(trusted_fake_ip_host("new-feed.example"))
        self.assertTrue(allow_fake_ip_for_host("new-feed.example", "https"))
        self.assertFalse(allow_fake_ip_for_host("new-feed.example", "http"))
        self.assertFalse(allow_fake_ip_for_host("localhost", "https"))
        with patch("neurodaily.security.socket.getaddrinfo", side_effect=fake_dns):
            self.assertEqual(public_addresses("www.nature.com", 443, allow_fake_ip=True),
                             ("198.18.0.157",))
            self.assertEqual(public_addresses("new-feed.example", 443, allow_fake_ip=True),
                             ("198.18.0.160",))
            with self.assertRaises(ValueError):
                public_addresses("www.nature.com", 443, allow_fake_ip=False)

    def test_schedule_label_rejects_paths(self):
        self.assertEqual(validate_label("com.neurodaily.daily"), "com.neurodaily.daily")
        for value in ("../evil", "a/b", "a..b", ""):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    validate_label(value)

    def test_source_transport_pins_validated_addresses_and_checks_each_request(self):
        def dns(host, port, **kwargs):
            address = "93.184.216.34" if host == "public.example.test" else "192.0.2.12"
            return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", (address, port))]

        def upstream(request):
            self.assertEqual(request.url.host, "93.184.216.34")
            self.assertEqual(request.headers["Host"], "public.example.test")
            self.assertEqual(request.extensions["sni_hostname"], "public.example.test")
            return httpx.Response(302, headers={"location": "https://different.example.test/"})

        with patch("neurodaily.security.socket.getaddrinfo", side_effect=dns), \
             patch.object(httpx.HTTPTransport, "handle_request", side_effect=upstream) as sent, \
             httpx.Client(transport=_SourceTransport(), follow_redirects=True) as client:
            with self.assertRaises(httpx.RequestError):
                client.get("https://public.example.test/feed")
            sent.assert_called_once()

    def test_output_must_stay_inside_root(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            self.assertTrue(within(root, root / "report.html"))
            self.assertFalse(within(root, root / ".." / "outside.html"))

    @unittest.skipIf(os.name == "nt", "POSIX mode bits")
    def test_loading_old_credential_file_tightens_mode_without_changing_content(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "credentials.json"
            path.write_text('{"example":true}', encoding="utf-8")
            path.chmod(0o644)
            self.assertEqual(read_private_text(str(path)), '{"example":true}')
            self.assertEqual(S_IMODE(path.stat().st_mode), 0o600)
            path.chmod(0o400)
            self.assertEqual(read_private_text(str(path)), '{"example":true}')
            self.assertEqual(S_IMODE(path.stat().st_mode), 0o400)

    def test_model_connections_validate_dns_and_pin_the_address(self):
        from neurodaily import ai_summary

        def dns(host, port, **kwargs):
            return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", (dns.address, port))]

        with (patch("neurodaily.security.socket.getaddrinfo", side_effect=dns),
              patch.dict(os.environ, {"NEURODAILY_AI_PRIVATE_HOSTS": "", "NEURODAILY_ALLOW_PRIVATE_SOURCES": "1"}),
              patch.object(httpx.HTTPTransport, "handle_request", return_value=httpx.Response(200)) as connect):
            dns.address = "127.0.0.1"
            with self.assertRaises(httpx.RequestError):
                ai_summary._AI_CLIENT.post("https://models.example.test/v1")
            connect.assert_not_called()
            dns.address = "93.184.216.34"
            ai_summary._AI_CLIENT.post("https://models.example.test/v1")
            outbound = connect.call_args.args[0]
            self.assertEqual(outbound.url.host, dns.address)
            self.assertEqual(outbound.extensions["sni_hostname"], "models.example.test")

    def test_local_ai_and_private_smtp_require_explicit_operator_allowlist(self):
        from neurodaily import ai_summary, mailer

        addresses = [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", 443))]
        with (patch("neurodaily.security.socket.getaddrinfo", return_value=addresses),
              patch.dict(os.environ, {"NEURODAILY_AI_PRIVATE_HOSTS": "localhost",
                                      "NEURODAILY_SMTP_PRIVATE_HOSTS": ""}),
              patch.object(httpx.HTTPTransport, "handle_request", return_value=httpx.Response(200)) as model,
              patch.object(mailer.smtplib.SMTP, "_get_socket") as smtp):
            self.assertEqual(ai_summary._AI_CLIENT.post("http://localhost:4301/v1").status_code, 200)
            self.assertEqual(model.call_args.args[0].url.host, "127.0.0.1")
            relay = mailer._SMTP()
            with self.assertRaises(mailer._SMTPDestinationError):
                relay._get_socket("smtp.example.test", 587, 8)
            smtp.assert_not_called()
            with patch.dict(os.environ, {"NEURODAILY_SMTP_PRIVATE_HOSTS": "smtp.example.test"}):
                relay._get_socket("smtp.example.test", 587, 8)
            smtp.assert_called_once_with("127.0.0.1", 587, 8)

    def test_proxy_fake_ip_is_scoped_to_known_tls_service_hosts(self):
        from neurodaily import ai_summary, mailer

        address = "198.18.0.42"
        answers = [(socket.AF_INET, socket.SOCK_STREAM, 0, "", (address, 443))]
        with (patch("neurodaily.security.socket.getaddrinfo", return_value=answers),
              patch.dict(os.environ, {"NEURODAILY_ALLOW_FAKE_IP": "1", "NEURODAILY_AI_PRIVATE_HOSTS": "",
                                      "NEURODAILY_SMTP_PRIVATE_HOSTS": ""}),
              patch.object(httpx.HTTPTransport, "handle_request", return_value=httpx.Response(200)) as model,
              patch.object(mailer.smtplib.SMTP, "_get_socket") as smtp):
            with self.assertRaises(httpx.RequestError):
                ai_summary._AI_CLIENT.post("https://custom-service.example.test/v1")
            with self.assertRaises(mailer._SMTPDestinationError):
                mailer._SMTP()._get_socket("custom-service.example.test", 587, 8)
            ai_summary._AI_CLIENT.post("https://api.deepseek.com/v1")
            request = model.call_args.args[0]
            self.assertEqual((request.url.host, request.extensions["sni_hostname"]), (address, "api.deepseek.com"))
            mailer._SMTP()._get_socket("smtp.qq.com", 587, 8)
            smtp.assert_called_once_with(address, 587, 8)
            with patch.dict(os.environ, {"NEURODAILY_ALLOW_FAKE_IP": "0"}), self.assertRaises(httpx.RequestError):
                ai_summary._AI_CLIENT.post("https://api.deepseek.com/v1")

    def test_webhook_checks_dns_at_delivery_despite_local_source_override(self):
        from neurodaily import webhooks

        url = "https://hook.example.test/send?key=fixture-secret"

        def dns(host, port, **kwargs):
            return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", (dns.address, port))]

        dns.address = "93.184.216.34"
        with patch("neurodaily.security.socket.getaddrinfo", side_effect=dns), \
             patch.dict(os.environ, {"NEURODAILY_ALLOW_PRIVATE_SOURCES": "1"}), \
             patch.object(httpx.HTTPTransport, "handle_request") as send:
            self.assertEqual(webhooks.normalize_updates({"wecom": url}), {"wecom": url})
            dns.address = "127.0.0.1"
            with self.assertRaisesRegex(ValueError, "Webhook 推送失败") as error:
                webhooks.send_wecom(url, "test")
            self.assertNotIn("fixture-secret", str(error.exception))
            send.assert_not_called()

    def test_webhook_pins_https_and_does_not_follow_redirects(self):
        from neurodaily import webhooks

        url = "https://hook.example.test/send?key=fixture-secret"

        def dns(host, port, **kwargs):
            return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("93.184.216.34", port))]

        def redirect(request):
            self.assertEqual(request.url.host, "93.184.216.34")
            self.assertEqual(request.headers["Host"], "hook.example.test")
            self.assertEqual(request.extensions["sni_hostname"], "hook.example.test")
            return httpx.Response(302, headers={"location": "https://other.example.test/"})

        with patch("neurodaily.security.socket.getaddrinfo", side_effect=dns), \
             patch.object(httpx.HTTPTransport, "handle_request", side_effect=redirect) as send:
            with self.assertRaisesRegex(ValueError, "Webhook 推送失败") as error:
                webhooks.send_feishu(url, "test")
            self.assertNotIn("fixture-secret", str(error.exception))
            send.assert_called_once()

    def test_push_api_reports_status_and_keeps_unedited_webhooks(self):
        import json

        from fastapi.testclient import TestClient

        from neurodaily.config import DEFAULT_CONFIG, DEFAULT_DIRS
        from neurodaily.webapp import create_app

        with TemporaryDirectory() as directory, patch.dict(DEFAULT_DIRS, {"output": directory}):
            config = DEFAULT_CONFIG().save(str(Path(directory) / "config.json"))
            file = Path(directory) / "webhooks.json"
            file.write_text('{"feishu":"https://hook.example.test/?key=fixture-secret",'
                            '"wecom":"https://other.example.test/?key=other-secret"}', encoding="utf-8")
            client = TestClient(create_app(config))
            with patch("neurodaily.webhooks.CFG_PATH", str(file)):
                response = client.get("/api/push")
                self.assertEqual(response.headers["Cache-Control"], "no-store")
                self.assertNotIn("secret", response.text)
                self.assertTrue(response.json()["webhooks"]["feishu_configured"])
                response = client.post("/api/push", json={"webhooks": {"feishu": ""}})
                self.assertFalse(response.json()["webhooks"]["feishu_configured"])
                self.assertTrue(response.json()["webhooks"]["wecom_configured"])
                self.assertNotIn("secret", response.text)
                saved = json.loads(file.read_text(encoding="utf-8"))
                self.assertEqual(saved["feishu"], "")
                self.assertTrue(saved["wecom"].endswith("other-secret"))


if __name__ == "__main__":
    unittest.main()
