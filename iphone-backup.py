#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""A/B encrypted iPhone Wi-Fi backup runner.

A single invocation runs at most one due backup. Failed runs do not advance
state; a systemd timer retries the same pending slot later.
"""
from __future__ import annotations

VERSION = "0.2.0-rc12"

import argparse
import calendar
import fcntl
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import plistlib
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

# Deployment-specific values are supplied through a private systemd EnvironmentFile.
# The public source contains only safe placeholders; no device identifiers or paths.
SSD_MOUNT = Path(os.environ.get("IPHONE_BACKUP_MOUNT", "/mnt/iphone-backup"))
BACKUP_ROOT = Path(os.environ.get(
    "IPHONE_BACKUP_ROOT", str(SSD_MOUNT / "iPhone-Backups")
))
UDID = os.environ.get("IPHONE_BACKUP_UDID", "00000000-0000-0000-0000-000000000000")
VENV = Path(os.environ.get("IPHONE_BACKUP_VENV", str(Path.home() / ".venvs/iphone-backup")))
PMD = Path(os.environ.get("IPHONE_BACKUP_PMD", str(VENV / "bin" / "pymobiledevice3")))
MOBDEV2_HOST = os.environ.get("IPHONE_BACKUP_MOBDEV2_HOST", "").strip()
SECRET_TOOL = os.environ.get(
    "IPHONE_BACKUP_SECRET_TOOL", shutil.which("secret-tool") or "secret-tool"
)
KEYRING_SERVICE = os.environ.get("IPHONE_BACKUP_KEYRING_SERVICE", "iphone-backup")

STATE_DIR = Path(os.environ.get(
    "IPHONE_BACKUP_STATE_DIR", str(Path.home() / ".local" / "state" / "iphone-backup")
))
STATE_FILE = STATE_DIR / "state.json"
LOG_FILE = STATE_DIR / "backup.log"
LOCK_FILE = STATE_DIR / "backup.lock"

BACKUP_INTERVAL = timedelta(days=5)
FULL_INTERVAL_MONTHS = 3
BACKUP_TIMEOUT_SECONDS = 8 * 60 * 60
PROCESS_POLL_SECONDS = 60
MIN_FREE_BYTES = 50 * 1024**3
WARN_FREE_BYTES = 100 * 1024**3

def keyring_query() -> list[str]:
    """Build the Secret Service lookup command from current configuration."""
    return [
        str(SECRET_TOOL), "lookup", "service", KEYRING_SERVICE, "device", UDID
    ]

# New installations start with an intentionally old baseline, making A the first
# full backup and B the next full backup five days later. Existing installations
# can set these four values in their private EnvironmentFile.



def configured_zone() -> ZoneInfo:
    """Load timezone configuration at runtime, after logging is configured."""
    return ZoneInfo(os.environ.get("IPHONE_BACKUP_TIMEZONE", "UTC"))


def now_local() -> datetime:
    return datetime.now(configured_zone())


def parse_time(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError(f"Timestamp has no timezone: {value!r}")
    return parsed


def add_calendar_months(value: datetime, months: int) -> datetime:
    month_index = value.year * 12 + value.month - 1 + months
    year, month_zero = divmod(month_index, 12)
    month = month_zero + 1
    day = min(value.day, calendar.monthrange(year, month)[1])
    return value.replace(year=year, month=month, day=day)


def choose_run(state: dict, now: datetime) -> tuple[str, bool]:
    """Return next slot and whether that slot needs a quarterly full refresh."""
    slot = "B" if state["last_slot"] == "A" else "A"

    if slot == "A":
        last_full_a = (
            parse_time(state["last_full_A"])
            if state["last_full_A"] else None
        )
        return "A", last_full_a is None or now >= add_calendar_months(
            last_full_a, FULL_INTERVAL_MONTHS
        )

    last_full_a = (
        parse_time(state["last_full_A"])
        if state["last_full_A"] else None
    )
    last_full_b = (
        parse_time(state["last_full_B"])
        if state["last_full_B"] else None
    )

    # B's full refresh is paired five days after each successful full A.
    b_full_due = last_full_a + BACKUP_INTERVAL if last_full_a else None
    full_b_due = (
        b_full_due is not None
        and now >= b_full_due
        and (last_full_b is None or last_full_b < b_full_due)
    )
    return "B", full_b_due


def initial_state() -> dict:
    """Build the first-run baseline from the current deployment environment."""
    return {
        "schema": 1,
        "last_success": os.environ.get(
            "IPHONE_BACKUP_BASELINE_LAST_SUCCESS", "2000-01-01T00:00:00+00:00"
        ),
        "last_slot": os.environ.get("IPHONE_BACKUP_BASELINE_LAST_SLOT", "B"),
        "last_full_A": os.environ.get("IPHONE_BACKUP_BASELINE_LAST_FULL_A") or None,
        "last_full_B": os.environ.get("IPHONE_BACKUP_BASELINE_LAST_FULL_B") or None,
    }


def validate_state(state: dict) -> None:
    expected = {"schema", "last_success", "last_slot", "last_full_A", "last_full_B"}
    if set(state) != expected or state["schema"] != 1:
        raise RuntimeError("Backup state file has an unsupported structure.")
    if state["last_slot"] not in {"A", "B"}:
        raise RuntimeError("Backup state contains an invalid last_slot.")
    last_success = parse_time(state["last_success"])
    for key in ("last_full_A", "last_full_B"):
        if state[key] is not None and parse_time(state[key]) > last_success:
            raise RuntimeError(f"Backup state timestamp {key} is later than last_success.")


def load_state() -> dict:
    if not STATE_FILE.is_file():
        raise RuntimeError(
            "Backup state is not initialized. Run this script once with --initialize."
        )
    with STATE_FILE.open(encoding="utf-8") as handle:
        state = json.load(handle)
    validate_state(state)
    return state


def save_state(state: dict) -> None:
    validate_state(state)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(STATE_DIR, 0o700)
    fd, temp_name = tempfile.mkstemp(prefix="state.", dir=STATE_DIR)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(state, handle, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_name, 0o600)
        os.replace(temp_name, STATE_FILE)
        dir_fd = os.open(STATE_DIR, os.O_DIRECTORY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def configure_logging() -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(STATE_DIR, 0o700)
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    file_handler = RotatingFileHandler(
        LOG_FILE, maxBytes=2 * 1024 * 1024, backupCount=5, encoding="utf-8"
    )
    file_handler.setFormatter(formatter)
    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setFormatter(formatter)
    root.handlers.clear()
    root.addHandler(file_handler)
    root.addHandler(console_handler)


def tree_size(path: Path) -> int:
    """Return regular-file bytes below a generation, without following symlinks."""
    total = 0
    for item in path.rglob("*"):
        try:
            if item.is_file() and not item.is_symlink():
                total += item.stat().st_size
        except FileNotFoundError:
            continue
    return total


def check_storage(slot: str | None = None, full: bool = False) -> int:
    # SSD_MOUNT is the UUID-named mount point; BACKUP_ROOT is a child directory.
    if not SSD_MOUNT.is_mount():
        raise RuntimeError(f"Backup SSD is not mounted at {SSD_MOUNT}")
    if not BACKUP_ROOT.is_dir():
        raise RuntimeError(f"Backup root is missing: {BACKUP_ROOT}")
    if os.stat(SSD_MOUNT).st_dev != os.stat(BACKUP_ROOT).st_dev:
        raise RuntimeError("Backup root is not on the configured mounted SSD.")
    for existing_slot in ("A", "B"):
        directory = BACKUP_ROOT / f"Backup-{existing_slot}"
        if not directory.is_dir():
            raise RuntimeError(f"Expected generation directory is missing: {directory}")

    free = shutil.disk_usage(SSD_MOUNT).free
    if free < MIN_FREE_BYTES:
        raise RuntimeError(
            f"Only {free / 1024**3:.1f} GiB free; below 50 GiB. Backup postponed."
        )
    if full and slot in {"A", "B"}:
        existing = tree_size(BACKUP_ROOT / f"Backup-{slot}")
        required = existing + MIN_FREE_BYTES
        if free < required:
            raise RuntimeError(
                f"Full Backup-{slot} needs staging space: "
                f"{existing / 1024**3:.1f} GiB estimated existing size "
                f"plus 50 GiB reserve; only {free / 1024**3:.1f} GiB free."
            )
    if free < WARN_FREE_BYTES:
        logging.warning(
            "SSD has %.1f GiB free; below the 100 GiB warning threshold.",
            free / 1024**3,
        )
    else:
        logging.info("SSD free space: %.1f GiB.", free / 1024**3)
    return free


def verify_backup(device_dir: Path) -> int:
    """Verify completion metadata, encryption, password and readable file manifest."""
    required = ("Status.plist", "Info.plist", "Manifest.plist", "Manifest.db")
    missing = [name for name in required if not (device_dir / name).is_file()]
    if missing:
        raise RuntimeError(f"Backup is missing required files: {', '.join(missing)}")

    with (device_dir / "Manifest.plist").open("rb") as handle:
        manifest = plistlib.load(handle)
    if manifest.get("IsEncrypted") is not True:
        raise RuntimeError("Backup manifest does not declare encryption enabled.")

    # Status.plist's SnapshotState is not treated as proof of completion:
    # pymobiledevice3 creates/initializes it before the transfer starts.
    secret_result = subprocess.run(
        keyring_query(), check=True, text=True, capture_output=True
    )
    password = secret_result.stdout.rstrip("\r\n")
    if not password:
        raise RuntimeError("GNOME Keyring returned an empty backup password.")

    from pyiosbackup import Backup

    backup = Backup.from_path(device_dir, password)
    file_count = sum(1 for _ in backup.iter_files())
    if file_count <= 0:
        raise RuntimeError("Decrypted backup manifest contains no files.")
    return file_count


def stop_process_group(process: subprocess.Popen) -> None:
    """Stop the backup process and any children it may have started."""
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        process.wait(timeout=30)
    except subprocess.TimeoutExpired:
        pass
    # The CLI may have exited while a descendant remains in its process group.
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    process.wait()


def run_command_with_monitoring(command: list[str]) -> None:
    """Run backup with a hard timeout and periodic SSD-space observations."""
    started = time.monotonic()
    next_space_check = started
    last_band = None
    # A separate process group lets timeout/low-space handling stop descendants too.
    process = subprocess.Popen(command, start_new_session=True)
    try:
        while True:
            elapsed = time.monotonic() - started
            if elapsed >= BACKUP_TIMEOUT_SECONDS:
                stop_process_group(process)
                raise subprocess.TimeoutExpired(command, BACKUP_TIMEOUT_SECONDS)

            try:
                return_code = process.wait(timeout=min(
                    PROCESS_POLL_SECONDS,
                    max(0.01, BACKUP_TIMEOUT_SECONDS - elapsed)
                ))
                if return_code:
                    raise subprocess.CalledProcessError(return_code, command)
                return
            except subprocess.TimeoutExpired:
                if time.monotonic() - started >= BACKUP_TIMEOUT_SECONDS:
                    stop_process_group(process)
                    raise subprocess.TimeoutExpired(command, BACKUP_TIMEOUT_SECONDS)

            now_mono = time.monotonic()
            if now_mono >= next_space_check:
                if not SSD_MOUNT.is_mount():
                    stop_process_group(process)
                    raise RuntimeError("Backup SSD became unmounted during backup.")
                free = shutil.disk_usage(SSD_MOUNT).free
                band = "critical" if free < MIN_FREE_BYTES else (
                    "warning" if free < WARN_FREE_BYTES else "normal"
                )
                if band != last_band:
                    if band == "critical":
                        logging.error(
                            "Free space fell below 50 GiB during backup (%.1f GiB).",
                            free / 1024**3,
                        )
                        stop_process_group(process)
                        raise RuntimeError(
                            "Backup stopped below the 50 GiB reserve; "
                            "the other A/B generation remains available."
                        )
                    elif band == "warning":
                        logging.warning(
                            "Free space fell below 100 GiB during backup (%.1f GiB).",
                            free / 1024**3,
                        )
                    else:
                        logging.info(
                            "Free space is back above 100 GiB (%.1f GiB).",
                            free / 1024**3,
                        )
                    last_band = band
                next_space_check = now_mono + PROCESS_POLL_SECONDS

    except BaseException:
        stop_process_group(process)
        raise

def full_transaction_paths(slot: str) -> tuple[Path, Path, Path]:
    if slot not in {"A", "B"}:
        raise ValueError(f"Invalid backup slot: {slot!r}")
    target = BACKUP_ROOT / f"Backup-{slot}"
    staging = BACKUP_ROOT / f".Backup-{slot}.full-staging"
    previous = BACKUP_ROOT / f".Backup-{slot}.previous"
    return target, staging, previous


def transaction_journal_path(slot: str) -> Path:
    if slot not in {"A", "B"}:
        raise ValueError(f"Invalid backup slot: {slot!r}")
    return STATE_DIR / f"full-transaction-{slot}.json"


def fsync_directory(path: Path) -> None:
    """Persist directory-entry changes on the filesystem containing path."""
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def sync_backup_root() -> None:
    """Persist generation directory renames/deletions on the backup SSD."""
    fsync_directory(BACKUP_ROOT)


def ensure_recovery_store() -> None:
    """Ensure recovery commands operate on the configured, mounted SSD store."""
    if not SSD_MOUNT.is_mount():
        raise RuntimeError(f"Backup SSD is not mounted at {SSD_MOUNT}")
    if not BACKUP_ROOT.is_dir():
        raise RuntimeError(f"Backup root is missing: {BACKUP_ROOT}")
    if os.stat(SSD_MOUNT).st_dev != os.stat(BACKUP_ROOT).st_dev:
        raise RuntimeError(
            "Backup root is not on the configured mounted SSD; recovery refused."
        )


GENERATION_MARKER = ".iphone-backup-generation.json"


def read_generation_marker(path: Path) -> dict:
    """Read and validate a generation marker without changing filesystem state."""
    marker = path / GENERATION_MARKER
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("marker JSON must be an object")
        generation_id = data.get("generation_id")
        if not isinstance(generation_id, str):
            raise ValueError("generation_id must be a string")
        uuid.UUID(generation_id)
        return {"generation_id": generation_id}
    except FileNotFoundError as exc:
        raise RuntimeError(
            f"Generation identity marker is missing: {marker}; preserve this generation."
        ) from exc
    except OSError:
        # Preserve transient/read-only storage failures as filesystem errors.
        raise
    except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        raise RuntimeError(
            f"Generation identity marker is invalid: {marker}; "
            "preserve this generation."
        ) from exc


def ensure_generation_identity(path: Path) -> dict:
    """Return a persistent generation UUID, creating and syncing its marker once."""
    if not path.is_dir():
        raise RuntimeError(f"Generation directory is missing: {path}")
    marker = path / GENERATION_MARKER
    if marker.exists():
        identity = read_generation_marker(path)
        # Keep the durability barrier outside marker parsing/validation: a
        # filesystem sync failure is a sync failure, not evidence of corruption.
        # Retry it on every read before allowing a journal to rely on this UUID.
        fsync_directory(path)
        return identity

    generation_id = str(uuid.uuid4())
    payload = {"schema": 1, "generation_id": generation_id}
    fd, temp_name = tempfile.mkstemp(prefix=f"{GENERATION_MARKER}.", dir=path)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_name, 0o600)
        os.replace(temp_name, marker)
        fsync_directory(path)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)
    return {"generation_id": generation_id}


def generation_identity(path: Path) -> dict:
    """Read the persistent identity that survives SSD device renumbering."""
    return ensure_generation_identity(path)


def write_transaction_journal(
    slot: str,
    phase: str,
    *,
    transaction_id: str | None = None,
    staged_identity: dict | None = None,
    previous_identity: dict | None = None,
    completed_at: str | None = None,
) -> dict:
    """Atomically persist transaction identity and phase before relying on them."""
    allowed = {
        "prepared", "old_moved", "installing", "manual_recovery_required",
        "installed_pending_state",
    }
    if phase not in allowed:
        raise ValueError(f"Invalid full transaction phase: {phase!r}")
    current = read_transaction_journal(slot)
    if transaction_id is None:
        transaction_id = (
            current["transaction_id"] if current else str(uuid.uuid4())
        )
    if staged_identity is None:
        if current:
            staged_identity = current.get("staged_identity")
        else:
            _, staging, _ = full_transaction_paths(slot)
            staged_identity = generation_identity(staging) if staging.exists() else None
    if previous_identity is None:
        if current:
            previous_identity = current.get("previous_identity")
        else:
            target, _, previous = full_transaction_paths(slot)
            source = previous if previous.exists() else target
            if phase == "prepared" and target.exists():
                previous_identity = generation_identity(target)
            elif source.exists() and (phase == "manual_recovery_required"):
                previous_identity = generation_identity(source)
    if completed_at is None and current:
        completed_at = current.get("completed_at")
    journal = {
        "schema": 3,
        "slot": slot,
        "phase": phase,
        "transaction_id": transaction_id,
        "staged_identity": staged_identity,
        "previous_identity": previous_identity,
        "completed_at": completed_at,
    }
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(STATE_DIR, 0o700)
    path = transaction_journal_path(slot)
    fd, temp_name = tempfile.mkstemp(prefix=f"{path.name}.", dir=STATE_DIR)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(journal, handle)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_name, 0o600)
        os.replace(temp_name, path)
        fsync_directory(STATE_DIR)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)
    return journal


def read_transaction_journal(slot: str) -> dict | None:
    path = transaction_journal_path(slot)
    if not path.exists():
        return None
    try:
        with path.open(encoding="utf-8") as handle:
            journal = json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(
            f"Full Backup-{slot} transaction journal is unreadable; "
            "preserve all generation directories for operator inspection."
        ) from exc
    if (not isinstance(journal, dict) or journal.get("schema") not in {1, 2, 3}
            or journal.get("slot") != slot
            or journal.get("phase") not in {
                "prepared", "old_moved", "installing",
                "manual_recovery_required", "installed_pending_state"
            }):
        raise RuntimeError(
            f"Full Backup-{slot} transaction journal is invalid; "
            "preserve all generation directories for operator inspection."
        )
    if journal["schema"] >= 2 and (
            not isinstance(journal.get("transaction_id"), str)
            or not journal["transaction_id"]):
        raise RuntimeError(
            f"Full Backup-{slot} transaction journal is invalid; "
            "preserve all generation directories for operator inspection."
        )
    if journal["schema"] >= 2:
        try:
            uuid.UUID(journal["transaction_id"])
        except (ValueError, AttributeError) as exc:
            raise RuntimeError(
                f"Full Backup-{slot} transaction ID is invalid; preserve all candidates."
            ) from exc
    for identity_key in ("staged_identity", "previous_identity"):
        if journal["schema"] == 1:
            continue
        identity = journal.get(identity_key)
        if journal["schema"] == 2:
            valid_identity = (
                identity is None or (
                    isinstance(identity, dict)
                    and isinstance(identity.get("device"), int)
                    and isinstance(identity.get("inode"), int)
                    and identity["device"] >= 0 and identity["inode"] >= 0
                )
            )
        else:
            valid_identity = (
                identity is None or (
                    isinstance(identity, dict)
                    and isinstance(identity.get("generation_id"), str)
                )
            )
            if valid_identity and identity is not None:
                try:
                    uuid.UUID(identity["generation_id"])
                except (ValueError, AttributeError):
                    valid_identity = False
        if not valid_identity:
            raise RuntimeError(
                f"Full Backup-{slot} {identity_key} is invalid; "
                "preserve all generation directories for operator inspection."
            )
    completed_at = journal.get("completed_at")
    if completed_at is not None:
        try:
            parse_time(completed_at)
        except (TypeError, ValueError) as exc:
            raise RuntimeError(
                f"Full Backup-{slot} completion timestamp is invalid; preserve all candidates."
            ) from exc
    return journal


def clear_transaction_journal(slot: str) -> None:
    path = transaction_journal_path(slot)
    if path.exists():
        path.unlink()
        fsync_directory(STATE_DIR)


def rejected_generation_path(slot: str, transaction_id: str) -> Path:
    return BACKUP_ROOT / f".Backup-{slot}.rejected-{transaction_id}"


def recovery_rollback_available(
    slot: str, journal: dict | None, target: Path, staging: Path, previous: Path
) -> bool:
    """Return true only when restore_previous can safely use the recorded old generation."""
    if not journal or journal.get("schema") != 3:
        return False
    expected_previous = journal.get("previous_identity")
    if not isinstance(expected_previous, dict):
        return False
    if journal.get("phase") != "manual_recovery_required":
        return False
    rejected = rejected_generation_path(slot, journal["transaction_id"])
    try:
        if previous.is_dir():
            if read_generation_marker(previous) != expected_previous:
                return False
            if target.exists() and rejected.exists():
                return False
            if staging.exists():
                expected_staged = journal.get("staged_identity")
                if not isinstance(expected_staged, dict):
                    return False
                if read_generation_marker(staging) != expected_staged:
                    return False
            return True
        if (not previous.exists() and target.is_dir()
                and read_generation_marker(target) == expected_previous):
            if staging.exists():
                expected_staged = journal.get("staged_identity")
                if not isinstance(expected_staged, dict):
                    return False
                if read_generation_marker(staging) != expected_staged or rejected.exists():
                    return False
            return True
    except RuntimeError:
        return False
    return False


def show_full_recovery(slot: str) -> None:
    target, staging, previous = full_transaction_paths(slot)
    journal = read_transaction_journal(slot)
    rejected = (
        rejected_generation_path(slot, journal["transaction_id"])
        if journal and journal.get("transaction_id") else None
    )
    previous_already_restored = False
    previous_already_restored_check_error = None
    if target.is_dir() and journal and journal.get("previous_identity"):
        try:
            previous_already_restored = (
                read_generation_marker(target) == journal["previous_identity"]
            )
        except RuntimeError:
            previous_already_restored = False
        except OSError as exc:
            # Keep the transaction ID and other recovery evidence available.
            # The unreadable target marker makes only this check indeterminate;
            # restore_previous can independently validate the previous copy.
            previous_already_restored = None
            previous_already_restored_check_error = (
                f"{type(exc).__name__}: {exc}"
            )
    rollback_check_error = None
    try:
        rollback_available = recovery_rollback_available(
            slot, journal, target, staging, previous
        )
    except OSError as exc:
        rollback_available = None
        rollback_check_error = f"{type(exc).__name__}: {exc}"
    print(json.dumps({
        "slot": slot,
        "journal": journal,
        "recovery_id": journal.get("transaction_id") if journal else None,
        "target_exists": target.exists(),
        "staging_exists": staging.exists(),
        "previous_exists": previous.exists(),
        "previous_already_restored": previous_already_restored,
        "previous_already_restored_check_error": previous_already_restored_check_error,
        "rollback_available": rollback_available,
        "rollback_check_error": rollback_check_error,
        "rejected_exists": bool(rejected and rejected.exists()),
        "target": str(target),
        "staging": str(staging),
        "previous": str(previous),
        "rejected": str(rejected) if rejected else None,
    }, indent=2))


def record_accepted_full_backup(slot: str, journal: dict) -> None:
    """Persist operator acceptance in scheduler state before releasing the hold."""
    state = load_state()
    completed = journal.get("completed_at")
    if not completed:
        completed = now_local().isoformat(timespec="seconds")
        journal = write_transaction_journal(
            slot, "installed_pending_state",
            transaction_id=journal["transaction_id"],
            staged_identity=journal.get("staged_identity"),
            previous_identity=journal.get("previous_identity"),
            completed_at=completed,
        )
    state["last_success"] = completed
    state["last_slot"] = slot
    state[f"last_full_{slot}"] = completed
    save_state(state)


def resolve_full_recovery(
    slot: str, resolution: str, recovery_id: str | None = None
) -> None:
    """Resolve only the exact recovery hold displayed to the operator."""
    target, staging, previous = full_transaction_paths(slot)
    journal = read_transaction_journal(slot)
    if journal is None or journal["phase"] != "manual_recovery_required":
        raise RuntimeError(f"Backup-{slot} has no manual-recovery hold to resolve.")
    if journal["schema"] != 3:
        raise RuntimeError(
            f"Backup-{slot} has a legacy recovery journal (schema "
            f"{journal['schema']}). Resolve it using its matching older runner before switching versions; "
            "RC9 will not reinterpret legacy device/inode identities."
        )
    if recovery_id is not None and recovery_id != journal["transaction_id"]:
        raise RuntimeError(
            "Recovery ID is stale: the active hold has changed since inspection."
        )
    # Only acceptance paths that need a new completion timestamp require a
    # configured timezone. Compute it before verification or filesystem changes.
    # Rollback itself is timezone-independent.
    acceptance_completed_at = None
    if resolution in {"accept_staging", "accept_installed"} and not journal.get("completed_at"):
        acceptance_completed_at = now_local().isoformat(timespec="seconds")
    if resolution == "restore_previous":
        expected_previous = journal.get("previous_identity")
        if not isinstance(expected_previous, dict):
            raise RuntimeError(
                "The hold has no validated previous-generation identity; "
                "preserving all directories."
            )
        if (not previous.exists() and target.is_dir()
                and read_generation_marker(target) == expected_previous):
            # The previous generation is already back at target. Preserve any
            # still-staged candidate before acknowledging the completed rollback.
            rejected = rejected_generation_path(slot, journal["transaction_id"])
            if staging.exists():
                if (journal.get("staged_identity") is None
                        or generation_identity(staging) != journal["staged_identity"]
                        or rejected.exists()):
                    raise RuntimeError(
                        "Rollback candidates are ambiguous; preserving all directories."
                    )
                os.replace(staging, rejected)
            sync_backup_root()
            clear_transaction_journal(slot)
            logging.warning(
                "Confirmed previously completed rollback for Backup-%s; "
                "candidate preserved at %s.", slot, rejected,
            )
            return
        if not previous.is_dir():
            raise RuntimeError(
                "restore_previous requires an existing, identity-matched previous "
                "generation or a provably restored target."
            )
        if generation_identity(previous) != expected_previous:
            raise RuntimeError(
                "Previous-generation identity does not match the recovery journal; "
                "preserving all directories."
            )
        if staging.exists() and (
            journal.get("staged_identity") is None
            or generation_identity(staging) != journal["staged_identity"]
        ):
            raise RuntimeError(
                "Staging identity does not match the recovery journal; "
                "preserving all directories."
            )
        if target.exists():
            rejected = rejected_generation_path(slot, journal["transaction_id"])
            if rejected.exists():
                raise RuntimeError(
                    f"Rejected-candidate path already exists; preserving all data: {rejected}"
                )
            os.replace(target, rejected)
            sync_backup_root()
        os.replace(previous, target)
        sync_backup_root()
        if staging.exists():
            shutil.rmtree(staging)
            sync_backup_root()
    elif resolution == "accept_staging":
        if target.exists() or not staging.is_dir():
            raise RuntimeError(
                "accept_staging requires an absent target and an existing staging generation."
            )
        expected_staged = journal.get("staged_identity")
        if (not isinstance(expected_staged, dict)
                or read_generation_marker(staging) != expected_staged):
            raise RuntimeError(
                "Staging generation identity does not match the inspected recovery hold; "
                "preserving all directories."
            )
        verify_backup(staging / UDID)
        os.replace(staging, target)
        sync_backup_root()
        try:
            verify_backup(target / UDID)
        except Exception:
            write_transaction_journal(
                slot, "manual_recovery_required",
                transaction_id=journal["transaction_id"],
                staged_identity=journal.get("staged_identity"),
                previous_identity=journal.get("previous_identity"),
                completed_at=journal.get("completed_at"),
            )
            raise
        journal = write_transaction_journal(
            slot, "installed_pending_state",
            transaction_id=journal["transaction_id"],
            staged_identity=generation_identity(target),
            completed_at=(
                journal.get("completed_at") or acceptance_completed_at
            ),
        )
        record_accepted_full_backup(slot, journal)
        if previous.exists():
            if (not isinstance(journal.get("previous_identity"), dict)
                    or generation_identity(previous) != journal["previous_identity"]):
                raise RuntimeError("Previous generation identity changed; preserving it.")
            shutil.rmtree(previous)
            sync_backup_root()
    elif resolution == "accept_installed":
        if not target.exists():
            raise RuntimeError("accept_installed requires an existing target generation.")
        if (not isinstance(journal.get("staged_identity"), dict)
                or generation_identity(target) != journal["staged_identity"]):
            raise RuntimeError(
                "Target is not the staged generation recorded by this hold; "
                "preserve candidates and choose another resolution."
            )
        verify_backup(target / UDID)
        sync_backup_root()
        journal = write_transaction_journal(
            slot, "installed_pending_state",
            transaction_id=journal["transaction_id"],
            staged_identity=generation_identity(target),
            # Acceptance may happen long after the backup completed. Preserve
            # the original completion timestamp captured by the transaction.
            completed_at=(
                journal.get("completed_at")
                or now_local().isoformat(timespec="seconds")
            ),
        )
        record_accepted_full_backup(slot, journal)
        if previous.exists():
            if (not isinstance(journal.get("previous_identity"), dict)
                    or generation_identity(previous) != journal["previous_identity"]):
                raise RuntimeError("Previous generation identity changed; preserving it.")
            shutil.rmtree(previous)
            sync_backup_root()
        if staging.exists():
            if (not isinstance(journal.get("staged_identity"), dict)
                    or generation_identity(staging) != journal["staged_identity"]):
                raise RuntimeError("Staging generation identity changed; preserving it.")
            shutil.rmtree(staging)
            sync_backup_root()
    else:
        raise ValueError(f"Unknown recovery resolution: {resolution!r}")
    clear_transaction_journal(slot)
    logging.warning("Operator explicitly resolved Backup-%s full recovery using %s.",
                    slot, resolution)


def recover_full_transaction(slot: str) -> int | None:
    """Reconcile a full swap using the staged generation's durable inode identity."""
    target, staging, previous = full_transaction_paths(slot)
    journal = read_transaction_journal(slot)
    phase = journal["phase"] if journal else None

    if journal is not None and journal["schema"] != 3:
        raise RuntimeError(
            f"Backup-{slot} has a legacy recovery journal (schema "
            f"{journal['schema']}). Quiesce the runner and resolve it using the matching older runner "
            "before allowing RC9 to manage this slot."
        )

    if phase == "manual_recovery_required":
        raise RuntimeError(
            f"Backup-{slot} is held in manual_recovery_required state. "
            f"Inspect with --show-full-recovery {slot}; resolve explicitly."
        )

    if phase == "installed_pending_state":
        if not target.exists() or not journal.get("staged_identity"):
            write_transaction_journal(
                slot, "manual_recovery_required",
                transaction_id=journal["transaction_id"],
                staged_identity=journal.get("staged_identity"),
            )
            raise RuntimeError("Installed generation identity is ambiguous; candidates preserved.")
        if generation_identity(target) != journal["staged_identity"]:
            write_transaction_journal(
                slot, "manual_recovery_required",
                transaction_id=journal["transaction_id"],
                staged_identity=journal.get("staged_identity"),
            )
            raise RuntimeError("Installed generation identity changed; candidates preserved.")
        try:
            count = verify_backup(target / UDID)
        except Exception as exc:
            write_transaction_journal(
                slot, "manual_recovery_required",
                transaction_id=journal["transaction_id"],
                staged_identity=journal.get("staged_identity"),
                previous_identity=journal.get("previous_identity"),
                completed_at=journal.get("completed_at"),
            )
            raise RuntimeError(
                f"Installed Backup-{slot} candidate failed verification; "
                "existing candidates are preserved; rollback is available only if "
                "the previous generation still exists or is already restored."
            ) from exc
        if previous.exists():
            if (not isinstance(journal.get("previous_identity"), dict)
                    or generation_identity(previous) != journal["previous_identity"]):
                raise RuntimeError("Previous generation identity changed; preserving recovery journal.")
            shutil.rmtree(previous)
        if staging.exists():
            if (not isinstance(journal.get("staged_identity"), dict)
                    or generation_identity(staging) != journal["staged_identity"]):
                raise RuntimeError("Staging generation identity changed; preserving recovery journal.")
            shutil.rmtree(staging)
        # Retry even when an earlier attempt removed paths but failed its fsync.
        sync_backup_root()
        return count

    if previous.exists() and not target.exists():
        if phase == "old_moved":
            os.replace(previous, target)
            sync_backup_root()
            if staging.exists():
                shutil.rmtree(staging)
                sync_backup_root()
            clear_transaction_journal(slot)
            logging.warning("Restored previous Backup-%s before stage installation.", slot)
            return None
        write_transaction_journal(
            slot, "manual_recovery_required",
            transaction_id=journal["transaction_id"] if journal else None,
            staged_identity=journal.get("staged_identity") if journal else None,
        )
        raise RuntimeError(
            f"Backup-{slot} recovery is ambiguous; all candidates preserved "
            "under manual_recovery_required."
        )

    if target.exists() and phase in {"prepared", "old_moved"}:
        if staging.exists():
            shutil.rmtree(staging)
            sync_backup_root()
        clear_transaction_journal(slot)
        return None

    if phase == "installing":
        staged_identity = journal.get("staged_identity")
        target_identity = generation_identity(target) if target.exists() else None
        stage_identity = generation_identity(staging) if staging.exists() else None
        if (not target.exists() and previous.is_dir() and staging.is_dir()
                and isinstance(journal.get("previous_identity"), dict)
                and generation_identity(previous) == journal["previous_identity"]
                and isinstance(staged_identity, dict) and stage_identity == staged_identity):
            os.replace(previous, target)
            sync_backup_root()
            if generation_identity(staging) != staged_identity:
                raise RuntimeError("Staging identity changed during interrupted-swap recovery.")
            shutil.rmtree(staging)
            sync_backup_root()
            clear_transaction_journal(slot)
            logging.warning("Restored previous Backup-%s after interrupted pre-install swap.", slot)
            return None
        if staged_identity and target_identity == staged_identity:
            try:
                count = verify_backup(target / UDID)
            except Exception as exc:
                write_transaction_journal(
                    slot, "manual_recovery_required",
                    transaction_id=journal["transaction_id"],
                    staged_identity=staged_identity,
                )
                raise RuntimeError(
                    f"Installed Backup-{slot} candidate failed verification; "
                    "all recovery candidates preserved."
                ) from exc
            # Persist the installed rename before advancing the journal.
            sync_backup_root()
            completed_at = now_local().isoformat(timespec="seconds")
            journal = write_transaction_journal(
                slot, "installed_pending_state",
                transaction_id=journal["transaction_id"],
                staged_identity=staged_identity,
                completed_at=completed_at,
            )
            if previous.exists():
                shutil.rmtree(previous)
                sync_backup_root()
            if staging.exists():
                shutil.rmtree(staging)
                sync_backup_root()
            return count
        if (target.exists() and journal.get("previous_identity") is not None
                and target_identity == journal["previous_identity"]
                and (stage_identity is None or stage_identity == staged_identity)
                and not previous.exists()):
            # The old target was restored after a failed install. It is not a full refresh.
            if staging.exists():
                shutil.rmtree(staging)
            sync_backup_root()
            clear_transaction_journal(slot)
            logging.warning(
                "Detected completed rollback for Backup-%s; full refresh will be retried.",
                slot,
            )
            return None
        write_transaction_journal(
            slot, "manual_recovery_required",
            transaction_id=journal["transaction_id"],
            staged_identity=staged_identity,
            previous_identity=journal.get("previous_identity"),
        )
        raise RuntimeError(
            f"Backup-{slot} generation identity is ambiguous; candidates preserved."
        )

    if previous.exists() and target.exists():
        try:
            count = verify_backup(target / UDID)
        except Exception as exc:
            write_transaction_journal(
                slot, "manual_recovery_required",
                transaction_id=journal["transaction_id"] if journal else None,
                staged_identity=journal.get("staged_identity") if journal else None,
            )
            logging.critical(
                "Cannot verify installed Backup-%s candidate; preserving all "
                "remaining candidates for operator recovery.", slot,
            )
            raise RuntimeError(
                f"Backup-{slot} full-swap recovery is ambiguous; existing candidates "
            "preserved. A previous-generation rollback is available only if the "
            "previous generation still exists or is already restored."
            ) from exc
        if not journal or not journal.get("staged_identity") or (
            generation_identity(target) != journal["staged_identity"]
        ):
            write_transaction_journal(
                slot, "manual_recovery_required",
                transaction_id=journal["transaction_id"] if journal else None,
                staged_identity=journal.get("staged_identity") if journal else None,
            )
            raise RuntimeError(
                f"Backup-{slot} generation identity is ambiguous; candidates preserved."
            )
        # The target may be a recovered rename not yet confirmed durable.
        sync_backup_root()
        journal = write_transaction_journal(
            slot, "installed_pending_state",
            transaction_id=journal["transaction_id"],
            staged_identity=journal["staged_identity"],
            completed_at=now_local().isoformat(timespec="seconds"),
        )
        shutil.rmtree(previous)
        sync_backup_root()
        if staging.exists():
            shutil.rmtree(staging)
            sync_backup_root()
        logging.info("Recovered completed full Backup-%s swap (%d files).", slot, count)
        return count

    if staging.exists() and not previous.exists() and phase is None:
        shutil.rmtree(staging)
        sync_backup_root()
    elif phase is not None:
        write_transaction_journal(
            slot, "manual_recovery_required",
            transaction_id=journal["transaction_id"],
            staged_identity=journal.get("staged_identity"),
        )
        raise RuntimeError(
            f"Backup-{slot} transaction layout is ambiguous; candidates preserved."
        )
    return None


