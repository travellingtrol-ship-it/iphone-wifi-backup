"""Offline encrypted-backup verification using the GNOME Secret Service keyring."""
from __future__ import annotations

import plistlib
import shutil
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .models import VerificationEvidence, VerificationLevel


class VerificationError(RuntimeError):
    """Encrypted backup verification could not be completed."""


@dataclass(frozen=True)
class VerificationConfig:
    device_udid: str
    keyring_service: str = "iphone-backup"
    secret_tool: str | None = None
    keyring_timeout_seconds: int = 15

    def __post_init__(self) -> None:
        if not self.device_udid or not self.device_udid.strip():
            raise ValueError("device_udid is required")
        if not self.keyring_service or not self.keyring_service.strip():
            raise ValueError("keyring_service is required")
        if self.keyring_timeout_seconds < 1:
            raise ValueError("keyring timeout must be positive")


class EncryptedBackupVerifier:
    """Verify backup metadata and decrypt/iterate its manifest without exposing secrets."""

    REQUIRED_FILES = ("Status.plist", "Info.plist", "Manifest.plist", "Manifest.db")

    def __init__(self, config: VerificationConfig):
        self.config = config

    def _secret_tool_path(self) -> str:
        path = self.config.secret_tool or shutil.which("secret-tool")
        if not path:
            raise VerificationError("secret-tool is unavailable")
        return path

    def backup_password(self) -> str:
        """Return the encryption secret from Secret Service, never from config or argv."""
        return self._password()

    def _password(self) -> str:
        command = [
            self._secret_tool_path(),
            "lookup",
            "service",
            self.config.keyring_service,
            "device",
            self.config.device_udid,
        ]
        try:
            result = subprocess.run(
                command,
                check=True,
                text=True,
                capture_output=True,
                timeout=self.config.keyring_timeout_seconds,
            )
        except subprocess.TimeoutExpired as exc:
            raise VerificationError("keyring lookup timed out") from exc
        except subprocess.CalledProcessError as exc:
            raise VerificationError(f"keyring lookup failed with exit status {exc.returncode}") from exc
        except OSError as exc:
            raise VerificationError(f"cannot execute secret-tool: {exc}") from exc
        password = result.stdout.rstrip("\r\n")
        if not password:
            raise VerificationError("keyring returned an empty backup password")
        return password

    @staticmethod
    def _load_plist(path: Path) -> dict:
        try:
            with path.open("rb") as stream:
                value = plistlib.load(stream)
        except (OSError, plistlib.InvalidFileException, ValueError) as exc:
            raise VerificationError(f"backup metadata is unreadable: {path.name}") from exc
        if not isinstance(value, dict):
            raise VerificationError(f"backup metadata has an invalid structure: {path.name}")
        return value

    def open_backup(self, backup_directory: Path, device_udid: str | None = None):
        """Open a device-matched encrypted backup using the keyring password."""
        backup_directory = Path(backup_directory)
        expected_udid = device_udid or self.config.device_udid
        if expected_udid != self.config.device_udid:
            raise VerificationError("requested device identity differs from verifier configuration")
        if not backup_directory.is_dir() or backup_directory.is_symlink():
            raise VerificationError("backup directory is missing or is not a real directory")

        missing: list[str] = []
        for name in self.REQUIRED_FILES:
            path = backup_directory / name
            try:
                info = path.lstat()
            except FileNotFoundError:
                missing.append(name)
                continue
            except OSError as exc:
                raise VerificationError(f"cannot inspect backup metadata: {name}") from exc
            if not stat.S_ISREG(info.st_mode):
                raise VerificationError(f"backup metadata is not a regular file: {name}")
        if missing:
            raise VerificationError(f"backup is missing required files: {', '.join(missing)}")

        manifest = self._load_plist(backup_directory / "Manifest.plist")
        if manifest.get("IsEncrypted") is not True:
            raise VerificationError("backup manifest does not declare encryption enabled")
        info = self._load_plist(backup_directory / "Info.plist")
        backup_udid = info.get("Unique Identifier") or info.get("Target Identifier")
        if not isinstance(backup_udid, str) or backup_udid.casefold() != expected_udid.casefold():
            raise VerificationError("backup Info.plist does not identify the expected iPhone")
        self._load_plist(backup_directory / "Status.plist")

        password = self._password()
        try:
            from pyiosbackup import Backup
            backup = Backup.from_path(backup_directory, password)
            if backup.target_identifier.casefold() != expected_udid.casefold():
                raise VerificationError("decrypted backup manifest identifies a different iPhone")
            return backup
        except VerificationError:
            raise
        except Exception as exc:
            # Avoid propagating library exception text that might include sensitive metadata.
            raise VerificationError(f"encrypted manifest could not be decrypted ({type(exc).__name__})") from exc

    def verify(self, backup_directory: Path, device_udid: str | None = None) -> VerificationEvidence:
        """Return encrypted-manifest evidence; this is not a full payload audit or restore test."""
        backup = self.open_backup(backup_directory, device_udid)
        try:
            file_count = sum(1 for _ in backup.iter_files())
        except Exception as exc:
            raise VerificationError(f"encrypted manifest could not be iterated ({type(exc).__name__})") from exc
        if file_count <= 0:
            raise VerificationError("decrypted backup manifest contains no files")

        from datetime import datetime, timezone
        return VerificationEvidence(
            level=VerificationLevel.ENCRYPTED_MANIFEST,
            verified_at=datetime.now(timezone.utc),
            file_count=file_count,
            manifest_ok=True,
            details="Encrypted Manifest.db decrypted and iterated; payload contents not fully audited.",
        )
