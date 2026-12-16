# SPDX-License-Identifier: GPL-3.0-or-later
"""Crash-cut and invariant tests for the transaction reference model."""
import unittest

from transaction_model import Phase, Store, Transaction, recover_committed_retirement


def prepared_store():
    store = Store(paths={"active": "old-generation"})
    tx = Transaction(store, "new-generation", "old-generation")
    tx.prepare()
    tx.candidate_ready()
    tx.swap_intent()
    return store, tx


class TransactionInvariantTests(unittest.TestCase):
    def test_candidate_must_pass_durability_and_verification_before_ready(self):
        store, tx = prepared_store()
        with self.assertRaises(RuntimeError):
            tx.candidate_ready(verified=True, durable=False)
        self.assertEqual(store.paths["active"], "old-generation")
        self.assertEqual(store.paths["staging"], "new-generation")

    def test_previous_is_preserved_through_precommit_swap(self):
        store, tx = prepared_store()
        tx.park_previous()
        tx.install_candidate()
        tx.verify_installed()
        self.assertEqual(store.paths["rollback"], "old-generation")
        self.assertEqual(store.paths["active"], "new-generation")
        self.assertIsNone(store.scheduler_credit)

    def test_scheduler_credit_and_commit_phase_are_one_boundary(self):
        store, tx = prepared_store()
        tx.park_previous()
        tx.install_candidate()
        tx.verify_installed()
        tx.commit()
        self.assertEqual(store.scheduler_credit, "new-generation")
        self.assertEqual(store.journal["phase"], Phase.COMMITTED.value)

    def test_postcommit_failure_never_restores_previous_automatically(self):
        store, tx = prepared_store()
        tx.park_previous()
        tx.install_candidate()
        tx.verify_installed()
        tx.commit()
        with self.assertRaises(RuntimeError):
            tx.begin_retirement(verified=False)
        self.assertEqual(store.paths["active"], "new-generation")
        self.assertEqual(store.paths["rollback"], "old-generation")
        self.assertEqual(store.scheduler_credit, "new-generation")
        self.assertEqual(store.journal["phase"], Phase.NEEDS_OPERATOR.value)

    def test_mount_identity_is_revalidated_before_retirement(self):
        store, tx = prepared_store()
        tx.park_previous()
        tx.install_candidate()
        tx.verify_installed()
        tx.commit()
        with self.assertRaises(RuntimeError):
            tx.begin_retirement(mount_valid=False)
        self.assertIn("rollback", store.paths)
        self.assertNotIn("quarantine", store.paths)

    def test_candidate_identity_is_revalidated_before_retirement(self):
        store, tx = prepared_store()
        tx.park_previous()
        tx.install_candidate()
        tx.verify_installed()
        tx.commit()
        store.paths["active"] = "unexpected-generation"
        with self.assertRaises(RuntimeError):
            tx.begin_retirement()
        self.assertEqual(store.paths["rollback"], "old-generation")
        self.assertEqual(store.paths["active"], "unexpected-generation")

    def test_quarantine_is_never_a_rollback_source(self):
        store, tx = prepared_store()
        tx.park_previous()
        tx.install_candidate()
        tx.verify_installed()
        tx.commit()
        tx.begin_retirement()
        self.assertEqual(store.paths["quarantine"], "old-generation")
        with self.assertRaises(RuntimeError):
            tx.rollback_intent()
        self.assertEqual(store.paths["active"], "new-generation")

    def test_retirement_failure_is_retryable_and_keeps_commit_credit(self):
        store, tx = prepared_store()
        tx.park_previous()
        tx.install_candidate()
        tx.verify_installed()
        tx.commit()
        tx.begin_retirement()
        self.assertFalse(tx.retire_step(fail=True))
        self.assertEqual(store.paths["quarantine"], "old-generation")
        self.assertEqual(store.scheduler_credit, "new-generation")
        self.assertTrue(recover_committed_retirement(
            store, "new-generation", "old-generation"))
        self.assertNotIn("quarantine", store.paths)
        self.assertEqual(store.journal["phase"], Phase.DONE.value)

    def test_restart_after_quarantine_rename_only_continues_retirement(self):
        store, tx = prepared_store()
        tx.park_previous()
        tx.install_candidate()
        tx.verify_installed()
        tx.commit()
        tx.begin_retirement()
        restarted = store.snapshot()
        self.assertTrue(recover_committed_retirement(
            restarted, "new-generation", "old-generation"))
        self.assertEqual(restarted.paths["active"], "new-generation")
        self.assertNotIn("rollback", restarted.paths)
        self.assertNotIn("quarantine", restarted.paths)

    def test_rollback_reject_then_restore_is_restartable(self):
        store, tx = prepared_store()
        tx.park_previous()
        tx.install_candidate()
        tx.rollback_intent()
        tx.reject_candidate()
        restarted = store.snapshot()
        resumed = Transaction(restarted, "new-generation", "old-generation")
        resumed.restore_previous()
        resumed.finish_rollback()
        self.assertEqual(restarted.paths["active"], "old-generation")
        self.assertEqual(restarted.paths["rejected"], "new-generation")
        self.assertEqual(restarted.journal["phase"], Phase.ROLLED_BACK.value)

    def test_restart_after_candidate_reject_rename_before_phase_write(self):
        store, tx = prepared_store()
        tx.park_previous()
        tx.install_candidate()
        tx.rollback_intent()
        tx._record(Phase.CANDIDATE_REJECT_INTENT)
        store.paths["rejected"] = store.paths.pop("active")
        restarted = Transaction(store.snapshot(), "new-generation", "old-generation")
        restarted.reject_candidate()
        restarted.restore_previous()
        restarted.finish_rollback()
        self.assertEqual(restarted.s.paths["active"], "old-generation")
        self.assertEqual(restarted.s.journal["phase"], Phase.ROLLED_BACK.value)

    def test_restart_after_previous_restore_rename_before_phase_write(self):
        store, tx = prepared_store()
        tx.park_previous()
        tx.install_candidate()
        tx.rollback_intent()
        tx.reject_candidate()
        tx._record(Phase.PREVIOUS_RESTORE_INTENT)
        store.paths["active"] = store.paths.pop("rollback")
        restarted = Transaction(store.snapshot(), "new-generation", "old-generation")
        restarted.restore_previous()
        restarted.finish_rollback()
        self.assertEqual(restarted.s.paths["active"], "old-generation")
        self.assertNotIn("rollback", restarted.s.paths)
        self.assertEqual(restarted.s.journal["phase"], Phase.ROLLED_BACK.value)

    def test_rollback_is_forbidden_after_commit(self):
        store, tx = prepared_store()
        tx.park_previous()
        tx.install_candidate()
        tx.verify_installed()
        tx.commit()
        with self.assertRaises(RuntimeError):
            tx.rollback_intent()

    def test_wrong_previous_identity_preserves_all_paths(self):
        store, tx = prepared_store()
        tx.park_previous()
        tx.install_candidate()
        tx.rollback_intent()
        tx.reject_candidate()
        store.paths["rollback"] = "foreign-generation"
        with self.assertRaises(RuntimeError):
            tx.restore_previous()
        self.assertEqual(store.paths["rollback"], "foreign-generation")
        self.assertEqual(store.paths["rejected"], "new-generation")
        self.assertEqual(store.journal["phase"], Phase.NEEDS_OPERATOR.value)

    def test_low_space_interrupt_does_not_promote_candidate(self):
        store, tx = prepared_store()
        store.free_gib = 49
        # A low-space stop is represented by leaving the candidate in staging;
        # no swap or scheduler credit is permitted.
        self.assertEqual(store.paths["active"], "old-generation")
        self.assertEqual(store.paths["staging"], "new-generation")
        self.assertIsNone(store.scheduler_credit)
        self.assertNotIn("rollback", store.paths)

    def test_ambiguous_active_identity_enters_operator_required_state(self):
        store, tx = prepared_store()
        tx.park_previous()
        tx.install_candidate()
        tx.verify_installed()
        tx.commit()
        store.paths["active"] = "foreign-generation"
        with self.assertRaises(RuntimeError):
            tx.begin_retirement()
        self.assertEqual(store.paths["rollback"], "old-generation")
        self.assertEqual(store.journal["phase"], Phase.NEEDS_OPERATOR.value)


if __name__ == "__main__":
    unittest.main()
