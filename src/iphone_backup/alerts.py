"""Daily alert orchestration with one shared throttle across both channels and alert types."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from zoneinfo import ZoneInfo

from .models import PersistentState
from .monitor import assess_full_backup_age, assess_storage
from .notifications import Notification, NotificationDispatcher
from .state_store import StateStore


class AlertService:
    def __init__(
        self,
        state_store: StateStore,
        dispatcher: NotificationDispatcher,
        *,
        timezone_name: str,
    ):
        self.state_store = state_store
        self.dispatcher = dispatcher
        self.timezone_name = timezone_name
        self.timezone = ZoneInfo(timezone_name)

    def _already_sent_today(self, state: PersistentState, now: datetime) -> bool:
        sent_at = max(
            (value for value in (state.last_storage_alert_at, state.last_full_backup_alert_at) if value is not None),
            default=None,
        )
        return sent_at is not None and sent_at.astimezone(self.timezone).date() == now.astimezone(self.timezone).date()

    def daily_alert(self, free_bytes: int, now: datetime):
        """Combine due conditions into one email and one iPhone notification per local day."""
        state = self.state_store.load()
        storage = assess_storage(free_bytes, state, now, self.timezone_name)
        full_age = assess_full_backup_age(state, now, self.timezone_name)
        if not storage.alert_due and not full_age.alert_due:
            return []
        if self._already_sent_today(state, now):
            return []

        def update(current: PersistentState) -> PersistentState:
            return PersistentState(
                revision=current.revision,
                scheduler=current.scheduler,
                transaction=current.transaction,
                last_storage_alert_at=now if storage.alert_due else current.last_storage_alert_at,
                last_full_backup_alert_at=now if full_age.alert_due else current.last_full_backup_alert_at,
            )
        self.state_store.update(update)

        parts = []
        if storage.alert_due:
            free_gib = free_bytes / 1024**3
            parts.append(
                f"Storage: {storage.reason}. Available space: {free_gib:.1f} GiB. "
                "The backup scheduler preserves the 50 GiB minimum reserve."
            )
        if full_age.alert_due:
            parts.append(
                f"Full backup: {full_age.reason}. A successful full backup is required "
                "to refresh the A/B recovery set."
            )
        priority = 5 if free_bytes < 50 * 1024**3 and storage.alert_due else 3
        return self.dispatcher.send(Notification(
            "iPhone backup maintenance warning",
            "\n".join(parts),
            priority,
        ))

    def storage_alert(self, free_bytes: int, now: datetime):
        state = self.state_store.load()
        assessment = assess_storage(free_bytes, state, now, self.timezone_name)
        if not assessment.alert_due or self._already_sent_today(state, now):
            return []
        self.state_store.update(
            lambda current: PersistentState(
                revision=current.revision,
                scheduler=current.scheduler,
                transaction=current.transaction,
                last_storage_alert_at=now,
                last_full_backup_alert_at=current.last_full_backup_alert_at,
            )
        )
        free_gib = free_bytes / 1024**3
        priority = 5 if free_bytes < 50 * 1024**3 else 3
        return self.dispatcher.send(Notification(
            "iPhone backup SSD storage warning",
            f"{assessment.reason}. Available space: {free_gib:.1f} GiB.",
            priority,
        ))

    def full_backup_age_alert(self, now: datetime):
        state = self.state_store.load()
        assessment = assess_full_backup_age(state, now, self.timezone_name)
        if not assessment.alert_due or self._already_sent_today(state, now):
            return []
        self.state_store.update(
            lambda current: PersistentState(
                revision=current.revision,
                scheduler=current.scheduler,
                transaction=current.transaction,
                last_storage_alert_at=current.last_storage_alert_at,
                last_full_backup_alert_at=now,
            )
        )
        body = (
            f"{assessment.reason}.\n"
            "A successful full backup is required to refresh the A/B recovery set."
        )
        return self.dispatcher.send(Notification("iPhone backup full refresh overdue", body, 3))
