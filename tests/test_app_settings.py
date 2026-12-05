import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from neurodaily import ai_summary, app_settings, mailer
from neurodaily.config import Config, DEFAULT_CONFIG


class AppSettingsTests(unittest.TestCase):
    def test_export_excludes_secrets_and_contains_per_recipient_email(self):
        data = app_settings.export_settings()
        self.assertEqual(data["format"], "neurodaily.app-settings")
        email = data["settings"]["email"]
        self.assertNotIn("password", email)
        self.assertNotIn("api_key", data["settings"]["ai"])
        self.assertIn("recipients", email)
        self.assertNotIn("disciplines", data["settings"])
        self.assertNotIn("search", data["settings"])

    def test_import_requires_correct_wrapper(self):
        with self.assertRaises(ValueError):
            app_settings.import_settings({"format": "wrong", "version": 1, "settings": {}})

    def test_import_rejects_server_changes_before_writing_any_settings(self):
        for settings, message in (
            ({"ai": {"base_url": "https://other.example.test/v1"}}, "API"),
            ({"email": {"smtp_host": "smtp.other.example.test"}}, "SMTP"),
            ({"webhooks": {"feishu": "https://127.0.0.1/value"}}, "Webhook"),
        ):
            with self.subTest(settings=settings), \
                 patch.object(ai_summary, "load_cfg", return_value={**ai_summary.DEFAULT_CFG,
                                                                    "api_key": "saved-key"}), \
                 patch.object(mailer, "load_cfg", return_value={**mailer.DEFAULT_CFG,
                                                                 "password": "saved-password"}), \
                 patch.object(app_settings, "Config") as config, patch.object(app_settings, "_write") as write:
                document = {"format": app_settings.FORMAT, "version": 1,
                            "settings": {"output": {"dir": "elsewhere"}, **settings}}
                with self.assertRaisesRegex(ValueError, message):
                    app_settings.import_settings(document, "/tmp/neurodaily-invalid-settings.json")
                config.load.assert_not_called()
                write.assert_not_called()

    def test_import_merges_only_whitelisted_sections(self):
        with TemporaryDirectory() as folder:
            config = str(Path(folder, "config.json"))
            DEFAULT_CONFIG().save(config)
            with patch.object(mailer, "CFG_PATH", str(Path(folder, "email.json"))):
                app_settings.import_settings({
                    "format": "neurodaily.app-settings", "version": 1,
                    "settings": {"output": {"dir": "/new", "unknown": {"x": 1}},
                                 "email": {"enabled": False}},
                }, config)
                self.assertFalse(mailer.load_cfg()["enabled"])
            self.assertEqual(Config.load(config).output["dir"], "/new")
            self.assertNotIn("unknown", Config.load(config).output)

    def test_import_rejects_invalid_schedule_without_saving(self):
        with TemporaryDirectory() as folder:
            path = Path(folder, "config.json")
            DEFAULT_CONFIG().save(str(path))
            original = path.read_bytes()
            with self.assertRaisesRegex(ValueError, r"scheduled\.hour"):
                app_settings.import_settings({
                    "format": app_settings.FORMAT, "version": 1,
                    "settings": {"scheduled": {"enabled": True, "hour": 99}},
                }, str(path))
            self.assertEqual(path.read_bytes(), original)

    def test_import_rolls_back_when_a_later_settings_file_fails_to_replace(self):
        with TemporaryDirectory() as folder:
            path = Path(folder, "config.json")
            DEFAULT_CONFIG().save(str(path))
            email = Path(folder, "email.json")
            email.write_bytes(b'{"enabled": true, "from_name": "fixture"}')
            ui = Path(folder, "ui.json")
            original_config, original_email = path.read_bytes(), email.read_bytes()
            replace = Path.replace

            def fail_ui(source, target):
                if target == ui:
                    raise PermissionError("fixture settings write failure")
                return replace(source, target)

            with (patch.object(mailer, "CFG_PATH", str(email)), patch.object(Path, "replace", new=fail_ui),
                  self.assertRaises(PermissionError)):
                app_settings.import_settings({
                    "format": app_settings.FORMAT, "version": 1,
                    "settings": {"scheduled": {"enabled": True, "hour": 7},
                                 "email": {"enabled": False}, "ui": {"language": "en"}},
                }, str(path))
            self.assertEqual(path.read_bytes(), original_config)
            self.assertEqual(email.read_bytes(), original_email)
            self.assertFalse(ui.exists())
            self.assertFalse(list(Path(folder).glob(".settings-*")))

    def test_import_removes_new_sidecar_if_main_config_save_fails(self):
        with TemporaryDirectory() as folder:
            path = Path(folder, "config.json")
            DEFAULT_CONFIG().save(str(path))
            email = Path(folder, "email.json")
            original = path.read_bytes()
            with (patch.object(mailer, "CFG_PATH", str(email)), patch.object(Config, "save", side_effect=OSError),
                  self.assertRaises(OSError)):
                app_settings.import_settings({
                    "format": app_settings.FORMAT, "version": 1,
                    "settings": {"scheduled": {"hour": 7}, "email": {"enabled": False}},
                }, str(path))
            self.assertFalse(email.exists())
            self.assertEqual(path.read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
