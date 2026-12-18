"""Adopt legacy backup generations into the current A/B journal."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .generation import GenerationMarker, read_marker, write_marker
from .models import Slot
from .storage import StorageGuard, resolve_device_backup_path
from .verification import VerificationError


class AdoptionError(RuntimeError):
    """A legacy generation could not be safely adopted."""


@dataclass(frozen=True)
class AdoptionResult:
    marker: GenerationMarker
    adopted: bool


class LegacyGenerationAdopter:
    def __init__(
        self,
        backup_root: Path,
        storage_guard: StorageGuard,
        verifier,
    ):
        self.backup_root = backup_root
        self.storage_guard = storage_guard
        self.verifier = verifier

    def adopt(
        self,
        device_path: Path,
        *,
        slot: Slot,
        device_udid: str,
    ) -> GenerationMarker:
        """Verify an existing backup directory and ensure it has a generation marker."""
        self.storage_guard.validate()
        marker_path = device_path / ".iphone-backup-generation.json"
        if marker_path.exists():
            try:
                marker = read_marker(device_path)
            except Exception as exc:
                raise AdoptionError(f"existing generation marker is unreadable: {exc}") from exc
            if marker.device_udid.casefold() != device_udid.casefold():
                raise AdoptionError("existing generation belongs to a different iPhone")
            if marker.slot is not slot:
                raise AdoptionError("existing generation is registered in a different slot")
            return marker

        try:
            evidence = self.verifier(device_path, device_udid)
        except VerificationError as exc:
            raise AdoptionError(
                f"existing backup cannot be adopted as complete: {exc}"
            ) from exc

        marker = GenerationMarker(
            generation_uuid=None,
            transaction_id="legacy-adoption",
            slot=slot,
            device_udid=device_udid,
            backup_format="mobilebackup2",
            tool_version="unknown",
            created_at=evidence.verified_at,
            full_backup=True,
            parent_uuid=None,
            verification=evidence,
        )
        try:
            write_marker(device_path, marker)
        except Exception as exc:
            raise AdoptionError(f"could not write generation marker during adoption: {exc}") from exc
        return marker
