"""Runtime paths follow the process workspace without changing persisted settings."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from neurodaily import api_billing, archive_search, delivery, delivery_receipts, history, task_runs
from neurodaily.config import Config, DEFAULT_CONFIG, DEFAULT_DIRS, config_lock_path
from neurodaily.optimization_store import Store


class WorkspaceStateTests(TestCase):
    def setUp(self):
        home = TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.root = Path(home.name)
        self.output = self.root / "output"
        defaults = patch.dict(DEFAULT_DIRS, {"config": str(self.root / "config"), "output": str(self.output)})
        defaults.start()
        self.addCleanup(defaults.stop)

    def test_default_config_uses_existing_local_state(self):
        from neurodaily.workspace_state import isolated_workspace_active, workspace_lock_path, workspace_state

        with workspace_state(Config.default_path()):
            self.assertFalse(isolated_workspace_active())
            self.assertEqual(Path(history.db_path()), self.output / "search_history.db")
            self.assertEqual(workspace_lock_path(None).parent, self.output)
            self.assertEqual(Path(DEFAULT_CONFIG().output_dir()), self.output)

    def test_custom_config_isolates_history_locks_and_background_worker_paths(self):
        from neurodaily.workspace_state import runtime_output_dir, workspace_lock_path, workspace_state

        first_path, second_path = (self.root / name / "config.json" for name in ("first", "second"))
        original_config_lock = config_lock_path(str(first_path))
        stamp = "2026-11-29T08:00:00"
        with workspace_state(first_path):
            first_output = runtime_output_dir()
            self.assertEqual(config_lock_path(str(first_path)), original_config_lock)
            self.assertEqual(workspace_lock_path(first_path).parent, first_output)
            self.assertEqual(Path(history.db_path()).parent, first_output)
            self.assertEqual(delivery._queue_path().parent, first_output)
            self.assertEqual(archive_search._db_path().parent, first_output)
            self.assertEqual(Store().path.parent, first_output)
            self.assertEqual(api_billing._db_path().parent, first_output)
            with ThreadPoolExecutor(max_workers=1) as pool:
                self.assertEqual(pool.submit(runtime_output_dir).result(), first_output)
            history.record_run("test", "neuro", "completed", stamp, stamp)
            first_lock = task_runs.acquire()
        self.assertIsNotNone(first_lock)
        self.addCleanup(first_lock.close)
        with workspace_state(second_path):
            self.assertNotEqual(runtime_output_dir(), first_output)
            self.assertNotEqual(workspace_lock_path(second_path), workspace_lock_path(first_path))
            self.assertEqual(history.count_runs(), 0)
            second_lock = task_runs.acquire()
            self.assertIsNotNone(second_lock)
            second_lock.close()
        with workspace_state(first_path.parent / "nested" / ".." / first_path.name):
            self.assertEqual(history.count_runs(), 1)
            self.assertIsNone(task_runs.acquire())
        self.assertEqual(runtime_output_dir(), self.output)

    def test_custom_report_dir_remains_explicit_and_legacy_default_is_scoped(self):
        from neurodaily.workspace_state import runtime_output_dir, workspace_state
        from neurodaily.seen import _path as seen_path

        config = DEFAULT_CONFIG()
        inherited = config.output["dir"]
        with workspace_state(self.root / "other.json"):
            self.assertEqual(Path(config.output_dir()), runtime_output_dir())
            self.assertEqual(seen_path(config).parent, runtime_output_dir())
            self.assertEqual(config.to_dict()["output"]["dir"], inherited)
            config.output["dir"] = str(self.root / "selected-by-user")
            self.assertEqual(config.output_dir(), str(self.root / "selected-by-user"))
            config.output.pop("dir")
            self.assertEqual(Path(config.output_dir()), runtime_output_dir())

    def test_same_profile_does_not_share_scheduled_email_queue(self):
        from datetime import datetime
        from neurodaily.workspace_state import workspace_state

        first = self.root / "a.json"
        second = self.root / "b.json"
        due = "2026-11-29T08:00:00"
        address = "reader@example.test"
        destination = delivery_receipts.destination_id("email", address)
        with workspace_state(first):
            task_id = str(history.record_run("fixture", "neuro", "completed", due, due))
            delivery_receipts.prepare(task_id, "neuro", [(destination, "email", "reader")])
            delivery_receipts.enqueue_email(task_id=task_id, report_path="first.html", profile="neuro",
                                            address=address, language="en", due=due)
            self.assertEqual([row["task_id"] for row in delivery._read_queue(now=datetime.fromisoformat(due))],
                             [task_id])
        with workspace_state(second):
            self.assertEqual(delivery._read_queue(now=datetime.fromisoformat(due)), [])
