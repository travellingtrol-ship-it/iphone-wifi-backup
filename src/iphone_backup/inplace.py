"""Durable journal and on-SSD marker for in-place A/B slot refreshes."""
from __future__ import annotations

import json
import os
import stat
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from enum import StrEnum
from pathlib import Path
from typing import Any

from .models import Slot
from .backup_tool import BackupToolConfig, PymobiledeviceBackupTool, BackupToolError, ShutdownIncompleteError
from uuid import UUID, uuid4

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



class TargetSlotDisposition(StrEnum):
    EMPTY = "empty"
    VERIFIED = "verified"
    REBUILD_REQUIRED = "rebuild_required"


@dataclass(frozen=True)
class TargetSlotStatus:
    disposition: TargetSlotDisposition
    marker: Any | None = None
    reason: str | None = None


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


class InPlaceBackupUpdater:
    """Refresh only the older A/B slot; the latest verified slot remains untouched."""

    def __init__(
        self,
        config,
        storage_guard,
        state_store,
        verifier,
        *,
        free_space_probe,
        logger,
        settings_inventory_callback=None,
    ):
        self.config = config
        self.storage_guard = storage_guard
        self.state_store = state_store
        self.verifier = verifier
        self.free_space_probe = free_space_probe
        self.logger = logger
        self.settings_inventory_callback = settings_inventory_callback
        self.last_settings_inventory = None
        self.last_settings_inventory_error = None
        self.journal = InPlaceJournalStore(config.state_directory / IN_PLACE_JOURNAL_NAME)
        self.last_committed_marker = None
        self.last_committed_path = None

    def _slot_root(self, slot: str) -> Path:
        return self.config.backup_root / f"Backup-{slot}"

    def _device_path(self, slot: str) -> Path:
        from .storage import resolve_device_backup_path
        slot_root = self._slot_root(slot)
        return resolve_device_backup_path(self.config.backup_root, slot_root, self.config.device_udid)

    @staticmethod
    def _path_exists(path: Path) -> bool:
        try:
            path.lstat()
            return True
        except FileNotFoundError:
            return False

    @staticmethod
    def _info_signature(path: Path):
        info_path = path / "Info.plist"
        try:
            info = info_path.lstat()
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise InPlaceError("backup Info.plist must be a single-link regular file")
        return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)

    def _verify_generation(self, path: Path, slot: str):
        from .generation import GenerationError, read_marker
        marker = read_marker(path)
        if marker.slot.value != slot or marker.device_udid.casefold() != self.config.device_udid.casefold():
            raise InPlaceError("generation marker does not identify the expected slot and iPhone")
        if marker.durability is None:
            raise InPlaceError("generation has no recorded filesystem durability evidence")
        evidence = self.verifier.verify(path)
        if evidence.level.value not in {"payload_audit", "physical_restore"}:
            raise InPlaceError("generation does not meet the payload-audit verification level")
        return marker

    def _read_target_marker(self, path: Path, slot: str) -> TargetSlotStatus:
        """Distinguish an empty slot from a present generation that must be rebuilt."""
        from .generation import read_marker
        from .models import VerificationLevel

        if not self._path_exists(path):
            return TargetSlotStatus(TargetSlotDisposition.EMPTY)
        if path.is_symlink() or not path.is_dir():
            raise InPlaceError("inactive A/B target is not a real directory; refusing overwrite")
        try:
            with os.scandir(path) as entries:
                has_entries = next(entries, None) is not None
        except OSError as exc:
            raise InPlaceError("cannot safely inspect inactive A/B target") from exc
        if not has_entries:
            return TargetSlotStatus(TargetSlotDisposition.EMPTY, reason="target directory is empty")

        try:
            marker = read_marker(path)
        except Exception as exc:
            raise InPlaceError(
                "inactive A/B target contains data but has no valid generation marker; operator review is required"
            ) from exc
        if marker.slot.value != slot or marker.device_udid.casefold() != self.config.device_udid.casefold():
            raise InPlaceError("inactive A/B generation marker identifies a different slot or iPhone")
        if (
            marker.durability is None
            or marker.verification is None
            or marker.verification.level not in {
                VerificationLevel.PAYLOAD_AUDIT,
                VerificationLevel.PHYSICAL_RESTORE,
            }
        ):
            return TargetSlotStatus(
                TargetSlotDisposition.REBUILD_REQUIRED,
                marker=marker,
                reason="existing generation lacks payload-audit or durability evidence",
            )
        self.storage_guard.validate_path_on_mount(path)
        return TargetSlotStatus(TargetSlotDisposition.VERIFIED, marker=marker)

    def _verify_candidate(self, path: Path, *, allow_in_progress: bool):
        verify_with_inventory = getattr(self.verifier, "verify_with_inventory", None)
        if self.settings_inventory_callback is None or not callable(verify_with_inventory):
            return self.verifier.verify(path, allow_in_progress=allow_in_progress), None, None
        return verify_with_inventory(
            path,
            allow_in_progress=allow_in_progress,
            inventory_callback=self.settings_inventory_callback,
        )

    def _validate_anchor(self, record: InPlaceRecord) -> None:
        if record.anchor_path is None:
            return
        from .durability import validate_tree
        anchor = Path(record.anchor_path)
        try:
            self.storage_guard.validate()
            self.storage_guard.validate_path_on_mount(anchor)
            self._verify_generation(anchor, record.anchor_slot)
            # This read-only descriptor walk rejects hardlinks, symlinks,
            # special files and nested mount boundaries. The anchor's durable
            # marker was committed with a full fsync+syncfs barrier previously;
            # re-fsyncing every payload on each run would add needless I/O.
            validate_tree(anchor)
        except Exception as exc:
            raise InPlaceError(f"protected recovery anchor is unavailable or unsafe: {type(exc).__name__}") from exc

    def _writer_group_exists(self, record: InPlaceRecord) -> bool:
        if record.writer_pgid is None:
            return False
        from .transaction import current_boot_id
        observed_boot = current_boot_id()
        if record.writer_boot_id and observed_boot and record.writer_boot_id != observed_boot:
            return False
        try:
            os.killpg(record.writer_pgid, 0)
            return True
        except ProcessLookupError:
            return False
        except OSError:
            # Permission errors are ambiguous; fail closed as still running.
            return True

    def _mark_needs_operator(self, record: InPlaceRecord, reason: str) -> str:
        self.journal.save(replace(record, phase="NEEDS_OPERATOR", error=reason))
        self.logger.critical("in-place backup transaction %s requires operator resolution: %s", record.transaction_id, reason)
        return "needs-operator"

    def recover(self) -> str | None:
        """Reconcile journal, writer process group and generation identity after restart."""
        record = self.journal.load()
        if record is None:
            for slot in ("A", "B"):
                marker_path = self._slot_root(slot) / IN_PROGRESS_MARKER_NAME
                if self._path_exists(marker_path):
                    return "dirty"
            return None
        if record.phase == "NEEDS_OPERATOR":
            return "needs-operator"
        if self._writer_group_exists(record):
            return "writer-still-running"

        target = Path(record.target_path)
        try:
            marker = __import__("iphone_backup.generation", fromlist=["read_marker"]).read_marker(target)
        except Exception:
            marker = None
        if (
            marker is not None
            and marker.transaction_id == record.transaction_id
            and marker.generation_uuid == record.candidate_generation_uuid
            and record.phase in {"MARKER_COMMITTED", "STATE_COMMITTED", "VERIFYING", "WRITING"}
        ):
            try:
                self._finalize(record, marker, revalidate=True)
                return "committed"
            except InPlaceError as exc:
                return self._mark_needs_operator(record, str(exc))

        try:
            self._validate_anchor(record)
        except InPlaceError as exc:
            return self._mark_needs_operator(record, str(exc))

        failed = replace(
            record,
            phase="FAILED",
            writer_pgid=None,
            writer_boot_id=None,
            error=record.error or "writer stopped before a verifiable generation marker was committed",
        )
        self.journal.save(failed)
        return "dirty"

    def _commit_scheduler(self, record: InPlaceRecord, marker) -> None:
        from dataclasses import replace as dc_replace
        from .models import PendingSettingsAudit, PersistentState
        from .state_store import StateStoreError

        now = marker.created_at

        def commit(state):
            scheduler = state.scheduler
            if scheduler.last_slot == record.target_slot and scheduler.last_success_at is not None:
                if scheduler.last_success_at >= record.started_at:
                    return state
                raise InPlaceError("scheduler points at target slot with an older commit timestamp")
            if record.anchor_slot is None:
                if scheduler.last_success_at is not None:
                    raise InPlaceError("scheduler acquired a successful backup during initial A/B bootstrap")
            elif scheduler.last_slot != record.anchor_slot:
                raise InPlaceError("scheduler latest-slot identity conflicts with in-place transaction journal")
            updated_scheduler = dc_replace(
                scheduler,
                last_success_at=now,
                last_slot=Slot(record.target_slot),
                pending_slot=None,
                last_full_a_at=now if record.full_backup and record.target_slot == "A" else scheduler.last_full_a_at,
                last_full_b_at=now if record.full_backup and record.target_slot == "B" else scheduler.last_full_b_at,
            )
            pending = state.pending_settings_audit or PendingSettingsAudit(
                generation_uuid=marker.generation_uuid,
                active_path=record.target_path,
                device_udid=record.device_udid,
                captured_at=now,
            )
            return dc_replace(state, scheduler=updated_scheduler, pending_settings_audit=pending)

        try:
            self.state_store.update(commit)
        except (StateStoreError, InPlaceError):
            raise
        except Exception as exc:
            raise InPlaceError("cannot durably commit in-place scheduler state") from exc

    def _finalize(self, record: InPlaceRecord, marker, *, revalidate: bool) -> None:
        from .durability import durable_candidate
        from .generation import update_marker
        from .models import DurabilityEvidence

        target = Path(record.target_path)
        if revalidate:
            self._validate_anchor(record)
            evidence, inventory, inventory_error = self._verify_candidate(
                target, allow_in_progress=True
            )
            self.last_settings_inventory = inventory
            self.last_settings_inventory_error = inventory_error
            if evidence.file_count is None or evidence.file_count <= 0:
                raise InPlaceError("committed target has no payload audit evidence")
            filesystem_type = self.storage_guard.validate()
            self.storage_guard.validate_path_on_mount(target)
            barrier = durable_candidate(target, filesystem_type=filesystem_type)
            durability = DurabilityEvidence(
                method=str(barrier["method"]),
                filesystem_type=str(barrier["filesystem_type"]),
                regular_files=int(barrier["regular_files"]),
                completed_at=datetime.fromtimestamp(
                    int(barrier["completed_unix_ns"]) / 1_000_000_000,
                    timezone.utc,
                ),
            )
            updated_marker = replace(marker, verification=evidence, durability=durability)
            update_marker(
                target,
                updated_marker,
                expected_generation_uuid=marker.generation_uuid,
                expected_transaction_id=marker.transaction_id,
            )
        else:
            if marker.durability is None or marker.verification.level.value not in {"payload_audit", "physical_restore"}:
                raise InPlaceError("new generation marker lacks payload-audit or durability evidence")
            updated_marker = marker

        self.journal.save(replace(record, phase="MARKER_COMMITTED", writer_pgid=None, writer_boot_id=None))
        self._commit_scheduler(record, updated_marker)
        self.last_committed_marker = updated_marker
        self.last_committed_path = record.target_path
        self.journal.save(replace(record, phase="STATE_COMMITTED", writer_pgid=None, writer_boot_id=None))
        remove_in_progress_marker(self._slot_root(record.target_slot))
        self.journal.clear()

    def _tree_bytes(self, root: Path) -> int:
        total = 0
        stack = [root]
        while stack:
            directory = stack.pop()
            with os.scandir(directory) as entries:
                for entry in entries:
                    info = entry.stat(follow_symlinks=False)
                    if stat.S_ISDIR(info.st_mode):
                        stack.append(Path(entry.path))
                    elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                        total += info.st_size
                    else:
                        raise InPlaceError("full-backup size estimate encountered an unsafe filesystem entry")
        return total

    def _full_preflight(self, anchor_path: Path | None, target_path: Path, now: datetime) -> bool:
        gib = 1024**3
        if anchor_path is not None:
            estimate = self._tree_bytes(anchor_path)
        else:
            estimate = int(getattr(self.config, "initial_full_backup_estimate_bytes", 350 * gib))
        margin = max(20 * gib, estimate // 10)
        required = estimate + margin + self.config.min_free_bytes
        free = self.free_space_probe(self.config.storage_mountpoint, now)
        reclaimable = self._tree_bytes(target_path) if self._path_exists(target_path) else 0
        effective_headroom = free + reclaimable
        if effective_headroom < required:
            self.logger.warning(
                "full backup postponed by headroom preflight: %s GiB free plus %s GiB reclaimable, %s GiB required including reserve and margin",
                round(free / gib, 1),
                round(reclaimable / gib, 1),
                round(required / gib, 1),
            )
            return False
        return True

    def run(self, *, slot: str, device, now: datetime, full_requested: bool) -> str:
        self.last_settings_inventory = None
        self.last_settings_inventory_error = None
        self.last_committed_marker = None
        self.last_committed_path = None
        from .durability import durable_candidate, validate_tree
        from .generation import GenerationMarker, GenerationError, read_marker, update_marker, write_marker
        from .models import DurabilityEvidence, Slot
        from .storage import ensure_directory, resolve_device_backup_path, safe_remove_tree
        from .transaction import current_boot_id
        from importlib.metadata import version

        recovery = self.recover()
        if recovery == "writer-still-running":
            return recovery
        if recovery == "needs-operator":
            return recovery
        if recovery == "committed":
            return "recovered:in-place-commit"
        if recovery == "dirty":
            self.journal.clear()

        state = self.state_store.load()
        if state.transaction is not None:
            raise InPlaceError("legacy swap transaction is still present; operator recovery is required")
        self.storage_guard.validate()
        self.storage_guard.validate_path_on_mount(self.config.backup_root)

        slot_root = self._slot_root(slot)
        ensure_directory(self.config.storage_mountpoint, slot_root)
        target_path = resolve_device_backup_path(self.config.backup_root, slot_root, device.udid)
        marker_path = slot_root / IN_PROGRESS_MARKER_NAME
        dirty = self._path_exists(marker_path)

        anchor_slot = None
        anchor_path = None
        if state.scheduler.last_success_at is not None:
            anchor_slot = state.scheduler.last_slot.value
            if anchor_slot == slot:
                raise InPlaceError("scheduler selected the latest verified slot for overwrite")
            anchor_path = self._device_path(anchor_slot)
            anchor_record = InPlaceRecord(
                transaction_id=str(uuid4()),
                target_slot=slot,
                anchor_slot=anchor_slot,
                device_udid=self.config.device_udid,
                target_path=str(target_path),
                anchor_path=str(anchor_path),
                previous_generation_uuid=str(uuid4()),
                candidate_generation_uuid=str(uuid4()),
                full_backup=True,
                phase="PREPARING",
                started_at=now,
            )
            try:
                self._validate_anchor(anchor_record)
            except InPlaceError as exc:
                raise InPlaceError(f"no verified protected recovery anchor: {exc}") from exc
        else:
            if slot != "A" or not full_requested:
                raise InPlaceError("without a committed anchor, only the initial full A backup is permitted")
            for other_slot in ("A", "B"):
                other_root = self._slot_root(other_slot)
                if not self._path_exists(other_root):
                    continue
                entries = [
                    child for child in other_root.iterdir()
                    if child.name != IN_PROGRESS_MARKER_NAME
                ]
                if other_slot == slot and entries and not dirty:
                    raise InPlaceError("backup data exists but scheduler has no committed anchor; explicit initialization is required")
                if other_slot != slot and entries:
                    raise InPlaceError("backup data exists but scheduler has no committed anchor; explicit initialization is required")
        previous_marker = None
        target_valid = False
        target_status = self._read_target_marker(target_path, slot) if not dirty else TargetSlotStatus(
            TargetSlotDisposition.REBUILD_REQUIRED,
            reason="an earlier in-place update left the slot marked in progress",
        )
        if target_status.disposition is TargetSlotDisposition.VERIFIED:
            previous_marker = target_status.marker
            # The target's last committed marker proves it passed the full
            # payload audit. The protected anchor is reverified above, and the
            # updated target receives a fresh payload audit after the writer exits.
            validate_tree(target_path)
            target_valid = True
        elif target_status.disposition is TargetSlotDisposition.REBUILD_REQUIRED:
            self.logger.warning(
                "older A/B slot %s requires a full rebuild: %s",
                slot,
                target_status.reason or "incomplete previous generation",
            )
        full = bool(full_requested or dirty or not target_valid)
        if not full and previous_marker is None:
            full = True
        if full and not self._full_preflight(anchor_path, target_path, now):
            return "postponed-low-space-preflight"

        transaction_id = str(uuid4())
        candidate_uuid = str(uuid4())
        record = InPlaceRecord(
            transaction_id=transaction_id,
            target_slot=slot,
            anchor_slot=anchor_slot,
            device_udid=self.config.device_udid,
            target_path=str(target_path),
            anchor_path=str(anchor_path) if anchor_path is not None else None,
            previous_generation_uuid=previous_marker.generation_uuid if previous_marker else None,
            candidate_generation_uuid=candidate_uuid,
            full_backup=full,
            phase="PREPARING",
            started_at=now.astimezone(timezone.utc),
        )
        self.journal.save(record)
        write_in_progress_marker(slot_root, record)

        if full and self._path_exists(target_path):
            safe_remove_tree(self.config.backup_root, target_path)
        ensure_directory(self.config.storage_mountpoint, slot_root)

        info_before = self._info_signature(target_path) if self._path_exists(target_path) else None

        def writer_started(pgid: int) -> None:
            self.journal.save(replace(
                record,
                phase="WRITING",
                writer_pgid=pgid,
                writer_boot_id=current_boot_id(),
            ))

        def writer_stopped() -> None:
            current = self.journal.load() or record
            self.journal.save(replace(
                current,
                phase="VERIFYING",
                writer_pgid=None,
                writer_boot_id=None,
            ))

        tool_config = BackupToolConfig(
            executable=self.config.pymobiledevice3,
            # Preserve the existing on-disk UDID spelling: pymobiledevice3
            # uses this value both to select the paired device and name its
            # destination directory. Discovery identity was checked casefold().
            device_udid=target_path.name,
            mobdev2_host=device.host,
            timeout_seconds=self.config.backup_timeout_seconds,
            space_check_interval_seconds=self.config.space_check_interval_seconds,
            graceful_stop_seconds=self.config.graceful_stop_seconds,
            terminate_seconds=self.config.terminate_seconds,
            kill_reap_seconds=self.config.kill_reap_seconds,
            min_free_bytes=self.config.min_free_bytes,
            log_directory=self.config.state_directory / "logs",
            log_max_bytes=5 * 1024 * 1024,
            log_keep=10,
        )
        backup_tool = PymobiledeviceBackupTool(
            tool_config,
            free_space_probe=lambda path: self.free_space_probe(path, now),
            on_started=writer_started,
            on_stopped=writer_stopped,
            logger=self.logger,
        )
        try:
            backup_tool.run(slot_root, full=full, storage_mount=self.config.storage_mountpoint)
        except ShutdownIncompleteError:
            raise
        except Exception as exc:
            current = self.journal.load() or record
            self.journal.save(replace(
                current,
                phase="FAILED",
                writer_pgid=None,
                writer_boot_id=None,
                error=type(exc).__name__,
            ))
            raise

        if not self._path_exists(target_path) or target_path.is_symlink() or not target_path.is_dir():
            self.journal.save(replace(record, phase="FAILED", error="backup directory missing after writer exit"))
            raise BackupToolError("pymobiledevice3 completed without producing the expected device backup directory")
        info_after = self._info_signature(target_path)
        if info_after is None or info_after == info_before:
            self.journal.save(replace(record, phase="FAILED", error="Info.plist did not change"))
            raise BackupToolError("pymobiledevice3 returned without updating Info.plist")

        evidence, inventory, inventory_error = self._verify_candidate(
            target_path, allow_in_progress=True
        )
        self.last_settings_inventory = inventory
        self.last_settings_inventory_error = inventory_error
        filesystem_type = self.storage_guard.validate()
        self.storage_guard.validate_path_on_mount(target_path)
        barrier = durable_candidate(target_path, filesystem_type=filesystem_type)
        durability = DurabilityEvidence(
            method=str(barrier["method"]),
            filesystem_type=str(barrier["filesystem_type"]),
            regular_files=int(barrier["regular_files"]),
            completed_at=datetime.fromtimestamp(
                int(barrier["completed_unix_ns"]) / 1_000_000_000,
                timezone.utc,
            ),
        )
        new_marker = GenerationMarker(
            generation_uuid=candidate_uuid,
            transaction_id=transaction_id,
            slot=Slot(slot),
            device_udid=self.config.device_udid,
            backup_format="mobilebackup2",
            tool_version=version("pymobiledevice3"),
            created_at=now.astimezone(timezone.utc),
            full_backup=full,
            parent_uuid=previous_marker.generation_uuid if previous_marker and not full else None,
            verification=evidence,
            durability=durability,
        )
        if previous_marker is not None and not full:
            update_marker(
                target_path,
                new_marker,
                expected_generation_uuid=previous_marker.generation_uuid,
                expected_transaction_id=previous_marker.transaction_id,
                allow_identity_change=True,
            )
        else:
            write_marker(target_path, new_marker)
        self.journal.save(replace(record, phase="MARKER_COMMITTED"))
        self._finalize(record, new_marker, revalidate=False)
        return f"backup-complete:{slot}:{'full' if full else 'incremental'}:in-place"
