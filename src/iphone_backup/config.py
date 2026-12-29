"""Strict TOML configuration for the clean iPhone backup runner."""
from __future__ import annotations

import math
import re
import tomllib
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo


_UDID = re.compile(r"^[0-9A-Fa-f-]{16,64}$")


class ConfigurationError(ValueError):
    """Configuration is incomplete, inconsistent or unsafe."""


@dataclass(frozen=True)
class NotificationConfig:
    sendmail: str | None = None
    email_sender: str | None = None
    email_recipient: str | None = None
    ntfy_server: str | None = None
    ntfy_topic: str | None = None
    ntfy_token_service: str = "iphone-backup-notifications"
    ntfy_token_key: str = "ntfy-token"


@dataclass(frozen=True)
class BackupConfig:
    device_udid: str
    filesystem_uuid: str
    storage_mountpoint: Path
    backup_root: Path
    state_directory: Path
    lock_path: Path
    pymobiledevice3: Path
    secret_tool: str
    keyring_service: str
    timezone_name: str
    discovery_timeout_seconds: float
    backup_timeout_seconds: int
    space_check_interval_seconds: float
    graceful_stop_seconds: float
    terminate_seconds: float
    kill_reap_seconds: float
    min_free_bytes: int
    alert_free_bytes: int
    notifications: NotificationConfig
    laptop_battery_floor_start_percent: int = 30
    laptop_battery_floor_during_percent: int = 20
    phone_battery_floor_start_percent: int = 30
    phone_battery_floor_during_percent: int = 20
    battery_check_interval_seconds: int = 60
    attempt_deadline_hours: int = 48
    attempt_warning_repeat_hours: int = 24
    full_prewarning_stages_hours: tuple[float, ...] = (6, 3, 0.25)
    retry_backoff_base_seconds: int = 60
    retry_backoff_max_seconds: int = 3600
    retry_backoff_alert_after: int = 10
    backup_interval_days: int = 5
    full_interval_months: int = 3

    @property
    def slot_a_backup_directory(self) -> Path:
        return self.backup_root / "A" / "Backup"

    @property
    def slot_a_state_directory(self) -> Path:
        return self.backup_root / "A" / "State"

    @property
    def slot_a_logs_directory(self) -> Path:
        return self.backup_root / "A" / "Logs"

    @property
    def slot_b_backup_directory(self) -> Path:
        return self.backup_root / "B" / "Backup"

    @property
    def slot_b_state_directory(self) -> Path:
        return self.backup_root / "B" / "State"

    @property
    def slot_b_logs_directory(self) -> Path:
        return self.backup_root / "B" / "Logs"

    @property
    def coordinator_directory(self) -> Path:
        return self.backup_root / "Coordinator"

    @property
    def coordinator_state_path(self) -> Path:
        return self.coordinator_directory / "coordinator.json"

    @property
    def coordinator_lock_path(self) -> Path:
        return self.coordinator_directory / "run.lock"

    def slot_paths(self, slot: str) -> dict[str, Path]:
        """Return the isolated paths for one slot without touching the filesystem."""
        if slot not in {"A", "B"}:
            raise ConfigurationError("slot must be A or B")
        root = self.backup_root / slot
        return {
            "backup": root / "Backup",
            "state": root / "State",
            "logs": root / "Logs",
        }

    def slot_backup_root(self, slot: str) -> Path:
        """Return the isolated slot backup root (the directory holding <UDID>)."""
        if slot == "A":
            return self.slot_a_backup_directory
        if slot == "B":
            return self.slot_b_backup_directory
        raise ConfigurationError("slot must be A or B")

    def validate_layout(self) -> None:
        """Refuse legacy roots without modifying any existing data."""
        shared_state = self.state_directory / "state.json"
        if shared_state.exists() or shared_state.is_symlink():
            raise ConfigurationError(
                "pre-2b shared state detected at "
                f"{shared_state}; the file and legacy root are untouched; "
                "automatic migration is refused; configure a fresh backup root"
            )

        legacy_markers = (
            self.backup_root / "Backup-A",
            self.backup_root / "Backup-B",
        )
        present = [
            marker for marker in legacy_markers
            if marker.exists() or marker.is_symlink()
        ]

        # Shared logs corroborate a legacy root when its old backup layout
        # is present. Logs alone are not sufficient to classify a fresh root.
        if present:
            for log_path in (
                self.state_directory / "runner.log",
                self.state_directory / "pymobiledevice3.log",
            ):
                if log_path.exists() or log_path.is_symlink():
                    present.append(log_path)

        if present:
            names = ", ".join(str(marker) for marker in present)
            raise ConfigurationError(
                "legacy layout detected; the old root is untouched; "
                "use a fresh root or an explicitly designed manual migration "
                f"(legacy markers: {names})"
            )

    @classmethod
    def load(cls, path: Path) -> "BackupConfig":
        try:
            with Path(path).open("rb") as stream:
                raw = tomllib.load(stream)
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise ConfigurationError(
                f"cannot read configuration file: {exc}"
            ) from exc

        allowed_sections = {
            "device", "storage", "paths", "tools", "schedule", "notifications"
        }
        unknown_sections = set(raw) - allowed_sections
        if unknown_sections:
            raise ConfigurationError(
                "unknown configuration sections: "
                + ", ".join(sorted(unknown_sections))
            )

        def section(name: str, allowed: set[str]) -> dict[str, Any]:
            value = raw.get(name, {})
            if not isinstance(value, dict):
                raise ConfigurationError(f"[{name}] must be a table")
            extra = set(value) - allowed
            if extra:
                raise ConfigurationError(
                    f"unknown [{name}] keys: {', '.join(sorted(extra))}"
                )
            return value

        device = section("device", {"udid"})
        storage = section(
            "storage",
            {
                "filesystem_uuid", "mountpoint", "backup_root",
                "min_free_gib", "alert_free_gib",
            },
        )
        paths = section("paths", {"state_directory", "lock_path"})
        tools = section(
            "tools", {"pymobiledevice3", "secret_tool", "keyring_service"}
        )
        schedule = section(
            "schedule",
            {
                "timezone", "discovery_timeout_seconds",
                "backup_timeout_seconds", "space_check_interval_seconds",
                "graceful_stop_seconds", "terminate_seconds",
                "kill_reap_seconds", "laptop_battery_floor_start_percent",
                "laptop_battery_floor_during_percent",
                "phone_battery_floor_start_percent",
                "phone_battery_floor_during_percent",
                "battery_check_interval_seconds", "attempt_deadline_hours",
                "attempt_warning_repeat_hours", "full_prewarning_stages_hours",
                "retry_backoff_base_seconds", "retry_backoff_max_seconds",
                "retry_backoff_alert_after", "backup_interval_days",
                "full_interval_months",
            },
        )
        notifications = section(
            "notifications",
            {
                "sendmail", "email_sender", "email_recipient", "ntfy_server",
                "ntfy_topic", "ntfy_token_service", "ntfy_token_key",
            },
        )

        def required(
            table: dict[str, Any], key: str, section_name: str
        ) -> Any:
            if key not in table or table[key] in (None, ""):
                raise ConfigurationError(
                    f"missing [{section_name}] {key}"
                )
            return table[key]

        udid = str(required(device, "udid", "device")).upper()
        fs_uuid = str(required(storage, "filesystem_uuid", "storage"))
        if not _UDID.fullmatch(udid):
            raise ConfigurationError("device UDID has an invalid format")
        try:
            fs_uuid = str(uuid.UUID(fs_uuid))
        except ValueError as exc:
            raise ConfigurationError(
                "filesystem UUID has an invalid format"
            ) from exc

        mountpoint = Path(
            str(required(storage, "mountpoint", "storage"))
        ).expanduser()
        backup_root = Path(
            str(required(storage, "backup_root", "storage"))
        ).expanduser()
        state_dir = Path(
            str(required(paths, "state_directory", "paths"))
        ).expanduser()
        lock_path = Path(
            str(required(paths, "lock_path", "paths"))
        ).expanduser()
        executable = Path(
            str(required(tools, "pymobiledevice3", "tools"))
        ).expanduser()
        secret_tool = str(tools.get("secret_tool", "/usr/bin/secret-tool"))
        keyring_service = str(tools.get("keyring_service", "iphone-backup"))

        for name, value in (
            ("mountpoint", mountpoint),
            ("backup_root", backup_root),
            ("state_directory", state_dir),
            ("lock_path", lock_path),
            ("pymobiledevice3", executable),
        ):
            if not value.is_absolute():
                raise ConfigurationError(f"{name} must be an absolute path")

        try:
            # Resolve existing symlink components before containment checks.
            # StateStore and the runner lock must still use no-follow opens
            # when accessing paths at runtime.
            mountpoint = mountpoint.resolve(strict=False)
            backup_root = backup_root.resolve(strict=False)
            state_dir = state_dir.resolve(strict=False)
            lock_path = lock_path.resolve(strict=False)
        except OSError as exc:
            raise ConfigurationError(
                f"cannot resolve configured paths safely: {exc}"
            ) from exc

        if not Path(secret_tool).is_absolute():
            raise ConfigurationError(
                "tools.secret_tool must be an absolute path"
            )
        if not keyring_service.strip():
            raise ConfigurationError(
                "tools.keyring_service must be non-empty"
            )

        for name, value in (
            ("mountpoint", mountpoint),
            ("backup_root", backup_root),
            ("state_directory", state_dir),
            ("lock_path", lock_path),
            ("pymobiledevice3", executable),
        ):
            if not value.is_absolute():
                raise ConfigurationError(f"{name} must be an absolute path")

        try:
            backup_root.relative_to(mountpoint)
        except ValueError as exc:
            raise ConfigurationError(
                "backup_root must be beneath storage.mountpoint"
            ) from exc

        try:
            state_dir.relative_to(mountpoint)
        except ValueError:
            pass
        else:
            raise ConfigurationError(
                "state_directory must be on the internal disk, "
                "outside the external SSD"
            )

        try:
            ZoneInfo(str(schedule.get("timezone", "Europe/Brussels")))
        except Exception as exc:
            raise ConfigurationError(
                "schedule.timezone is not a valid IANA timezone"
            ) from exc

        # Keep validating the legacy configured lock_path for compatibility
        # with existing config files. The isolated coordinator lock used by
        # the new persistence layer is coordinator_lock_path.
        try:
            lock_path.relative_to(state_dir)
        except ValueError as exc:
            raise ConfigurationError(
                "lock_path must be inside state_directory"
            ) from exc

        reserved_lock_paths = {
            state_dir,
            state_dir / "state.json",
            state_dir / "state.json.lock",
            state_dir / "runner.log",
            state_dir / "pymobiledevice3.log",
            state_dir / "pymobiledevice3.log.1",
            state_dir / "pymobiledevice3.log.rotate",
            state_dir / "settings-audit",
            state_dir / "alert-quota.json",
            state_dir / "alert-delivery.json",
        }
        if lock_path.parent != state_dir or lock_path in reserved_lock_paths:
            raise ConfigurationError(
                "lock_path must be a dedicated file directly inside state_directory"
            )

        notification_config = NotificationConfig(**notifications)
        for key in (
            "sendmail", "email_sender", "email_recipient", "ntfy_server",
            "ntfy_topic", "ntfy_token_service", "ntfy_token_key",
        ):
            value = getattr(notification_config, key)
            if value is not None and not isinstance(value, str):
                raise ConfigurationError(
                    f"notifications.{key} must be text"
                )

        if (
            notification_config.sendmail
            and not Path(notification_config.sendmail).is_absolute()
        ):
            raise ConfigurationError(
                "notifications.sendmail must be an absolute path"
            )
        if bool(notification_config.email_sender) != bool(
            notification_config.email_recipient
        ):
            raise ConfigurationError(
                "email_sender and email_recipient must be configured together"
            )
        if notification_config.email_sender and not notification_config.sendmail:
            raise ConfigurationError(
                "sendmail is required when email delivery is configured"
            )
        if bool(notification_config.ntfy_server) != bool(
            notification_config.ntfy_topic
        ):
            raise ConfigurationError(
                "ntfy_server and ntfy_topic must be configured together"
            )

        if notification_config.ntfy_server:
            try:
                parsed_ntfy = urlparse(notification_config.ntfy_server)
                ntfy_hostname = parsed_ntfy.hostname
                ntfy_port = parsed_ntfy.port
            except ValueError as exc:
                message = (
                    "notifications.ntfy_server has an invalid port"
                    if "Port out of range" in str(exc)
                    else "notifications.ntfy_server is malformed"
                )
                raise ConfigurationError(message) from exc

            if ntfy_port is not None and not 1 <= ntfy_port <= 65535:
                raise ConfigurationError(
                    "notifications.ntfy_server has an invalid port"
                )
            if (
                parsed_ntfy.scheme != "https"
                or not parsed_ntfy.netloc
                or not ntfy_hostname
                or parsed_ntfy.username
                or parsed_ntfy.password
                or parsed_ntfy.path not in ("", "/")
                or parsed_ntfy.query
                or parsed_ntfy.fragment
            ):
                raise ConfigurationError(
                    "notifications.ntfy_server must be an HTTPS URL "
                    "without embedded credentials"
                )

        if notification_config.ntfy_topic and not re.fullmatch(
            r"[A-Za-z0-9_-]{1,64}", notification_config.ntfy_topic
        ):
            raise ConfigurationError(
                "notifications.ntfy_topic must be 1–64 letters, "
                "digits, underscores or hyphens"
            )
        if (
            not notification_config.ntfy_token_service.strip()
            or not notification_config.ntfy_token_key.strip()
        ):
            raise ConfigurationError(
                "notification token service and key must be non-empty"
            )

        email_configured = bool(
            notification_config.email_sender
            and notification_config.email_recipient
            and notification_config.sendmail
        )
        iphone_configured = bool(
            notification_config.ntfy_server and notification_config.ntfy_topic
        )
        if email_configured != iphone_configured:
            raise ConfigurationError(
                "email and iPhone push channels must be configured together"
            )

        def positive_number(
            table: dict[str, Any], key: str, default: float
        ) -> float:
            try:
                raw_value = table.get(key, default)
                if isinstance(raw_value, bool) or not isinstance(
                    raw_value, (int, float)
                ):
                    raise ValueError("value must be numeric")
                value = float(raw_value)
            except (TypeError, ValueError, OverflowError) as exc:
                raise ConfigurationError(
                    f"{key} must be a valid number"
                ) from exc
            if not math.isfinite(value) or value <= 0:
                raise ConfigurationError(
                    f"{key} must be finite and positive"
                )
            return value

        def positive_integer(
            table: dict[str, Any], key: str, default: int
        ) -> int:
            try:
                raw_value = table.get(key, default)
                if isinstance(raw_value, bool) or not isinstance(raw_value, int):
                    raise ValueError("value must be an integer")
                value = raw_value
            except (TypeError, ValueError, OverflowError) as exc:
                raise ConfigurationError(
                    f"{key} must be a valid integer"
                ) from exc
            if value <= 0:
                raise ConfigurationError(f"{key} must be positive")
            return value

        min_free = positive_integer(storage, "min_free_gib", 50) * 1024**3
        alert_free = positive_integer(storage, "alert_free_gib", 100) * 1024**3
        if min_free <= 0 or alert_free <= min_free:
            raise ConfigurationError(
                "alert_free_gib must be greater than min_free_gib"
            )

        backup_timeout = positive_integer(
            schedule, "backup_timeout_seconds", 8 * 60 * 60
        )
        floors = {}
        for key, default in (
            ("laptop_battery_floor_start_percent", 30),
            ("laptop_battery_floor_during_percent", 20),
            ("phone_battery_floor_start_percent", 30),
            ("phone_battery_floor_during_percent", 20),
        ):
            value = schedule.get(key, default)
            if (
                isinstance(value, bool)
                or not isinstance(value, int)
                or not 0 <= value < 100
            ):
                raise ConfigurationError(
                    f"{key} must be an integer from 0 to 99"
                )
            floors[key] = value

        battery_interval = positive_integer(
            schedule, "battery_check_interval_seconds", 60
        )
        deadline_hours = positive_integer(
            schedule, "attempt_deadline_hours", 48
        )
        repeat_hours = positive_integer(
            schedule, "attempt_warning_repeat_hours", 24
        )
        backoff_base = positive_integer(
            schedule, "retry_backoff_base_seconds", 60
        )
        backoff_max = positive_integer(
            schedule, "retry_backoff_max_seconds", 3600
        )
        backoff_alert = positive_integer(
            schedule, "retry_backoff_alert_after", 10
        )
        backup_interval_days = positive_integer(
            schedule, "backup_interval_days", 5
        )
        full_interval_months = positive_integer(
            schedule, "full_interval_months", 3
        )
        if backoff_max < backoff_base:
            raise ConfigurationError(
                "retry_backoff_max_seconds must be >= retry_backoff_base_seconds"
            )

        stages = schedule.get(
            "full_prewarning_stages_hours", [6, 3, 0.25]
        )
        if (
            not isinstance(stages, list)
            or not stages
            or any(
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or float(value) not in {6.0, 3.0, 0.25}
                for value in stages
            )
            or len({float(value) for value in stages}) != len(stages)
        ):
            raise ConfigurationError(
                "full_prewarning_stages_hours must contain unique values "
                "from 6, 3 and 0.25"
            )

        config = cls(
            device_udid=udid,
            filesystem_uuid=fs_uuid.lower(),
            storage_mountpoint=mountpoint,
            backup_root=backup_root,
            state_directory=state_dir,
            lock_path=lock_path,
            pymobiledevice3=executable,
            secret_tool=secret_tool,
            keyring_service=keyring_service,
            timezone_name=str(
                schedule.get("timezone", "Europe/Brussels")
            ),
            discovery_timeout_seconds=positive_number(
                schedule, "discovery_timeout_seconds", 8.0
            ),
            backup_timeout_seconds=backup_timeout,
            space_check_interval_seconds=positive_number(
                schedule, "space_check_interval_seconds", 30.0
            ),
            graceful_stop_seconds=positive_number(
                schedule, "graceful_stop_seconds", 30.0
            ),
            terminate_seconds=positive_number(
                schedule, "terminate_seconds", 10.0
            ),
            kill_reap_seconds=positive_number(
                schedule, "kill_reap_seconds", 10.0
            ),
            min_free_bytes=min_free,
            alert_free_bytes=alert_free,
            notifications=notification_config,
            **floors,
            battery_check_interval_seconds=battery_interval,
            attempt_deadline_hours=deadline_hours,
            attempt_warning_repeat_hours=repeat_hours,
            full_prewarning_stages_hours=tuple(
                float(value) for value in stages
            ),
            retry_backoff_base_seconds=backoff_base,
            retry_backoff_max_seconds=backoff_max,
            retry_backoff_alert_after=backoff_alert,
            backup_interval_days=backup_interval_days,
            full_interval_months=full_interval_months,
        )
        config.validate_layout()
        return config