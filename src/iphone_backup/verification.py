"""Offline encrypted-backup verification using the GNOME Secret Service keyring."""
from __future__ import annotations

import hashlib
import os
import plistlib
import shutil
import sqlite3
import stat
import subprocess
import xml.parsers.expat
from datetime import datetime, timezone
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

from .models import VerificationEvidence, VerificationLevel


class VerificationError(RuntimeError):
    """Encrypted backup verification could not be completed."""


class CompletionReceiptMissingError(VerificationError):
    """Candidate backup has no writer-exit completion receipt."""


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
    COMPLETION_MARKER = ".backup-complete.json"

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
    def _load_plist_safe(path: Path) -> dict:
        fd = -1
        try:
            try:
                fd = os.open(
                    path,
                    os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0),
                )
            except FileNotFoundError as exc:
                raise VerificationError(f"backup metadata is missing: {path.name}") from exc
            except OSError as exc:
                raise VerificationError(f"cannot open backup metadata: {path.name}") from exc
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise VerificationError(f"backup metadata is not a regular file: {path.name}")
            if info.st_nlink != 1:
                raise VerificationError(f"backup metadata must be a single-link file: {path.name}")
            max_size = 4 * 1024 * 1024
            if info.st_size > max_size:
                raise VerificationError(f"backup metadata is unexpectedly large: {path.name}")
            chunks: list[bytes] = []
            total = 0
            while True:
                try:
                    piece = os.read(fd, 65536)
                except BlockingIOError as exc:
                    raise VerificationError("unexpected EAGAIN reading regular file") from exc
                except InterruptedError:
                    continue
                if not piece:
                    break
                chunks.append(piece)
                total += len(piece)
                if total > max_size:
                    raise VerificationError(f"backup metadata is unexpectedly large: {path.name}")
            raw = b"".join(chunks)
        except VerificationError:
            raise
        except OSError as exc:
            raise VerificationError(f"backup metadata is unreadable: {path.name}") from exc
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
        try:
            value = plistlib.loads(raw)
        except (plistlib.InvalidFileException, ValueError, xml.parsers.expat.ExpatError) as exc:
            raise VerificationError(f"backup metadata is unreadable: {path.name}") from exc
        if not isinstance(value, dict):
            raise VerificationError(f"backup metadata has an invalid structure: {path.name}")
        return value

    def _require_completion_marker(self, backup_directory: Path, expected_udid: str) -> str:
        """Completion proof: receipt written only after clean writer exit.
        Returns the recorded manifest_sha256 so the caller can verify it."""
        import json
        marker_path = backup_directory / self.COMPLETION_MARKER
        # The parent directory is trusted after open_backup validates it as a real directory.
        fd = -1
        try:
            try:
                fd = os.open(
                    marker_path,
                    os.O_RDONLY
                    | getattr(os, "O_NOFOLLOW", 0)
                    | getattr(os, "O_CLOEXEC", 0)
                    | getattr(os, "O_NONBLOCK", 0),
                )
            except FileNotFoundError as exc:
                raise CompletionReceiptMissingError(
                    "backup has no completion receipt; it may have been interrupted"
                ) from exc
            except OSError as exc:
                raise VerificationError("cannot open backup completion receipt") from exc
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise VerificationError("backup completion receipt is not a regular file")
            if info.st_nlink != 1:
                raise VerificationError("backup completion receipt must be a single-link file")
            if info.st_size > 65536:
                raise VerificationError("backup completion receipt is unexpectedly large")
            chunks: list[bytes] = []
            total = 0
            while True:
                try:
                    piece = os.read(fd, 65536)
                except BlockingIOError as exc:
                    raise VerificationError("unexpected EAGAIN reading regular file") from exc
                except InterruptedError:
                    continue
                if not piece:
                    break
                chunks.append(piece)
                total += len(piece)
                if total > 65536:
                    raise VerificationError("backup completion receipt is unexpectedly large")
            raw = b"".join(chunks)
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass

        try:
            marker = json.loads(raw.decode("utf-8"))
        except (UnicodeError, ValueError) as exc:
            raise VerificationError("backup completion receipt is unreadable") from exc
        if not isinstance(marker, dict):
            raise VerificationError("backup completion receipt has an invalid structure")

        schema = marker.get("schema")
        if type(schema) is not int or schema != 1:
            raise VerificationError("backup completion receipt has an unsupported schema")

        writer_exit = marker.get("writer_exit")
        if type(writer_exit) is not int or writer_exit != 0:
            raise VerificationError("backup writer did not exit cleanly")

        if str(marker.get("backup_udid", "")).casefold() != expected_udid.casefold():
            raise VerificationError("backup completion receipt is for a different iPhone")

        finished_raw = marker.get("finished_at")
        if not isinstance(finished_raw, str) or not finished_raw:
            raise VerificationError("backup completion receipt is missing its finish time")
        try:
            finished_at = datetime.fromisoformat(finished_raw.replace("Z", "+00:00"))
        except ValueError as exc:
            raise VerificationError("backup completion receipt has an invalid finish time") from exc
        if finished_at.tzinfo is None or finished_at.utcoffset() is None:
            raise VerificationError("backup completion receipt finish time must be timezone-aware")
        digest = marker.get("manifest_sha256")
        if (
            not isinstance(digest, str)
            or len(digest) != 64
            or any(ch not in "0123456789abcdef" for ch in digest)
        ):
            raise VerificationError("backup completion receipt has an invalid manifest digest")
        return digest

    @staticmethod
    def _read_manifest_bytes(backup_directory: Path) -> bytes:
        manifest_path = backup_directory / "Manifest.db"
        manifest_fd = -1
        try:
            manifest_fd = os.open(
                manifest_path,
                os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0),
            )
            manifest_info = os.fstat(manifest_fd)
            if not stat.S_ISREG(manifest_info.st_mode):
                raise VerificationError("backup Manifest.db is not a regular file")
            if manifest_info.st_nlink != 1:
                raise VerificationError("backup Manifest.db must be a single-link file")
            manifest_chunks: list[bytes] = []
            while True:
                try:
                    piece = os.read(manifest_fd, 1024 * 1024)
                except BlockingIOError as exc:
                    raise VerificationError("unexpected EAGAIN reading regular file") from exc
                except InterruptedError:
                    continue
                if not piece:
                    break
                manifest_chunks.append(piece)
            return b"".join(manifest_chunks)
        except VerificationError:
            raise
        except OSError as exc:
            raise VerificationError("backup Manifest.db is unreadable") from exc
        finally:
            if manifest_fd >= 0:
                try:
                    os.close(manifest_fd)
                except OSError:
                    pass

    @contextmanager
    def _open_candidate(
        self,
        backup_directory: Path,
        device_udid: str | None = None,
        *,
        manifest_bytes: bytes | None = None,
    ) -> Iterator[object]:
        """Open and decrypt a candidate without requiring a completion receipt."""
        backup_directory = Path(backup_directory)
        expected_udid = device_udid or self.config.device_udid
        if expected_udid.casefold() != self.config.device_udid.casefold():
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
            if info.st_nlink != 1:
                raise VerificationError(f"backup metadata must be a single-link file: {name}")
        if missing:
            message = f"backup is missing required files: {', '.join(missing)}"
            if "Manifest.db" in missing:
                message += "; old MBDB-format backups (iOS <= 10.2) are not supported"
            raise VerificationError(message)

        manifest = self._load_plist_safe(backup_directory / "Manifest.plist")
        if manifest.get("IsEncrypted") is not True:
            raise VerificationError("backup manifest does not declare encryption enabled")
        info = self._load_plist_safe(backup_directory / "Info.plist")
        backup_udid = info.get("Unique Identifier") or info.get("Target Identifier")
        if not isinstance(backup_udid, str) or backup_udid.casefold() != expected_udid.casefold():
            raise VerificationError("backup Info.plist does not identify the expected iPhone")
        status = self._load_plist_safe(backup_directory / "Status.plist")
        if status.get("SnapshotState") != "finished":
            raise VerificationError("backup snapshot is not marked finished")

        if manifest_bytes is None:
            manifest_bytes = self._read_manifest_bytes(backup_directory)

        manifest_db = None
        connection = None
        try:
            from packaging.version import Version
            from pyiosbackup.backup import Backup
            from pyiosbackup.keybag import Keybag
            from pyiosbackup.manifest_dbs.sqlite3 import ManifestDbSqlite3
            from pyiosbackup.manifest_plist import ManifestPlist

            # Reuse descriptor-pinned plist data; never reopen Manifest.plist by path.
            parsed_manifest = ManifestPlist(manifest)
            if parsed_manifest.product_version <= Version("10.2"):
                raise VerificationError(
                    "backup format uses the legacy MBDB manifest; only SQLite manifest backups are supported"
                )
            password = self._password()
            keybag = Keybag.from_manifest(parsed_manifest, password) if parsed_manifest.is_encrypted else None
            decrypted = manifest_bytes
            if parsed_manifest.is_encrypted:
                decrypted = keybag.decrypt(decrypted, parsed_manifest.manifest_key)
            connection = self._new_manifest_connection()
            connection.row_factory = sqlite3.Row
            try:
                if not hasattr(connection, "deserialize"):
                    raise VerificationError(
                        "Python SQLite lacks in-memory database deserialization; refusing plaintext disk fallback"
                    )
                connection.deserialize(decrypted)
                manifest_db = ManifestDbSqlite3.__new__(ManifestDbSqlite3)
                manifest_db.path = backup_directory / "Manifest.db"
                manifest_db._conn = connection
            except BaseException:
                connection.close()
                connection = None
                raise

            backup = Backup(backup_directory, manifest_db, parsed_manifest, status, info, keybag)
            if backup.target_identifier.casefold() != expected_udid.casefold():
                raise VerificationError("decrypted backup manifest identifies a different iPhone")
        except VerificationError:
            db_connection = getattr(manifest_db, "_conn", None)
            if db_connection is not None:
                db_connection.close()
            elif connection is not None:
                connection.close()
            raise
        except Exception as exc:
            db_connection = getattr(manifest_db, "_conn", None)
            if db_connection is not None:
                db_connection.close()
            elif connection is not None:
                connection.close()
            raise VerificationError(
                f"encrypted manifest could not be decrypted ({type(exc).__name__})"
            ) from exc

        try:
            yield backup
        finally:
            db_connection = getattr(manifest_db, "_conn", None)
            if db_connection is not None:
                db_connection.close()
            elif connection is not None:
                connection.close()

    @contextmanager
    def open_backup(
        self, backup_directory: Path, device_udid: str | None = None
    ) -> Iterator[object]:
        """Yield a decrypted backup whose plaintext manifest exists only in memory."""
        backup_directory = Path(backup_directory)
        expected_udid = device_udid or self.config.device_udid
        if expected_udid.casefold() != self.config.device_udid.casefold():
            raise VerificationError("requested device identity differs from verifier configuration")
        if not backup_directory.is_dir() or backup_directory.is_symlink():
            raise VerificationError("backup directory is missing or is not a real directory")
        expected_manifest_digest = self._require_completion_marker(backup_directory, expected_udid)
        manifest_bytes_for_digest = self._read_manifest_bytes(backup_directory)
        actual_digest = hashlib.sha256(manifest_bytes_for_digest).hexdigest()
        if actual_digest != expected_manifest_digest:
            raise VerificationError("backup completion receipt does not match Manifest.db contents")
        with self._open_candidate(
            backup_directory, device_udid, manifest_bytes=manifest_bytes_for_digest
        ) as backup:
            yield backup

    def verify_candidate(
        self, backup_directory: Path, device_udid: str | None = None
    ) -> VerificationEvidence:
        """Verify a candidate backup before its receipt exists.

        Skips the completion receipt requirement and the manifest digest
        binding (the receipt is written only after this method succeeds).
        Everything else — required files, encryption flag, device identity,
        SnapshotState == finished, decryptability, non-empty manifest — is
        enforced exactly as in verify().
        """
        try:
            with self._open_candidate(backup_directory, device_udid) as backup:
                file_count = sum(1 for _ in backup.iter_files())
        except VerificationError:
            raise
        except Exception as exc:
            raise VerificationError(f"encrypted manifest could not be iterated ({type(exc).__name__})") from exc
        if file_count <= 0:
            raise VerificationError("decrypted backup manifest contains no files")
        return VerificationEvidence(
            level=VerificationLevel.ENCRYPTED_MANIFEST,
            verified_at=datetime.now(timezone.utc),
            file_count=file_count,
            manifest_ok=True,
            details="Candidate manifest verified before receipt; payload not audited.",
        )

    def verify(self, backup_directory: Path, device_udid: str | None = None) -> VerificationEvidence:
        """Return encrypted-manifest evidence; this is not a full payload audit or restore test."""
        try:
            with self.open_backup(backup_directory, device_udid) as backup:
                file_count = sum(1 for _ in backup.iter_files())
        except VerificationError:
            raise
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
