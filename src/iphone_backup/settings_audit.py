"""Hash-only audit of identifiable settings artifacts across verified backups.

The inventory adapter is intentionally separate: this module does not claim
that iOS exposes a universal settings-change history or record preference values.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping
from uuid import UUID

from .durability import DurabilityError, atomic_write_json, ensure_directory_path_nofollow, open_directory_nofollow


class SettingsAuditError(RuntimeError):
    """Settings audit data is malformed or cannot be persisted safely."""


_ALLOWED_PREFIXES = (
    "HomeDomain/Library/Preferences/",
    "RootDomain/Library/Preferences/",
    "HomeDomain/Library/ConfigurationProfiles/",
    "RootDomain/Library/ConfigurationProfiles/",
)
_SHA256 = re.compile(r"^[0-9a-f]{64}$")


def filter_settings_inventory(entries: Mapping[str, str]) -> dict[str, str]:
    """Keep only identifiable preference/configuration artifacts and SHA-256 hashes."""
    filtered: dict[str, str] = {}
    for raw_path, digest in entries.items():
        if not isinstance(raw_path, str) or not isinstance(digest, str):
            raise SettingsAuditError("settings inventory keys and hashes must be text")
        path = raw_path.replace("\\", "/").lstrip("/")
        if ".." in Path(path).parts:
            raise SettingsAuditError("settings inventory path traversal rejected")
        app_preferences = (
            (path.startswith("AppDomain-") or path.startswith("AppDomainGroup-"))
            and "/Library/Preferences/" in path
        )
        if not path.startswith(_ALLOWED_PREFIXES) and not app_preferences:
            continue
        if not _SHA256.fullmatch(digest):
            raise SettingsAuditError(f"invalid SHA-256 digest for {path}")
        filtered[path] = digest
    return dict(sorted(filtered.items()))


def compare_settings(
    previous: Mapping[str, str],
    current: Mapping[str, str],
) -> list[dict[str, str]]:
    changes: list[dict[str, str]] = []
    for path in sorted(set(previous) | set(current)):
        old = previous.get(path)
        new = current.get(path)
        if old == new:
            continue
        kind = "added" if old is None else "removed" if new is None else "modified"
        changes.append({
            "path": path,
            "change": kind,
            "previous_sha256": old or "",
            "current_sha256": new or "",
        })
    return changes


class SettingsAudit:
    def __init__(self, state_directory: Path):
        self.state_directory = Path(state_directory)
        self.snapshot_path = self.state_directory / "settings-snapshot.json"
        self.log_path = self.state_directory / "settings-changes.jsonl"

    def _ensure_state_directory(self) -> None:
        """Create the audit directory with a durable parent entry and no symlink traversal."""
        parent_fd = -1
        child_fd = -1
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        try:
            parent_fd = open_directory_nofollow(self.state_directory.parent)
            created = False
            try:
                os.mkdir(self.state_directory.name, mode=0o700, dir_fd=parent_fd)
                created = True
            except FileExistsError:
                pass
            child_fd = os.open(self.state_directory.name, flags, dir_fd=parent_fd)
            child_info = os.fstat(child_fd)
            if not stat.S_ISDIR(child_info.st_mode) or child_info.st_mode & 0o077:
                raise SettingsAuditError("settings audit directory must be a private mode-0700 directory")
            # Always repeat the parent barrier: a prior attempt may have
            # created or rotated the log but failed before syncing the entry.
            os.fsync(parent_fd)
        except (OSError, DurabilityError) as exc:
            raise SettingsAuditError(f"cannot create or durably open settings audit directory: {exc}") from exc
        finally:
            if child_fd >= 0:
                os.close(child_fd)
            if parent_fd >= 0:
                os.close(parent_fd)

    def _read_snapshot_document(self) -> dict | None:
        try:
            parent_fd = open_directory_nofollow(self.snapshot_path.parent)
        except OSError as exc:
            raise SettingsAuditError(f"cannot safely open settings state directory: {exc}") from exc
        try:
            try:
                info = os.stat(self.snapshot_path.name, dir_fd=parent_fd, follow_symlinks=False)
            except FileNotFoundError:
                return None
            except OSError as exc:
                raise SettingsAuditError(f"cannot inspect previous settings snapshot: {exc}") from exc
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 8 * 1024 * 1024:
                raise SettingsAuditError("previous settings snapshot is not a safe regular file")
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
            try:
                fd = os.open(self.snapshot_path.name, flags, dir_fd=parent_fd)
                with os.fdopen(fd, "rb") as stream:
                    opened = os.fstat(stream.fileno())
                    if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                        raise SettingsAuditError("settings snapshot changed while opening")
                    raw = stream.read(8 * 1024 * 1024 + 1)
            except SettingsAuditError:
                raise
            except OSError as exc:
                raise SettingsAuditError(f"cannot read previous settings snapshot: {exc}") from exc
        finally:
            os.close(parent_fd)
        if len(raw) > 8 * 1024 * 1024:
            raise SettingsAuditError("previous settings snapshot exceeds its size limit")
        try:
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict) or data.get("schema_version") != 1 or not isinstance(data.get("entries"), dict):
                raise SettingsAuditError("previous settings snapshot has an unsupported schema")
            return data
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SettingsAuditError(f"previous settings snapshot is unreadable: {exc}") from exc

    def _read_previous(self) -> dict[str, str]:
        data = self._read_snapshot_document()
        if data is None:
            return {}
        return filter_settings_inventory(data["entries"])

    MAX_LOG_SEGMENT_BYTES = 32 * 1024 * 1024
    MAX_ARCHIVE_SEGMENTS = 12

    def _append_log(self, record: dict) -> None:
        parent_fd = -1
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
        payload = (json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n").encode()
        if len(payload) > self.MAX_LOG_SEGMENT_BYTES:
            raise SettingsAuditError("one settings audit record exceeds the maximum segment size")
        try:
            parent_fd = ensure_directory_path_nofollow(self.state_directory)
            current_size = 0
            try:
                current_info = os.stat(self.log_path.name, dir_fd=parent_fd, follow_symlinks=False)
            except FileNotFoundError:
                current_info = None
            if current_info is not None:
                if not stat.S_ISREG(current_info.st_mode) or current_info.st_nlink != 1:
                    raise SettingsAuditError("settings audit log must be a single-link regular file")
                current_size = current_info.st_size
                if current_size > self.MAX_LOG_SEGMENT_BYTES:
                    raise SettingsAuditError("current settings audit segment exceeds its size limit")

            if current_size + len(payload) > self.MAX_LOG_SEGMENT_BYTES:
                archive_numbers = []
                for name in os.listdir(parent_fd):
                    match = re.fullmatch(r"settings-changes-(\d{8})\.jsonl", name)
                    if match:
                        archive_numbers.append(int(match.group(1)))
                archive_name = f"settings-changes-{max(archive_numbers, default=0) + 1:08d}.jsonl"
                if current_info is not None:
                    try:
                        os.stat(archive_name, dir_fd=parent_fd, follow_symlinks=False)
                    except FileNotFoundError:
                        pass
                    else:
                        raise SettingsAuditError("settings audit archive name already exists")
                    os.rename(
                        self.log_path.name,
                        archive_name,
                        src_dir_fd=parent_fd,
                        dst_dir_fd=parent_fd,
                    )
                    os.fsync(parent_fd)
                    archives = []
                    for name in os.listdir(parent_fd):
                        match = re.fullmatch(r"settings-changes-(\d{8})\.jsonl", name)
                        if match:
                            archives.append((int(match.group(1)), name))
                    for _number, old_name in sorted(archives)[:-self.MAX_ARCHIVE_SEGMENTS]:
                        old_info = os.stat(old_name, dir_fd=parent_fd, follow_symlinks=False)
                        if not stat.S_ISREG(old_info.st_mode) or old_info.st_nlink != 1:
                            raise SettingsAuditError("old settings audit segment is unsafe; refusing retention cleanup")
                        os.unlink(old_name, dir_fd=parent_fd)
                    os.fsync(parent_fd)
                current_info = None
                current_size = 0

            created = current_info is None
            fd = os.open(self.log_path.name, flags, 0o600, dir_fd=parent_fd)
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise SettingsAuditError("settings audit log must be a single-link regular file")
                if info.st_size + len(payload) > self.MAX_LOG_SEGMENT_BYTES:
                    raise SettingsAuditError("settings audit segment admission check failed")
                view = memoryview(payload)
                while view:
                    written = os.write(fd, view)
                    if written <= 0:
                        raise OSError("short write while appending settings audit record")
                    view = view[written:]
                os.fsync(fd)
            finally:
                os.close(fd)
            # The log entry or an earlier append may have been visible even
            # when a previous parent barrier failed. Repeat the barrier always.
            os.fsync(parent_fd)
        except SettingsAuditError:
            raise
        except (OSError, ValueError, DurabilityError) as exc:
            raise SettingsAuditError(f"cannot append settings audit log: {exc}") from exc
        finally:
            if parent_fd >= 0:
                os.close(parent_fd)

    def _read_log_file(self, parent_fd: int, name: str, *, repair_tail: bool) -> list[dict]:
        try:
            info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            return []
        except OSError as exc:
            raise SettingsAuditError(f"cannot inspect settings audit segment {name}: {exc}") from exc
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_size > self.MAX_LOG_SEGMENT_BYTES
        ):
            raise SettingsAuditError(f"settings audit segment is not a safe bounded regular file: {name}")
        # Open read/write so a retry can re-establish file durability before
        # trusting a record whose earlier append may have failed at fsync().
        flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        try:
            fd = os.open(name, flags, dir_fd=parent_fd)
            with os.fdopen(fd, "rb") as stream:
                opened = os.fstat(stream.fileno())
                if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                    raise SettingsAuditError(f"settings audit segment changed while opening: {name}")
                raw = stream.read(self.MAX_LOG_SEGMENT_BYTES + 1)
                if repair_tail:
                    # Only the live append log may need a durability retry.
                    # Archived segments were fsynced before atomic rotation.
                    os.fsync(stream.fileno())
        except SettingsAuditError:
            raise
        except OSError as exc:
            raise SettingsAuditError(f"cannot read settings audit segment {name}: {exc}") from exc
        if len(raw) > self.MAX_LOG_SEGMENT_BYTES:
            raise SettingsAuditError(f"settings audit segment exceeds its size limit: {name}")
        if raw and not raw.endswith(b"\n"):
            if not repair_tail:
                raise SettingsAuditError(f"archived settings audit segment has an incomplete record: {name}")
            last_complete = raw.rfind(b"\n") + 1
            write_flags = os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
            try:
                write_fd = os.open(name, write_flags, dir_fd=parent_fd)
                try:
                    current = os.fstat(write_fd)
                    if (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino):
                        raise SettingsAuditError(f"settings audit segment changed before tail repair: {name}")
                    os.ftruncate(write_fd, last_complete)
                    os.fsync(write_fd)
                finally:
                    os.close(write_fd)
            except SettingsAuditError:
                raise
            except OSError as exc:
                raise SettingsAuditError(f"cannot repair incomplete audit log tail: {exc}") from exc
            raw = raw[:last_complete]
        records: list[dict] = []
        try:
            for line in raw.splitlines():
                if not line:
                    continue
                record = json.loads(line.decode("utf-8"))
                if not isinstance(record, dict):
                    raise ValueError("record is not an object")
                records.append(record)
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            raise SettingsAuditError(f"settings audit segment contains a malformed complete record: {name}") from exc
        return records

    def _read_log_records(self) -> list[dict]:
        try:
            parent_fd = open_directory_nofollow(self.log_path.parent)
        except OSError as exc:
            raise SettingsAuditError(f"cannot safely open settings log directory: {exc}") from exc
        try:
            try:
                names = os.listdir(parent_fd)
            except OSError as exc:
                raise SettingsAuditError(f"cannot list settings audit segments: {exc}") from exc
            archives = []
            for name in names:
                match = re.fullmatch(r"settings-changes-(\d{8})\.jsonl", name)
                if match:
                    archives.append((int(match.group(1)), name))
            records: list[dict] = []
            for _, name in sorted(archives)[-3:]:
                records.extend(self._read_log_file(parent_fd, name, repair_tail=False))
            records.extend(self._read_log_file(parent_fd, self.log_path.name, repair_tail=True))
            # Re-establish directory-entry durability as well: an earlier
            # append may have created or rotated a segment before fsync failed.
            try:
                os.fsync(parent_fd)
            except OSError as exc:
                raise SettingsAuditError(f"cannot sync settings audit directory: {exc}") from exc
            return records
        finally:
            os.close(parent_fd)

    def _record_for_generation(self, generation_uuid: str) -> dict | None:
        matches = [
            record for record in self._read_log_records()
            if record.get("generation_uuid") == generation_uuid
        ]
        if len(matches) > 1:
            raise SettingsAuditError("generation UUID appears more than once in settings audit log")
        if not matches:
            return None
        record = matches[0]
        if record.get("status") == "incomplete":
            failure_reason = record.get("failure_reason", record.get("error_type"))
            if (
                record.get("schema_version") != 1
                or not isinstance(failure_reason, str)
                or not failure_reason.strip()
                or not isinstance(record.get("captured_at"), str)
            ):
                raise SettingsAuditError("incomplete settings audit record has an invalid schema or failure reason")
        return record

    def _reconcile_snapshot_from_log(self) -> None:
        records = self._read_log_records()
        complete_records = [
            record for record in records if record.get("status", "complete") == "complete"
        ]
        if not complete_records:
            return
        latest = complete_records[-1]
        entries = latest.get("current_entries")
        generation_uuid = latest.get("generation_uuid")
        captured_at = latest.get("captured_at")
        changes = latest.get("changes")
        if (
            latest.get("schema_version") != 1
            or not isinstance(entries, dict)
            or not isinstance(generation_uuid, str)
            or not isinstance(captured_at, str)
            or not isinstance(changes, list)
            or not all(isinstance(item, dict) for item in changes)
        ):
            raise SettingsAuditError("latest settings audit record has an invalid schema")
        try:
            parsed_capture = datetime.fromisoformat(captured_at.replace("Z", "+00:00"))
        except ValueError as exc:
            raise SettingsAuditError("latest settings audit timestamp is invalid") from exc
        if parsed_capture.tzinfo is None or parsed_capture.utcoffset() is None:
            raise SettingsAuditError("latest settings audit timestamp must include a timezone")
        try:
            generation_uuid = str(UUID(generation_uuid))
            entries = filter_settings_inventory(entries)
        except (ValueError, SettingsAuditError):
            raise SettingsAuditError("latest settings audit record cannot repair its snapshot")
        try:
            snapshot = self._read_snapshot_document()
        except SettingsAuditError as exc:
            raise SettingsAuditError(f"cannot inspect settings snapshot during reconciliation: {exc}") from exc
        if (isinstance(snapshot, dict)
                and snapshot.get("generation_uuid") == generation_uuid
                and snapshot.get("entries") == entries):
            return
        snapshot_document = {
            "schema_version": 1,
            "captured_at": latest.get("captured_at"),
            "generation_uuid": generation_uuid,
            "entries": entries,
        }
        snapshot_payload = json.dumps(snapshot_document, sort_keys=True, separators=(",", ":")).encode("utf-8")
        # A legacy oversized complete record must not make every later backup
        # unrecoverable. Keep the last known-good snapshot; the next capture
        # can compare against it and publish a bounded replacement.
        if len(snapshot_payload) + 1 > 8 * 1024 * 1024:
            return
        try:
            atomic_write_json(self.snapshot_path, snapshot_document, mode=0o600)
        except (OSError, DurabilityError) as exc:
            raise SettingsAuditError(f"cannot reconcile settings snapshot from audit log: {exc}") from exc

    def record_for_generation(self, generation_uuid: str) -> dict | None:
        try:
            generation_uuid = str(UUID(generation_uuid))
        except ValueError as exc:
            raise SettingsAuditError("generation_uuid must be a UUID") from exc
        self._ensure_state_directory()
        return self._record_for_generation(generation_uuid)

    def capture_failure(
        self,
        *,
        generation_uuid: str,
        slot: str,
        captured_at: datetime,
        error_type: str,
    ) -> None:
        """Record an incomplete supplemental audit without blocking later backups."""
        try:
            generation_uuid = str(UUID(generation_uuid))
        except ValueError as exc:
            raise SettingsAuditError("generation_uuid must be a UUID") from exc
        if captured_at.tzinfo is None or captured_at.utcoffset() is None:
            raise SettingsAuditError("captured_at must be timezone-aware")
        self._ensure_state_directory()
        existing = self._record_for_generation(generation_uuid)
        if existing is not None:
            return
        self._append_log({
            "schema_version": 1,
            "status": "incomplete",
            "captured_at": captured_at.astimezone(timezone.utc).isoformat(),
            "generation_uuid": generation_uuid,
            "slot": slot,
            "baseline": False,
            "change_count": 0,
            "changes": [],
            "current_entries": {},
            "error_type": error_type[:80],
            "failure_reason": error_type[:160],
        })

    def capture(
        self,
        entries: Mapping[str, str],
        *,
        generation_uuid: str,
        captured_at: datetime | None = None,
    ) -> list[dict[str, str]]:
        try:
            generation_uuid = str(UUID(generation_uuid))
        except ValueError as exc:
            raise SettingsAuditError("generation_uuid must be a UUID") from exc
        captured_at = captured_at or datetime.now(timezone.utc)
        if captured_at.tzinfo is None or captured_at.utcoffset() is None:
            raise SettingsAuditError("captured_at must be timezone-aware")
        current = filter_settings_inventory(entries)
        self._ensure_state_directory()
        self._reconcile_snapshot_from_log()
        has_previous = self.snapshot_path.exists()
        previous = self._read_previous()
        changes = compare_settings(previous, current) if has_previous else []
        existing = self._record_for_generation(generation_uuid)
        if existing is not None:
            if existing.get("status", "complete") == "incomplete":
                return []
            logged_entries = existing.get("current_entries")
            if not isinstance(logged_entries, dict):
                raise SettingsAuditError("existing generation audit record has no valid inventory")
            try:
                logged_entries = filter_settings_inventory(logged_entries)
            except SettingsAuditError as exc:
                raise SettingsAuditError("existing generation audit inventory is invalid") from exc
            if logged_entries != current:
                raise SettingsAuditError("generation UUID was already audited with a different inventory")
            self._reconcile_snapshot_from_log()
            logged_changes = existing.get("changes")
            if (existing.get("schema_version") != 1
                    or not isinstance(existing.get("captured_at"), str)
                    or not isinstance(logged_changes, list)
                    or not all(isinstance(item, dict) for item in logged_changes)):
                raise SettingsAuditError("existing generation audit record has invalid schema or changes")
            return logged_changes

        record = {
            "schema_version": 1,
            "captured_at": captured_at.astimezone(timezone.utc).isoformat(),
            "generation_uuid": generation_uuid,
            "baseline": not has_previous,
            "change_count": len(changes),
            "changes": changes,
            "current_entries": current,
        }
        snapshot_document = {
            "schema_version": 1,
            "captured_at": record["captured_at"],
            "generation_uuid": generation_uuid,
            "entries": current,
        }
        snapshot_payload = json.dumps(snapshot_document, sort_keys=True, separators=(",", ":")).encode("utf-8")
        record_payload = (
            json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n"
        ).encode("utf-8")
        if len(snapshot_payload) + 1 > 8 * 1024 * 1024 or len(record_payload) > self.MAX_LOG_SEGMENT_BYTES:
            reason = (
                "settings snapshot exceeds the 8 MiB limit"
                if len(snapshot_payload) + 1 > 8 * 1024 * 1024
                else "settings audit record exceeds the 32 MiB segment limit"
            )
            # Supplemental audit is explicitly incomplete, not a blocker for
            # the already-committed encrypted backup or future scheduled runs.
            self._append_log({
                "schema_version": 1,
                "status": "incomplete",
                "captured_at": record["captured_at"],
                "generation_uuid": generation_uuid,
                "slot": "",
                "baseline": False,
                "change_count": 0,
                "changes": [],
                "current_entries": {},
                "error_type": "SettingsAuditSizeLimit",
                "failure_reason": reason,
            })
            return []
        self._append_log(record)
        try:
            atomic_write_json(self.snapshot_path, snapshot_document, mode=0o600)
        except (OSError, DurabilityError) as exc:
            raise SettingsAuditError(f"cannot persist settings snapshot: {exc}") from exc
        return changes
