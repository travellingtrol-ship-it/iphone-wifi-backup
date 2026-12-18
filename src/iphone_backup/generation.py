"""Generation identity markers stored inside candidate backup directories."""
from __future__ import annotations

import ctypes
import json
import os
import stat
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from .durability import DurabilityError
from .models import DurabilityEvidence, Slot, VerificationEvidence


MARKER_NAME = ".iphone-backup-generation.json"
MARKER_SCHEMA_VERSION = 1
MAX_MARKER_BYTES = 64 * 1024


class GenerationError(RuntimeError):
    """Generation identity is missing, malformed or does not match intent."""


@dataclass(frozen=True)
class GenerationMarker:
    generation_uuid: str
    transaction_id: str
    slot: Slot
    device_udid: str
    backup_format: str
    tool_version: str
    created_at: datetime
    full_backup: bool | None
    parent_uuid: str | None
    verification: VerificationEvidence
    durability: DurabilityEvidence | None = None

    def __post_init__(self) -> None:
        try:
            UUID(self.generation_uuid)
            UUID(self.transaction_id)
            if self.parent_uuid is not None:
                UUID(self.parent_uuid)
        except (ValueError, TypeError, AttributeError) as exc:
            raise GenerationError("generation and transaction identities must be UUIDs") from exc
        if not isinstance(self.device_udid, str) or not self.device_udid.strip():
            raise GenerationError("device_udid is required")
        if not isinstance(self.backup_format, str) or not self.backup_format.strip():
            raise GenerationError("backup_format is required")
        if not isinstance(self.tool_version, str) or not self.tool_version.strip():
            raise GenerationError("tool_version is required")
        if not isinstance(self.created_at, datetime) or self.created_at.tzinfo is None or self.created_at.utcoffset() is None:
            raise GenerationError("created_at must be timezone-aware")
        if self.full_backup is not None and not isinstance(self.full_backup, bool):
            raise GenerationError("full_backup must be boolean or null")
        if not isinstance(self.slot, Slot):
            raise GenerationError("slot must be a Slot")
        if not isinstance(self.verification, VerificationEvidence):
            raise GenerationError("verification must be VerificationEvidence")
        if self.durability is not None and not isinstance(self.durability, DurabilityEvidence):
            raise GenerationError("durability must be DurabilityEvidence or null")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": MARKER_SCHEMA_VERSION,
            "generation_uuid": str(UUID(self.generation_uuid)),
            "transaction_id": str(UUID(self.transaction_id)),
            "slot": self.slot.value,
            "device_udid": self.device_udid,
            "backup_format": self.backup_format,
            "tool_version": self.tool_version,
            "created_at": self.created_at.astimezone(timezone.utc).isoformat(),
            "full_backup": self.full_backup,
            "parent_uuid": str(UUID(self.parent_uuid)) if self.parent_uuid else None,
            "verification": self.verification.to_dict(),
            "durability": self.durability.to_dict() if self.durability else None,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "GenerationMarker":
        allowed = {
            "schema_version", "generation_uuid", "transaction_id", "slot", "device_udid",
            "backup_format", "tool_version", "created_at", "full_backup", "parent_uuid",
            "verification", "durability",
        }
        if not isinstance(data, dict) or set(data) - allowed:
            raise GenerationError("generation marker has an invalid document shape")
        if isinstance(data.get("schema_version"), bool) or data.get("schema_version") != MARKER_SCHEMA_VERSION:
            raise GenerationError("unsupported generation marker schema")
        try:
            created = datetime.fromisoformat(data["created_at"].replace("Z", "+00:00"))
            if created.tzinfo is None or created.utcoffset() is None:
                raise GenerationError("created_at must include a timezone")
            verification_data = data["verification"]
            if not isinstance(verification_data, dict):
                raise GenerationError("verification must be an object")
            return cls(
                generation_uuid=data["generation_uuid"],
                transaction_id=data["transaction_id"],
                slot=Slot(data["slot"]),
                device_udid=data["device_udid"],
                backup_format=data["backup_format"],
                tool_version=data["tool_version"],
                created_at=created.astimezone(timezone.utc),
                full_backup=data["full_backup"],
                parent_uuid=data.get("parent_uuid"),
                verification=VerificationEvidence.from_dict(verification_data),
                durability=DurabilityEvidence.from_dict(data["durability"]) if data.get("durability") is not None else None,
            )
        except GenerationError:
            raise
        except (KeyError, ValueError, TypeError, AttributeError) as exc:
            raise GenerationError(f"invalid generation marker: {exc}") from exc


