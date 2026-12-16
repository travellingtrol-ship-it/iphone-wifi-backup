# SPDX-License-Identifier: GPL-3.0-or-later
import os
import importlib.util
import json
import plistlib
import subprocess
import tempfile
import unittest
from datetime import datetime
import io
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch, MagicMock, call
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

SCRIPT = Path(__file__).with_name("iphone-backup.py")
spec = importlib.util.spec_from_file_location("iphone_backup", SCRIPT)
app = importlib.util.module_from_spec(spec)
spec.loader.exec_module(app)
ZONE = ZoneInfo("Europe/Brussels")


def dt(value):
    return datetime.fromisoformat(value).astimezone(ZONE)


class ScheduleTests(unittest.TestCase):
    def setUp(self):
        self.state = {
            "schema": 1,
            "last_success": "2026-12-10T21:20:00+01:00",
            "last_slot": "B",
            "last_full_A": None,
            "last_full_B": "2026-12-10T21:20:00+01:00",
        }

    def test_first_a_replacement_is_full(self):
        self.assertEqual(app.choose_run(self.state, dt("2026-12-15T21:21:00+01:00")), ("A", True))

    def test_b_full_five_days_after_a(self):
        self.state.update(last_slot="A", last_full_A="2026-12-15T22:00:00+01:00")
        self.assertEqual(app.choose_run(self.state, dt("2026-12-20T22:01:00+01:00")), ("B", True))

    def test_regular_a_is_incremental(self):
        self.state.update(last_slot="B", last_full_A="2026-12-15T22:00:00+01:00",
                          last_full_B="2026-12-20T22:00:00+01:00")
        self.assertEqual(app.choose_run(self.state, dt("2026-12-25T22:01:00+01:00")), ("A", False))

    def test_quarterly_a_refresh(self):
        self.state.update(last_slot="B", last_full_A="2026-12-15T22:00:00+01:00")
        self.assertEqual(app.choose_run(self.state, dt("2027-03-15T22:01:00+01:00")), ("A", True))

    def test_quarterly_b_five_days_after_a(self):
        self.state.update(last_slot="A", last_full_A="2027-03-15T22:00:00+01:00")
        self.assertEqual(app.choose_run(self.state, dt("2027-03-20T22:01:00+01:00")), ("B", True))

    def test_b_not_full_before_five_day_stagger(self):
        self.state.update(last_slot="A", last_full_A="2027-03-15T22:00:00+01:00")
        self.assertEqual(app.choose_run(self.state, dt("2027-03-19T22:00:00+01:00")), ("B", False))

    def test_calendar_month_end_clamps(self):
        jan31 = dt("2027-01-31T12:00:00+01:00")
        self.assertEqual(app.add_calendar_months(jan31, 1).date().isoformat(), "2027-02-28")

    def test_leap_year_month_end(self):
        nov30 = dt("2027-11-30T12:00:00+01:00")
        self.assertEqual(app.add_calendar_months(nov30, 3).date().isoformat(), "2028-02-29")


class StateTests(unittest.TestCase):
    def test_state_roundtrip_atomic(self):
        with tempfile.TemporaryDirectory() as td:
            app.STATE_DIR = Path(td)
            app.STATE_FILE = Path(td) / "state.json"
            state = app.initial_state()
            app.save_state(state)
            self.assertEqual(json.loads(app.STATE_FILE.read_text()), state)
            self.assertEqual(app.STATE_FILE.stat().st_mode & 0o777, 0o600)

    def test_invalid_state_rejected(self):
        with self.assertRaises(RuntimeError):
            app.validate_state({"schema": 1, "last_slot": "C"})

    def test_naive_timestamp_rejected(self):
        with self.assertRaises(ValueError):
            app.parse_time("2026-12-10T21:20:00")

    def test_full_backup_timestamp_cannot_be_later_than_last_success(self):
        state = app.initial_state()
        state["last_full_A"] = "2026-12-11T00:00:00+00:00"
        state["last_success"] = "2026-12-10T21:20:00+00:00"
        with self.assertRaisesRegex(RuntimeError, "later than last_success"):
            app.validate_state(state)


    def test_initial_state_reads_environment_at_call_time(self):
        with patch.dict(os.environ, {
            "IPHONE_BACKUP_BASELINE_LAST_SUCCESS": "2026-12-01T00:00:00+00:00",
            "IPHONE_BACKUP_BASELINE_LAST_SLOT": "A",
            "IPHONE_BACKUP_BASELINE_LAST_FULL_A": "2026-11-01T00:00:00+00:00",
        }, clear=False):
            state = app.initial_state()
        self.assertEqual(state["last_success"], "2026-12-01T00:00:00+00:00")
        self.assertEqual(state["last_slot"], "A")
        self.assertEqual(state["last_full_A"], "2026-11-01T00:00:00+00:00")


class InitializeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        base = Path(self.temp.name)
        app.STATE_DIR = base / "state"
        app.STATE_FILE = app.STATE_DIR / "state.json"
        app.LOCK_FILE = app.STATE_DIR / "backup.lock"
        app.configure_logging = lambda: None

    @patch.object(app, "verify_backup", return_value=15794)
    @patch.object(app, "check_storage", return_value=500 * 1024**3)
    def test_initialize_checks_mounted_disk_and_verified_b_before_state(self, storage_mock, verify_mock):
        with patch.object(Path, "is_mount", return_value=True):
            self.assertEqual(app.main(["--initialize"]), 0)
        storage_mock.assert_called_once_with()
        verify_mock.assert_called_once_with(app.BACKUP_ROOT / "Backup-B" / app.UDID)
        self.assertEqual(json.loads(app.STATE_FILE.read_text()), app.initial_state())

    @patch.object(app, "check_storage")
    @patch.object(app, "verify_backup")
    def test_initialize_refuses_unmounted_disk(self, verify_mock, storage_mock):
        with patch.object(Path, "is_mount", return_value=False):
            with self.assertRaisesRegex(RuntimeError, "not mounted"):
                app.main(["--initialize"])
        storage_mock.assert_not_called()
        verify_mock.assert_not_called()
        self.assertFalse(app.STATE_FILE.exists())

    @patch.object(app, "verify_backup")
    def test_initialize_refuses_to_overwrite_existing_state(self, verify_mock):
        app.save_state(app.initial_state())
        with self.assertRaisesRegex(RuntimeError, "already exists"):
            app.main(["--initialize"])
        verify_mock.assert_not_called()


class VerificationTests(unittest.TestCase):
    def _make_backup(self, root):
        root.mkdir(exist_ok=True)
        (root / "Status.plist").write_bytes(plistlib.dumps({"SnapshotState": "finished"}))
        (root / "Info.plist").write_bytes(plistlib.dumps({"Device Name": "Test iPhone"}))
        (root / "Manifest.plist").write_bytes(plistlib.dumps({"IsEncrypted": True}))
        (root / "Manifest.db").write_bytes(b"fake manifest db")

    @patch("subprocess.run")
    def test_valid_encrypted_backup(self, run_mock):
        with tempfile.TemporaryDirectory() as td:
            folder = Path(td) / "device"
            self._make_backup(folder)
            run_mock.return_value = MagicMock(stdout="test-secret\n")
            fake_backup = MagicMock()
            fake_backup.iter_files.return_value = iter([1, 2, 3])
            with patch.dict("sys.modules", {"pyiosbackup": MagicMock(Backup=MagicMock(from_path=MagicMock(return_value=fake_backup)))}):
                self.assertEqual(app.verify_backup(folder), 3)

    def test_missing_manifest_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            folder = Path(td)
            (folder / "Status.plist").write_bytes(plistlib.dumps({"SnapshotState": "finished"}))
            with self.assertRaises(RuntimeError):
                app.verify_backup(folder)

    @patch("subprocess.run")
    def test_unencrypted_backup_rejected(self, run_mock):
        with tempfile.TemporaryDirectory() as td:
            folder = Path(td)
            self._make_backup(folder)
            (folder / "Manifest.plist").write_bytes(plistlib.dumps({"IsEncrypted": False}))
            with self.assertRaises(RuntimeError):
                app.verify_backup(folder)
            run_mock.assert_not_called()

    @patch("subprocess.run")
    def test_empty_manifest_file_list_rejected(self, run_mock):
        with tempfile.TemporaryDirectory() as td:
            folder = Path(td)
            self._make_backup(folder)
            run_mock.return_value = MagicMock(stdout="test-secret\n")
            fake_backup = MagicMock()
            fake_backup.iter_files.return_value = iter([])
            with patch.dict("sys.modules", {"pyiosbackup": MagicMock(Backup=MagicMock(from_path=MagicMock(return_value=fake_backup)))}):
                with self.assertRaises(RuntimeError):
                    app.verify_backup(folder)


