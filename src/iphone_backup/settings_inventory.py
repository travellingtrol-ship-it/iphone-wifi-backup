"""Extract hash-only settings inventory from decrypted iPhone backup entries."""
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

    def inventory(self, backup_directory: Path, device_udid: str) -> dict[str, str]:
        entries: dict[str, str] = {}
        try:
            with self.verifier.open_backup(backup_directory, device_udid) as backup:
                for entry in backup.iter_files():
                    domain = str(entry.domain).strip("/")
                    relative_path = str(entry.relative_path).replace("\\", "/").lstrip("/")
                    key = f"{domain}/{relative_path}"
                    # The shared filter is the authoritative allowlist and path validator.
                    if not filter_settings_inventory({key: "0" * 64}):
                        continue
                    try:
                        size = getattr(entry, "size", None)
                        if isinstance(size, int) and size > 4 * 1024 * 1024:
                            raise SettingsInventoryError(
                                f"settings artifact exceeds the 4 MiB audit limit: {key}"
                            )
                        content = entry.read_bytes()
                        if len(content) > 4 * 1024 * 1024:
                            raise SettingsInventoryError(
                                f"settings artifact exceeds the 4 MiB audit limit: {key}"
                            )
                    except SettingsInventoryError:
                        raise
                    except Exception as exc:
                        raise SettingsInventoryError(
                            f"cannot decrypt settings artifact {key} ({type(exc).__name__})"
                        ) from exc
                    entries[key] = hashlib.sha256(content).hexdigest()
        except VerificationError as exc:
            raise SettingsInventoryError(
                f"cannot open verified backup for settings audit: {exc}"
            ) from exc
        except SettingsAuditError as exc:
            raise SettingsInventoryError(f"settings inventory is invalid: {exc}") from exc
        except SettingsInventoryError:
            raise
        except Exception as exc:
            raise SettingsInventoryError(
                f"cannot enumerate settings artifacts ({type(exc).__name__})"
            ) from exc
        return filter_settings_inventory(entries)
