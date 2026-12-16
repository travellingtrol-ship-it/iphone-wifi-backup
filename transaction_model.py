# SPDX-License-Identifier: GPL-3.0-or-later
"""Executable reference model for the A/B transaction protocol.

This model is an acceptance oracle for the filesystem implementation. It is
intentionally independent of the backup device and real backup directories.
It models durable journal state separately from SSD namespace state so tests
can inject a crash between either persistence operation.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum


class Phase(StrEnum):
    PREPARING = "PREPARING"
    CANDIDATE_READY = "CANDIDATE_READY"
    SWAP_INTENT = "SWAP_INTENT"
    OLD_PARKED = "OLD_PARKED"
    NEW_INSTALLED = "NEW_INSTALLED"
    INSTALLED_VERIFIED = "INSTALLED_VERIFIED"
    COMMITTED = "COMMITTED"
    RETIRE_INTENT = "RETIRE_INTENT"
    RETIRING = "RETIRING"
    DONE = "DONE"
    ROLLBACK_INTENT = "ROLLBACK_INTENT"
    CANDIDATE_REJECT_INTENT = "CANDIDATE_REJECT_INTENT"
    CANDIDATE_REJECTED = "CANDIDATE_REJECTED"
    PREVIOUS_RESTORE_INTENT = "PREVIOUS_RESTORE_INTENT"
    PREVIOUS_RESTORED = "PREVIOUS_RESTORED"
    ROLLED_BACK = "ROLLED_BACK"
    NEEDS_OPERATOR = "NEEDS_OPERATOR"


@dataclass
class Store:
    """In-memory stand-in for SSD paths and the separate internal state file."""
    paths: dict[str, str] = field(default_factory=dict)
    journal: dict = field(default_factory=dict)
    scheduler_credit: str | None = None
    free_gib: int = 500

    def snapshot(self):
        return Store(dict(self.paths), dict(self.journal),
                     self.scheduler_credit, self.free_gib)


class Transaction:
    ACTIVE = "active"
    STAGING = "staging"
    ROLLBACK = "rollback"
    QUARANTINE = "quarantine"
    REJECTED = "rejected"

    def __init__(self, store: Store, candidate: str, previous: str):
        self.s = store
        self.candidate = candidate
        self.previous = previous

    def _record(self, phase: Phase):
        self.s.journal.update(phase=phase.value,
                              candidate=self.candidate,
                              previous=self.previous)

    def prepare(self):
        if self.ACTIVE not in self.s.paths:
            raise RuntimeError("active generation missing")
        if self.STAGING in self.s.paths:
            raise RuntimeError("staging path already exists")
        self.s.paths[self.STAGING] = self.candidate
        self._record(Phase.PREPARING)

    def candidate_ready(self, verified=True, durable=True):
        if self.s.paths.get(self.STAGING) != self.candidate:
            raise RuntimeError("staging identity mismatch")
        if not verified or not durable:
            raise RuntimeError("candidate failed verification or durability barrier")
        self._record(Phase.CANDIDATE_READY)

    def swap_intent(self):
        if self.s.journal.get("phase") != Phase.CANDIDATE_READY.value:
            raise RuntimeError("candidate not ready")
        if self.s.paths.get(self.ACTIVE) != self.previous:
            raise RuntimeError("previous identity mismatch")
        self._record(Phase.SWAP_INTENT)

    def park_previous(self):
        if self.s.journal.get("phase") != Phase.SWAP_INTENT.value:
            raise RuntimeError("swap intent missing")
        if self.s.paths.get(self.ACTIVE) != self.previous or self.ROLLBACK in self.s.paths:
            raise RuntimeError("unsafe previous-generation rename")
        self.s.paths[self.ROLLBACK] = self.s.paths.pop(self.ACTIVE)
        self._record(Phase.OLD_PARKED)

    def install_candidate(self):
        if self.s.paths.get(self.ROLLBACK) != self.previous:
            raise RuntimeError("rollback identity mismatch")
        if self.s.paths.get(self.STAGING) != self.candidate or self.ACTIVE in self.s.paths:
            raise RuntimeError("candidate staging identity mismatch")
        self.s.paths[self.ACTIVE] = self.s.paths.pop(self.STAGING)
        self._record(Phase.NEW_INSTALLED)

    def verify_installed(self, verified=True):
        if self.s.paths.get(self.ACTIVE) != self.candidate or not verified:
            raise RuntimeError("installed candidate verification failed")
        self._record(Phase.INSTALLED_VERIFIED)

    def commit(self):
        if self.s.journal.get("phase") != Phase.INSTALLED_VERIFIED.value:
            raise RuntimeError("installed candidate not verified")
        if self.s.paths.get(self.ACTIVE) != self.candidate:
            raise RuntimeError("candidate identity changed before commit")
        # This represents one atomic internal state replacement containing
        # both scheduler progress and the transaction's COMMITTED phase.
        self.s.scheduler_credit = self.candidate
        self._record(Phase.COMMITTED)

    def begin_retirement(self, verified=True, mount_valid=True):
        if self.s.journal.get("phase") not in {
            Phase.COMMITTED.value, Phase.RETIRE_INTENT.value,
            Phase.RETIRING.value,
        }:
            raise RuntimeError("transaction is not committed")
        if not mount_valid or self.s.paths.get(self.ACTIVE) != self.candidate or not verified:
            self._record(Phase.NEEDS_OPERATOR)
            raise RuntimeError("committed candidate cannot be revalidated")
        if self.ROLLBACK in self.s.paths:
            if self.s.paths[self.ROLLBACK] != self.previous:
                self._record(Phase.NEEDS_OPERATOR)
                raise RuntimeError("rollback identity mismatch")
            self._record(Phase.RETIRE_INTENT)
            self.s.paths[self.QUARANTINE] = self.s.paths.pop(self.ROLLBACK)
        self._record(Phase.RETIRING)

    def retire_step(self, fail=False):
        if self.s.journal.get("phase") not in {
            Phase.RETIRING.value, Phase.RETIRE_INTENT.value,
        }:
            raise RuntimeError("retirement not active")
        if self.s.paths.get(self.ACTIVE) != self.candidate:
            self._record(Phase.NEEDS_OPERATOR)
            raise RuntimeError("active candidate changed during retirement")
        if fail:
            return False
        self.s.paths.pop(self.QUARANTINE, None)
        self._record(Phase.DONE)
        return True

    def rollback_intent(self):
        if self.s.journal.get("phase") not in {
            Phase.SWAP_INTENT.value, Phase.OLD_PARKED.value,
            Phase.NEW_INSTALLED.value, Phase.INSTALLED_VERIFIED.value,
        }:
            raise RuntimeError("transaction is not pre-commit")
        if self.s.scheduler_credit == self.candidate:
            raise RuntimeError("committed transaction cannot roll back")
        self._record(Phase.ROLLBACK_INTENT)

    def reject_candidate(self):
        if self.s.journal.get("phase") not in {
            Phase.ROLLBACK_INTENT.value, Phase.CANDIDATE_REJECT_INTENT.value,
        }:
            raise RuntimeError("rollback intent missing")
        if self.ACTIVE in self.s.paths:
            if self.s.paths[self.ACTIVE] != self.candidate or self.REJECTED in self.s.paths:
                self._record(Phase.NEEDS_OPERATOR)
                raise RuntimeError("candidate identity ambiguous")
            self._record(Phase.CANDIDATE_REJECT_INTENT)
            self.s.paths[self.REJECTED] = self.s.paths.pop(self.ACTIVE)
        self._record(Phase.CANDIDATE_REJECTED)

    def restore_previous(self):
        if self.s.journal.get("phase") not in {
            Phase.CANDIDATE_REJECTED.value, Phase.PREVIOUS_RESTORE_INTENT.value,
        }:
            raise RuntimeError("candidate has not been rejected")
        # A crash can occur after rollback->active rename but before the
        # PREVIOUS_RESTORED journal write. Recognize only the exact expected
        # identity at active with rollback absent.
        if (self.s.paths.get(self.ACTIVE) == self.previous
                and self.ROLLBACK not in self.s.paths):
            self._record(Phase.PREVIOUS_RESTORED)
            return
        if (self.s.paths.get(self.ROLLBACK) != self.previous
                or self.ACTIVE in self.s.paths):
            self._record(Phase.NEEDS_OPERATOR)
            raise RuntimeError("previous generation identity ambiguous")
        self._record(Phase.PREVIOUS_RESTORE_INTENT)
        self.s.paths[self.ACTIVE] = self.s.paths.pop(self.ROLLBACK)
        self._record(Phase.PREVIOUS_RESTORED)

    def finish_rollback(self):
        if self.s.journal.get("phase") != Phase.PREVIOUS_RESTORED.value:
            raise RuntimeError("previous generation not restored")
        if self.s.paths.get(self.ACTIVE) != self.previous:
            self._record(Phase.NEEDS_OPERATOR)
            raise RuntimeError("restored generation identity mismatch")
        self.s.journal["phase"] = Phase.ROLLED_BACK.value


def recover_committed_retirement(store: Store, candidate: str, previous: str,
                                 verified=True, mount_valid=True):
    """Restart entry point: post-commit recovery only retires, never rolls back."""
    tx = Transaction(store, candidate, previous)
    if store.journal.get("phase") in {
        Phase.COMMITTED.value, Phase.RETIRE_INTENT.value, Phase.RETIRING.value,
    }:
        tx.begin_retirement(verified=verified, mount_valid=mount_valid)
        return tx.retire_step()
    return False