def run_backup(slot: str, full: bool) -> int:
    target = BACKUP_ROOT / f"Backup-{slot}"
    destination = target

    if full:
        recovered_count = recover_full_transaction(slot)
        if recovered_count is not None:
            return recovered_count
        _, destination, _ = full_transaction_paths(slot)
        destination.mkdir(parents=True, exist_ok=True)

    command = [str(PMD), "backup2", "backup"]
    if MOBDEV2_HOST:
        command.extend(["--mobdev2-host", MOBDEV2_HOST])
    else:
        command.append("--mobdev2")
    command.extend(["--udid", UDID])
    if full:
        command.append("--full")
    command.append(str(destination))

    logging.info("Starting Backup-%s (full=%s).", slot, full)
    # Enforce the 50 GiB floor for incremental and staged full runs alike.
    run_command_with_monitoring(command)
    file_count = verify_backup(destination / UDID)

    if full:
        _, staging, previous = full_transaction_paths(slot)
        # UUID markers survive remounts where Linux st_dev values can change.
        staged_identity = ensure_generation_identity(staging)
        previous_identity = ensure_generation_identity(target)
        write_transaction_journal(
            slot, "prepared",
            staged_identity=staged_identity,
            previous_identity=previous_identity,
        )
        os.replace(target, previous)
        sync_backup_root()
        write_transaction_journal(slot, "old_moved")
        write_transaction_journal(slot, "installing")
        try:
            os.replace(staging, target)
            sync_backup_root()
        except Exception as swap_error:
            try:
                os.replace(previous, target)
                sync_backup_root()
            except Exception as rollback_error:
                try:
                    write_transaction_journal(slot, "manual_recovery_required")
                except Exception:
                    logging.exception("Could not update manual-recovery journal; "
                                      "durable installing marker remains.")
                logging.critical(
                    "Full Backup-%s install and rollback failed. Preserving %s and %s.",
                    slot, previous, staging,
                )
                raise RuntimeError(
                    f"Backup-{slot} install and rollback failed; manual recovery required."
                ) from rollback_error
            # Keep installing + both generation identities until recovery can
            # positively identify this as a completed rollback on the next run.
            raise swap_error
        verify_backup(target / UDID)
        completed_at = now_local().isoformat(timespec="seconds")
        journal = write_transaction_journal(
            slot, "installed_pending_state",
            staged_identity=staged_identity,
            previous_identity=previous_identity,
            completed_at=completed_at,
        )
        if previous.exists():
            shutil.rmtree(previous)
            sync_backup_root()

    logging.info(
        "Offline encrypted verification passed: %d files in manifest.", file_count
    )
    return file_count


