import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit

import httpx

from neurodaily.campus import SESSION_COOKIE, STATE_COOKIE, create_campus_app


ORIGIN = "https://demo.example.test"


class CampusTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.app = create_campus_app(self.root, ORIGIN, "test-client", "unused-test-secret")

    async def client(self):
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url=ORIGIN,
                                   headers={"Origin": ORIGIN})
        self.addAsyncCleanup(client.aclose)
        return client

    async def login(self, client, account):
        start = await client.get("/auth/login")
        self.assertEqual(start.status_code, 303)
        params = parse_qs(urlsplit(start.headers["location"]).query)
        self.assertEqual(params["scope"], ["basic"])
        self.assertEqual(params["redirect_uri"], [ORIGIN + "/auth/callback"])
        with patch("neurodaily.campus._exchange_code", new_callable=AsyncMock) as provider:
            provider.return_value = {"id": f"test-{account}", "account": account, "kind": "canvas.profile"}
            response = await client.get("/auth/callback", params={"state": params["state"][0], "code": "test-code"})
            provider.assert_awaited_once_with("test-code", ORIGIN + "/auth/callback", "test-client",
                                              "unused-test-secret")
        self.assertEqual(response.status_code, 303)
        self.assertIn("HttpOnly", response.headers["set-cookie"])
        self.assertIn("Secure", response.headers["set-cookie"])
        return params["state"][0]

    async def test_settings_and_offline_report_are_private_and_persist(self):
        first, second = await self.client(), await self.client()
        self.assertEqual((await first.get("/api/settings")).status_code, 401)
        self.assertIn("使用 jAccount 登录", (await first.get("/")).text)
        await self.login(first, "alice")
        await self.login(second, "bob")
        options = {"preset": "oncology", "keywords": ["tumor"], "query": "TS=tumor", "language": "en"}
        self.assertEqual((await first.put("/api/settings", json=options)).json(), options)
        self.assertEqual((await second.get("/api/settings")).json()["preset"], "neuroscience")
        self.assertIn("个人检索设置", (await first.get("/")).text)
        self.assertEqual((await first.post("/api/run", json={"demo": True})).status_code, 202)
        for _ in range(200):
            await asyncio.sleep(0.05)
            report_list = (await first.get("/api/reports")).json()
            if not report_list["running"]:
                break
        self.assertEqual(report_list["status"], "completed")
        self.assertEqual(len(report_list["reports"]), 1)
        path = "/reports/" + report_list["reports"][0]
        report = await first.get(path)
        self.assertEqual(report.status_code, 200)
        self.assertIn("sandbox", report.headers["content-security-policy"])
        self.assertIn("Personal dashboard", report.text)
        self.assertIn("Sample report", report.text)
        self.assertNotIn('id="runNow"', report.text)
        self.assertEqual((await second.get("/api/reports")).json()["reports"], [])
        self.assertEqual((await second.get(path)).status_code, 404)

        self.app = create_campus_app(self.root, ORIGIN, "test-client", "unused-test-secret")
        returning = await self.client()
        await self.login(returning, "alice")
        self.assertEqual((await returning.get("/api/settings")).json(), options)
        self.assertEqual((await returning.get(path)).status_code, 200)

    async def test_callback_state_is_bound_to_browser_and_used_once(self):
        first, second = await self.client(), await self.client()
        state = await self.login(first, "alice")
        with patch("neurodaily.campus._exchange_code", new_callable=AsyncMock) as provider:
            params = {"state": state, "code": "test-code"}
            self.assertEqual((await second.get("/auth/callback", params=params)).status_code, 400)
            first.cookies.set(STATE_COOKIE, state, domain="demo.example.test", path="/")
            self.assertEqual((await first.get("/auth/callback", params=params)).status_code, 400)
            provider.assert_not_called()

    async def test_settings_require_same_origin_and_logout_revokes_session(self):
        client = await self.client()
        await self.login(client, "alice")
        refused = await client.put("/api/settings", json={"language": "en"},
                                   headers={"Origin": "https://other.example.test"})
        self.assertEqual(refused.status_code, 403)
        invalid = await client.put("/api/settings", json={"query": "TS=("})
        self.assertEqual(invalid.status_code, 422)
        unknown = await client.put("/api/settings", json={"output": {"dir": "/tmp"}})
        self.assertEqual(unknown.status_code, 422)
        self.assertEqual((await client.get("/api/settings")).json()["language"], "zh")
        token = client.cookies.get(SESSION_COOKIE)
        self.assertEqual((await client.post("/auth/logout")).status_code, 303)
        client.cookies.set(SESSION_COOKIE, token, domain="demo.example.test", path="/")
        self.assertEqual((await client.get("/api/settings")).status_code, 401)
