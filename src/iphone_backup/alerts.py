"""Once-daily alert orchestration with a persisted shared channel throttle."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime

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

    def storage_alert(self, free_bytes: int, now: datetime):
        state = self.state_store.load()
        assessment = assess_storage(free_bytes, state, now, self.timezone_name)
        if not assessment.alert_due:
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
        title = "iPhone backup SSD storage warning"
        body = (
            f"{assessment.reason}.\n"
            f"Available space: {free_gib:.1f} GiB.\n"
            "The backup scheduler will preserve the 50 GiB minimum reserve."
        )
        priority = 5 if free_bytes < 50 * 1024**3 else 3
        return self.dispatcher.send(Notification(title, body, priority))

    def full_backup_age_alert(self, now: datetime):
        state = self.state_store.load()
        assessment = assess_full_backup_age(state, now, self.timezone_name)
        if not assessment.alert_due:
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