def ensure_no_legacy_transactions() -> None:
    """Enforce the documented quiesce-and-drain boundary before any RC9 run."""
    for slot in ("A", "B"):
        journal = read_transaction_journal(slot)
        if journal is not None and journal["schema"] != 3:
            raise RuntimeError(
                f"Legacy Backup-{slot} full-transaction journal schema "
                f"{journal['schema']} detected. No backup has been started. "
                "Stop RC8 and resolve the pending transaction using the matching "
                "older release (RC5 for schema 1; RC6 for schema 2), then retry."
            )


def reconcile_recorded_transactions(state: dict) -> None:
    """Clear pending journals only when scheduler state already records that exact transaction."""
    for slot in ("A", "B"):
        journal = read_transaction_journal(slot)
        if (journal and journal["schema"] == 3
                and journal["phase"] == "installed_pending_state"
                and journal.get("completed_at")
                and state.get(f"last_full_{slot}") == journal["completed_at"]):
            # Scheduler state is already durable; clearing this local journal
            # requires no further access to the SSD.
            clear_transaction_journal(slot)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the next due A/B iPhone backup.")
    parser.add_argument("--version", action="version", version=VERSION)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="check schedule and prerequisites without starting a backup",
    )
    parser.add_argument(
        "--initialize",
        action="store_true",
        help="create the one-time state file from the reviewed existing-backup baseline",
    )
    parser.add_argument("--show-full-recovery", choices=("A", "B"))
    parser.add_argument("--resolve-full-recovery", choices=("A", "B"))
    parser.add_argument(
        "--resolution",
        choices=("restore_previous", "accept_staging", "accept_installed"),
    )
    parser.add_argument(
        "--recovery-id",
        help="transaction ID displayed by --show-full-recovery; required for resolution",
    )
    args = parser.parse_args(argv)
    if args.resolution and not args.resolve_full_recovery:
        parser.error("--resolution requires --resolve-full-recovery")
    if args.resolve_full_recovery and not args.resolution:
        parser.error("--resolve-full-recovery requires --resolution")
    if args.resolve_full_recovery and not args.recovery_id:
        parser.error("--resolve-full-recovery requires --recovery-id from the inspection output")
    if args.recovery_id and not args.resolve_full_recovery:
        parser.error("--recovery-id requires --resolve-full-recovery")
    if args.resolve_full_recovery and (args.dry_run or args.show_full_recovery):
        parser.error("--resolve-full-recovery cannot be combined with --dry-run or --show-full-recovery")

    os.umask(0o077)
    configure_logging()
    STATE_DIR.mkdir(parents=True, exist_ok=True)

    with LOCK_FILE.open("a", encoding="utf-8") as lock_handle:
        try:
            fcntl.flock(lock_handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            logging.info("Another backup process holds the lock; skipping this tick.")
            return 75 if (args.show_full_recovery or args.resolve_full_recovery) else 0

        if args.show_full_recovery:
            ensure_recovery_store()
            show_full_recovery(args.show_full_recovery)
            return 0
        if args.resolve_full_recovery:
            ensure_recovery_store()
            resolve_full_recovery(
                args.resolve_full_recovery, args.resolution, args.recovery_id
            )
            return 0

        if args.initialize:
            if STATE_FILE.exists():
                raise RuntimeError(
                    f"Backup state already exists; refusing to overwrite it: {STATE_FILE}"
                )
            if not SSD_MOUNT.is_mount():
                raise RuntimeError(f"Backup SSD is not mounted at {SSD_MOUNT}")
            check_storage()
            baseline_count = verify_backup(BACKUP_ROOT / "Backup-B" / UDID)
            save_state(initial_state())
            logging.info(
                "Backup state initialized from the configured baseline "
                "after verifying Backup-B (%d manifest files).",
                baseline_count,
            )
            return 0

        state = load_state()
        # A legacy journal on either slot blocks all RC7 backup activity until
        # the matching older release has drained it; this also applies to dry runs.
        ensure_no_legacy_transactions()
        if not args.dry_run:
            reconcile_recorded_transactions(state)
        now = now_local()
        due_at = parse_time(state["last_success"]) + BACKUP_INTERVAL
        if now < due_at:
            logging.info("No backup due yet; next run is due at %s.", due_at.isoformat())
            return 0

        slot, full = choose_run(state, now)
        if not SSD_MOUNT.is_mount():
            raise RuntimeError(f"Backup SSD is not mounted at {SSD_MOUNT}")

        # Any pending transaction must be reconciled only against the intended SSD.
        if full:
            _, staging_path, previous_path = full_transaction_paths(slot)
            if (transaction_journal_path(slot).exists()
                    or staging_path.exists() or previous_path.exists()):
                ensure_recovery_store()

        # A dry run is read-only, including when a previous full swap needs recovery.
        if args.dry_run and full:
            _, staging_path, previous_path = full_transaction_paths(slot)
            journal_path = transaction_journal_path(slot)
            if (journal_path.exists() or staging_path.exists()
                    or previous_path.exists()):
                logging.info(
                    "Dry run: Backup-%s has a pending full-swap recovery.",
                    slot,
                )
                return 0

        # Recover an interrupted full-generation swap before checking that both
        # visible A/B directories exist.
        recovered_count = recover_full_transaction(slot) if full else None
        check_storage(slot=slot, full=full and recovered_count is None)
        if not PMD.is_file() and recovered_count is None:
            raise RuntimeError(f"pymobiledevice3 executable is missing: {PMD}")

        logging.info("Selected Backup-%s; full refresh=%s.", slot, full)
        if args.dry_run:
            logging.info("Dry run passed; no backup started.")
            return 0

        # A recovered, already-verified swap counts as the completed backup.
        # Otherwise run the backup now. State advances only after verification.
        if recovered_count is None:
            run_backup(slot, full)
        else:
            logging.info(
                "Recovered Backup-%s already verified (%d manifest files).",
                slot, recovered_count,
            )
        pending_journal = read_transaction_journal(slot) if full else None
        completed = (
            pending_journal.get("completed_at")
            if pending_journal and pending_journal.get("phase") == "installed_pending_state"
            else now_local().isoformat(timespec="seconds")
        )
        state["last_success"] = completed
        state["last_slot"] = slot
        if full:
            state[f"last_full_{slot}"] = completed
        save_state(state)
        if pending_journal and pending_journal.get("phase") == "installed_pending_state":
            clear_transaction_journal(slot)
        logging.info(
            "Backup-%s completed and verified. Five-day interval starts now.",
            slot,
        )
        return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except subprocess.TimeoutExpired:
        logging.exception("Backup exceeded the eight-hour timeout.")
        raise SystemExit(1)
    except subprocess.CalledProcessError as error:
        logging.error("Backup command failed with exit status %s.", error.returncode)
        raise SystemExit(error.returncode or 1)
    except Exception as error:
        logging.exception("Backup run failed: %s", error)
        raise SystemExit(1)