def _rename_noreplace(directory_fd: int, source: str, destination: str) -> None:
    """Atomically publish a file without overwrite and without a crash-visible hardlink."""
    libc = ctypes.CDLL(None, use_errno=True)
    renameat2 = getattr(libc, "renameat2", None)
    if renameat2 is None:
        raise GenerationError("libc renameat2 is unavailable; refusing non-atomic marker publication")
    renameat2.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    renameat2.restype = ctypes.c_int
    result = renameat2(
        directory_fd,
        os.fsencode(source),
        directory_fd,
        os.fsencode(destination),
        1,  # RENAME_NOREPLACE
    )
    if result != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), destination)


def write_marker(root: Path, marker: GenerationMarker) -> Path:
    """Create a marker through a pinned directory descriptor; never follow swapped paths."""
    root = Path(root)
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        root_info = root.lstat()
        if stat.S_ISLNK(root_info.st_mode) or not stat.S_ISDIR(root_info.st_mode):
            raise GenerationError("generation root must be a real directory")
        root_fd = os.open(root, flags)
    except GenerationError:
        raise
    except OSError as exc:
        raise GenerationError(f"cannot safely open generation root: {exc}") from exc
    temporary = f".{MARKER_NAME}.{uuid4().hex}.tmp"
    try:
        opened = os.fstat(root_fd)
        if (opened.st_dev, opened.st_ino) != (root_info.st_dev, root_info.st_ino):
            raise GenerationError("generation root changed while opening")
        try:
            os.stat(MARKER_NAME, dir_fd=root_fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise GenerationError("generation marker already exists")
        payload = (json.dumps(marker.to_dict(), sort_keys=True, separators=(",", ":")) + "\n").encode()
        if len(payload) > MAX_MARKER_BYTES:
            raise GenerationError("generation marker exceeds maximum size")
        file_fd = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0),
            0o600,
            dir_fd=root_fd,
        )
        try:
            with os.fdopen(file_fd, "wb", closefd=True) as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            _rename_noreplace(root_fd, temporary, MARKER_NAME)
            os.fsync(root_fd)
        except BaseException:
            try:
                os.unlink(temporary, dir_fd=root_fd)
            except OSError:
                pass
            raise
        return root / MARKER_NAME
    except GenerationError:
        raise
    except (OSError, DurabilityError) as exc:
        raise GenerationError(f"cannot durably write generation marker: {exc}") from exc
    finally:
        os.close(root_fd)


def read_marker(root: Path) -> GenerationMarker:
    """Read the marker through a pinned generation directory descriptor."""
    root = Path(root)
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        root_info = root.lstat()
        if stat.S_ISLNK(root_info.st_mode) or not stat.S_ISDIR(root_info.st_mode):
            raise GenerationError("generation root must be a real directory")
        root_fd = os.open(root, flags)
    except GenerationError:
        raise
    except OSError as exc:
        raise GenerationError(f"cannot safely open generation root: {exc}") from exc
    try:
        opened_root = os.fstat(root_fd)
        if (opened_root.st_dev, opened_root.st_ino) != (root_info.st_dev, root_info.st_ino):
            raise GenerationError("generation root changed while opening")
        marker_info = os.stat(MARKER_NAME, dir_fd=root_fd, follow_symlinks=False)
        if not stat.S_ISREG(marker_info.st_mode) or marker_info.st_nlink != 1:
            raise GenerationError("generation marker must be a single-link regular file")
        if marker_info.st_size > MAX_MARKER_BYTES:
            raise GenerationError("generation marker exceeds maximum size")
        marker_fd = os.open(
            MARKER_NAME,
            os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0),
            dir_fd=root_fd,
        )
        with os.fdopen(marker_fd, "rb") as stream:
            opened = os.fstat(stream.fileno())
            if (opened.st_dev, opened.st_ino) != (marker_info.st_dev, marker_info.st_ino):
                raise GenerationError("generation marker changed while opening")
            raw = stream.read(MAX_MARKER_BYTES + 1)
        if len(raw) > MAX_MARKER_BYTES:
            raise GenerationError("generation marker exceeds maximum size")
        marker = GenerationMarker.from_dict(json.loads(raw))
        final_root = os.fstat(root_fd)
        if (final_root.st_dev, final_root.st_ino) != (root_info.st_dev, root_info.st_ino):
            raise GenerationError("generation root identity changed while reading marker")
        return marker
    except GenerationError:
        raise
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise GenerationError(f"cannot read generation marker: {exc}") from exc
    finally:
        os.close(root_fd)


