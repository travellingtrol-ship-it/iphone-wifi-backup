#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""A/B encrypted iPhone Wi-Fi backup runner.

A single invocation runs at most one due backup. Failed runs do not advance
state; a systemd timer retries the same pending slot later.
"""
from __future__ import annotations

VERSION = "0.2.0-rc4"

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
ZONE = ZoneInfo(os.environ.get("IPHONE_BACKUP_TIMEZONE", "UTC"))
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
INITIAL_STATE = {
    "schema": 1,
    "last_success": os.environ.get(
        "IPHONE_BACKUP_BASELINE_LAST_SUCCESS", "2000-01-01T00:00:00+00:00"
    ),
    "last_slot": os.environ.get("IPHONE_BACKUP_BASELINE_LAST_SLOT", "B"),
    "last_full_A": os.environ.get("IPHONE_BACKUP_BASELINE_LAST_FULL_A") or None,
    "last_full_B": os.environ.get("IPHONE_BACKUP_BASELINE_LAST_FULL_B") or None,
}


def now_local() -> datetime:
    return datetime.now(ZONE)


def parse_time(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError(f"Timestamp has no timezone: {value!r}")
    return parsed.astimezone(ZONE)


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
    return dict(INITIAL_STATE)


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


def recover_full_transaction(slot: str) -> int | None:
    """Recover a full-backup swap without discarding an unverified generation."""
    if slot not in {"A", "B"}:
        raise ValueError(f"Invalid backup slot: {slot!r}")
    target, staging, previous = full_transaction_paths(slot)

    if previous.exists():
        if target.exists():
            try:
                count = verify_backup(target / UDID)
            except Exception as exc:
                # A verification error can mean keyring, dependency, I/O or password
                # trouble; it is not proof that the candidate backup is corrupt.
                # Preserve BOTH directories for diagnosis and manual recovery.
                logging.critical(
                    "Cannot verify the installed Backup-%s candidate. Preserving "
                    "%s and %s; no generation has been deleted.",
                    slot, target, previous,
                )
                raise RuntimeError(
                    f"Backup-{slot} full-swap recovery is ambiguous. Both the "
                    "installed candidate and previous generation were preserved; "
                    "resolve the verification problem before retrying."
                ) from exc
            else:
                logging.info(
                    "Recovered a completed full Backup-%s swap (%d manifest files).",
                    slot, count,
                )
                shutil.rmtree(previous)
                if staging.exists():
                    shutil.rmtree(staging)
                return count

        # Power loss after moving the old target aside but before installing staging.
        # The target is absent, so this rename restores the old generation safely.
        os.replace(previous, target)
        if staging.exists():
            shutil.rmtree(staging)
        logging.warning("Restored previous Backup-%s after an interrupted swap.", slot)
        return None

    # Staging without a previous directory means the swap never began.
    if staging.exists():
        shutil.rmtree(staging)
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
        # Both directories are on the same SSD, so rename operations stay local.
        os.replace(target, previous)
        try:
            os.replace(staging, target)
        except Exception as swap_error:
            try:
                os.replace(previous, target)
            except Exception as rollback_error:
                logging.critical(
                    "Full Backup-%s swap failed and rollback also failed. "
                    "The previous generation remains at %s; staging remains at %s.",
                    slot, previous, staging,
                )
                raise RuntimeError(
                    f"Backup-{slot} swap failed and automatic rollback failed; "
                    f"preserve {previous} and {staging} for manual recovery."
                ) from rollback_error
            raise swap_error
        # Treat cleanup as part of the commit: if it fails, leave state unchanged.
        # The next run can verify the installed generation and finish this cleanup.
        shutil.rmtree(previous)

    logging.info(
        "Offline encrypted verification passed: %d files in manifest.", file_count
    )
    return file_count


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
    args = parser.parse_args(argv)

    os.umask(0o077)
    configure_logging()
    STATE_DIR.mkdir(parents=True, exist_ok=True)

    with LOCK_FILE.open("a", encoding="utf-8") as lock_handle:
        try:
            fcntl.flock(lock_handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            logging.info("Another backup process holds the lock; skipping this tick.")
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
        now = now_local()
        due_at = parse_time(state["last_success"]) + BACKUP_INTERVAL
        if now < due_at:
            logging.info("No backup due yet; next run is due at %s.", due_at.isoformat())
            return 0

        slot, full = choose_run(state, now)
        if not SSD_MOUNT.is_mount():
            raise RuntimeError(f"Backup SSD is not mounted at {SSD_MOUNT}")

        # A dry run is read-only, including when a previous full swap needs recovery.
        if args.dry_run and full:
            _, staging_path, previous_path = full_transaction_paths(slot)
            if staging_path.exists() or previous_path.exists():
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
        completed = now_local().isoformat(timespec="seconds")
        state["last_success"] = completed
        state["last_slot"] = slot
        if full:
            state[f"last_full_{slot}"] = completed
        save_state(state)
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
