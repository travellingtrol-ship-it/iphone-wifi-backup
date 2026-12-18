"""Offline encrypted-backup verification using the GNOME Secret Service keyring."""
from __future__ import annotations

import os
import plistlib
import shutil
import sqlite3
import stat
import subprocess
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterator

from bpylist2 import archiver
from pyiosbackup.backup import Backup
from pyiosbackup.manifest_dbs.manifest_db_interface import ManifestDb
from .models import VerificationEvidence, VerificationLevel


IN_PROGRESS_MARKER_NAME = ".iphone-backup-in-progress.json"



class _InMemoryManifestDb(ManifestDb):
    """Public ManifestDb adapter backed by sqlite3's in-memory deserialize API."""

    NAME = "Manifest.db"

    def __init__(self, path: Path, connection: sqlite3.Connection):
        super().__init__(path)
        self.connection = connection

    @classmethod
    def from_path(cls, path: Path, manifest, keybag):
        raise NotImplementedError("the verifier constructs this adapter only from an in-memory database")

    @staticmethod
    def _decode_row(row: sqlite3.Row) -> dict:
        archive_obj = archiver.unarchive(row["file"])
        encryption_key = (
            archive_obj.decode("EncryptionKey").NSdata
            if "EncryptionKey" in archive_obj.object else b""
        )
        return {
            "file_id": row["fileID"],
            "domain": row["domain"],
            "relative_path": archive_obj.decode("RelativePath"),
            "last_modified": datetime.fromtimestamp(archive_obj.object["LastModified"], timezone.utc),
            "created": datetime.fromtimestamp(archive_obj.object["Birth"], timezone.utc),
            "last_status_change": datetime.fromtimestamp(archive_obj.object["LastStatusChange"], timezone.utc),
            "size": archive_obj.object["Size"],
            "mode": archive_obj.object["Mode"],
            "group_id": archive_obj.object["GroupID"],
            "user_id": archive_obj.object["UserID"],
            "encryption_key": encryption_key,
        }

    def get_metadata_by_id(self, file_id: str):
        row = self.connection.execute(
            "SELECT fileID, domain, relativePath, file FROM Files WHERE fileID = ?",
            (file_id,),
        ).fetchone()
        if row is None:
            from pyiosbackup.exceptions import MissingEntryError
            raise MissingEntryError()
        return self._decode_row(row)

    def get_metadata_by_domain_and_path(self, domain: str, relative_path: str):
        row = self.connection.execute(
            "SELECT fileID, domain, relativePath, file FROM Files WHERE domain = ? AND relativePath = ?",
            (domain, relative_path),
        ).fetchone()
        if row is None:
            from pyiosbackup.exceptions import MissingEntryError
            raise MissingEntryError()
        return self._decode_row(row)

    def get_all_entries(self):
        rows = self.connection.execute(
            "SELECT fileID, domain, relativePath, file FROM Files ORDER BY relativePath"
        )
        for row in rows:
            yield self._decode_row(row)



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

    @staticmethod
    def _new_manifest_connection() -> sqlite3.Connection:
        """Keep SQLite sort/temp pages in RAM; never spill decrypted manifest data to disk."""
        connection = sqlite3.connect(":memory:")
        try:
            connection.execute("PRAGMA temp_store=MEMORY")
            return connection
        except BaseException:
            connection.close()
            raise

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
        except UnicodeError as exc:
            raise VerificationError("keyring returned invalid text") from exc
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

    @contextmanager
    def open_backup(
        self,
        backup_directory: Path,
        device_udid: str | None = None,
        *,
        allow_in_progress: bool = False,
    ) -> Iterator[object]:
        """Yield a decrypted backup whose plaintext manifest exists only in memory.

        pyiosbackup 0.2.4 writes decrypted Manifest.db to a delete=False
        temporary file. This adapter uses SQLite's in-memory deserialize API
        instead, and closes the database connection on every exit path.
        """
        backup_directory = Path(backup_directory)
        expected_udid = device_udid or self.config.device_udid
        if expected_udid.casefold() != self.config.device_udid.casefold():
            raise VerificationError("requested device identity differs from verifier configuration")
        if not backup_directory.is_dir() or backup_directory.is_symlink():
            raise VerificationError("backup directory is missing or is not a real directory")
        if not allow_in_progress:
            for marker_path in (
                backup_directory / IN_PROGRESS_MARKER_NAME,
                backup_directory.parent / IN_PROGRESS_MARKER_NAME,
            ):
                try:
                    marker_path.lstat()
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    raise VerificationError("cannot safely inspect backup update marker") from exc
                raise VerificationError("backup generation is currently marked as being updated")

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
        status = self._load_plist(backup_directory / "Status.plist")
        self._validate_status(status, expected_udid)

        password = self._password()
        connection = None
        try:
            from packaging.version import Version
            from pyiosbackup.backup import Backup
            from pyiosbackup.keybag import Keybag
            from pyiosbackup.manifest_dbs.mbdb import ManifestDbMbdb
            from pyiosbackup.manifest_plist import ManifestPlist

            parsed_manifest = ManifestPlist.from_path(backup_directory / "Manifest.plist")
            keybag = Keybag.from_manifest(parsed_manifest, password) if parsed_manifest.is_encrypted else None
            if parsed_manifest.product_version > Version("10.2"):
                decrypted = (backup_directory / "Manifest.db").read_bytes()
                if parsed_manifest.is_encrypted:
                    decrypted = keybag.decrypt(decrypted, parsed_manifest.manifest_key)
                connection = self._new_manifest_connection()
                connection.row_factory = sqlite3.Row
                if not hasattr(connection, "deserialize"):
                    raise VerificationError(
                        "Python SQLite lacks in-memory database deserialization; refusing plaintext disk fallback"
                    )
                connection.deserialize(decrypted)
                manifest_db = _InMemoryManifestDb(backup_directory / "Manifest.db", connection)
            else:
                manifest_db = ManifestDbMbdb.from_path(
                    backup_directory / ManifestDbMbdb.NAME, parsed_manifest, keybag
                )

            backup = Backup(backup_directory, manifest_db, parsed_manifest, status, info, keybag)
            if backup.target_identifier.casefold() != expected_udid.casefold():
                raise VerificationError("decrypted backup manifest identifies a different iPhone")
        except VerificationError:
            if connection is not None:
                connection.close()
            raise
        except Exception as exc:
            if connection is not None:
                connection.close()
            # Avoid propagating library exception text that might include sensitive metadata.
            raise VerificationError(
                f"encrypted manifest could not be decrypted ({type(exc).__name__})"
            ) from exc

        try:
            yield backup
        finally:
            if connection is not None:
                connection.close()

    @staticmethod
    def _validate_status(status: dict, expected_udid: str) -> None:
        """Validate the Apple backup completion record, not just its plist syntax."""
        if not isinstance(status, dict):
            raise VerificationError("Status.plist must contain a dictionary")
        status_udid = status.get("UUID")
        if status_udid is not None and (
            not isinstance(status_udid, str)
            or status_udid.casefold() != expected_udid.casefold()
        ):
            raise VerificationError("Status.plist UUID does not identify the expected iPhone")
        if status.get("SnapshotState") != "finished":
            raise VerificationError("Status.plist does not report a finished backup snapshot")
        if not isinstance(status.get("Date"), datetime):
            raise VerificationError("Status.plist backup date is missing or malformed")
        if not isinstance(status.get("Version"), str) or not status["Version"].strip():
            raise VerificationError("Status.plist backup version is missing or malformed")
        if not isinstance(status.get("BackupState"), str) or not status["BackupState"].strip():
            raise VerificationError("Status.plist backup state is missing or malformed")
        if not isinstance(status.get("IsFullBackup"), bool):
            raise VerificationError("Status.plist IsFullBackup flag is missing or malformed")
        status_udid = status.get("UUID")
        if status_udid is not None and (
            not isinstance(status_udid, str)
            or status_udid.casefold() != expected_udid.casefold()
        ):
            raise VerificationError("Status.plist UUID does not identify the expected iPhone")

    @staticmethod
    def _payload_size(root_fd: int, relative_path: Path) -> int:
        """Open a manifest payload through pinned, no-follow directory descriptors."""
        parts = relative_path.parts
        if (
            relative_path.is_absolute()
            or not parts
            or any(part in {"", ".", ".."} for part in parts)
        ):
            raise VerificationError("manifest payload path is unsafe")
        current_fd = os.dup(root_fd)
        try:
            for part in parts[:-1]:
                try:
                    next_fd = os.open(
                        part,
                        os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0),
                        dir_fd=current_fd,
                    )
                except OSError as exc:
                    raise VerificationError("manifest payload parent directory is missing or unsafe") from exc
                os.close(current_fd)
                current_fd = next_fd
            try:
                payload_fd = os.open(
                    parts[-1],
                    os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0),
                    dir_fd=current_fd,
                )
            except OSError as exc:
                raise VerificationError("manifest-listed payload file is missing or unsafe") from exc
            try:
                info = os.fstat(payload_fd)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise VerificationError("manifest-listed payload is not a single-link regular file")
                return info.st_size
            finally:
                os.close(payload_fd)
        finally:
            os.close(current_fd)

    def verify_with_inventory(
        self,
        backup_directory: Path,
        device_udid: str | None = None,
        *,
        allow_in_progress: bool = False,
        inventory_callback: Callable[[object], object],
    ):
        """Verify and collect supplemental settings hashes using one manifest decryption."""
        result: dict[str, object] = {}

        def capture(backup) -> None:
            try:
                result["inventory"] = inventory_callback(backup)
            except Exception as exc:
                # The settings audit is supplemental; its failure cannot turn a
                # valid encrypted backup into a failed backup verification.
                result["error"] = exc

        evidence = self.verify(
            backup_directory,
            device_udid,
            allow_in_progress=allow_in_progress,
            _inventory_callback=capture,
        )
        return evidence, result.get("inventory"), result.get("error")

    def verify(
        self,
        backup_directory: Path,
        device_udid: str | None = None,
        *,
        allow_in_progress: bool = False,
        _inventory_callback: Callable[[object], None] | None = None,
    ) -> VerificationEvidence:
        """Decrypt the manifest, validate Status.plist, and audit every payload's path and size."""
        root = Path(backup_directory)
        root_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        try:
            root_fd = os.open(root, root_flags)
        except OSError as exc:
            raise VerificationError(f"cannot safely open backup directory ({type(exc).__name__})") from exc
        try:
            with self.open_backup(root, device_udid, allow_in_progress=allow_in_progress) as backup:
                file_count = 0
                for entry in backup.iter_files():
                    relative_path = Path(entry.hash_path)
                    actual_size = self._payload_size(root_fd, relative_path)
                    expected_plain_size = entry.size
                    if not isinstance(expected_plain_size, int) or isinstance(expected_plain_size, bool) or expected_plain_size < 0:
                        raise VerificationError("manifest payload size is malformed")
                    # Encrypted payloads use AES-CBC with PKCS#7 padding. The
                    # manifest records plaintext size; the on-disk object must
                    # contain exactly the corresponding padded ciphertext.
                    expected_disk_size = (
                        (expected_plain_size // 16 + 1) * 16
                        if getattr(entry, "encryption_key", b"")
                        else expected_plain_size
                    )
                    if actual_size != expected_disk_size:
                        raise VerificationError(
                            f"manifest payload size mismatch for {relative_path}: "
                            f"expected {expected_disk_size} bytes, found {actual_size}"
                        )
                    file_count += 1
                if _inventory_callback is not None:
                    _inventory_callback(backup)
        except VerificationError:
            raise
        except Exception as exc:
            raise VerificationError(f"encrypted manifest or payload audit failed ({type(exc).__name__})") from exc
        finally:
            os.close(root_fd)
        if file_count <= 0:
            raise VerificationError("decrypted backup manifest contains no files")

        return VerificationEvidence(
            level=VerificationLevel.PAYLOAD_AUDIT,
            verified_at=datetime.now(timezone.utc),
            file_count=file_count,
            manifest_ok=True,
            details="Encrypted Manifest.db decrypted; Status.plist completion fields validated; every manifest-listed regular payload exists with the expected encrypted size.",
        )
