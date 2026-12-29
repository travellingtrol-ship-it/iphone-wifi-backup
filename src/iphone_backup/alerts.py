"""Daily alert orchestration with one shared throttle across both channels and alert types."""
from __future__ import annotations

import json
import logging
import os
import stat
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from .durability import atomic_write_json, open_directory_nofollow
from .models import PersistentState
from .monitor import (
    GIB,
    assess_full_backup_age,
    assess_storage,
    assess_no_verified_backup,
)
from .notifications import Notification, NotificationDispatcher
from .state_store import StateStore


class AlertService:
    def __init__(
        self,
        state_store: StateStore,
        dispatcher: NotificationDispatcher,
        *,
        timezone_name: str,
        min_free_bytes: int = 50 * GIB,
        alert_free_bytes: int = 100 * GIB,
        full_interval_months: int = 3,
    ):
        self.state_store = state_store
        self.dispatcher = dispatcher
        self.timezone_name = timezone_name
        self.timezone = ZoneInfo(timezone_name)
        self.min_free_bytes = min_free_bytes
        self.alert_free_bytes = alert_free_bytes
        self.full_interval_months = full_interval_months

    @property
    def coordinator_directory(self) -> Path:
        return self.state_store.config.coordinator_directory

    def _channel_deliveries_path(self) -> Path:
        return self.coordinator_directory / "alert-delivery.json"

    def _alert_quota_path(self) -> Path:
        return self.coordinator_directory / "alert-quota.json"

    def _read_json_file(self, path: Path, label: str) -> dict | None:
        try:
            parent_fd = open_directory_nofollow(path.parent)
        except (OSError, RuntimeError) as exc:
            raise RuntimeError(
                f"{label} state directory cannot be opened safely"
            ) from exc

        try:
            try:
                info = os.stat(
                    path.name,
                    dir_fd=parent_fd,
                    follow_symlinks=False,
                )
            except FileNotFoundError:
                return None
            except OSError as exc:
                raise RuntimeError(
                    f"{label} state cannot be inspected safely"
                ) from exc

            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise RuntimeError(
                    f"{label} state must be a single-link regular file"
                )

            flags = (
                os.O_RDONLY
                | getattr(os, "O_CLOEXEC", 0)
                | getattr(os, "O_NOFOLLOW", 0)
            )
            try:
                fd = os.open(path.name, flags, dir_fd=parent_fd)
                with os.fdopen(fd, "rb") as stream:
                    opened = os.fstat(stream.fileno())
                    if (opened.st_dev, opened.st_ino) != (
                        info.st_dev,
                        info.st_ino,
                    ):
                        raise RuntimeError(
                            f"{label} state changed while opening"
                        )
                    raw_bytes = stream.read(65537)

                if len(raw_bytes) > 65536:
                    raise RuntimeError(
                        f"{label} state exceeds its size limit"
                    )
                raw = json.loads(raw_bytes.decode("utf-8"))
            except RuntimeError:
                raise
            except (OSError, UnicodeDecodeError, ValueError) as exc:
                raise RuntimeError(
                    f"{label} state cannot be read safely"
                ) from exc
        finally:
            os.close(parent_fd)

        if not isinstance(raw, dict):
            raise RuntimeError(f"{label} state is malformed")
        return raw

    def _channel_deliveries(self) -> dict[str, datetime]:
        raw = self._read_json_file(
            self._channel_deliveries_path(),
            "alert delivery",
        )
        if raw is None:
            return {}
        if raw.get("schema_version") != 1:
            raise RuntimeError(
                "alert delivery state has an unsupported schema"
            )

        allowed = {"schema_version", "email", "iphone"}
        if set(raw) - allowed:
            raise RuntimeError(
                "alert delivery state contains unknown fields"
            )

        deliveries: dict[str, datetime] = {}
        for channel in ("email", "iphone"):
            value = raw.get(channel)
            if value is None:
                continue
            if not isinstance(value, str):
                raise RuntimeError(
                    "alert delivery timestamp is malformed"
                )
            try:
                timestamp = datetime.fromisoformat(value)
            except ValueError as exc:
                raise RuntimeError(
                    "alert delivery timestamp is malformed"
                ) from exc
            if timestamp.tzinfo is None or timestamp.utcoffset() is None:
                raise RuntimeError(
                    "alert delivery timestamp lacks a timezone"
                )
            deliveries[channel] = timestamp
        return deliveries

    def _channels_due_today(self, now: datetime) -> set[str]:
        deliveries = self._channel_deliveries()
        local_date = now.astimezone(self.timezone).date()
        return {
            channel
            for channel in ("email", "iphone")
            if channel not in deliveries
            or deliveries[channel].astimezone(self.timezone).date()
            != local_date
        }

    def _record_channel_deliveries(
        self,
        now: datetime,
        channels: set[str],
    ) -> None:
        deliveries = self._channel_deliveries()
        for channel in channels:
            if channel in {"email", "iphone"}:
                deliveries[channel] = now

        payload = {
            "schema_version": 1,
            **{
                channel: deliveries[channel]
                .astimezone(self.timezone)
                .isoformat()
                for channel in ("email", "iphone")
                if channel in deliveries
            },
        }
        atomic_write_json(
            self._channel_deliveries_path(),
            payload,
            mode=0o600,
        )

    def _type_deliveries(self) -> dict[str, dict[str, datetime]]:
        raw = self._read_json_file(
            self._alert_quota_path(),
            "alert quota",
        )
        if raw is None:
            return {}
        if raw.get("schema_version") != 1:
            raise RuntimeError(
                "alert quota state has an unsupported schema"
            )

        result: dict[str, dict[str, datetime]] = {}
        for alert_type, channels in raw.items():
            if alert_type == "schema_version":
                continue
            if not isinstance(alert_type, str) or not isinstance(
                channels, dict
            ):
                raise RuntimeError("alert quota record is malformed")

            parsed: dict[str, datetime] = {}
            for channel, value in channels.items():
                if (
                    channel not in {"email", "iphone"}
                    or not isinstance(value, str)
                ):
                    raise RuntimeError(
                        "alert quota channel record is malformed"
                    )
                try:
                    stamp = datetime.fromisoformat(value)
                except ValueError as exc:
                    raise RuntimeError(
                        "alert quota timestamp is malformed"
                    ) from exc
                if stamp.tzinfo is None or stamp.utcoffset() is None:
                    raise RuntimeError(
                        "alert quota timestamp lacks timezone"
                    )
                parsed[channel] = stamp
            result[alert_type] = parsed
        return result

    def _type_channels_due_today(
        self,
        alert_type: str,
        now: datetime,
    ) -> set[str]:
        sent = self._type_deliveries().get(alert_type, {})
        local_date = now.astimezone(self.timezone).date()
        return {
            channel
            for channel in ("email", "iphone")
            if channel not in sent
            or sent[channel].astimezone(self.timezone).date()
            != local_date
        }

    def _record_type_delivery(
        self,
        alert_type: str,
        now: datetime,
        channels: set[str],
    ) -> None:
        deliveries = self._type_deliveries()
        sent = deliveries.setdefault(alert_type, {})
        for channel in channels:
            if channel in {"email", "iphone"}:
                sent[channel] = now

        payload = {"schema_version": 1}
        for kind, values in deliveries.items():
            payload[kind] = {
                channel: stamp.astimezone(self.timezone).isoformat()
                for channel, stamp in values.items()
            }
        atomic_write_json(
            self._alert_quota_path(),
            payload,
            mode=0o600,
        )

    def send_typed_alert(
        self,
        alert_type: str,
        notification: Notification,
        now: datetime,
    ):
        return self._send(
            notification,
            now,
            storage_due=False,
            full_due=False,
            alert_type=alert_type,
        )

    def no_verified_backup_alert(self, now: datetime):
        assessment = assess_no_verified_backup(
            self.state_store.load(),
            now,
        )
        if not assessment.alert_due:
            return []
        return self._send(
            Notification(
                "No verified iPhone backup recently",
                assessment.reason
                + ". Resolve the current attempt before the recovery "
                "window grows further.",
                4,
            ),
            now,
            storage_due=False,
            full_due=False,
            alert_type="no_verified",
        )

    def _record_event(
        self,
        now: datetime,
        *,
        storage_due: bool,
        full_due: bool,
    ) -> None:
        def update(current: PersistentState) -> PersistentState:
            return PersistentState(
                revision=current.revision,
                scheduler=current.scheduler,
                transaction=current.transaction,
                last_storage_alert_at=(
                    now if storage_due else current.last_storage_alert_at
                ),
                last_full_backup_alert_at=(
                    now if full_due else current.last_full_backup_alert_at
                ),
                pending_settings_audit=current.pending_settings_audit,
                last_fallback_warning=current.last_fallback_warning,
            )

        self.state_store.update(update)

    def _send(
        self,
        notification: Notification,
        now: datetime,
        *,
        storage_due: bool,
        full_due: bool,
        alert_type: str,
    ):
        try:
            channels = self._type_channels_due_today(alert_type, now)
        except (OSError, RuntimeError):
            logging.getLogger("iphone_backup").exception(
                "could not read alert quota state for %s; "
                "skipping notification without affecting backup work",
                alert_type,
            )
            return []

        if not channels:
            return []

        results = self.dispatcher.send(
            notification,
            channels=channels,
        )
        successful = {
            result.channel
            for result in results
            if result.delivered
        }

        if successful:
            try:
                self._record_type_delivery(
                    alert_type,
                    now,
                    successful,
                )
            except (OSError, RuntimeError):
                # Delivery already happened. Report bookkeeping failure, but
                # never let a broken quota file prevent the backup retry path.
                logging.getLogger("iphone_backup").exception(
                    "could not persist alert quota state for %s",
                    alert_type,
                )

            if alert_type in {"storage", "full_age"}:
                self._record_event(
                    now,
                    storage_due=storage_due,
                    full_due=full_due,
                )

        return results

    def daily_alert(self, free_bytes: int, now: datetime):
        """Send a combined warning, retrying only channels that failed earlier today."""
        state = self.state_store.load()
        storage = assess_storage(
            free_bytes,
            state,
            now,
            self.timezone_name,
            min_free_bytes=self.min_free_bytes,
            alert_free_bytes=self.alert_free_bytes,
        )
        full_age = assess_full_backup_age(
            state,
            now,
            self.timezone_name,
        )
        if not storage.alert_due and not full_age.alert_due:
            return []

        parts = []
        if storage.alert_due:
            free_gib = free_bytes / GIB
            parts.append(
                f"Storage: {storage.reason}. Available space: "
                f"{free_gib:.1f} GiB. The backup scheduler preserves "
                f"the {self.min_free_bytes / GIB:g} GiB minimum reserve."
            )
        if full_age.alert_due:
            parts.append(
                f"Full backup: {full_age.reason}. A successful full backup "
                "is required to refresh the A/B recovery set."
            )

        priority = (
            5
            if free_bytes < self.min_free_bytes and storage.alert_due
            else 3
        )
        return self._send(
            Notification(
                "iPhone backup maintenance warning",
                "\n".join(parts),
                priority,
            ),
            now,
            storage_due=storage.alert_due,
            full_due=full_age.alert_due,
            alert_type="maintenance",
        )

    def fallback_warning_alert(self, message: str, now: datetime):
        """Send fallback warning at most once per day per channel."""
        notification = Notification(
            "iPhone backup fallback needs attention",
            message,
            3,
        )
        return self._send(
            notification,
            now,
            storage_due=False,
            full_due=False,
            alert_type="fallback",
        )

    def storage_alert(self, free_bytes: int, now: datetime):
        state = self.state_store.load()
        assessment = assess_storage(
            free_bytes,
            state,
            now,
            self.timezone_name,
            min_free_bytes=self.min_free_bytes,
            alert_free_bytes=self.alert_free_bytes,
        )
        if not assessment.alert_due:
            return []

        priority = 5 if free_bytes < self.min_free_bytes else 3
        return self._send(
            Notification(
                "iPhone backup SSD storage warning",
                f"{assessment.reason}. Available space: "
                f"{free_bytes / GIB:.1f} GiB.",
                priority,
            ),
            now,
            storage_due=True,
            full_due=False,
            alert_type="storage",
        )

    def full_backup_age_alert(self, now: datetime):
        state = self.state_store.load()
        assessment = assess_full_backup_age(
            state,
            now,
            self.timezone_name,
            full_interval_months=self.full_interval_months,
        )
        if not assessment.alert_due:
            return []

        body = (
            f"{assessment.reason}.\n"
            "A successful full backup is required to refresh the A/B "
            "recovery set."
        )
        return self._send(
            Notification(
                "iPhone backup full refresh overdue",
                body,
                3,
            ),
            now,
            storage_due=False,
            full_due=True,
            alert_type="full_age",
        )