class CommandTests(unittest.TestCase):
    def test_keyring_query_uses_current_configuration(self):
        with patch.object(app, "SECRET_TOOL", Path("/custom/secret-tool")), \
             patch.object(app, "KEYRING_SERVICE", "review-service"), \
             patch.object(app, "UDID", "test-device-id"):
            self.assertEqual(
                app.keyring_query(),
                ["/custom/secret-tool", "lookup", "service",
                 "review-service", "device", "test-device-id"],
            )

    @patch.object(app, "verify_backup", return_value=42)
    @patch.object(app, "run_command_with_monitoring")
    def test_incremental_command_has_no_full_or_password(self, run_mock, verify_mock):
        with tempfile.TemporaryDirectory() as td:
            app.BACKUP_ROOT = Path(td)
            untouched_a = Path(td) / "Backup-A"
            untouched_a.mkdir()
            (untouched_a / "fallback-marker").write_text("keep")
            (Path(td) / "Backup-B").mkdir()
            app.run_backup("B", False)
            command = run_mock.call_args.args[0]
            self.assertTrue((untouched_a / "fallback-marker").exists())
            self.assertIn("--mobdev2", command)
            self.assertIn("--udid", command)
            self.assertNotIn("--full", command)
            self.assertNotIn("--password", command)
            self.assertEqual(verify_mock.call_args.args[0], Path(td) / "Backup-B" / app.UDID)

    @patch.object(app, "verify_backup", return_value=42)
    @patch.object(app, "run_command_with_monitoring")
    def test_incremental_command_uses_configured_mobdev2_host(self, run_mock, verify_mock):
        with tempfile.TemporaryDirectory() as td:
            app.BACKUP_ROOT = Path(td)
            (Path(td) / "Backup-A").mkdir()
            (Path(td) / "Backup-B").mkdir()
            with patch.object(app, "MOBDEV2_HOST", "192.0.2.20"):
                app.run_backup("B", False)
            command = run_mock.call_args.args[0]
            self.assertIn("--mobdev2-host", command)
            self.assertIn("192.0.2.20", command)
            self.assertNotIn("--mobdev2", command)

    @patch.object(app, "verify_backup", return_value=42)
    @patch.object(app, "run_command_with_monitoring")
    def test_full_command_stages_and_replaces_old_generation(self, run_mock, verify_mock):
        with tempfile.TemporaryDirectory() as td, \
             patch.object(app, "STATE_DIR", Path(td) / "state"):
            app.BACKUP_ROOT = Path(td)
            target = Path(td) / "Backup-A"
            target.mkdir()
            (target / "old-usb-backup-marker").write_text("old")
            other = Path(td) / "Backup-B"
            other.mkdir()
            (other / "fallback-marker").write_text("preserve")

            def fake_backup(command):
                staged_device = Path(command[-1]) / app.UDID
                staged_device.mkdir(parents=True)
                (staged_device / "new-full-marker").write_text("new")

            run_mock.side_effect = fake_backup
            app.run_backup("A", True)
            command = run_mock.call_args.args[0]
            self.assertIn("--full", command)
            self.assertFalse((target / "old-usb-backup-marker").exists())
            self.assertFalse((Path(td) / ".Backup-A.full-staging").exists())
            self.assertFalse((Path(td) / ".Backup-A.previous").exists())
            self.assertTrue((other / "fallback-marker").exists())
            self.assertTrue((target / app.UDID / "new-full-marker").exists())
            self.assertEqual(verify_mock.call_args_list[0].args[0],
                             Path(td) / ".Backup-A.full-staging" / app.UDID)


class MainFlowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        base = Path(self.temp.name)
        app.STATE_DIR = base / "state"
        app.STATE_FILE = app.STATE_DIR / "state.json"
        app.LOG_FILE = app.STATE_DIR / "backup.log"
        app.LOCK_FILE = app.STATE_DIR / "backup.lock"
        app.configure_logging = lambda: None
        mount_patcher = patch.object(Path, "is_mount", return_value=True)
        mount_patcher.start()
        self.addCleanup(mount_patcher.stop)
        app.PMD = base / "fake-pmd"
        app.PMD.write_text("#!/bin/sh\nexit 0\n")
        app.PMD.chmod(0o755)
        self.state = app.initial_state()
        self.state["last_success"] = "2026-12-10T21:20:00+01:00"
        app.save_state(self.state)
        self.now = dt("2026-12-15T22:00:00+01:00")

    @patch.object(app, "now_local")
    @patch.object(app, "check_storage", return_value=200 * 1024**3)
    @patch.object(app, "run_backup", return_value=10)
    def test_success_advances_to_a_and_sets_full_date(self, backup_mock, storage_mock, now_mock):
        now_mock.side_effect = [self.now, dt("2026-12-15T22:05:00+01:00")]
        self.assertEqual(app.main([]), 0)
        state = json.loads(app.STATE_FILE.read_text())
        self.assertEqual(state["last_slot"], "A")
        self.assertEqual(state["last_full_A"], "2026-12-15T22:05:00+01:00")
        backup_mock.assert_called_once_with("A", True)

    @patch.object(app, "now_local", return_value=dt("2026-12-15T22:00:00+01:00"))
    @patch.object(app, "check_storage", return_value=200 * 1024**3)
    @patch.object(app, "run_backup", side_effect=subprocess.CalledProcessError(1, ["fake"]))
    def test_failure_does_not_advance_state(self, backup_mock, storage_mock, now_mock):
        with self.assertRaises(subprocess.CalledProcessError):
            app.main([])
        state = json.loads(app.STATE_FILE.read_text())
        self.assertEqual(state["last_slot"], "B")
        self.assertIsNone(state["last_full_A"])

    @patch.object(app, "now_local", return_value=dt("2026-12-14T21:20:00+01:00"))
    @patch.object(app, "check_storage")
    def test_not_due_does_not_check_disk_or_run_backup(self, storage_mock, now_mock):
        self.assertEqual(app.main([]), 0)
        storage_mock.assert_not_called()

    @patch.object(app, "now_local", return_value=dt("2026-12-15T22:00:00+01:00"))
    @patch.object(app, "check_storage", side_effect=RuntimeError("below 50 GiB"))
    @patch.object(app, "run_backup")
    def test_low_disk_postpones_without_state_change(self, backup_mock, storage_mock, now_mock):
        with self.assertRaises(RuntimeError):
            app.main([])
        state = json.loads(app.STATE_FILE.read_text())
        self.assertEqual(state["last_slot"], "B")
        backup_mock.assert_not_called()


    @patch.object(app, "now_local")
    @patch.object(app, "check_storage", return_value=200 * 1024**3)
    @patch.object(app, "run_backup", side_effect=[subprocess.CalledProcessError(1, ["fake"]), 20])
    def test_retry_after_failure_retries_same_slot(self, backup_mock, storage_mock, now_mock):
        now_mock.side_effect = [
            dt("2026-12-15T22:00:00+01:00"),
            dt("2026-12-15T22:10:00+01:00"),
            dt("2026-12-15T22:11:00+01:00"),
        ]
        with self.assertRaises(subprocess.CalledProcessError):
            app.main([])
        self.assertEqual(app.main([]), 0)
        self.assertEqual(backup_mock.call_args_list[0].args, ("A", True))
        self.assertEqual(backup_mock.call_args_list[1].args, ("A", True))

    @patch.object(app, "now_local", side_effect=[
        dt("2026-12-15T22:00:00+01:00"), dt("2026-12-15T22:05:00+01:00")
    ])
    @patch.object(app, "check_storage", return_value=80 * 1024**3)
    @patch.object(app, "run_backup", return_value=100)
    def test_warning_band_allows_real_backup(self, backup_mock, storage_mock, now_mock):
        self.assertEqual(app.main([]), 0)
        backup_mock.assert_called_once_with("A", True)

    @patch.object(app, "run_backup")
    def test_legacy_journal_on_either_slot_blocks_all_rc7_backup_activity(self, backup_mock):
        app.STATE_DIR.mkdir(parents=True, exist_ok=True)
        app.transaction_journal_path("B").write_text(json.dumps({
            "schema": 2, "slot": "B", "phase": "manual_recovery_required",
            "transaction_id": "11111111-2222-4333-8444-555555555555",
            "staged_identity": {"device": 1, "inode": 2},
            "previous_identity": {"device": 1, "inode": 3},
            "completed_at": None,
        }))
        with self.assertRaisesRegex(RuntimeError, "No backup has been started"):
            app.main([])
        with self.assertRaisesRegex(RuntimeError, "No backup has been started"):
            app.main(["--dry-run"])
        backup_mock.assert_not_called()

    @patch.object(app, "now_local", return_value=dt("2026-12-15T22:00:00+01:00"))
    @patch.object(app, "check_storage", return_value=200 * 1024**3)
    @patch.object(app, "run_backup")
    def test_dry_run_never_starts_backup(self, backup_mock, storage_mock, now_mock):
        self.assertEqual(app.main(["--dry-run"]), 0)
        backup_mock.assert_not_called()


    def test_dry_run_does_not_consume_journal_only_completion_marker(self):
        app.SSD_MOUNT = Path(self.temp.name)
        app.BACKUP_ROOT = app.SSD_MOUNT / "backup-root"
        app.BACKUP_ROOT.mkdir()
        (app.BACKUP_ROOT / "Backup-A").mkdir()
        (app.BACKUP_ROOT / "Backup-B").mkdir()
        journal = app.write_transaction_journal(
            "A", "installed_pending_state",
            staged_identity=app.generation_identity(app.BACKUP_ROOT / "Backup-A"),
            completed_at="2026-12-15T22:00:00+01:00",
        )
        before_state = app.STATE_FILE.read_text()
        with patch.object(app, "now_local", return_value=dt("2026-12-15T22:00:00+01:00")):
            self.assertEqual(app.main(["--dry-run"]), 0)
        self.assertEqual(app.read_transaction_journal("A"), journal)
        self.assertEqual(app.STATE_FILE.read_text(), before_state)



class FullRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        app.BACKUP_ROOT = Path(self.temp.name)
        app.STATE_DIR = Path(self.temp.name) / "state"
        app.STATE_FILE = app.STATE_DIR / "state.json"
        self.target, self.staging, self.previous = app.full_transaction_paths("A")

    def test_recovery_inspection_does_not_promise_missing_rollback(self):
        self.target.mkdir()
        (self.target / app.UDID).mkdir()
        app.write_transaction_journal(
            "A", "manual_recovery_required",
            staged_identity=app.generation_identity(self.target),
            previous_identity={"generation_id": "11111111-2222-4333-8444-555555555555"},
        )
        with patch("builtins.print") as print_mock:
            app.show_full_recovery("A")
        report = json.loads(print_mock.call_args.args[0])
        self.assertFalse(report["previous_exists"])
        self.assertFalse(report["rollback_available"])

    def test_inspection_survives_non_object_generation_marker(self):
        self.target.mkdir()
        (self.target / app.GENERATION_MARKER).write_text("null")
        app.write_transaction_journal(
            "A", "manual_recovery_required",
            previous_identity={"generation_id": "11111111-2222-4333-8444-555555555555"},
        )
        with patch("builtins.print") as print_mock:
            app.show_full_recovery("A")
        report = json.loads(print_mock.call_args.args[0])
        self.assertTrue(report["target_exists"])
        self.assertFalse(report["rollback_available"])

    def test_rollback_available_requires_identity_matched_previous_and_stage(self):
        self.target.mkdir()
        self.previous.mkdir()
        self.staging.mkdir()
        expected_previous = app.generation_identity(self.previous)
        expected_staged = app.generation_identity(self.staging)
        journal = app.write_transaction_journal(
            "A", "manual_recovery_required",
            previous_identity=expected_previous,
            staged_identity=expected_staged,
        )
        self.assertTrue(app.recovery_rollback_available(
            "A", journal, self.target, self.staging, self.previous
        ))
        (self.staging / app.GENERATION_MARKER).write_text(json.dumps({
            "schema": 1, "generation_id": "11111111-2222-4333-8444-555555555555"
        }))
        self.assertFalse(app.recovery_rollback_available(
            "A", journal, self.target, self.staging, self.previous
        ))

    def test_interrupted_before_stage_install_restores_old_generation(self):
        self.previous.mkdir()
        (self.previous / "old").write_text("old")
        self.staging.mkdir()
        (self.staging / "partial").write_text("partial")
        app.write_transaction_journal("A", "old_moved")
        result = app.recover_full_transaction("A")
        self.assertIsNone(result)
        self.assertTrue((self.target / "old").exists())
        self.assertFalse(self.staging.exists())
        self.assertFalse(self.previous.exists())

    @patch.object(app, "verify_backup", return_value=17)
    def test_interrupted_after_stage_install_finishes_commit(self, verify_mock):
        self.target.mkdir()
        (self.target / app.UDID).mkdir()
        self.previous.mkdir()
        (self.previous / "old").write_text("old")
        app.write_transaction_journal(
            "A", "installing", staged_identity=app.generation_identity(self.target)
        )
        result = app.recover_full_transaction("A")
        self.assertEqual(result, 17)
        self.assertFalse(self.previous.exists())
        self.assertEqual(app.read_transaction_journal("A")["phase"],
                         "installed_pending_state")
        verify_mock.assert_called_once()

    def test_recovery_inspection_does_not_create_missing_generation_markers(self):
        self.previous.mkdir()
        self.staging.mkdir()
        staged = app.generation_identity(self.staging)
        journal = app.write_transaction_journal(
            "A", "manual_recovery_required",
            previous_identity={"generation_id": "11111111-2222-4333-8444-555555555555"},
            staged_identity=staged,
        )
        marker = self.previous / app.GENERATION_MARKER
        self.assertFalse(marker.exists())
        self.assertFalse(app.recovery_rollback_available(
            "A", journal, self.target, self.staging, self.previous
        ))
        self.assertFalse(marker.exists())

    def test_recovery_inspection_preserves_id_when_target_marker_read_fails(self):
        self.previous.mkdir()
        previous_identity = app.ensure_generation_identity(self.previous)
        self.target.mkdir()
        journal = app.write_transaction_journal(
            "A", "manual_recovery_required",
            previous_identity=previous_identity,
        )
        original_read = app.read_generation_marker
        def fail_target_marker(path):
            if path == self.target:
                raise PermissionError("simulated target marker read failure")
            return original_read(path)
        output = io.StringIO()
        with patch.object(app, "read_generation_marker", side_effect=fail_target_marker):
            with redirect_stdout(output):
                app.show_full_recovery("A")
        inspection = json.loads(output.getvalue())
        self.assertEqual(inspection["recovery_id"], journal["transaction_id"])
        self.assertIsNone(inspection["previous_already_restored"])
        self.assertIn("PermissionError", inspection["previous_already_restored_check_error"])
        self.assertTrue(inspection["rollback_available"])

    def test_recovery_inspection_requires_manual_hold_and_absent_previous_for_restored_target(self):
        self.target.mkdir()
        self.previous.write_text("not a directory")
        identity = app.generation_identity(self.target)
        journal = app.write_transaction_journal("A", "prepared", previous_identity=identity)
        self.assertFalse(app.recovery_rollback_available(
            "A", journal, self.target, self.staging, self.previous
        ))
        self.previous.unlink()
        journal = app.write_transaction_journal(
            "A", "manual_recovery_required", previous_identity=identity
        )
        self.assertTrue(app.recovery_rollback_available(
            "A", journal, self.target, self.staging, self.previous
        ))

    @patch.object(app, "verify_backup", return_value=17)
    def test_accept_staging_rejects_invalid_timezone_before_rename(self, verify_mock):
        self.staging.mkdir()
        (self.staging / app.UDID).mkdir()
        staged_id = app.generation_identity(self.staging)
        journal = app.write_transaction_journal(
            "A", "manual_recovery_required", staged_identity=staged_id,
            completed_at=None,
        )
        with patch.dict(os.environ, {"IPHONE_BACKUP_TIMEZONE": "Not/A_Real_Zone"}):
            with self.assertRaises(ZoneInfoNotFoundError):
                app.resolve_full_recovery("A", "accept_staging", journal["transaction_id"])
        verify_mock.assert_not_called()
        self.assertFalse(self.target.exists())
        self.assertTrue(self.staging.exists())
        self.assertEqual(app.read_transaction_journal("A")["transaction_id"], journal["transaction_id"])

    @patch.object(app, "verify_backup", side_effect=RuntimeError("keyring unavailable"))
    def test_verification_error_preserves_both_generations_for_manual_recovery(self, verify_mock):
        self.target.mkdir()
        (self.target / "partial-new").write_text("new")
        self.previous.mkdir()
        (self.previous / "old").write_text("old")
        with self.assertRaisesRegex(RuntimeError, "candidates preserved"):
            app.recover_full_transaction("A")
        self.assertTrue((self.target / "partial-new").exists())
        self.assertTrue((self.previous / "old").exists())


    def test_double_failure_sets_manual_hold_and_retry_preserves_every_candidate(self):
        target, staging, previous = self.target, self.staging, self.previous
        target.mkdir()
        (target / "old").write_text("old")
        def create_stage(command):
            device = staging / app.UDID
            device.mkdir(parents=True)
            (device / "new").write_text("new")
        with patch.object(app, "run_command_with_monitoring", side_effect=create_stage), \
             patch.object(app, "verify_backup", return_value=3):
            real_replace = app.os.replace
            def fail_install_and_rollback(src, dst):
                if (Path(src), Path(dst)) in {
                    (staging, target), (previous, target)
                }:
                    raise OSError("simulated rename failure")
                return real_replace(src, dst)
            with patch.object(app.os, "replace", side_effect=fail_install_and_rollback):
                with self.assertRaisesRegex(RuntimeError, "manual recovery required"):
                    app.run_backup("A", True)
        self.assertEqual(app.read_transaction_journal("A")["phase"],
                         "manual_recovery_required")
        self.assertTrue((previous / "old").exists())
        self.assertTrue((staging / app.UDID / "new").exists())
        with self.assertRaisesRegex(RuntimeError, "manual_recovery_required"):
            app.recover_full_transaction("A")
        self.assertTrue((previous / "old").exists())
        self.assertTrue((staging / app.UDID / "new").exists())
        self.assertFalse(target.exists())

    def test_failed_manual_journal_update_leaves_installing_marker_for_safe_retry(self):
        target, staging, previous = self.target, self.staging, self.previous
        target.mkdir()
        (target / "old").write_text("old")
        def create_stage(command):
            device = staging / app.UDID
            device.mkdir(parents=True)
            (device / "new").write_text("new")
        original_writer = app.write_transaction_journal
        def fail_manual_write(slot, phase, **kwargs):
            if phase == "manual_recovery_required":
                raise OSError("simulated journal update interruption")
            return original_writer(slot, phase, **kwargs)
        with patch.object(app, "run_command_with_monitoring", side_effect=create_stage), \
             patch.object(app, "verify_backup", return_value=3), \
             patch.object(app, "write_transaction_journal", side_effect=fail_manual_write):
            real_replace = app.os.replace
            def fail_install_and_rollback(src, dst):
                if (Path(src), Path(dst)) in {
                    (staging, target), (previous, target)
                }:
                    raise OSError("simulated rename failure")
                return real_replace(src, dst)
            with patch.object(app.os, "replace", side_effect=fail_install_and_rollback):
                with self.assertRaisesRegex(RuntimeError, "manual recovery required"):
                    app.run_backup("A", True)
        self.assertEqual(app.read_transaction_journal("A")["phase"], "installing")
        with self.assertRaisesRegex(RuntimeError, "candidates preserved"):
            app.recover_full_transaction("A")
        self.assertEqual(app.read_transaction_journal("A")["phase"],
                         "manual_recovery_required")
        self.assertTrue((previous / "old").exists())
        self.assertTrue((staging / app.UDID / "new").exists())
        self.assertFalse(target.exists())

    def test_installing_journal_with_absent_target_becomes_manual_hold(self):
        self.previous.mkdir()
        (self.previous / "old").write_text("old")
        self.staging.mkdir()
        (self.staging / "new").write_text("new")
        app.write_transaction_journal("A", "installing")
        with self.assertRaisesRegex(RuntimeError, "candidates preserved"):
            app.recover_full_transaction("A")
        self.assertEqual(app.read_transaction_journal("A")["phase"],
                         "manual_recovery_required")
        self.assertTrue((self.previous / "old").exists())
        self.assertTrue((self.staging / "new").exists())

    def test_interrupted_journal_replace_preserves_previous_valid_record(self):
        app.write_transaction_journal("A", "prepared")
        real_replace = app.os.replace
        def fail_journal_replace(src, dst):
            if Path(dst) == app.transaction_journal_path("A"):
                raise OSError("simulated journal replace interruption")
            return real_replace(src, dst)
        with patch.object(app.os, "replace", side_effect=fail_journal_replace):
            with self.assertRaisesRegex(OSError, "journal replace interruption"):
                app.write_transaction_journal("A", "installing")
        self.assertEqual(app.read_transaction_journal("A")["phase"], "prepared")

    def test_explicit_restore_previous_resolution_clears_hold(self):
        self.previous.mkdir()
        (self.previous / "old").write_text("old")
        self.staging.mkdir()
        (self.staging / "new").write_text("new")
        app.write_transaction_journal("A", "manual_recovery_required")
        journal = app.read_transaction_journal("A")
        app.resolve_full_recovery("A", "restore_previous", journal["transaction_id"])
        self.assertTrue((self.target / "old").exists())
        self.assertFalse(self.staging.exists())
        self.assertIsNone(app.read_transaction_journal("A"))

    @patch.object(app, "verify_backup", return_value=4)
    def test_explicit_accept_staging_resolution_verifies_and_installs(self, verify_mock):
        self.previous.mkdir()
        (self.previous / "old").write_text("old")
        self.staging.mkdir()
        (self.staging / app.UDID).mkdir()
        app.write_transaction_journal("A", "manual_recovery_required")
        app.save_state(app.initial_state())
        journal = app.read_transaction_journal("A")
        app.resolve_full_recovery("A", "accept_staging", journal["transaction_id"])
        self.assertTrue((self.target / app.UDID).is_dir())
        self.assertFalse(self.previous.exists())
        self.assertIsNone(app.read_transaction_journal("A"))
        self.assertEqual(verify_mock.call_count, 2)

    @patch.object(app, "verify_backup", return_value=7)
    def test_accept_staging_rejects_replaced_staging_generation(self, verify_mock):
        self.previous.mkdir()
        (self.previous / "old").write_text("old")
        self.staging.mkdir()
        (self.staging / app.UDID).mkdir()
        journal = app.write_transaction_journal("A", "manual_recovery_required")
        (self.staging / app.GENERATION_MARKER).write_text(json.dumps({
            "schema": 1, "generation_id": "11111111-2222-4333-8444-555555555555"
        }))
        with self.assertRaisesRegex(RuntimeError, "identity does not match"):
            app.resolve_full_recovery("A", "accept_staging", journal["transaction_id"])
        self.assertTrue(self.staging.exists())
        self.assertTrue(self.previous.exists())
        self.assertFalse(self.target.exists())
        verify_mock.assert_not_called()

    @patch.object(app, "verify_backup", return_value=7)
    @patch.object(app, "run_command_with_monitoring")
    def test_swap_failure_restores_previous_generation(self, run_mock, verify_mock):
        with tempfile.TemporaryDirectory() as td:
            app.BACKUP_ROOT = Path(td)
            target = Path(td) / "Backup-A"
            target.mkdir()
            (target / "old").write_text("old")
            staging = Path(td) / ".Backup-A.full-staging"
            previous = Path(td) / ".Backup-A.previous"

            def create_stage(command):
                device = staging / app.UDID
                device.mkdir(parents=True)
                (device / "new").write_text("new")
            run_mock.side_effect = create_stage
            real_replace = app.os.replace

            def fail_stage_install(src, dst):
                if Path(src) == staging and Path(dst) == target:
                    raise OSError("simulated stage install failure")
                return real_replace(src, dst)

            with patch.object(app.os, "replace", side_effect=fail_stage_install):
                with self.assertRaisesRegex(OSError, "simulated stage install failure"):
                    app.run_backup("A", True)
            self.assertTrue((target / "old").exists())
            self.assertTrue(staging.exists())
            self.assertFalse(previous.exists())
            self.assertEqual(app.read_transaction_journal("A")["phase"], "installing")
            self.assertIsNone(app.recover_full_transaction("A"))
            self.assertTrue((target / "old").exists())
            self.assertFalse(staging.exists())
            self.assertIsNone(app.read_transaction_journal("A"))

    @patch.object(app, "verify_backup", return_value=7)
    @patch.object(app, "run_command_with_monitoring")
    def test_failed_swap_and_failed_rollback_preserve_previous_directory(self, run_mock, verify_mock):
        with tempfile.TemporaryDirectory() as td:
            app.BACKUP_ROOT = Path(td)
            target = Path(td) / "Backup-A"
            target.mkdir()
            (target / "old").write_text("old")
            staging = Path(td) / ".Backup-A.full-staging"
            previous = Path(td) / ".Backup-A.previous"

            def create_stage(command):
                device = staging / app.UDID
                device.mkdir(parents=True)
                (device / "new").write_text("new")
            run_mock.side_effect = create_stage
            real_replace = app.os.replace

            def fail_install_and_rollback(src, dst):
                if Path(src) == staging and Path(dst) == target:
                    raise OSError("simulated stage install failure")
                if Path(src) == previous and Path(dst) == target:
                    raise OSError("simulated rollback failure")
                return real_replace(src, dst)

            with patch.object(app.os, "replace", side_effect=fail_install_and_rollback):
                with self.assertRaisesRegex(RuntimeError, "manual recovery required"):
                    app.run_backup("A", True)
            self.assertFalse(target.exists())
            self.assertTrue((previous / "old").exists())
            self.assertTrue(staging.exists())

    @patch.object(app, "verify_backup", side_effect=RuntimeError("bad staged manifest"))
    @patch.object(app, "run_command_with_monitoring")
    def test_failed_staged_full_preserves_old_generation(self, run_mock, verify_mock):
        with tempfile.TemporaryDirectory() as td:
            app.BACKUP_ROOT = Path(td)
            target = Path(td) / "Backup-A"
            target.mkdir()
            marker = target / "old-usb-generation"
            marker.write_text("old remains safe")

            def create_incomplete_stage(command):
                staged = Path(command[-1]) / app.UDID
                staged.mkdir(parents=True)
                (staged / "partial").write_text("partial")

            run_mock.side_effect = create_incomplete_stage
            with self.assertRaisesRegex(RuntimeError, "bad staged manifest"):
                app.run_backup("A", True)
            self.assertTrue(marker.exists())
            self.assertTrue((Path(td) / ".Backup-A.full-staging").exists())
            self.assertFalse((Path(td) / ".Backup-A.previous").exists())
            # Next retry discards only the failed stage and keeps the old generation.
            self.assertIsNone(app.recover_full_transaction("A"))
            self.assertTrue(marker.exists())
            self.assertFalse((Path(td) / ".Backup-A.full-staging").exists())


    def test_rollback_identity_is_not_credited_as_full_completion(self):
        target, staging, previous = self.target, self.staging, self.previous
        target.mkdir()
        (target / "old").write_text("old")
        def create_stage(command):
            device = staging / app.UDID
            device.mkdir(parents=True)
            (device / "new").write_text("new")
        with patch.object(app, "run_command_with_monitoring", side_effect=create_stage), \
             patch.object(app, "verify_backup", return_value=3):
            real_replace = app.os.replace
            def fail_install_then_allow_rollback(src, dst):
                if Path(src) == staging and Path(dst) == target:
                    raise OSError("simulated stage installation failure")
                return real_replace(src, dst)
            with patch.object(app.os, "replace", side_effect=fail_install_then_allow_rollback):
                with self.assertRaisesRegex(OSError, "stage installation failure"):
                    app.run_backup("A", True)
        journal = app.read_transaction_journal("A")
        self.assertEqual(journal["phase"], "installing")
        self.assertTrue((target / "old").exists())
        self.assertTrue(staging.exists())
        self.assertFalse(previous.exists())
        self.assertIsNone(app.recover_full_transaction("A"))
        self.assertTrue((target / "old").exists())
        self.assertFalse(staging.exists())
        self.assertIsNone(app.read_transaction_journal("A"))


    def test_restore_previous_accepts_proven_rollback_and_preserves_stage(self):
        self.target.mkdir()
        (self.target / "old").write_text("old")
        self.staging.mkdir()
        (self.staging / "candidate").write_text("candidate")
        journal = app.write_transaction_journal("A", "manual_recovery_required")
        # Simulate rollback already restoring target before the hold was recorded.
        journal = app.write_transaction_journal(
            "A", "manual_recovery_required",
            transaction_id=journal["transaction_id"],
            staged_identity=app.generation_identity(self.staging),
        )
        app.resolve_full_recovery("A", "restore_previous", journal["transaction_id"])
        rejected = app.rejected_generation_path("A", journal["transaction_id"])
        self.assertTrue((self.target / "old").exists())
        self.assertTrue((rejected / "candidate").exists())
        self.assertFalse(self.staging.exists())
        self.assertIsNone(app.read_transaction_journal("A"))

    def test_recorded_completion_reconciles_journal_without_rewinding_state(self):
        state = app.initial_state()
        state["last_success"] = "2026-12-20T22:00:00+01:00"
        state["last_slot"] = "B"
        state["last_full_A"] = "2026-12-15T22:00:00+01:00"
        app.save_state(state)
        journal = app.write_transaction_journal(
            "A", "installed_pending_state",
            staged_identity={"generation_id": "11111111-2222-4333-8444-555555555555"},
            completed_at="2026-12-15T22:00:00+01:00",
        )
        with patch.object(app, "ensure_recovery_store"):
            app.reconcile_recorded_transactions(state)
        self.assertIsNone(app.read_transaction_journal("A"))
        self.assertEqual(app.load_state()["last_success"], "2026-12-20T22:00:00+01:00")


    def test_stale_recovery_id_cannot_resolve_replacement_hold(self):
        self.previous.mkdir()
        (self.previous / "old").write_text("old")
        self.staging.mkdir()
        (self.staging / "candidate").write_text("candidate")
        first = app.write_transaction_journal("A", "manual_recovery_required")
        old_id = first["transaction_id"]
        app.write_transaction_journal(
            "A", "manual_recovery_required", transaction_id="11111111-2222-4333-8444-555555555555"
        )
        with self.assertRaisesRegex(RuntimeError, "stale"):
            app.resolve_full_recovery("A", "restore_previous", old_id)
        self.assertTrue((self.previous / "old").exists())
        self.assertFalse(self.target.exists())

    @patch.object(app, "verify_backup", side_effect=[4, RuntimeError("invalid after rename")])
    def test_failed_accept_staging_can_restore_previous_and_preserve_invalid_target(self, verify_mock):
        self.previous.mkdir()
        (self.previous / "known-good").write_text("good")
        self.staging.mkdir()
        (self.staging / app.UDID).mkdir()
        journal = app.write_transaction_journal("A", "manual_recovery_required")
        with self.assertRaisesRegex(RuntimeError, "invalid after rename"):
            app.resolve_full_recovery("A", "accept_staging", journal["transaction_id"])
        self.assertTrue(self.target.exists())
        self.assertTrue(self.previous.exists())
        app.resolve_full_recovery("A", "restore_previous", journal["transaction_id"])
        rejected = app.rejected_generation_path("A", journal["transaction_id"])
        self.assertTrue((self.target / "known-good").exists())
        self.assertTrue((rejected / app.UDID).exists())
        self.assertFalse(self.previous.exists())
        self.assertIsNone(app.read_transaction_journal("A"))

    @patch.object(app, "verify_backup", return_value=8)
    def test_accept_installed_records_full_completion_in_scheduler(self, verify_mock):
        self.target.mkdir()
        (self.target / app.UDID).mkdir()
        self.previous.mkdir()
        (self.previous / "fallback").write_text("old")
        app.save_state(app.initial_state())
        completed_at = "2026-12-15T22:00:00+01:00"
        journal = app.write_transaction_journal(
            "A", "manual_recovery_required",
            staged_identity=app.generation_identity(self.target),
            previous_identity=app.generation_identity(self.previous),
            completed_at=completed_at,
        )
        with patch.object(app, "now_local", return_value=dt("2026-12-18T09:00:00+01:00")):
            app.resolve_full_recovery("A", "accept_installed", journal["transaction_id"])
        state = app.load_state()
        self.assertEqual(state["last_slot"], "A")
        self.assertEqual(state["last_full_A"], completed_at)
        self.assertEqual(state["last_success"], completed_at)
        self.assertFalse(self.previous.exists())
        self.assertIsNone(app.read_transaction_journal("A"))

    @patch.object(app, "verify_backup", return_value=5)
    @patch.object(app, "run_command_with_monitoring")
    def test_generation_directory_is_synced_after_swap_renames(self, run_mock, verify_mock):
        self.target.mkdir()
        (self.target / "old").write_text("old")
        def create_stage(command):
            device = self.staging / app.UDID
            device.mkdir(parents=True)
            (device / "new").write_text("new")
        run_mock.side_effect = create_stage
        with patch.object(app, "sync_backup_root", wraps=app.sync_backup_root) as sync_mock:
            app.run_backup("A", True)
        self.assertGreaterEqual(sync_mock.call_count, 3)
        self.assertTrue((self.target / app.UDID / "new").exists())




    def test_existing_generation_marker_retries_directory_sync(self):
        with tempfile.TemporaryDirectory() as td:
            generation = Path(td) / "Backup-A"
            generation.mkdir()
            marker = generation / app.GENERATION_MARKER
            # Fail the directory sync after the marker has been atomically
            # published. The marker must survive and the next read must retry
            # the durability barrier using the same UUID.
            with patch.object(
                app, "fsync_directory",
                side_effect=[OSError("initial sync failed"), None],
            ) as sync_mock:
                with self.assertRaisesRegex(OSError, "initial sync failed"):
                    app.ensure_generation_identity(generation)
                self.assertTrue(marker.is_file())
                published = json.loads(marker.read_text(encoding="utf-8"))
                published_id = published["generation_id"]
                recovered = app.ensure_generation_identity(generation)
                self.assertEqual(sync_mock.call_count, 2)
                self.assertEqual(
                    sync_mock.call_args_list,
                    [call(generation), call(generation)],
                )
            self.assertEqual(recovered, {"generation_id": published_id})
            self.assertEqual(
                json.loads(marker.read_text(encoding="utf-8"))["generation_id"],
                published_id,
            )

    def test_malformed_generation_marker_is_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            generation = Path(td) / "Backup-A"
            generation.mkdir()
            (generation / app.GENERATION_MARKER).write_text("[]")
            with self.assertRaisesRegex(RuntimeError, "marker is invalid"):
                app.ensure_generation_identity(generation)

    def test_generation_marker_sync_error_is_not_misreported_as_corruption(self):
        with tempfile.TemporaryDirectory() as td:
            generation = Path(td) / "Backup-A"
            generation.mkdir()
            app.ensure_generation_identity(generation)
            with patch.object(app, "fsync_directory", side_effect=OSError("sync failed")):
                with self.assertRaisesRegex(OSError, "sync failed"):
                    app.ensure_generation_identity(generation)

    def test_generation_identity_survives_device_number_change(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as td:
            generation = Path(td) / "Backup-A"
            generation.mkdir()
            first = app.ensure_generation_identity(generation)
            original_stat = Path.stat

            def renumbered_stat(path, *args, **kwargs):
                info = original_stat(path, *args, **kwargs)
                if path == generation:
                    return SimpleNamespace(
                        st_mode=info.st_mode,
                        st_dev=info.st_dev + 100,
                        st_ino=info.st_ino + 200,
                    )
                return info

            with patch.object(Path, "stat", new=renumbered_stat):
                self.assertEqual(app.generation_identity(generation), first)

    @patch.object(app, "verify_backup", side_effect=RuntimeError("manifest unreadable"))
    def test_installed_pending_verification_failure_creates_manual_hold(self, verify_mock):
        self.target.mkdir()
        (self.target / app.UDID).mkdir()
        self.previous.mkdir()
        (self.previous / "old").write_text("old")
        staged_id = app.generation_identity(self.target)
        previous_id = app.generation_identity(self.previous)
        journal = app.write_transaction_journal(
            "A", "installed_pending_state",
            staged_identity=staged_id,
            previous_identity=previous_id,
            completed_at="2026-12-15T22:00:00+01:00",
        )
        with self.assertRaisesRegex(RuntimeError, "failed verification"):
            app.recover_full_transaction("A")
        held = app.read_transaction_journal("A")
        self.assertEqual(held["phase"], "manual_recovery_required")
        self.assertEqual(held["staged_identity"], staged_id)
        self.assertEqual(held["previous_identity"], previous_id)
        self.assertTrue(self.target.exists())
        self.assertTrue(self.previous.exists())

    def test_recovered_install_sync_precedes_installed_pending_journal(self):
        self.target.mkdir()
        (self.target / app.UDID).mkdir()
        self.previous.mkdir()
        staged_id = app.generation_identity(self.target)
        previous_id = app.generation_identity(self.previous)
        app.write_transaction_journal(
            "A", "installing",
            staged_identity=staged_id,
            previous_identity=previous_id,
        )
        events = []
        original_writer = app.write_transaction_journal

        def record_writer(slot, phase, **kwargs):
            if phase == "installed_pending_state":
                events.append("journal")
            return original_writer(slot, phase, **kwargs)

        with patch.object(app, "verify_backup", return_value=7), \
             patch.object(app, "sync_backup_root", side_effect=lambda: events.append("sync")), \
             patch.object(app, "write_transaction_journal", side_effect=record_writer):
            self.assertEqual(app.recover_full_transaction("A"), 7)
        self.assertLess(events.index("sync"), events.index("journal"))

    def test_recovered_install_sync_failure_does_not_advance_journal(self):
        self.target.mkdir()
        (self.target / app.UDID).mkdir()
        self.previous.mkdir()
        app.write_transaction_journal(
            "A", "installing",
            staged_identity=app.generation_identity(self.target),
            previous_identity=app.generation_identity(self.previous),
        )
        with patch.object(app, "verify_backup", return_value=7), \
             patch.object(app, "sync_backup_root", side_effect=OSError("fsync failed")):
            with self.assertRaisesRegex(OSError, "fsync failed"):
                app.recover_full_transaction("A")
        self.assertEqual(app.read_transaction_journal("A")["phase"], "installing")
        self.assertTrue(self.target.exists())
        self.assertTrue(self.previous.exists())

    def test_installed_pending_retries_backup_root_sync_when_cleanup_paths_absent(self):
        self.target.mkdir()
        (self.target / app.UDID).mkdir()
        staged_id = app.generation_identity(self.target)
        journal = app.write_transaction_journal(
            "A", "installed_pending_state",
            staged_identity=staged_id,
            completed_at="2026-12-15T22:00:00+01:00",
        )
        with patch.object(app, "verify_backup", return_value=7), \
             patch.object(app, "sync_backup_root") as sync_mock:
            self.assertEqual(app.recover_full_transaction("A"), 7)
        sync_mock.assert_called_once_with()

    def test_legacy_rc5_journal_is_inspectable_but_not_automatically_reinterpreted(self):
        app.STATE_DIR.mkdir(parents=True, exist_ok=True)
        path = app.transaction_journal_path("A")
        path.write_text(json.dumps({
            "schema": 1, "slot": "A", "phase": "manual_recovery_required"
        }))
        self.assertEqual(app.read_transaction_journal("A")["schema"], 1)
        with self.assertRaisesRegex(RuntimeError, "legacy recovery journal"):
            app.recover_full_transaction("A")

    def test_legacy_rc6_journal_is_inspectable_but_not_automatically_reinterpreted(self):
        app.STATE_DIR.mkdir(parents=True, exist_ok=True)
        path = app.transaction_journal_path("A")
        path.write_text(json.dumps({
            "schema": 2, "slot": "A", "phase": "manual_recovery_required",
            "transaction_id": "11111111-2222-4333-8444-555555555555",
            "staged_identity": {"device": 1, "inode": 2},
            "previous_identity": {"device": 1, "inode": 3},
            "completed_at": None,
        }))
        self.assertEqual(app.read_transaction_journal("A")["schema"], 2)
        with self.assertRaisesRegex(RuntimeError, "legacy recovery journal"):
            app.resolve_full_recovery(
                "A", "restore_previous", "11111111-2222-4333-8444-555555555555"
            )


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        app.SSD_MOUNT = Path(self.temp.name)
        app.BACKUP_ROOT = app.SSD_MOUNT / "iPhone-Backups"
        app.BACKUP_ROOT.mkdir()
        for slot in ("A", "B"):
            (app.BACKUP_ROOT / f"Backup-{slot}").mkdir()
        self.mount_patcher = patch.object(Path, "is_mount", return_value=True)
        self.mount_patcher.start()
        self.addCleanup(self.mount_patcher.stop)

    @patch.object(app.shutil, "disk_usage")
    def test_below_50_gib_postpones(self, disk_mock):
        disk_mock.return_value = type("Usage", (), {"free": 49 * 1024**3})()
        with self.assertRaisesRegex(RuntimeError, "below 50 GiB"):
            app.check_storage()

    @patch.object(app.shutil, "disk_usage")
    def test_50_to_100_gib_is_warning_band_not_postponed(self, disk_mock):
        disk_mock.return_value = type("Usage", (), {"free": 75 * 1024**3})()
        self.assertEqual(app.check_storage(), 75 * 1024**3)

    @patch.object(app.shutil, "disk_usage")
    def test_full_backup_requires_existing_generation_size_plus_reserve(self, disk_mock):
        target = app.BACKUP_ROOT / "Backup-A"
        (target / "old.data").write_bytes(b"x" * (2 * 1024**2))
        disk_mock.return_value = type("Usage", (), {"free": 50 * 1024**3 + 1024})()
        with self.assertRaisesRegex(RuntimeError, "staging space"):
            app.check_storage(slot="A", full=True)

    @patch.object(app.shutil, "disk_usage")
    def test_full_backup_passes_when_staging_reserve_is_available(self, disk_mock):
        target = app.BACKUP_ROOT / "Backup-A"
        (target / "old.data").write_bytes(b"x" * (2 * 1024**2))
        disk_mock.return_value = type("Usage", (), {"free": 60 * 1024**3})()
        self.assertEqual(app.check_storage(slot="A", full=True), 60 * 1024**3)


class ProcessSimulationTests(unittest.TestCase):
    def _executable(self, directory, body):
        path = Path(directory) / "fake-device-command"
        path.write_text("#!/usr/bin/python3 -S\n" + body)
        path.chmod(0o755)
        return path

    def test_device_unavailable_or_transfer_interrupted_returns_failure(self):
        with tempfile.TemporaryDirectory() as td:
            fake = self._executable(td, "import sys; sys.exit(7)\n")
            with self.assertRaises(subprocess.CalledProcessError) as caught:
                app.run_command_with_monitoring([str(fake)])
            self.assertEqual(caught.exception.returncode, 7)

    def test_backup_timeout_terminates_process(self):
        with tempfile.TemporaryDirectory() as td:
            fake = self._executable(td, "import time; time.sleep(5)\n")
            old_timeout = app.BACKUP_TIMEOUT_SECONDS
            app.BACKUP_TIMEOUT_SECONDS = 0.05
            try:
                with self.assertRaises(subprocess.TimeoutExpired):
                    app.run_command_with_monitoring([str(fake)])
            finally:
                app.BACKUP_TIMEOUT_SECONDS = old_timeout

    def test_full_staging_stops_if_free_space_falls_below_50_gib(self):
        with tempfile.TemporaryDirectory() as td:
            fake = self._executable(td, "import time; time.sleep(2)\n")
            old_mount = app.SSD_MOUNT
            old_poll = app.PROCESS_POLL_SECONDS
            app.SSD_MOUNT = Path(td)
            app.PROCESS_POLL_SECONDS = 0.01
            mount_patcher = patch.object(Path, "is_mount", return_value=True)
            usage_patcher = patch.object(
                app.shutil, "disk_usage",
                return_value=type("Usage", (), {"free": 49 * 1024**3})()
            )
            mount_patcher.start()
            usage_patcher.start()
            try:
                with self.assertRaisesRegex(RuntimeError, "stopped below"):
                    app.run_command_with_monitoring([str(fake)])
            finally:
                usage_patcher.stop()
                mount_patcher.stop()
                app.SSD_MOUNT = old_mount
                app.PROCESS_POLL_SECONDS = old_poll

    def test_incremental_process_failure_is_reported(self):
        with tempfile.TemporaryDirectory() as td:
            fake = self._executable(td, "import sys; sys.exit(3)\n")
            with self.assertRaises(subprocess.CalledProcessError):
                app.run_command_with_monitoring([str(fake)])

    def test_incremental_backup_also_stops_below_50_gib(self):
        with tempfile.TemporaryDirectory() as td:
            fake = self._executable(td, "import time; time.sleep(2)\n")
            old_mount = app.SSD_MOUNT
            old_poll = app.PROCESS_POLL_SECONDS
            app.SSD_MOUNT = Path(td)
            app.PROCESS_POLL_SECONDS = 0.01
            mount_patcher = patch.object(Path, "is_mount", return_value=True)
            usage_patcher = patch.object(
                app.shutil, "disk_usage",
                return_value=type("Usage", (), {"free": 49 * 1024**3})()
            )
            mount_patcher.start()
            usage_patcher.start()
            try:
                with self.assertRaisesRegex(RuntimeError, "stopped below"):
                    app.run_command_with_monitoring([str(fake)])
            finally:
                usage_patcher.stop()
                mount_patcher.stop()
                app.SSD_MOUNT = old_mount
                app.PROCESS_POLL_SECONDS = old_poll


class RecoveryCliTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        base = Path(self.temp.name)
        app.STATE_DIR = base / "state"
        app.STATE_FILE = app.STATE_DIR / "state.json"
        app.LOCK_FILE = app.STATE_DIR / "backup.lock"
        app.SSD_MOUNT = base / "ssd"
        app.SSD_MOUNT.mkdir()
        app.BACKUP_ROOT = app.SSD_MOUNT / "iPhone-Backups"
        app.BACKUP_ROOT.mkdir()
        app.configure_logging = lambda: None

    def test_cli_requires_recovery_id_for_resolution(self):
        with self.assertRaises(SystemExit) as caught:
            app.main(["--resolve-full-recovery", "A", "--resolution", "restore_previous"])
        self.assertEqual(caught.exception.code, 2)

    def test_recovery_commands_return_nonzero_when_lock_is_held(self):
        import fcntl
        app.save_state(app.initial_state())
        with app.LOCK_FILE.open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(app.main(["--show-full-recovery", "A"]), 75)

    def test_recovery_store_rejects_unmounted_ssd(self):
        with patch.object(Path, "is_mount", return_value=False):
            with self.assertRaisesRegex(RuntimeError, "not mounted"):
                app.ensure_recovery_store()

    def test_show_recovery_displays_transaction_id(self):
        (app.BACKUP_ROOT / "Backup-A").mkdir()
        journal = app.write_transaction_journal("A", "manual_recovery_required")
        with patch.object(app, "ensure_recovery_store"):
            self.assertEqual(app.main(["--show-full-recovery", "A"]), 0)
        self.assertEqual(journal["transaction_id"], app.read_transaction_journal("A")["transaction_id"])



class LockTests(unittest.TestCase):
    def test_second_invocation_skips_when_lock_is_held(self):
        import fcntl
        with tempfile.TemporaryDirectory() as td:
            app.STATE_DIR = Path(td)
            app.STATE_FILE = Path(td) / "state.json"
            app.LOCK_FILE = Path(td) / "backup.lock"
            app.configure_logging = lambda: None
            app.save_state(app.initial_state())
            with app.LOCK_FILE.open("a") as handle:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.assertEqual(app.main([]), 0)

class EndToEndSimulationTests(unittest.TestCase):
    def test_three_run_ab_cycle_with_fake_device_cli(self):
        import os
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            app.STATE_DIR = base / "state"
            app.STATE_FILE = app.STATE_DIR / "state.json"
            app.LOG_FILE = app.STATE_DIR / "backup.log"
            app.LOCK_FILE = app.STATE_DIR / "backup.lock"
            app.SSD_MOUNT = base / "ssd"
            app.SSD_MOUNT.mkdir()
            app.BACKUP_ROOT = app.SSD_MOUNT / "iPhone-Backups"
            app.BACKUP_ROOT.mkdir()
            a = app.BACKUP_ROOT / "Backup-A"
            b = app.BACKUP_ROOT / "Backup-B"
            a.mkdir()
            b.mkdir()
            (a / "old-usb-generation").write_text("old A")
            (b / "existing-b-generation").write_text("old B")
            app.configure_logging = lambda: None

            call_log = base / "fake-device-calls.jsonl"
            fake_pmd = base / "pymobiledevice3"
            fake_pmd.write_text(
                "#!/usr/bin/python3 -S\n"
                "import json, os, pathlib, plistlib, sys\n"
                f"udid = {app.UDID!r}\n"
                "args = sys.argv[1:]\n"
                "destination = pathlib.Path(args[-1])\n"
                "device = destination / udid\n"
                "device.mkdir(parents=True, exist_ok=True)\n"
                "for name, data in {\n"
                " 'Status.plist': {'SnapshotState': 'finished'},\n"
                " 'Info.plist': {'Device Name': 'SIMULATED iPhone'},\n"
                " 'Manifest.plist': {'IsEncrypted': True},\n"
                "}.items():\n"
                " (device / name).write_bytes(plistlib.dumps(data))\n"
                " (device / 'Manifest.db').write_bytes(b'simulated')\n"
                " (device / 'fake-payload').write_text('simulated payload')\n"
                "with open(os.environ['FAKE_CALL_LOG'], 'a') as f:\n"
                " f.write(json.dumps(args) + '\\n')\n"
            )
            fake_pmd.chmod(0o755)
            app.PMD = fake_pmd

            mount_patcher = patch.object(Path, "is_mount", return_value=True)
            usage_patcher = patch.object(
                app.shutil, "disk_usage",
                return_value=type("Usage", (), {"free": 500 * 1024**3})()
            )
            verify_patcher = patch.object(app, "verify_backup", return_value=123)
            mount_patcher.start()
            usage_patcher.start()
            verify_patcher.start()
            self.addCleanup(mount_patcher.stop)
            self.addCleanup(usage_patcher.stop)
            self.addCleanup(verify_patcher.stop)

            with patch.dict(os.environ, {"FAKE_CALL_LOG": str(call_log)}):
                # Dec 15: first Wi-Fi replacement of A must be full.
                app.save_state(app.initial_state())
                with patch.object(app, "now_local", side_effect=[
                    dt("2026-12-15T22:00:00+01:00"),
                    dt("2026-12-15T22:04:00+01:00"),
                ]):
                    self.assertEqual(app.main([]), 0)
                self.assertFalse((a / "old-usb-generation").exists())
                self.assertTrue((b / "existing-b-generation").exists())

                # Dec 20: B gets its staggered quarterly full refresh.
                with patch.object(app, "now_local", side_effect=[
                    dt("2026-12-20T22:05:00+01:00"),
                    dt("2026-12-20T22:09:00+01:00"),
                ]):
                    self.assertEqual(app.main([]), 0)
                self.assertFalse((b / "existing-b-generation").exists())

                # Dec 25: A is incremental; the full flag must be absent.
                with patch.object(app, "now_local", side_effect=[
                    dt("2026-12-25T22:10:00+01:00"),
                    dt("2026-12-25T22:13:00+01:00"),
                ]):
                    self.assertEqual(app.main([]), 0)

            calls = [json.loads(line) for line in call_log.read_text().splitlines()]
            self.assertEqual(len(calls), 3)
            self.assertIn("--full", calls[0])
            self.assertIn("--full", calls[1])
            self.assertNotIn("--full", calls[2])
            self.assertIn(".Backup-A.full-staging", calls[0][-1])
            self.assertIn(".Backup-B.full-staging", calls[1][-1])
            self.assertTrue((a / app.UDID / "fake-payload").exists())
            self.assertTrue((b / app.UDID / "fake-payload").exists())
            state = json.loads(app.STATE_FILE.read_text())
            self.assertEqual(state["last_slot"], "A")
            self.assertEqual(state["last_full_A"], "2026-12-15T22:04:00+01:00")
            self.assertEqual(state["last_full_B"], "2026-12-20T22:09:00+01:00")


if __name__ == "__main__":
    unittest.main(verbosity=2)
