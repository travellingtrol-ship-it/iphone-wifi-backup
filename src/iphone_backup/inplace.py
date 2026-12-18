"""Durable journal and on-SSD marker for in-place A/B slot refreshes."""
from __future__ import annotations

import json
import os
import stat
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import UUID

from .durability import DurabilityError, atomic_write_json, open_directory_nofollow


IN_PROGRESS_MARKER_NAME = ".iphone-backup-in-progress.json"
IN_PLACE_JOURNAL_NAME = "in-place-transaction.json"
MAX_IN_PLACE_JOURNAL_BYTES = 64 * 1024
PHASES = {
    "PREPARING",
    "WRITING",
    "VERIFYING",
    "MARKER_COMMITTED",
    "STATE_COMMITTED",
    "FAILED",
    "NEEDS_OPERATOR",
}


class InPlaceError(RuntimeError):
    """An in-place generation update cannot safely proceed or recover."""


@dataclass(frozen=True)
class InPlaceRecord:
    transaction_id: str
    target_slot: str
    anchor_slot: str | None
    device_udid: str
    target_path: str
    anchor_path: str | None
    previous_generation_uuid: str | None
    candidate_generation_uuid: str
    full_backup: bool
    phase: str
    started_at: datetime
    writer_pgid: int | None = None
    writer_boot_id: str | None = None
    error: str | None = None

    def __post_init__(self) -> None:
        try:
            UUID(self.transaction_id)
            UUID(self.candidate_generation_uuid)
            if self.previous_generation_uuid is not None:
                UUID(self.previous_generation_uuid)
        except (ValueError, TypeError, AttributeError) as exc:
            raise InPlaceError("in-place transaction identities must be UUIDs") from exc
        if self.target_slot not in {"A", "B"}:
            raise InPlaceError("target slot must be A or B")
        if self.anchor_slot not in {None, "A", "B"}:
            raise InPlaceError("anchor slot must be A, B or null")
        if self.anchor_slot == self.target_slot:
            raise InPlaceError("protected anchor and target slot must differ")
        if (self.anchor_slot is None) != (self.anchor_path is None):
            raise InPlaceError("anchor slot and path must either both exist or both be null")
        if not self.full_backup and (self.anchor_slot is None or self.previous_generation_uuid is None):
            raise InPlaceError("incremental updates require a protected anchor and previous generation")
        if not isinstance(self.device_udid, str) or not self.device_udid.strip():
            raise InPlaceError("device UDID is required")
        if not Path(self.target_path).is_absolute():
            raise InPlaceError("target path must be absolute")
        if self.anchor_path is not None and not Path(self.anchor_path).is_absolute():
            raise InPlaceError("anchor path must be absolute")
        if self.phase not in PHASES:
            raise InPlaceError("in-place transaction phase is invalid")
        if not isinstance(self.full_backup, bool):
            raise InPlaceError("full_backup must be boolean")
        if not isinstance(self.started_at, datetime) or self.started_at.tzinfo is None or self.started_at.utcoffset() is None:
            raise InPlaceError("started_at must be timezone-aware")
        if self.writer_pgid is not None and (
            isinstance(self.writer_pgid, bool) or not isinstance(self.writer_pgid, int) or self.writer_pgid <= 0
        ):
            raise InPlaceError("writer process-group ID must be positive or null")
        if self.writer_boot_id is not None and not isinstance(self.writer_boot_id, str):
            raise InPlaceError("writer boot ID must be text or null")
        if self.error is not None and not isinstance(self.error, str):
            raise InPlaceError("error must be text or null")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "transaction_id": str(UUID(self.transaction_id)),
            "target_slot": self.target_slot,
            "anchor_slot": self.anchor_slot,
            "device_udid": self.device_udid,
            "target_path": self.target_path,
            "anchor_path": self.anchor_path,
            "previous_generation_uuid": (
                str(UUID(self.previous_generation_uuid)) if self.previous_generation_uuid else None
            ),
            "candidate_generation_uuid": str(UUID(self.candidate_generation_uuid)),
            "full_backup": self.full_backup,
            "phase": self.phase,
            "started_at": self.started_at.astimezone(timezone.utc).isoformat(),
            "writer_pgid": self.writer_pgid,
            "writer_boot_id": self.writer_boot_id,
            "error": self.error,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "InPlaceRecord":
        allowed = {
            "schema_version", "transaction_id", "target_slot", "anchor_slot",
            "device_udid", "target_path", "anchor_path", "previous_generation_uuid",
            "candidate_generation_uuid", "full_backup", "phase", "started_at",
            "writer_pgid", "writer_boot_id", "error",
        }
        if not isinstance(data, dict) or set(data) != allowed or data.get("schema_version") != 1:
            raise InPlaceError("in-place journal has an unsupported schema or document shape")
        try:
            started_at = datetime.fromisoformat(str(data["started_at"]).replace("Z", "+00:00"))
            return cls(
                transaction_id=data["transaction_id"],
                target_slot=data["target_slot"],
                anchor_slot=data["anchor_slot"],
                device_udid=data["device_udid"],
                target_path=data["target_path"],
                anchor_path=data["anchor_path"],
                previous_generation_uuid=data["previous_generation_uuid"],
                candidate_generation_uuid=data["candidate_generation_uuid"],
                full_backup=data["full_backup"],
                phase=data["phase"],
                started_at=started_at,
                writer_pgid=data["writer_pgid"],
                writer_boot_id=data["writer_boot_id"],
                error=data["error"],
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise InPlaceError("in-place journal fields are malformed") from exc


class InPlaceJournalStore:
    """Single-writer, no-follow journal on the internal state filesystem."""

    def __init__(self, path: Path):
        self.path = Path(path)

    def load(self) -> InPlaceRecord | None:
        try:
            parent_fd = open_directory_nofollow(self.path.parent)
        except (OSError, DurabilityError) as exc:
            raise InPlaceError("cannot safely open in-place journal directory") from exc
        try:
            try:
                info = os.stat(self.path.name, dir_fd=parent_fd, follow_symlinks=False)
            except FileNotFoundError:
                return None
            except OSError as exc:
                raise InPlaceError("cannot inspect in-place journal") from exc
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > MAX_IN_PLACE_JOURNAL_BYTES:
                raise InPlaceError("in-place journal must be a bounded single-link regular file")
            fd = os.open(
                self.path.name,
                os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0),
                dir_fd=parent_fd,
            )
            with os.fdopen(fd, "rb") as stream:
                opened = os.fstat(stream.fileno())
                if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                    raise InPlaceError("in-place journal changed while opening")
                raw = stream.read(MAX_IN_PLACE_JOURNAL_BYTES + 1)
            if len(raw) > MAX_IN_PLACE_JOURNAL_BYTES:
                raise InPlaceError("in-place journal exceeds its size limit")
        except InPlaceError:
            raise
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise InPlaceError("cannot safely read in-place journal") from exc
        finally:
            os.close(parent_fd)
        try:
            return InPlaceRecord.from_dict(json.loads(raw))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise InPlaceError("in-place journal is not valid JSON") from exc

    def save(self, record: InPlaceRecord) -> None:
        try:
            atomic_write_json(self.path, record.to_dict(), mode=0o600)
        except (OSError, DurabilityError) as exc:
            raise InPlaceError("cannot durably write in-place journal") from exc

    def clear(self) -> None:
        try:
            parent_fd = open_directory_nofollow(self.path.parent)
        except (OSError, DurabilityError) as exc:
            raise InPlaceError("cannot safely open in-place journal directory for removal") from exc
        try:
            try:
                info = os.stat(self.path.name, dir_fd=parent_fd, follow_symlinks=False)
            except FileNotFoundError:
                os.fsync(parent_fd)
                return
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise InPlaceError("refusing to remove unsafe in-place journal")
            os.unlink(self.path.name, dir_fd=parent_fd)
            os.fsync(parent_fd)
        except InPlaceError:
            raise
        except OSError as exc:
            raise InPlaceError("cannot durably remove in-place journal") from exc
        finally:
            os.close(parent_fd)


