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

from .durability import atomic_write_json, fsync_directory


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

    def _read_previous(self) -> dict[str, str]:
        try:
            info = self.snapshot_path.lstat()
        except FileNotFoundError:
            return {}
        except OSError as exc:
            raise SettingsAuditError(f"cannot inspect previous settings snapshot: {exc}") from exc
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 8 * 1024 * 1024:
            raise SettingsAuditError("previous settings snapshot is not a safe regular file")
        try:
            data = json.loads(self.snapshot_path.read_text(encoding="utf-8"))
            if data.get("schema_version") != 1 or not isinstance(data.get("entries"), dict):
                raise SettingsAuditError("previous settings snapshot has an unsupported schema")
            return filter_settings_inventory(data["entries"])
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, AttributeError) as exc:
            raise SettingsAuditError(f"previous settings snapshot is unreadable: {exc}") from exc

    def _append_log(self, record: dict) -> None:
        self.state_directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        created = False
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            try:
                self.log_path.lstat()
            except FileNotFoundError:
                created = True
            fd = os.open(self.log_path, flags, 0o600)
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise SettingsAuditError("settings audit log must be a single-link regular file")
                payload = (json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n").encode()
                view = memoryview(payload)
                while view:
                    written = os.write(fd, view)
                    view = view[written:]
                os.fsync(fd)
            finally:
                os.close(fd)
            if created:
                fsync_directory(self.state_directory)
        except (OSError, ValueError) as exc:
            raise SettingsAuditError(f"cannot append settings audit log: {exc}") from exc


    def _log_contains_generation(self, generation_uuid: str) -> bool:
        try:
            info = self.log_path.lstat()
        except FileNotFoundError:
            return False
        except OSError as exc:
            raise SettingsAuditError(f"cannot inspect settings audit log: {exc}") from exc
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 32 * 1024 * 1024:
            raise SettingsAuditError("settings audit log is not a safe regular file")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        try:
            fd = os.open(self.log_path, flags)
            with os.fdopen(fd, "r", encoding="utf-8") as stream:
                for line in stream:
                    record = json.loads(line)
                    if record.get("generation_uuid") == generation_uuid:
                        return True
            return False
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, AttributeError) as exc:
            raise SettingsAuditError(f"settings audit log is unreadable: {exc}") from exc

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
        has_previous = self.snapshot_path.exists()
        previous = self._read_previous()
        changes = compare_settings(previous, current) if has_previous else []
        record = {
            "schema_version": 1,
            "captured_at": captured_at.astimezone(timezone.utc).isoformat(),
            "generation_uuid": generation_uuid,
            "baseline": not has_previous,
            "change_count": len(changes),
            "changes": changes,
        }
        if not self._log_contains_generation(generation_uuid):
            self._append_log(record)
        atomic_write_json(self.snapshot_path, {
            "schema_version": 1,
            "captured_at": record["captured_at"],
            "generation_uuid": generation_uuid,
            "entries": current,
        }, mode=0o600)
        return changes
