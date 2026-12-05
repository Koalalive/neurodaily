import contextlib
import errno
import io
from pathlib import Path
import plistlib
import socket
import subprocess
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from neurodaily import cli, workspace_service
from neurodaily.config import DEFAULT_DIRS


class WorkspaceServiceTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name).resolve()
        dirs = patch.dict(DEFAULT_DIRS, {"output": str(self.folder), "config": str(self.folder)})
        dirs.start()
        self.addCleanup(dirs.stop)
        self.workspace = workspace_service.Workspace(553, str(self.folder / "secondary.json"), "f" * 64)

    def invoke(self, *argv):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return cli.main(list(argv))

    def test_pause_uses_running_port_and_refuses_explicit_mismatch(self):
        with patch.object(workspace_service, "active_workspace", return_value=self.workspace), \
             patch.object(workspace_service, "request", return_value={"ok": True}) as request, \
             patch.object(cli.Config, "load") as config:
            self.assertEqual(self.invoke("service", "pause", "--port", "8032"), 0)
            request.assert_called_once_with(8032, self.workspace, "/api/service/pause", method="POST")
            request.reset_mock()
            self.assertEqual(self.invoke("service", "pause", "--port", "8032",
                                         "--config", str(self.folder / "config.json")), 1)
            request.assert_not_called()
            config.assert_not_called()

    def test_unmanaged_listener_is_never_stopped_or_reported_as_neurodaily(self):
        with patch.object(workspace_service, "active_workspace", return_value=None), \
             patch.object(workspace_service, "port_open", return_value=True), \
             patch.object(workspace_service, "request") as request, patch.object(cli, "_service_start") as start:
            for action in ("stop", "restart", "start", "pause", "status"):
                with self.subTest(action=action):
                    self.assertEqual(self.invoke("service", "--port", "8032", action), 1)
            request.assert_not_called()
            start.assert_not_called()

    def test_foreground_start_rejects_occupied_port_before_creating_the_application(self):
        address = (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.1", 8032))
        with patch.object(socket, "getaddrinfo", return_value=[address]), \
             patch.object(socket, "socket") as server_socket, patch("neurodaily.webapp.create_app") as create_app, \
             contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as errors:
            listener = server_socket.return_value.__enter__.return_value
            listener.listen.side_effect = OSError(errno.EADDRINUSE, "occupied")
            for command in ("serve", "web"):
                self.assertEqual(cli.main([command, "--port", "8032"]), 1)
            self.assertEqual(errors.getvalue().count("127.0.0.1:8032 is occupied"), 2)
            create_app.assert_not_called()
            self.assertEqual(server_socket.return_value.__exit__.call_count, 2)

    def test_service_start_reuses_only_a_matching_configuration(self):
        with patch.object(workspace_service, "active_workspace", return_value=self.workspace), \
             patch.object(cli, "_service_start") as start:
            self.assertEqual(self.invoke("service", "start", "--port", "8032"), 1)
            self.assertEqual(self.invoke("service", "start", "--port", "8032", "--config", self.workspace.config), 0)
            start.assert_not_called()

    def test_restart_preserves_the_configuration_at_that_port(self):
        with patch.object(workspace_service, "active_workspace", return_value=self.workspace), \
             patch.object(cli, "_service_stop", return_value=True) as stop, \
             patch.object(cli, "_service_start", return_value=0) as start:
            self.assertEqual(self.invoke("service", "restart", "--port", "8032"), 0)
            stop.assert_called_once_with(8032, self.workspace)
            start.assert_called_once_with(8032, self.workspace.config)

    def test_startup_timeout_reaps_the_child_it_started(self):
        with patch.object(workspace_service, "active_workspace", return_value=None), \
             patch.object(workspace_service, "port_open", return_value=False), \
             patch.object(cli.time, "monotonic", side_effect=[0, 31]), \
             patch.object(cli.subprocess, "Popen") as spawn:
            process = spawn.return_value
            process.poll.return_value = None
            process.wait.side_effect = [subprocess.TimeoutExpired("fixture", 5), 0]
            self.assertEqual(self.invoke("service", "start", "--port", "8032"), 1)
            process.terminate.assert_called_once()
            process.kill.assert_called_once()
            self.assertEqual(process.wait.call_count, 2)

    def test_launchd_dry_run_uses_selected_profile_without_installing(self):
        from neurodaily.config import DEFAULT_CONFIG

        config = self.folder / "research & development.json"
        cfg = DEFAULT_CONFIG()
        cfg.output["dir"] = str(self.folder / "reports")
        cfg.save(str(config))
        mock_package = self.folder / "fixture-package" / "neurodaily" / "cli.py"
        with (patch.object(cli, "__file__", str(mock_package)),
              patch.object(cli.subprocess, "run") as run,
              contextlib.redirect_stdout(io.StringIO()) as out):
            status = cli.main(["--config", str(config), "launchd", "--dry-run", "install"])
        self.assertEqual(status, 0)
        run.assert_not_called()
        self.assertFalse((mock_package.parent.parent / "scripts").exists())
        self.assertFalse((self.folder / "reports").exists())
        plist = plistlib.loads(out.getvalue().split("\n", 1)[1].encode("utf-8"))
        self.assertEqual(plist["ProgramArguments"][1:],
                         ["-m", "neurodaily", "--config", str(config), "run", "--mode", "daily", "--dedupe"])

    def test_launchd_installs_and_removes_queue_worker_for_the_same_config(self):
        from neurodaily.config import DEFAULT_CONFIG

        path = self.folder / "fixture.json"
        cfg = DEFAULT_CONFIG()
        cfg.scheduled["launchd"] = {"label": "com.neurodaily.fixture"}
        cfg.save(str(path))
        home = self.folder / "home"
        agents = home / "Library" / "LaunchAgents"
        daily = agents / "com.neurodaily.fixture.plist"
        queue = agents / "com.neurodaily.fixture.mail.plist"
        with patch.object(Path, "home", return_value=home), patch.object(cli.subprocess, "run") as run:
            self.assertEqual(self.invoke("--config", str(path), "launchd", "install"), 0)
            self.assertEqual([call.args[0][-1] for call in run.call_args_list], [str(queue), str(daily)])
            job = plistlib.loads(queue.read_bytes())
            self.assertEqual(job["ProgramArguments"][1:],
                             ["-m", "neurodaily", "--config", str(path), "mail", "--flush-queue"])
            self.assertEqual(job["StartInterval"], 60)
            self.assertEqual(plistlib.loads(daily.read_bytes())["StartCalendarInterval"]["Hour"], 8)
            self.assertEqual(self.invoke("--config", str(path), "launchd", "uninstall"), 0)
            self.assertFalse(daily.exists())
            self.assertFalse(queue.exists())

    def test_registration_cleans_up_state_and_checks_process_identity(self):
        with workspace_service.register_workspace(8032, Path(self.workspace.config)) as instance:
            self.assertEqual(workspace_service.load_workspace(8032), instance)
            with patch.object(workspace_service, "request", return_value={"pid": instance.pid + 1}):
                self.assertIsNone(workspace_service.active_workspace(8032))
            with patch.object(workspace_service, "request", return_value={"pid": instance.pid}):
                self.assertEqual(workspace_service.active_workspace(8032), instance)
        self.assertIsNone(workspace_service.load_workspace(8032))

    def test_report_route_only_serves_html(self):
        from fastapi.testclient import TestClient
        from neurodaily.webapp import create_app

        (self.folder / "not-a-report.json").write_text('{"fixture": true}', encoding="utf-8")
        (self.folder / "report.html").write_text("<html><body>Fixture report</body></html>", encoding="utf-8")
        client = TestClient(create_app(str(self.folder / "config.json")))
        self.assertEqual(client.get("/reports/not-a-report.json").status_code, 404)
        self.assertIn("Fixture report", client.get("/reports/report.html").text)