def write_in_progress_marker(slot_root: Path, record: InPlaceRecord) -> None:
    """Durably make the target slot unavailable to restore and external verification."""
    payload = {
        "schema_version": 1,
        "transaction_id": record.transaction_id,
        "candidate_generation_uuid": record.candidate_generation_uuid,
        "target_slot": record.target_slot,
        "device_udid": record.device_udid,
        "started_at": record.started_at.astimezone(timezone.utc).isoformat(),
        "full_backup": record.full_backup,
    }
    try:
        atomic_write_json(Path(slot_root) / IN_PROGRESS_MARKER_NAME, payload, mode=0o600)
    except (OSError, DurabilityError) as exc:
        raise InPlaceError("cannot durably mark target generation as in progress") from exc


def remove_in_progress_marker(slot_root: Path) -> None:
    """Remove the restore-blocking marker only after scheduler state is durable."""
    slot_root = Path(slot_root)
    try:
        directory_fd = open_directory_nofollow(slot_root)
    except (OSError, DurabilityError) as exc:
        raise InPlaceError("cannot safely open target slot to clear update marker") from exc
    try:
        try:
            info = os.stat(IN_PROGRESS_MARKER_NAME, dir_fd=directory_fd, follow_symlinks=False)
        except FileNotFoundError:
            os.fsync(directory_fd)
            return
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise InPlaceError("in-progress marker is not a single-link regular file")
        os.unlink(IN_PROGRESS_MARKER_NAME, dir_fd=directory_fd)
        os.fsync(directory_fd)
    except InPlaceError:
        raise
    except OSError as exc:
        raise InPlaceError("cannot durably clear target update marker") from exc
    finally:
        os.close(directory_fd)