def require_generation(
    root: Path,
    *,
    generation_uuid: str,
    transaction_id: str,
    slot: Slot,
) -> GenerationMarker:
    marker = read_marker(root)
    if marker.generation_uuid != str(UUID(generation_uuid)):
        raise GenerationError("generation UUID does not match transaction intent")
    if marker.transaction_id != str(UUID(transaction_id)):
        raise GenerationError("generation transaction ID does not match transaction intent")
    if marker.slot is not slot:
        raise GenerationError("generation slot does not match transaction intent")
    return marker

def update_marker(
    path: Path,
    marker: GenerationMarker,
    *,
    expected_generation_uuid: str,
    expected_transaction_id: str,
    allow_identity_change: bool = False,
) -> None:
    """Atomically update marker metadata through a pinned generation directory."""
    path = Path(path)
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        before = path.lstat()
        if stat.S_ISLNK(before.st_mode) or not stat.S_ISDIR(before.st_mode):
            raise GenerationError("generation root must be a real directory")
        root_fd = os.open(path, flags)
    except GenerationError:
        raise
    except OSError as exc:
        raise GenerationError(f"cannot safely open generation root: {exc}") from exc
    temporary = f".{MARKER_NAME}.{uuid4().hex}.tmp"
    try:
        opened = os.fstat(root_fd)
        if (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino):
            raise GenerationError("generation root changed while opening")
        marker_fd = os.open(
            MARKER_NAME,
            os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0),
            dir_fd=root_fd,
        )
        try:
            info = os.fstat(marker_fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > MAX_MARKER_BYTES:
                raise GenerationError("generation marker must be a bounded single-link regular file")
            with os.fdopen(marker_fd, "rb", closefd=False) as stream:
                raw = stream.read(MAX_MARKER_BYTES + 1)
            existing = GenerationMarker.from_dict(json.loads(raw))
        finally:
            os.close(marker_fd)
        if (
            existing.generation_uuid != expected_generation_uuid
            or existing.transaction_id != expected_transaction_id
            or marker.slot is not existing.slot
            or marker.device_udid.casefold() != existing.device_udid.casefold()
            or (
                not allow_identity_change
                and (
                    marker.generation_uuid != existing.generation_uuid
                    or marker.transaction_id != existing.transaction_id
                )
            )
        ):
            raise GenerationError("generation identity or device changed before marker replacement")
        payload = (json.dumps(marker.to_dict(), sort_keys=True, separators=(",", ":")) + "\n").encode()
        temp_fd = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0),
            0o600,
            dir_fd=root_fd,
        )
        try:
            with os.fdopen(temp_fd, "wb", closefd=True) as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, MARKER_NAME, src_dir_fd=root_fd, dst_dir_fd=root_fd)
            os.fsync(root_fd)
        except BaseException:
            try:
                os.unlink(temporary, dir_fd=root_fd)
            except OSError:
                pass
            raise
    except GenerationError:
        raise
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
        raise GenerationError(f"cannot safely update generation marker: {exc}") from exc
    finally:
        os.close(root_fd)

