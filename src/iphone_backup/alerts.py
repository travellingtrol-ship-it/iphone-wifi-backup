"""Per-alert-class daily throttling with independent email and iPhone delivery."""
from __future__ import annotations

import json
import os
import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from .durability import atomic_write_json, open_directory_nofollow
from .monitor import GIB, assess_backup_age, assess_full_refresh, assess_storage
from .notifications import Notification, NotificationDispatcher
from .state_store import StateStore


ALERT_CLASSES = ("storage", "backup_age", "full_refresh", "operational")


class AlertService:
    def __init__(
        self,
        state_store: StateStore,
        dispatcher: NotificationDispatcher,
        *,
        timezone_name: str,
        min_free_bytes: int = 50 * GIB,
        alert_free_bytes: int = 100 * GIB,
    ):
        self.state_store = state_store
        self.dispatcher = dispatcher
        self.timezone_name = timezone_name
        self.timezone = ZoneInfo(timezone_name)
        self.min_free_bytes = min_free_bytes
        self.alert_free_bytes = alert_free_bytes

    def _channel_deliveries(self) -> dict[str, dict[str, datetime]]:
        """Read schema 2 per-class delivery timestamps; safely migrate schema 1."""
        path = self.state_store.path.with_name("alert-delivery.json")
        try:
            parent_fd = open_directory_nofollow(path.parent)
        except (OSError, RuntimeError) as exc:
            raise RuntimeError("alert delivery state directory cannot be opened safely") from exc
        try:
            try:
                info = os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)
            except FileNotFoundError:
                return {"email": {}, "iphone": {}}
            except OSError as exc:
                raise RuntimeError("alert delivery state cannot be inspected safely") from exc
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise RuntimeError("alert delivery state must be a single-link regular file")
            flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
            try:
                fd = os.open(path.name, flags, dir_fd=parent_fd)
                with os.fdopen(fd, "rb") as stream:
                    opened = os.fstat(stream.fileno())
                    if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                        raise RuntimeError("alert delivery state changed while opening")
                    raw_bytes = stream.read(65537)
                if len(raw_bytes) > 65536:
                    raise RuntimeError("alert delivery state exceeds its size limit")
                raw = json.loads(raw_bytes.decode("utf-8"))
            except RuntimeError:
                raise
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise RuntimeError("alert delivery state cannot be read safely") from exc
        finally:
            os.close(parent_fd)

        if not isinstance(raw, dict):
            raise RuntimeError("alert delivery state has an unsupported schema")
        version = raw.get("schema_version")
        deliveries: dict[str, dict[str, datetime]] = {"email": {}, "iphone": {}}
        if version == 1:
            # The old shared per-channel throttle may have represented a
            # combined warning. Conservatively migrate it to every class for
            # that local day so migration cannot create duplicate alerts.
            for channel in deliveries:
                value = raw.get(channel)
                if value is not None:
                    timestamp = self._parse_timestamp(value)
                    deliveries[channel] = {kind: timestamp for kind in ALERT_CLASSES}
            return deliveries
        if version != 2:
            raise RuntimeError("alert delivery state has an unsupported schema")

        for channel in deliveries:
            values = raw.get(channel, {})
            if not isinstance(values, dict) or set(values) - set(ALERT_CLASSES):
                raise RuntimeError("alert delivery class map is malformed")
            deliveries[channel] = {
                kind: self._parse_timestamp(value)
                for kind, value in values.items()
            }
        return deliveries

    @staticmethod
    def _parse_timestamp(value: object) -> datetime:
        if not isinstance(value, str):
            raise RuntimeError("alert delivery timestamp is malformed")
        try:
            timestamp = datetime.fromisoformat(value)
        except ValueError as exc:
            raise RuntimeError("alert delivery timestamp is malformed") from exc
        if timestamp.tzinfo is None or timestamp.utcoffset() is None:
            raise RuntimeError("alert delivery timestamp lacks a timezone")
        return timestamp

    def _record_channel_deliveries(
        self, now: datetime, delivered: dict[str, set[str]]
    ) -> None:
        deliveries = self._channel_deliveries()
        for channel, classes in delivered.items():
            for kind in classes:
                if channel in deliveries and kind in ALERT_CLASSES:
                    deliveries[channel][kind] = now
        payload = {
            "schema_version": 2,
            **{
                channel: {
                    kind: timestamp.astimezone(self.timezone).isoformat()
                    for kind, timestamp in values.items()
                }
                for channel, values in deliveries.items()
            },
        }
        atomic_write_json(
            self.state_store.path.with_name("alert-delivery.json"),
            payload,
            mode=0o600,
        )

    def _send_classes(
        self,
        messages: dict[str, str],
        now: datetime,
        *,
        priority: int = 3,
        title: str = "iPhone backup maintenance warning",
        cooldowns: dict[str, timedelta] | None = None,
    ):
        """Send each class to channels whose own daily slot is still available."""
        if not messages:
            return []
        deliveries = self._channel_deliveries()
        local_date = now.astimezone(self.timezone).date()
        cooldowns = cooldowns or {}
        groups: dict[frozenset[str], set[str]] = {}
        for channel, channel_deliveries in deliveries.items():
            daily_already_sent = any(
                kind in channel_deliveries
                and channel_deliveries[kind].astimezone(self.timezone).date() == local_date
                for kind in ("storage", "backup_age", "operational")
            )
            due_kinds = set()
            for kind in messages:
                last_sent = channel_deliveries.get(kind)
                if kind in cooldowns:
                    due_now = (
                        last_sent is None
                        or now.astimezone(timezone.utc) - last_sent.astimezone(timezone.utc) >= cooldowns[kind]
                    )
                else:
                    due_now = (
                        last_sent is None
                        or last_sent.astimezone(self.timezone).date() != local_date
                    )
                # A non-daily full-refresh notice must not create a second
                # same-day notification after a daily maintenance warning.
                if kind == "full_refresh" and daily_already_sent:
                    due_now = False
                if due_now:
                    due_kinds.add(kind)
            due = frozenset(due_kinds)
            if due:
                groups.setdefault(due, set()).add(channel)

        all_results = []
        for classes, channels in groups.items():
            body = "\n".join(messages[kind] for kind in ALERT_CLASSES if kind in classes)
            results = self.dispatcher.send(
                Notification(title, body, priority),
                channels=channels,
            )
            all_results.extend(results)
            successful: dict[str, set[str]] = {}
            for result in results:
                if result.delivered:
                    successful[result.channel] = set(classes)
            if successful:
                self._record_channel_deliveries(now, successful)
        return all_results

    def _backup_age_baseline(self, state, now: datetime) -> datetime | None:
        """Start the ten-day clock once when no successful backup exists yet."""
        if state.scheduler.last_success_at is not None:
            return None
        path = self.state_store.path.with_name("backup-age-baseline.json")
        try:
            parent_fd = open_directory_nofollow(path.parent)
        except (OSError, RuntimeError) as exc:
            raise RuntimeError("backup-age baseline directory cannot be opened safely") from exc
        try:
            try:
                info = os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)
            except FileNotFoundError:
                baseline = now.astimezone(self.timezone)
                atomic_write_json(
                    path,
                    {"schema_version": 1, "started_at": baseline.isoformat()},
                    mode=0o600,
                )
                return baseline
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 4096:
                raise RuntimeError("backup-age baseline must be a bounded single-link regular file")
            fd = os.open(
                path.name,
                os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0),
                dir_fd=parent_fd,
            )
            with os.fdopen(fd, "rb") as stream:
                opened = os.fstat(stream.fileno())
                if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                    raise RuntimeError("backup-age baseline changed while opening")
                raw = stream.read(4097)
            if len(raw) > 4096:
                raise RuntimeError("backup-age baseline exceeds its size limit")
        except RuntimeError:
            raise
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RuntimeError("backup-age baseline cannot be read safely") from exc
        finally:
            os.close(parent_fd)
        try:
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict) or set(data) != {"schema_version", "started_at"} or data["schema_version"] != 1:
                raise RuntimeError("backup-age baseline has an unsupported schema")
            return self._parse_timestamp(data["started_at"])
        except (UnicodeDecodeError, json.JSONDecodeError, KeyError, TypeError) as exc:
            raise RuntimeError("backup-age baseline is malformed") from exc

    def _full_refresh_baselines(self, state, now: datetime) -> dict[str, datetime]:
        """Persist the first-known age baseline for slots without a recorded full."""
        path = self.state_store.path.with_name("full-refresh-baseline.json")
        try:
            parent_fd = open_directory_nofollow(path.parent)
        except (OSError, RuntimeError) as exc:
            raise RuntimeError("full-refresh baseline directory cannot be opened safely") from exc
        try:
            try:
                info = os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)
            except FileNotFoundError:
                baseline = state.scheduler.last_success_at
                if baseline is None:
                    baseline = self._backup_age_baseline(state, now) or now
                slots: dict[str, datetime] = {}
                if state.scheduler.last_full_a_at is None:
                    slots["A"] = baseline
                if state.scheduler.last_full_b_at is None:
                    if state.scheduler.last_full_a_at is not None:
                        slots["B"] = state.scheduler.last_full_a_at + timedelta(days=5)
                    else:
                        slots["B"] = baseline
                if state.scheduler.last_full_b_at is not None and state.scheduler.last_full_a_at is None:
                    slots["A"] = state.scheduler.last_full_b_at - timedelta(days=5)
                payload = {
                    "schema_version": 1,
                    "slots": {
                        slot: value.astimezone(self.timezone).isoformat()
                        for slot, value in slots.items()
                    },
                }
                atomic_write_json(path, payload, mode=0o600)
                return slots
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 4096:
                raise RuntimeError("full-refresh baseline must be a bounded single-link regular file")
            fd = os.open(
                path.name,
                os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0),
                dir_fd=parent_fd,
            )
            with os.fdopen(fd, "rb") as stream:
                opened = os.fstat(stream.fileno())
                if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                    raise RuntimeError("full-refresh baseline changed while opening")
                raw = stream.read(4097)
            if len(raw) > 4096:
                raise RuntimeError("full-refresh baseline exceeds its size limit")
        except RuntimeError:
            raise
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RuntimeError("full-refresh baseline cannot be read safely") from exc
        finally:
            os.close(parent_fd)
        try:
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict) or set(data) != {"schema_version", "slots"} or data["schema_version"] != 1:
                raise RuntimeError("full-refresh baseline has an unsupported schema")
            values = data["slots"]
            if not isinstance(values, dict) or set(values) - {"A", "B"}:
                raise RuntimeError("full-refresh baseline slot map is malformed")
            return {slot: self._parse_timestamp(value) for slot, value in values.items()}
        except (UnicodeDecodeError, json.JSONDecodeError, KeyError, TypeError) as exc:
            raise RuntimeError("full-refresh baseline is malformed") from exc

    def daily_alert(self, free_bytes: int, now: datetime):
        """Evaluate storage and backup-age conditions without sharing their throttle slots."""
        state = self.state_store.load()
        storage = assess_storage(
            free_bytes, state, now, self.timezone_name,
            min_free_bytes=self.min_free_bytes,
            alert_free_bytes=self.alert_free_bytes,
        )
        backup_age = assess_backup_age(state, now, baseline_at=self._backup_age_baseline(state, now))
        messages: dict[str, str] = {}
        if storage.alert_due:
            free_gib = free_bytes / GIB
            messages["storage"] = (
                f"Storage: {storage.reason}. Available space: {free_gib:.1f} GiB. "
                f"The backup scheduler preserves the {self.min_free_bytes / GIB:g} GiB minimum reserve."
            )
        if backup_age.alert_due:
            messages["backup_age"] = (
                f"Backup age: {backup_age.reason}. A successful incremental or full backup resets this warning."
            )
        full_refresh = assess_full_refresh(
            state, now, self._full_refresh_baselines(state, now)
        )
        if full_refresh.alert_due:
            messages["full_refresh"] = (
                f"Quarterly full refresh: {full_refresh.reason}. "
                "This is separate from the ten-day warning, which counts every successful backup."
            )
        priority = 5 if free_bytes < self.min_free_bytes and storage.alert_due else 3
        return self._send_classes(
            messages,
            now,
            priority=priority,
            cooldowns={"full_refresh": timedelta(days=30)},
        )

    def full_refresh_alert(self, now: datetime):
        """Send a monthly, non-daily warning if a slot's quarterly full materially slipped."""
        state = self.state_store.load()
        assessment = assess_full_refresh(
            state, now, self._full_refresh_baselines(state, now)
        )
        if not assessment.alert_due:
            return []
        return self._send_classes(
            {
                "full_refresh": (
                    f"Quarterly full refresh: {assessment.reason}. "
                    "This does not replace the ten-day warning based on any successful backup."
                )
            },
            now,
            priority=2,
            title="iPhone backup quarterly full refresh overdue",
            cooldowns={"full_refresh": timedelta(days=30)},
        )

    def storage_alert(self, free_bytes: int, now: datetime):
        state = self.state_store.load()
        assessment = assess_storage(
            free_bytes, state, now, self.timezone_name,
            min_free_bytes=self.min_free_bytes,
            alert_free_bytes=self.alert_free_bytes,
        )
        if not assessment.alert_due:
            return []
        priority = 5 if free_bytes < self.min_free_bytes else 3
        return self._send_classes(
            {"storage": f"{assessment.reason}. Available space: {free_bytes / GIB:.1f} GiB."},
            now,
            priority=priority,
            title="iPhone backup SSD storage warning",
        )

    def backup_age_alert(self, now: datetime):
        state = self.state_store.load()
        assessment = assess_backup_age(state, now, baseline_at=self._backup_age_baseline(state, now))
        if not assessment.alert_due:
            return []
        return self._send_classes(
            {"backup_age": f"{assessment.reason}. A successful incremental or full backup resets this warning."},
            now,
            title="iPhone backup overdue",
        )

    def operational_alert(self, message: str, now: datetime):
        """Throttle persistent operator-blocked and unattended-configuration warnings separately."""
        if not message.strip():
            raise ValueError("operational alert message is required")
        return self._send_classes(
            {"operational": message.strip()},
            now,
            priority=4,
            title="iPhone backup needs attention",
        )
