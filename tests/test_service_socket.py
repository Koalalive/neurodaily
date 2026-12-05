"""Exercise the installed CLI and ASGI server with a disposable local workspace."""
from base64 import b64encode
import errno
from http.client import HTTPConnection
import os
from pathlib import Path
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from unittest import TestCase


class ServiceSocketTests(TestCase):
    def _bind_test_listener(self, listener):
        try:
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
        except OSError as exc:
            if (exc.errno in {errno.EACCES, errno.EPERM}
                    and os.environ.get("NEURODAILY_REQUIRE_LOOPBACK") != "1"):
                self.skipTest("Local TCP listening is restricted in this environment")
            raise
        return listener.getsockname()[1]

    def test_refuses_occupied_port_then_starts_and_stops_owned_workspace(self):
        def command(*args):
            return [sys.executable, "-m", "neurodaily", *args]

        with TemporaryDirectory() as folder:
            root = Path(folder)
            config = root / "fixture.json"
            env = {**os.environ, "NEURODAILY_HOME": folder, "NEURODAILY_NO_OPEN": "1",
                   "PYTHONIOENCODING": "utf-8"}
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
                port = str(self._bind_test_listener(listener))
                workspace = ["--port", port, "--config", str(config)]
                web = command("web", *workspace, "--no-open")
                blocked = subprocess.run(web, env=env, capture_output=True, encoding="utf-8", timeout=20)
                self.assertEqual(blocked.returncode, 1, blocked.stderr)
                self.assertIn(f"127.0.0.1:{port} is occupied", blocked.stderr)
                self.assertFalse(config.exists())

            def http_status(path, *, method="GET", headers=None):
                conn = HTTPConnection("127.0.0.1", int(port), timeout=0.5)
                try:
                    conn.request(method, path, headers=headers or {})
                    response = conn.getresponse()
                    response.read()
                    return response.status
                finally:
                    conn.close()

            log_path = root / "workspace.log"
            record = root / "output" / ".services" / f"web-{port}.json"
            with log_path.open("wb") as log:
                process = subprocess.Popen(web, env=env, stdout=log, stderr=subprocess.STDOUT)
                try:
                    deadline = time.monotonic() + 20
                    while process.poll() is None and time.monotonic() < deadline:
                        try:
                            if http_status("/desktop") == 200:
                                break
                        except OSError:
                            pass
                        time.sleep(0.1)
                    else:
                        self.fail(log_path.read_text(encoding="utf-8", errors="replace"))

                    self.assertTrue(record.is_file())
                    self.assertEqual(http_status("/api/service/identity"), 403)
                    self.assertEqual(http_status("/api/service/pause", method="POST",
                                                 headers={"Origin": "https://example.com"}), 403)
                    status = subprocess.run(command("service", "status", *workspace), env=env,
                                            capture_output=True, encoding="utf-8", timeout=20)
                    self.assertEqual(status.returncode, 0, status.stderr + status.stdout)
                    self.assertIn(f"pid {process.pid}", status.stdout)
                    stopped = subprocess.run(command("service", "stop", *workspace), env=env,
                                             capture_output=True, encoding="utf-8", timeout=20)
                    self.assertEqual(stopped.returncode, 0, stopped.stderr + stopped.stdout)
                    self.assertEqual(process.wait(timeout=10), 0)
                    self.assertFalse(record.exists())
                finally:
                    if process.poll() is None:
                        process.kill()
                        process.wait(timeout=10)

    def test_serve_requires_credentials_over_real_http(self):
        with socket.socket() as listener:
            port = self._bind_test_listener(listener)
        password = "disposable-real-http-test-password"
        with TemporaryDirectory() as folder:
            env = {**os.environ, "NEURODAILY_HOME": folder, "NEURODAILY_WEB_PASSWORD": password,
                   "NEURODAILY_WEB_ORIGIN": "", "NEURODAILY_DEMO": "1"}
            path = Path(folder, "serve.log")
            with path.open("wb") as log:
                process = subprocess.Popen([sys.executable, "-m", "neurodaily", "serve", "--port", str(port)],
                                           env=env, stdout=log, stderr=subprocess.STDOUT)
                try:
                    deadline = time.monotonic() + 20
                    while process.poll() is None and time.monotonic() < deadline:
                        connection = HTTPConnection("127.0.0.1", port, timeout=0.5)
                        try:
                            connection.request("GET", "/api/status")
                            response = connection.getresponse()
                            response.read()
                            self.assertEqual(response.status, 401)
                            self.assertTrue(response.getheader("WWW-Authenticate").startswith("Basic "))
                            token = b64encode(f"neurodaily:{password}".encode()).decode("ascii")
                            connection.request("GET", "/api/status", headers={"Authorization": f"Basic {token}"})
                            self.assertEqual(connection.getresponse().status, 200)
                            break
                        except OSError:
                            time.sleep(0.1)
                        finally:
                            connection.close()
                    else:
                        self.fail(path.read_text(encoding="utf-8", errors="replace"))
                finally:
                    if process.poll() is None:
                        process.terminate()
                        try:
                            process.wait(timeout=10)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            process.wait(timeout=10)
