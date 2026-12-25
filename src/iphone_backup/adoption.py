"""Adopt previously verified USB/Wi-Fi backups into the new generation protocol."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import json
from pathlib import Path
import os
import re
import stat
from typing import Callable
from uuid import uuid4

from .durability import durable_candidate
from .generation import GenerationError, GenerationMarker, MARKER_NAME, read_marker, update_marker, write_marker
from .models import DurabilityEvidence, Slot, VerificationEvidence, VerificationLevel
from .storage import path_under_root
from .verification import has_payload_audit_evidence, receipt_size_limit


class AdoptionError(RuntimeError):
    """An existing generation could not be adopted without ambiguity."""


class LegacyGenerationAdopter:
    def __init__(
        self,
        backup_root: Path,
        storage_guard,
        verifier: Callable[[Path, str], VerificationEvidence],
        *,
        tool_version: str = "legacy-origin-unknown",
    ):
        self.backup_root = Path(backup_root)
        self.storage_guard = storage_guard
        self.verifier = verifier
        self.tool_version = tool_version

    @staticmethod
    def _receipt_finished_at(path: Path, *, file_count: int) -> datetime:
        receipt = path / ".backup-complete.json"
        fd = -1
        try:
            fd = os.open(
                receipt,
                os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0),
            )
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise AdoptionError("completion receipt is not a regular single-link file")
            max_bytes = receipt_size_limit(file_count)
            if info.st_size > max_bytes:
                raise AdoptionError("completion receipt exceeds its manifest-derived size limit")
            raw = bytearray()
            total = 0
            while True:
                try:
                    piece = os.read(fd, 65536)
                except InterruptedError:
                    continue
                if not piece:
                    break
                total += len(piece)
                if total > max_bytes:
                    raise AdoptionError("completion receipt exceeds its manifest-derived size limit")
                raw.extend(piece)
            payload = json.loads(raw)
            if not isinstance(payload, dict):
                raise AdoptionError("completion receipt has an invalid structure")
            payload_hashes = payload.get("payload_hashes")
            if not isinstance(payload_hashes, dict):
                raise AdoptionError("completion receipt has no per-payload hash map")
            for file_id, digest in payload_hashes.items():
                if (
                    not isinstance(file_id, str)
                    or re.fullmatch(r"[0-9a-fA-F]{40}", file_id) is None
                    or not isinstance(digest, str)
                    or re.fullmatch(r"[0-9a-f]{64}", digest) is None
                ):
                    raise AdoptionError("completion receipt has an invalid per-payload hash map")
            value = payload.get("finished_at")
            if not isinstance(value, str):
                raise AdoptionError("completion receipt has no finished_at timestamp")
            finished_at = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if finished_at.tzinfo is None or finished_at.utcoffset() is None:
                raise AdoptionError("completion receipt finished_at is not timezone-aware")
            return finished_at.astimezone(timezone.utc)
        except AdoptionError:
            raise
        except FileNotFoundError as exc:
            raise AdoptionError("legacy generation has no completion receipt") from exc
        except OSError as exc:
            raise AdoptionError("completion receipt is not a safe regular single-link file") from exc
        except (UnicodeError, ValueError, json.JSONDecodeError) as exc:
            raise AdoptionError("cannot read original backup completion time from completion receipt") from exc
        finally:
            if fd >= 0:
                os.close(fd)

    def adopt(self, path: Path, *, slot: Slot, device_udid: str) -> GenerationMarker:
        path = path_under_root(self.backup_root, path, allow_missing=False)
        try:
            info = path.lstat()
        except OSError as exc:
            raise AdoptionError(f"cannot inspect legacy generation: {exc}") from exc
        if not path.is_dir() or path.is_symlink():
            raise AdoptionError("legacy generation must be a real directory")

        filesystem_type = self.storage_guard.validate()
        try:
            root_info = self.backup_root.stat()
            generation_info = path.stat()
        except OSError as exc:
            raise AdoptionError(f"cannot inspect backup filesystem identity: {exc}") from exc
        if (
            (info.st_dev, info.st_ino) != (generation_info.st_dev, generation_info.st_ino)
            or generation_info.st_dev != root_info.st_dev
            or os.path.ismount(path)
        ):
            raise AdoptionError("legacy generation identity changed, is a mountpoint, or resides on another filesystem")

        def revalidate_path_identity() -> None:
            try:
                current = path.lstat()
            except OSError as exc:
                raise AdoptionError(f"legacy generation path changed during adoption: {exc}") from exc
            if (
                (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino)
                or not stat.S_ISDIR(current.st_mode)
                or stat.S_ISLNK(current.st_mode)
                or current.st_dev != root_info.st_dev
                or os.path.ismount(path)
            ):
                raise AdoptionError("legacy generation path identity changed during adoption")

        revalidate_path_identity()
        # Verify the receipt and payload before changing or creating a marker.
        evidence = self._verify(path, device_udid)
        finished_at = self._receipt_finished_at(path, file_count=evidence.file_count)
        marker_path = path / MARKER_NAME
        try:
            marker_path.lstat()
            marker_exists = True
        except FileNotFoundError:
            marker_exists = False
        except OSError as exc:
            raise AdoptionError(f"cannot inspect generation marker: {exc}") from exc

        needs_barrier = False
        if marker_exists:
            try:
                marker = read_marker(path)
            except GenerationError as exc:
                raise AdoptionError(f"existing generation marker is invalid: {exc}") from exc
            if marker.slot is not slot or marker.device_udid.casefold() != device_udid.casefold():
                raise AdoptionError("existing generation marker belongs to another slot or device")
            if marker.created_at != finished_at:
                marker = replace(marker, created_at=finished_at)
                update_marker(
                    path,
                    marker,
                    expected_generation_uuid=marker.generation_uuid,
                    expected_transaction_id=marker.transaction_id,
                )
                needs_barrier = True
            needs_barrier = needs_barrier or marker.durability is None or marker.durability.filesystem_type != filesystem_type
        else:
            marker = GenerationMarker(
                generation_uuid=str(uuid4()),
                transaction_id=str(uuid4()),
                slot=slot,
                device_udid=device_udid,
                backup_format="mobilebackup2",
                tool_version=self.tool_version,
                created_at=finished_at,
                full_backup=None,
                parent_uuid=None,
                verification=evidence,
            )
            try:
                write_marker(path, marker)
            except GenerationError as exc:
                raise AdoptionError(f"cannot write legacy generation marker: {exc}") from exc
            needs_barrier = True

        barrier = None
        if needs_barrier:
            barrier = durable_candidate(path, filesystem_type=filesystem_type)
            self.storage_guard.validate()
            revalidate_path_identity()

        # Publish no durability claim until a fresh verification after the
        # durability barrier agrees with the evidence recorded in the marker.
        # An interrupted or mismatched adoption remains visibly incomplete
        # (durability=None) and can be retried without stale evidence.
        fresh = self._verify(path, device_udid)
        revalidate_path_identity()
        if fresh.file_count != marker.verification.file_count:
            raise AdoptionError("legacy generation file count changed during adoption")
        if fresh.level != marker.verification.level:
            raise AdoptionError("legacy generation verification level changed during adoption")

        if barrier is not None:
            durability = DurabilityEvidence(
                method=str(barrier["method"]),
                filesystem_type=str(barrier["filesystem_type"]),
                regular_files=int(barrier["regular_files"]),
                completed_at=datetime.fromtimestamp(
                    int(barrier["completed_unix_ns"]) / 1_000_000_000, timezone.utc
                ),
            )
            marker = replace(marker, durability=durability)
            update_marker(
                path,
                marker,
                expected_generation_uuid=marker.generation_uuid,
                expected_transaction_id=marker.transaction_id,
            )
            self.storage_guard.validate()
            revalidate_path_identity()
        return marker

    def _verify(self, path: Path, device_udid: str) -> VerificationEvidence:
        # Check the receipt path directly so we do not depend on verifier
        # exception wording.
        receipt_path = path / ".backup-complete.json"
        try:
            receipt_info = receipt_path.lstat()
        except FileNotFoundError:
            raise AdoptionError(
                "this backup has no completion receipt and cannot be adopted automatically. "
                "If it is a pre-receipt legacy backup, choose a new backup root and new state directory, "
                "initialize, run one full backup, then retire the old root. "
                "If it is a new backup whose receipt was lost, discard it and start again."
            )
        except OSError as exc:
            raise AdoptionError(f"cannot inspect legacy receipt: {exc}") from exc
        if not stat.S_ISREG(receipt_info.st_mode) or receipt_info.st_nlink != 1:
            raise AdoptionError(
                "legacy backup completion receipt is not a regular single-link file"
            )
        try:
            evidence = self.verifier(path, device_udid)
        except Exception as exc:
            raise AdoptionError(
                f"legacy backup verification failed ({type(exc).__name__})"
            ) from exc
        if not isinstance(evidence, VerificationEvidence):
            raise AdoptionError("legacy verifier returned invalid evidence")
        if not has_payload_audit_evidence(evidence):
            raise AdoptionError("legacy backup lacks PAYLOAD_AUDIT verification")
        return evidence
