"""Interactive storage setup wizard for per-phone isolated stores.

Creates one config file per phone under
~/.config/iphone-backup/phones/<phone-name>.toml and points its
backup_root at <mount>/iphone_backup/wifi/<phone-name>.
"""
from __future__ import annotations

import asyncio
import os
import re
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path


class SetupWizardError(RuntimeError):
    """Setup could not complete safely."""


_PSEUDO_FSTYPES = {
    "proc", "sysfs", "devtmpfs", "devpts", "tmpfs", "overlay", "squashfs",
    "cgroup", "cgroup2", "pstore", "debugfs", "tracefs", "securityfs",
    "autofs", "mqueue", "hugetlbfs", "fusectl", "configfs", "efivarfs",
    "ramfs", "binfmt_misc", "rpc_pipefs", "nsfs", "bpf",
}


@dataclass(frozen=True)
class PhoneCandidate:
    udid: str
    name: str
    product_version: str


@dataclass(frozen=True)
class MountCandidate:
    mountpoint: Path
    fstype: str
    filesystem_uuid: str
    label: str
    free_bytes: int


def sanitize_phone_name(name: str, udid: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", (name or "").strip()).strip("-._")
    udid_clean = re.sub(r"[^A-Za-z0-9._-]+", "-", (udid or "").strip()).strip("-._")
    suffix = udid_clean or "unknown"
    if not cleaned:
        return f"iPhone-{suffix}"
    return f"{cleaned}-{suffix}"


async def _enumerate_paired_phones_async(timeout_seconds: float) -> list[PhoneCandidate]:
    try:
        from pymobiledevice3.lockdown import get_mobdev2_lockdowns
    except ImportError as exc:
        raise SetupWizardError("pymobiledevice3 Python API is unavailable") from exc

    found: list[PhoneCandidate] = []

    async def collect() -> None:
        iterator = get_mobdev2_lockdowns(only_paired=True, timeout=timeout_seconds)
        try:
            async for _ip, lockdown in iterator:
                async with lockdown:
                    try:
                        name = getattr(lockdown, "device_name", None)
                    except Exception:
                        name = None
                    if not name:
                        try:
                            name = await lockdown.get_value("DeviceName")
                        except Exception:
                            name = None
                    try:
                        version = lockdown.product_version
                    except Exception:
                        version = ""
                    found.append(PhoneCandidate(
                        udid=lockdown.udid,
                        name=str(name) if name else "",
                        product_version=str(version or ""),
                    ))
        finally:
            await iterator.aclose()

    try:
        await asyncio.wait_for(collect(), timeout=timeout_seconds)
    except asyncio.TimeoutError:
        pass
    except SetupWizardError:
        raise
    except Exception as exc:
        raise SetupWizardError(f"device enumeration failed ({type(exc).__name__})") from exc
    return found


def enumerate_paired_phones(timeout_seconds: float = 8.0) -> list[PhoneCandidate]:
    """List currently reachable paired phones with their user-set names."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(_enumerate_paired_phones_async(timeout_seconds))
    raise SetupWizardError("synchronous enumeration cannot run inside an event loop")


def _uuid_by_device() -> dict[tuple[int, int], str]:
    result: dict[tuple[int, int], str] = {}
    by_uuid = Path("/dev/disk/by-uuid")
    if not by_uuid.is_dir():
        return result
    for entry in by_uuid.iterdir():
        try:
            target = entry.resolve(strict=True)
            info = os.stat(target)
        except OSError:
            continue
        if os.path.isfile(target) or os.path.exists(target):
            result.setdefault((os.major(info.st_rdev), os.minor(info.st_rdev)), entry.name)
    return result


def _unescape_mount_field(value: str) -> str:
    return value.replace("\\040", " ").replace("\\011", "\t").replace("\\012", "\n").replace("\\134", "\\")


def enumerate_mounted_filesystems(
    mountinfo_path: Path = Path("/proc/self/mountinfo"),
) -> list[MountCandidate]:
    """List mounted real filesystems excluding pseudo filesystems and the root disk."""
    try:
        lines = mountinfo_path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise SetupWizardError(f"cannot read {mountinfo_path}: {exc}") from exc
    uuid_by_dev = _uuid_by_device()
    root_dev = None
    for line in lines:
        parts = line.split()
        if len(parts) > 4 and parts[4] == "/":
            root_dev = parts[2]
            break
    candidates: list[MountCandidate] = []
    seen: set[Path] = set()
    for line in lines:
        parts = line.split()
        if len(parts) < 7 or "-" not in parts:
            continue
        sep = parts.index("-")
        if sep + 2 >= len(parts):
            continue
        dev = parts[2]
        mountpoint = Path(_unescape_mount_field(parts[4]))
        fstype = parts[sep + 1]
        source = _unescape_mount_field(parts[sep + 2])
        if fstype in _PSEUDO_FSTYPES or fstype.startswith("fuse."):
            continue
        if mountpoint == Path("/"):
            continue
        if str(mountpoint).startswith(("/proc", "/sys", "/dev", "/run/user", "/boot")):
            continue
        if mountpoint in seen:
            continue
        major_minor = dev.split(":")
        filesystem_uuid = ""
        if len(major_minor) == 2 and all(x.isdigit() for x in major_minor):
            filesystem_uuid = uuid_by_dev.get((int(major_minor[0]), int(major_minor[1])), "")
        if not filesystem_uuid:
            continue
        if root_dev is not None and dev == root_dev:
            continue
        options = parts[5] if len(parts) > 5 else ""
        if "ro" in options.split(","):
            continue
        if not os.access(mountpoint, os.W_OK):
            continue
        label = Path(source).name if source else ""
        try:
            free_bytes = shutil.disk_usage(mountpoint).free
        except OSError:
            continue
        seen.add(mountpoint)
        candidates.append(MountCandidate(
            mountpoint=mountpoint,
            fstype=fstype,
            filesystem_uuid=filesystem_uuid,
            label=label,
            free_bytes=free_bytes,
        ))
    candidates.sort(key=lambda item: str(item.mountpoint))
    return candidates


def _prompt(prompt: str, default: str | None = None, input_func=input) -> str:
    suffix = f" [{default}]" if default else ""
    answer = input_func(f"{prompt}{suffix}: ").strip()
    if not answer and default is not None:
        return default
    return answer


def _toml_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def render_config_toml(
    *,
    udid: str,
    filesystem_uuid: str,
    mountpoint: Path,
    backup_root: Path,
    state_directory: Path,
    lock_path: Path,
    pymobiledevice3: str,
    secret_tool: str,
    keyring_service: str,
    timezone_name: str,
    backup_interval_days: int,
    full_interval_months: int,
) -> str:
    return (
        "[device]\n"
        f'udid = "{_toml_escape(udid)}"\n\n'
        "[storage]\n"
        f'filesystem_uuid = "{_toml_escape(filesystem_uuid)}"\n'
        f'mountpoint = "{_toml_escape(str(mountpoint))}"\n'
        f'backup_root = "{_toml_escape(str(backup_root))}"\n'
        "min_free_gib = 50\n"
        "alert_free_gib = 100\n\n"
        "[paths]\n"
        f'state_directory = "{_toml_escape(str(state_directory))}"\n'
        f'lock_path = "{_toml_escape(str(lock_path))}"\n\n'
        "[tools]\n"
        f'pymobiledevice3 = "{_toml_escape(pymobiledevice3)}"\n'
        f'secret_tool = "{_toml_escape(secret_tool)}"\n'
        f'keyring_service = "{_toml_escape(keyring_service)}"\n\n'
        "[schedule]\n"
        f'timezone = "{_toml_escape(timezone_name)}"\n'
        f"backup_interval_days = {backup_interval_days}\n"
        f"full_interval_months = {full_interval_months}\n"
        "discovery_timeout_seconds = 8\n"
        "backup_timeout_seconds = 28800\n"
        "space_check_interval_seconds = 30\n"
        "graceful_stop_seconds = 30\n"
        "terminate_seconds = 10\n"
        "kill_reap_seconds = 10\n"
        "laptop_battery_floor_start_percent = 30\n"
        "laptop_battery_floor_during_percent = 20\n"
        "phone_battery_floor_start_percent = 30\n"
        "phone_battery_floor_during_percent = 20\n"
        "battery_check_interval_seconds = 60\n"
        "attempt_deadline_hours = 48\n"
        "attempt_warning_repeat_hours = 24\n"
        "full_prewarning_stages_hours = [6, 3, 0.25]\n"
        "retry_backoff_base_seconds = 60\n"
        "retry_backoff_max_seconds = 3600\n"
        "retry_backoff_alert_after = 10\n\n"
        "# Notifications (optional): configure both channels when ready.\n"
        "[notifications]\n"
    )


def write_config_atomic(path: Path, text: str, *, force: bool) -> None:
    path = Path(path).expanduser()
    if path.exists() and not force:
        raise SetupWizardError(f"config already exists: {path} (use --force to replace)")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
        installed = False
        stream = None
        try:
            try:
                stream = os.fdopen(fd, "w", encoding="utf-8")
            except BaseException:
                try:
                    os.close(fd)
                finally:
                    fd = -1
                raise
            fd = -1
            with stream:
                stream.write(text)
                stream.flush()
                os.fsync(stream.fileno())
            from .config import BackupConfig, ConfigurationError
            try:
                BackupConfig.load(Path(temp_name))
            except ConfigurationError as exc:
                raise SetupWizardError(f"candidate config failed validation: {exc}") from exc
            if force:
                os.replace(temp_name, path)
            else:
                try:
                    os.link(temp_name, path)
                except FileExistsError as exc:
                    raise SetupWizardError(
                        f"config already exists: {path} (use --force to replace)"
                    ) from exc
                os.unlink(temp_name)
            installed = True
            try:
                dir_fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
            except OSError as exc:
                raise SetupWizardError(
                    f"config installed at {path}, but durability sync failed: {exc}"
                ) from exc
        except SetupWizardError:
            if not installed:
                try:
                    os.unlink(temp_name)
                except FileNotFoundError:
                    pass
            raise
        except BaseException:
            if fd >= 0:
                os.close(fd)
            if not installed:
                try:
                    os.unlink(temp_name)
                except FileNotFoundError:
                    pass
            raise
    except SetupWizardError:
        raise
    except OSError as exc:
        raise SetupWizardError(f"cannot write config {path}: {exc}") from exc


def run_setup(
    *,
    config_dir: Path | None = None,
    force: bool = False,
    input_func=input,
    print_func=print,
) -> Path:
    phones = []
    try:
        phones = enumerate_paired_phones()
    except SetupWizardError as exc:
        print_func(f"Device discovery unavailable: {exc}")
    if phones:
        print_func("Paired phones:")
        for index, phone in enumerate(phones, start=1):
            label = phone.name or "(name unavailable)"
            print_func(f"  {index}. {label} — {phone.udid}")
        choice = input_func(f"Select a phone [1]: ").strip() or "1"
        try:
            selected_phone = phones[int(choice) - 1]
        except (ValueError, IndexError) as exc:
            raise SetupWizardError("invalid phone selection") from exc
    else:
        udid = input_func("Enter the iPhone UDID: ").strip()
        if not re.fullmatch(r"[0-9A-Fa-f-]{16,64}", udid):
            raise SetupWizardError("invalid UDID format")
        selected_phone = PhoneCandidate(udid=udid.upper(), name="", product_version="")
    if not re.fullmatch(r"[0-9A-Fa-f-]{16,64}", selected_phone.udid):
        raise SetupWizardError("invalid UDID format")

    mounts = enumerate_mounted_filesystems()
    if not mounts:
        raise SetupWizardError("no mounted external filesystems with UUIDs were found")
    print_func("Mounted filesystems:")
    for index, mount in enumerate(mounts, start=1):
        free_gib = mount.free_bytes // (1024 ** 3)
        print_func(
            f"  {index}. {mount.mountpoint} ({mount.fstype}, uuid {mount.filesystem_uuid}, label {mount.label}, {free_gib} GiB free)"
        )
    choice = input_func("Select the backup drive [1]: ").strip() or "1"
    try:
        selected_mount = mounts[int(choice) - 1]
    except (ValueError, IndexError) as exc:
        raise SetupWizardError("invalid drive selection") from exc

    phone_folder = sanitize_phone_name(selected_phone.name, selected_phone.udid)
    default_root = selected_mount.mountpoint / "iphone_backup" / "wifi" / phone_folder
    backup_root_text = _prompt("Backup root", str(default_root), input_func=input_func)
    try:
        resolved_mount = selected_mount.mountpoint.resolve(strict=False)
        backup_root = Path(backup_root_text).expanduser().resolve(strict=False)
        backup_root.relative_to(resolved_mount)
    except ValueError as exc:
        raise SetupWizardError("backup root must be under the selected mountpoint") from exc
    except OSError as exc:
        raise SetupWizardError(f"cannot resolve backup root or mountpoint: {exc}") from exc
    if backup_root == resolved_mount:
        raise SetupWizardError("backup root must be a subfolder of the selected mountpoint, not the mountpoint itself")
    try:
        non_empty = backup_root.exists() and any(backup_root.iterdir())
    except OSError as exc:
        raise SetupWizardError(f"cannot inspect backup root {backup_root}: {exc}") from exc
    if non_empty:
        raise SetupWizardError(
            f"backup root already exists and is not empty: {backup_root}; refusing to overwrite existing data"
        )

    default_state = Path.home() / ".local" / "state" / "iphone-backup" / phone_folder
    state_text = _prompt("State directory", str(default_state), input_func=input_func)
    try:
        state_directory = Path(state_text).expanduser().resolve(strict=False)
    except OSError as exc:
        raise SetupWizardError(f"cannot resolve state directory: {exc}") from exc
    try:
        state_directory.relative_to(resolved_mount)
    except ValueError:
        pass
    else:
        raise SetupWizardError("state directory must be on the internal disk, outside the backup drive")
    lock_path = state_directory / "runner.lock"

    pymobiledevice3 = _prompt("pymobiledevice3 path", "~/iphone-verify-env/bin/pymobiledevice3", input_func=input_func)
    secret_tool = _prompt("secret-tool path", "/usr/bin/secret-tool", input_func=input_func)
    timezone_name = _prompt("Timezone", "Europe/Brussels", input_func=input_func)
    backup_interval_days_text = _prompt("Backup interval (days)", "5", input_func=input_func)
    full_interval_months_text = _prompt("Full interval (months)", "3", input_func=input_func)
    try:
        backup_interval_days = int(backup_interval_days_text)
        full_interval_months = int(full_interval_months_text)
    except ValueError as exc:
        raise SetupWizardError("intervals must be integers") from exc
    if backup_interval_days <= 0 or full_interval_months <= 0:
        raise SetupWizardError("intervals must be positive integers")

    text = render_config_toml(
        udid=selected_phone.udid,
        filesystem_uuid=selected_mount.filesystem_uuid,
        mountpoint=selected_mount.mountpoint,
        backup_root=backup_root,
        state_directory=state_directory,
        lock_path=lock_path,
        pymobiledevice3=str(Path(pymobiledevice3).expanduser()),
        secret_tool=secret_tool,
        keyring_service="iphone-backup",
        timezone_name=timezone_name,
        backup_interval_days=backup_interval_days,
        full_interval_months=full_interval_months,
    )

    base_dir = Path(config_dir).expanduser() if config_dir else (Path.home() / ".config" / "iphone-backup" / "phones")
    config_path = base_dir / f"{phone_folder}.toml"
    write_config_atomic(config_path, text, force=force)

    print_func(f"Config written: {config_path}")
    print_func(
        "Next step: iphone-backup --config "
        f"{config_path} initialize --confirm-device-udid {selected_phone.udid} "
        f"--confirm-backup-root {backup_root} --confirm-writer-stopped"
    )
    return config_path