"""Hash-only settings inventory from an already-open decrypted backup."""
from __future__ import annotations

import hashlib
from pathlib import Path

from .settings_audit import SettingsAuditError, filter_settings_inventory
from .verification import EncryptedBackupVerifier, VerificationError


class SettingsInventoryError(RuntimeError):
    """A settings artifact could not be safely read from the encrypted backup."""


class PyiosbackupSettingsInventory:
    """Hash Home/Root/App preferences and configuration-profile artifacts only."""

    def __init__(self, verifier: EncryptedBackupVerifier):
        self.verifier = verifier

    def inventory_from_backup(self, backup) -> dict[str, str]:
        """Collect settings hashes while reusing the verifier's open manifest."""
        entries: dict[str, str] = {}
        try:
            for entry in backup.iter_files():
                domain = str(entry.domain).strip("/")
                relative_path = str(entry.relative_path).replace("\\", "/").lstrip("/")
                key = f"{domain}/{relative_path}"
                # The shared filter is the authoritative allowlist and path validator.
                if not filter_settings_inventory({key: "0" * 64}):
                    continue
                try:
                    content = entry.read_bytes()
                except Exception as exc:
                    raise SettingsInventoryError(
                        f"cannot decrypt settings artifact {key} ({type(exc).__name__})"
                    ) from exc
                entries[key] = hashlib.sha256(content).hexdigest()
        except SettingsAuditError as exc:
            raise SettingsInventoryError(f"settings inventory is invalid: {exc}") from exc
        except SettingsInventoryError:
            raise
        except Exception as exc:
            raise SettingsInventoryError(
                f"cannot enumerate settings artifacts ({type(exc).__name__})"
            ) from exc
        return filter_settings_inventory(entries)

    def inventory(self, backup_directory: Path, device_udid: str) -> dict[str, str]:
        """Compatibility path for retrying an audit after a crash."""
        try:
            with self.verifier.open_backup(backup_directory, device_udid) as backup:
                return self.inventory_from_backup(backup)
        except VerificationError as exc:
            raise SettingsInventoryError(
                f"cannot open verified backup for settings audit: {exc}"
            ) from exc
