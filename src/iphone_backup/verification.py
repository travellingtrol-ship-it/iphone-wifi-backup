"""Offline encrypted-backup verification using the GNOME Secret Service keyring."""
from __future__ import annotations

import hashlib
import os
import plistlib
import re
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


def has_payload_audit_evidence(evidence: VerificationEvidence) -> bool:
    """Acceptance requires manifest_ok, a recorded file count, and PAYLOAD_AUDIT
    or PHYSICAL_RESTORE with explicit payload_audit_ok."""
    return (
        evidence.manifest_ok
        and evidence.file_count is not None
        and (
            evidence.level is VerificationLevel.PAYLOAD_AUDIT
            or (
                evidence.level is VerificationLevel.PHYSICAL_RESTORE
                and evidence.payload_audit_ok
            )
        )
    )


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
        self._audit_cache: dict[tuple[str, str, str, str, bool, str, str], VerificationEvidence] = {}
        self._audit_cache_limit = 32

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
    def _load_plist_safe(path: Path, *, max_size: int = 4 * 1024 * 1024) -> dict:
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
        info = self._load_plist_safe(backup_directory / "Info.plist", max_size=64 * 1024 * 1024)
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
            if parsed_manifest.product_version < Version("15.4"):
                raise VerificationError(
                    "unsupported iOS version; only iOS 15.4 and newer is supported"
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

    @staticmethod
    def _payload_path(backup_directory: Path, entry: object) -> Path:
        file_id = getattr(entry, "file_id", None)
        if not isinstance(file_id, str) or len(file_id) < 2 or re.fullmatch(r"[0-9a-fA-F]{40}", file_id) is None:
            raise VerificationError("manifest file entry has an invalid or unresolved file identifier")
        return backup_directory / file_id[:2] / file_id

    @staticmethod
    def _read_payload_file(path: Path, backup: object, entry: object, root_device: int) -> tuple[int, str]:
        expected_size = getattr(entry, "size", None)
        if not isinstance(expected_size, int) or isinstance(expected_size, bool) or expected_size < 0:
            raise VerificationError(f"manifest has an invalid payload size: {path.name}")
        encrypted = bool(getattr(backup, "is_encrypted", False))
        expected_disk_size = ((expected_size // 16) + 1) * 16 if encrypted else expected_size
        directory_fd = -1
        fd = -1
        try:
            directory_flags = (
                os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
                | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
            )
            directory_fd = os.open(path.parent, directory_flags)
            directory_info = os.fstat(directory_fd)
            if not stat.S_ISDIR(directory_info.st_mode) or directory_info.st_dev != root_device:
                raise VerificationError(f"payload hash directory is unsafe: {path.parent.name}")
            flags = (
                os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0)
            )
            fd = os.open(path.name, flags, dir_fd=directory_fd)
            opened = os.fstat(fd)
            if not stat.S_ISREG(opened.st_mode):
                raise VerificationError(f"payload is not a regular file: {path.name}")
            if opened.st_nlink != 1:
                raise VerificationError(f"payload must be a single-link file: {path.name}")
            if opened.st_dev != root_device:
                raise VerificationError(f"payload crosses the backup filesystem boundary: {path.name}")
            if opened.st_size != expected_disk_size:
                raise VerificationError(f"payload on-disk size differs from manifest: {path.name}")
            try:
                current = os.stat(path.name, dir_fd=directory_fd, follow_symlinks=False)
            except OSError as exc:
                raise VerificationError(f"payload changed while opening: {path.name}") from exc
            if (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino):
                raise VerificationError(f"payload changed while opening: {path.name}")

            total_disk = 0
            plaintext_total = 0
            pending = b""
            last_decrypted_block = b""
            decryptor = None
            if encrypted:
                # pyiosbackup 0.2.4 uses AES-CBC with a zero IV and returns
                # raw padded plaintext. Reproduce that streaming operation while
                # retaining only one ciphertext fragment and the final plaintext block.
                from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
                from cryptography.hazmat.primitives.keywrap import aes_key_unwrap
                from pyiosbackup.keybag import encryption_key_struct

                wrapped = encryption_key_struct.parse(getattr(entry, "encryption_key", b""))
                file_key = aes_key_unwrap(backup.keybag.get_key(wrapped.class_), wrapped.key)
                decryptor = Cipher(
                    algorithms.AES(file_key), modes.CBC(b"\x00" * 16)
                ).decryptor()

            eagain_count = 0
            while True:
                try:
                    piece = os.read(fd, 1024 * 1024)
                except InterruptedError:
                    continue
                except BlockingIOError as exc:
                    eagain_count += 1
                    if eagain_count > 3:
                        raise VerificationError(
                            f"payload remained unreadable after EAGAIN retries: {path.name}"
                        ) from exc
                    continue
                eagain_count = 0
                if not piece:
                    break
                total_disk += len(piece)
                if not encrypted:
                    plaintext_total += len(piece)
                    continue
                pending += piece
                usable = (len(pending) // 16) * 16
                if usable:
                    decrypted_piece = decryptor.update(pending[:usable])
                    pending = pending[usable:]
                    combined = last_decrypted_block + decrypted_piece
                    if len(combined) >= 16:
                        plaintext_total += len(combined) - 16
                        last_decrypted_block = combined[-16:]
                    else:
                        last_decrypted_block = combined

            if total_disk != expected_disk_size:
                raise VerificationError(f"payload byte count differs from manifest size: {path.name}")
            if encrypted:
                if pending:
                    raise VerificationError(f"encrypted payload has a partial final block: {path.name}")
                tail = decryptor.finalize()
                combined = last_decrypted_block + tail
                if len(combined) < 16:
                    raise VerificationError(f"encrypted payload produced no decrypted block: {path.name}")
                if len(combined) > 16:
                    plaintext_total += len(combined) - 16
                    last_decrypted_block = combined[-16:]
                else:
                    last_decrypted_block = combined
                padding_size = last_decrypted_block[-1]
                if (
                    padding_size < 1 or padding_size > 16
                    or last_decrypted_block[-padding_size:] != bytes([padding_size]) * padding_size
                ):
                    raise VerificationError(f"decrypted payload has invalid PKCS7 padding: {path.name}")
                plaintext_total += len(last_decrypted_block) - padding_size
            if plaintext_total != expected_size:
                raise VerificationError(f"payload size differs from manifest: {path.name}")
            return plaintext_total, ""
        except VerificationError:
            raise
        except Exception as exc:
            if isinstance(exc, OSError):
                raise VerificationError(f"payload is missing or unreadable: {path.name}") from exc
            raise VerificationError(f"payload decryption failed: {path.name}") from exc
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
            if directory_fd >= 0:
                try:
                    os.close(directory_fd)
                except OSError:
                    pass

    def _audit_payload(self, backup: object, backup_directory: Path) -> tuple[int, int, str]:
        """Read and decrypt every regular-file entry and reject unreferenced payload files.

        pyiosbackup exposes the per-file identifier and plaintext size from the
        decrypted Files table. Its current MBFile schema has no per-file content
        digest, so this audit intentionally performs no manifest-hash comparison.
        """
        root_info = backup_directory.lstat()
        if not stat.S_ISDIR(root_info.st_mode) or stat.S_ISLNK(root_info.st_mode):
            raise VerificationError("backup directory is not a real directory")
        expected_paths: set[str] = set()
        file_count = 0
        total_plaintext = 0
        entries = getattr(backup, "iter_entries", None)
        if not callable(entries):
            raise VerificationError("decrypted manifest adapter cannot enumerate every entry")

        try:
            for entry in entries():
                mode = getattr(entry, "mode", None)
                if not isinstance(mode, int):
                    raise VerificationError("manifest entry has no valid file mode")
                kind = stat.S_IFMT(mode)
                if kind == stat.S_IFDIR or kind == stat.S_IFLNK:
                    continue
                if kind != stat.S_IFREG:
                    raise VerificationError("manifest contains an unsupported special-file entry")
                payload_path = self._payload_path(backup_directory, entry)
                relative = payload_path.relative_to(backup_directory).as_posix()
                if relative in expected_paths:
                    raise VerificationError("manifest contains duplicate payload file identifiers")
                expected_paths.add(relative)
                size, _unused = self._read_payload_file(
                    payload_path, backup, entry, root_info.st_dev
                )
                total_plaintext += size
                file_count += 1
        except VerificationError:
            raise
        except Exception as exc:
            raise VerificationError(f"manifest payload audit could not enumerate entries ({type(exc).__name__})") from exc

        actual_paths: set[str] = set()
        try:
            allowed_metadata = set(self.REQUIRED_FILES) | {
                self.COMPLETION_MARKER, ".iphone-backup-generation.json"
            }
            with os.scandir(backup_directory) as top_entries:
                for top in top_entries:
                    if top.name in allowed_metadata:
                        continue
                    if re.fullmatch(r"[0-9a-fA-F]{2}", top.name) is None:
                        raise VerificationError(f"unaccounted backup entry is present: {top.name}")
                    top_info = top.stat(follow_symlinks=False)
                    if stat.S_ISLNK(top_info.st_mode) or not stat.S_ISDIR(top_info.st_mode):
                        raise VerificationError(f"payload hash directory is not a real directory: {top.name}")
                    if top_info.st_dev != root_info.st_dev:
                        raise VerificationError(f"payload hash directory crosses filesystems: {top.name}")
                    with os.scandir(top.path) as payload_entries:
                        for item in payload_entries:
                            item_info = item.stat(follow_symlinks=False)
                            if stat.S_ISLNK(item_info.st_mode) or not stat.S_ISREG(item_info.st_mode):
                                raise VerificationError(f"payload tree contains a non-regular entry: {item.name}")
                            if item_info.st_nlink != 1 or item_info.st_dev != root_info.st_dev:
                                raise VerificationError(f"payload tree contains an unsafe file: {item.name}")
                            actual_paths.add(f"{top.name}/{item.name}")
        except VerificationError:
            raise
        except OSError as exc:
            raise VerificationError("payload directory inventory is unreadable") from exc

        missing = expected_paths - actual_paths
        extra = actual_paths - expected_paths
        if missing:
            raise VerificationError(f"manifest payload file is missing: {sorted(missing)[0]}")
        if extra:
            raise VerificationError(f"unreferenced payload file is present: {sorted(extra)[0]}")
        if file_count <= 0:
            raise VerificationError("decrypted backup manifest contains no files")
        details = (
            f"Full payload audit passed: {file_count} manifest files decrypted and size-checked; "
            f"{total_plaintext} plaintext bytes audited; no orphan payload files. "
            "Payload integrity is verified by size only because the manifest provides no per-file content hash."
        )
        return file_count, total_plaintext, details

    def verify_candidate(
        self, backup_directory: Path, device_udid: str | None = None
    ) -> VerificationEvidence:
        """Require a complete payload audit before a candidate can receive its receipt."""
        backup_directory = Path(backup_directory)
        expected_udid = device_udid or self.config.device_udid
        if expected_udid.casefold() != self.config.device_udid.casefold():
            raise VerificationError("requested device identity differs from verifier configuration")
        if not backup_directory.is_dir() or backup_directory.is_symlink():
            raise VerificationError("backup directory is missing or is not a real directory")
        try:
            cache_key = self._audit_cache_key(
                backup_directory, require_receipt=False, device_udid=expected_udid
            )
            cached = self._audit_cache.get(cache_key)
            if cached is not None:
                return cached
            with self._open_candidate(backup_directory, expected_udid) as backup:
                file_count, _total_size, details = self._audit_payload(
                    backup, backup_directory
                )
        except VerificationError:
            raise
        except Exception as exc:
            raise VerificationError(
                f"encrypted manifest payload audit failed ({type(exc).__name__})"
            ) from exc
        evidence = VerificationEvidence(
            level=VerificationLevel.PAYLOAD_AUDIT,
            verified_at=datetime.now(timezone.utc),
            file_count=file_count,
            manifest_ok=True,
            details=details,
        )
        if len(self._audit_cache) >= self._audit_cache_limit:
            self._audit_cache.pop(next(iter(self._audit_cache)))
        self._audit_cache[cache_key] = evidence
        return evidence

    def _root_inventory_fingerprint(self, backup_directory: Path) -> str:
        """Fingerprint every top-level entry, including unexpected names."""
        digest = hashlib.sha256()
        allowed_metadata = set(self.REQUIRED_FILES) | {
            self.COMPLETION_MARKER, ".iphone-backup-generation.json"
        }
        volatile_markers = {self.COMPLETION_MARKER, ".iphone-backup-generation.json"}
        dir_fd = -1
        try:
            dir_fd = os.open(
                backup_directory,
                os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
                | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0),
            )
            with os.scandir(dir_fd) as iterator:
                names = sorted(entry.name for entry in iterator)
            for name in names:
                if name in volatile_markers:
                    digest.update(f"{name}|presence\n".encode("utf-8"))
                    continue
                info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
                kind = (
                    "dir" if stat.S_ISDIR(info.st_mode)
                    else "file" if stat.S_ISREG(info.st_mode)
                    else "other"
                )
                allowed = name in allowed_metadata or re.fullmatch(r"[0-9a-fA-F]{2}", name) is not None
                digest.update(
                    f"{name}|{kind}|{int(allowed)}|{info.st_dev}|{info.st_ino}|"
                    f"{info.st_size}|{info.st_mtime_ns}|{info.st_ctime_ns}\\n".encode("utf-8")
                )
        except OSError as exc:
            raise VerificationError("root inventory fingerprint is unreadable") from exc
        finally:
            if dir_fd >= 0:
                try:
                    os.close(dir_fd)
                except OSError:
                    pass
        return digest.hexdigest()

    def _payload_tree_fingerprint(self, backup_directory: Path) -> str:
        digest = hashlib.sha256()
        dir_fd = -1
        try:
            dir_fd = os.open(
                backup_directory,
                os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
                | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0),
            )
            with os.scandir(dir_fd) as top_entries:
                names = sorted(
                    entry.name for entry in top_entries
                    if re.fullmatch(r"[0-9a-fA-F]{2}", entry.name) is not None
                )
            for name in names:
                child_fd = os.open(
                    name,
                    os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
                    | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0),
                    dir_fd=dir_fd,
                )
                try:
                    with os.scandir(child_fd) as items:
                        item_names = sorted(item.name for item in items)
                    for item_name in item_names:
                        info = os.stat(item_name, dir_fd=child_fd, follow_symlinks=False)
                        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
                            raise VerificationError(
                                f"payload tree contains a non-regular entry: {item_name}"
                            )
                        digest.update(
                            f"{name}/{item_name}|{info.st_size}|{info.st_mtime_ns}|"
                            f"{info.st_ctime_ns}|{info.st_ino}\\n".encode("utf-8")
                        )
                finally:
                    os.close(child_fd)
        except VerificationError:
            raise
        except OSError as exc:
            raise VerificationError("payload tree fingerprint is unreadable") from exc
        finally:
            if dir_fd >= 0:
                try:
                    os.close(dir_fd)
                except OSError:
                    pass
        return digest.hexdigest()

    def _audit_cache_key(
        self,
        backup_directory: Path,
        *,
        require_receipt: bool,
        device_udid: str,
        manifest_digest: str | None = None,
    ) -> tuple[str, str, str, str, bool, str, str]:
        try:
            resolved = str(backup_directory.resolve())
        except OSError as exc:
            raise VerificationError("backup path cannot be resolved for cache key") from exc
        if manifest_digest is None:
            manifest_digest = hashlib.sha256(
                self._read_manifest_bytes(backup_directory)
            ).hexdigest()
        identities: list[str] = []
        for name in ("Manifest.plist", "Info.plist", "Status.plist"):
            marker_path = backup_directory / name
            try:
                marker_info = marker_path.stat(follow_symlinks=False)
                identities.append(":".join(str(value) for value in (
                    marker_info.st_dev, marker_info.st_ino, marker_info.st_size,
                    marker_info.st_mtime_ns, marker_info.st_ctime_ns,
                )))
            except FileNotFoundError:
                identities.append("missing")
            except OSError as exc:
                raise VerificationError("backup metadata cannot be stat'ed for cache key") from exc
        for volatile in (self.COMPLETION_MARKER, ".iphone-backup-generation.json"):
            identities.append(f"{volatile}|volatile")
        payload_fp = self._payload_tree_fingerprint(backup_directory)
        return (
            resolved,
            manifest_digest,
            "|".join(identities),
            payload_fp,
            require_receipt,
            device_udid.casefold(),
            self._root_inventory_fingerprint(backup_directory),
        )

    def verify(self, backup_directory: Path, device_udid: str | None = None) -> VerificationEvidence:
        """Require receipt integrity and a complete payload audit for accepted backups."""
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
        try:
            cache_key = self._audit_cache_key(
                backup_directory,
                require_receipt=True,
                device_udid=expected_udid,
                manifest_digest=actual_digest,
            )
            cached = self._audit_cache.get(cache_key)
            if cached is not None:
                return cached
            with self._open_candidate(
                backup_directory, expected_udid, manifest_bytes=manifest_bytes_for_digest
            ) as backup:
                file_count, _total_size, details = self._audit_payload(
                    backup, backup_directory
                )
        except VerificationError:
            raise
        except Exception as exc:
            raise VerificationError(
                f"encrypted manifest payload audit failed ({type(exc).__name__})"
            ) from exc
        evidence = VerificationEvidence(
            level=VerificationLevel.PAYLOAD_AUDIT,
            verified_at=datetime.now(timezone.utc),
            file_count=file_count,
            manifest_ok=True,
            details=details,
        )
        if len(self._audit_cache) >= self._audit_cache_limit:
            self._audit_cache.pop(next(iter(self._audit_cache)))
        self._audit_cache[cache_key] = evidence
        return evidence