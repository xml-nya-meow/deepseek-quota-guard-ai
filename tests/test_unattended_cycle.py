"""Run the real Tk scheduler against a permit-aware, entirely local platform."""
from concurrent.futures import Future
from decimal import Decimal
from types import SimpleNamespace
import tkinter as tk
import unittest
from unittest.mock import patch

import test_scheduler_workflow as scheduler
from quota_guard.ui import App
from quota_guard.browser_service import BrowserService, check_identity
from quota_guard.core import AccountMismatch, DataStore, GuardError, Person
from quota_guard.operator_status import OperatorCollectionError
from quota_guard.revocation_permit import RevocationNotSubmitted


class RecoveryPlatform(scheduler.SyntheticPlatform):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.read_failures = []
        self.verify_failures = []
        self.preparation_failure = None
        self.preparation_reason = 'KEY_TARGET_NOT_DELETABLE'

    def result(self, args):
        check_identity(self.keys, args['account_id'], args['known_keys'])
        result = super().result(args)
        if not result['requested_tracking_ids']:
            result.update(reason_code='NO_MANAGED_KEYS', totals=None, retryable=False)
        return result

    def submit(self, action, **args):
        future = Future()
        if action == 'collect' and self.read_failures:
            self.calls.append((action, args))
            response = self.read_failures.pop(0)
            if isinstance(response, Exception):
                future.set_exception(response)
            else:
                future.set_result({**self.result(args), **response})
        elif action == 'verify_revoke':
            self.calls.append((action, args))
            if self.verify_failures:
                future.set_exception(self.verify_failures.pop(0))
            else:
                inventory = SimpleNamespace(_keys=lambda: self.keys)
                result = BrowserService._verify_revoke(inventory, args['name'], args['tracking_id'],
                                                       args['known_keys'], http_keys=self.keys)
                future.set_result(result)
        elif action == 'login':
            self.calls.append((action, args))
            future.set_result({})
        elif action == 'revoke' and args['tracking_id'] == self.preparation_failure:
            self.calls.append((action, args))
            future.set_exception(RevocationNotSubmitted(reason_code=self.preparation_reason))
        else:
            return super().submit(action, **args)
        return future


class WindowTimerTests(unittest.TestCase):
    def test_destroy_cancels_queued_work_before_reopening_tk_in_same_process(self):
        old = tk.Tk()
        old.withdraw()
        old.update_idletasks()
        app = App.__new__(App)
        app.root, app.window_destroyed, app.closing = old, False, False
        app.management_generation, app.observing, app.poll_timer_generation = 2, True, 0
        app.workbook_timer = app.theme_timer = app.initial_load_timer = app.timer = None
        app.processing_timer = app.poll_arm_timer = app.drain_timer = None
        app._schedule_processing(delay_ms=1000)
        app._poll_after_completion()
        app._arm_lifecycle_timer('drain_timer', 0, app._drain_pending)
        owned = {app.processing_timer, app.poll_arm_timer, app.drain_timer}
        self.assertEqual(len(owned), 3)
        self.assertTrue(owned.issubset(old.tk.call('after', 'info')))
        app._destroy_window()
        self.assertTrue(owned.isdisjoint(old.tk.call('after', 'info')))
        replacement = tk.Tk()
        try:
            replacement.withdraw()
            replacement.update()
        finally:
            replacement.destroy()


class UnattendedCycleTests(unittest.TestCase):
    setUp = scheduler.SchedulerWorkflowTests.setUp
    tearDown = scheduler.SchedulerWorkflowTests.tearDown
    drive = scheduler.SchedulerWorkflowTests.drive

    def platform(self, limits, charges, **kwargs):
        self.keys = [dict(name=f'本地模拟人员{i}', tracking_id=f'unattended-{i}') for i in range(len(limits))]
        self.store.save_people([Person(key['name'], Decimal(limit)) for key, limit in zip(self.keys, limits)])
        self.app.load_folder()
        self.keys.append(dict(name='本地模拟对照', tracking_id='unattended-control'))
        self.remote = RecoveryPlatform(self.store, self.keys, self.start,
            totals={key['tracking_id']: Decimal(charge) for key, charge in zip(self.keys, charges)}, **kwargs)
        self.app.browser = self.remote
        self.app.collect()
        self.drive(lambda: not self.app.busy)
        self.assertTrue(self.app._collection_is_current())

    def fire_poll(self):
        timer = self.app.timer
        self.assertIsNotNone(timer)
        command = self.root.tk.call('after', 'info', timer)[0]
        self.root.tk.call('after', 'cancel', timer)
        self.root.tk.call(command)

    def wait_for_poll(self):
        self.drive(lambda: self.app.timer is not None and not self.app.busy)

    def test_unknown_submission_verifies_original_and_refreshes_other_fees_until_settled(self):
        self.platform([1, 10], [1, 2], auto_complete=False)
        self.app.start()
        self.drive(lambda: self.remote.revoke_futures and self.remote.revoke_futures[0].args['permit'].allowed)
        first = self.remote.revoke_futures[0]
        original = self.store.latest_action_record('unattended-0')['operation_id']
        self.remote.finish(first, unknown=True)
        self.wait_for_poll()
        self.assertTrue(self.app.observing)
        self.assertFalse(self.app.automatic)
        self.assertEqual(self.store.latest_action('unattended-0'), 'present_verified')
        self.remote.totals['unattended-1'] = Decimal(12)
        self.fire_poll()
        self.wait_for_poll()
        self.assertEqual(self.store.read_evaluation()[1]['spent'], Decimal(12))
        self.assertEqual(self.store.latest_action('unattended-0'), 'present_verified')
        self.assertEqual(self.remote.submitted, ['unattended-0'])
        open_receipts = self.app.responsibility_gate.registry.open_obligations()
        self.assertEqual([item['receipt']['operation_id'] for item in open_receipts], [original])
        self.remote.keys.remove(self.keys[0])
        self.fire_poll()
        self.drive(lambda: len(self.remote.revoke_futures) == 2 and self.remote.revoke_futures[-1].args['permit'].allowed)
        record = self.store.latest_action_record('unattended-0')
        self.assertEqual((record['operation_id'], record['status']), (original, 'absent_verified'))
        self.remote.finish(self.remote.revoke_futures[-1])
        self.wait_for_poll()
        self.assertEqual(self.remote.submitted, ['unattended-0', 'unattended-1'])
        self.assertEqual(self.app.responsibility_gate.registry.open_obligations(), [])
        self.assertEqual([args['tracking_id'] for op, args in self.remote.calls if op == 'revoke'],
                         self.remote.submitted)
        self.fire_poll()
        self.wait_for_poll()
        self.assertEqual(self.store.active_tracking_ids(), set())
        known = DataStore(self.folder).account_tracking_ids()
        self.assertEqual(known, {'unattended-control'})
        self.assertEqual(self.remote.calls[-1][0], 'collect')
        self.assertEqual(self.remote.calls[-1][1]['known_keys'], known)
        with self.assertRaises(AccountMismatch):
            check_identity([dict(name='其他', tracking_id='different-control')], self.remote.account, known)
        with self.assertRaises(AccountMismatch):
            self.store.bind_keys([dict(name='其他', tracking_id='different-control')], self.remote.account)
        self.assertEqual(self.store.account_tracking_ids(), known)
        self.assertTrue(self.app.observing)
        self.mocks[2].assert_called_once()

    def test_read_only_failure_and_target_specific_preparation_do_not_block_another_key(self):
        self.platform([9, 0, 0], [1, 0, 0])
        self.store.record_action(self.keys[0]['name'], 'unattended-0', 'pending', '只读',
                                 operation_id='local-read-only', read_only=True)
        self.store.record_action(self.keys[0]['name'], 'unattended-0', 'observation_failed', '临时中断',
                                 operation_id='local-read-only', continuation=True)
        self.remote.preparation_failure = 'unattended-1'
        self.remote.verify_failures.append(GuardError('模拟读取中断'))
        self.app.start()
        self.wait_for_poll()
        self.assertEqual(self.remote.submitted, ['unattended-2'])
        self.assertEqual(self.store.latest_action('unattended-1'), 'not_submitted')
        self.assertEqual(self.store.unresolved_actions()[0]['operation_id'], 'local-read-only')
        self.fire_poll()
        self.wait_for_poll()
        self.assertEqual(self.store.unresolved_actions(), [])
        self.assertEqual(self.store.latest_action('unattended-0'), 'present_verified')
        self.mocks[1].assert_not_called()
        self.mocks[2].assert_called_once()

    def test_repeated_definite_preparation_failure_rechecks_globally_and_rotates_targets(self):
        self.platform([1, 1, 1], [2, 2, 2])
        self.remote.preparation_failure = 'unattended-0'
        self.remote.preparation_reason = 'PREPARATION_FAILED'
        self.app.start()
        self.wait_for_poll()
        self.assertEqual(self.store.latest_action('unattended-0'), 'not_submitted')
        self.fire_poll()
        self.wait_for_poll()
        self.assertEqual(self.remote.submitted, ['unattended-1', 'unattended-2'])
        self.assertEqual(self.store.unresolved_actions(), [])

    def test_last_normal_keeps_polling_without_new_intents_until_another_key_appears(self):
        self.platform([0], [0])
        self.remote.preparation_failure = self.keys[0]['tracking_id']
        self.remote.preparation_reason = 'KEY_LAST_NORMAL_RETAINED'
        self.app.start()
        self.wait_for_poll()
        original = self.store.latest_action_record('unattended-0')
        self.assertEqual(original['status'], 'not_submitted')
        for _ in range(2):
            self.fire_poll()
            self.wait_for_poll()
        self.assertEqual(self.store.latest_action_record('unattended-0'), original)
        self.assertEqual(len([x for x, _ in self.remote.calls if x == 'revoke']), 1)
        self.assertTrue(self.app.observing)
        self.remote.keys.append({'name': 'New control', 'tracking_id': 'synthetic-new-control'})
        self.remote.preparation_failure = None
        self.fire_poll()
        self.wait_for_poll()
        self.assertEqual(self.remote.submitted, ['unattended-0'])

    def test_login_after_session_expiry_rearms_only_after_original_account_is_proven(self):
        self.platform([5], [1])
        self.app.start()
        self.wait_for_poll()
        self.remote.read_failures.extend([dict(reason_code='AUTH_REQUIRED', retryable=False, totals=None),
                                          AccountMismatch('模拟其他账户')])
        self.fire_poll()
        self.wait_for_poll()
        self.assertTrue(self.app.awaiting_login)
        self.app.login()
        self.drive(lambda: any(action == 'login' for action, _ in self.remote.calls) and self.app.timer)
        self.fire_poll()
        self.wait_for_poll()
        self.assertIsNotNone(self.app.account_mismatch)
        self.assertFalse(self.app.automatic)
        self.assertEqual(self.remote.submitted, [])
        self.remote.totals['unattended-0'] = Decimal(6)
        self.fire_poll()
        self.wait_for_poll()
        self.assertIsNone(self.app.account_mismatch)
        self.assertEqual(self.remote.submitted, ['unattended-0'])
        self.mocks[2].assert_called_once()

    def test_transient_backoff_respects_server_delay_and_stop_cancels_followup_actions(self):
        self.platform([5], [1])
        self.app.start()
        self.wait_for_poll()
        self.remote.read_failures.extend([OperatorCollectionError('AI_TIMEOUT'), OperatorCollectionError('AI_TIMEOUT'),
                                         dict(reason_code='HTTP_ERROR', retryable=True, totals=None,
                                              retry_after_seconds=1200)])
        for delay in (5, 10, 1200):
            self.fire_poll()
            self.wait_for_poll()
            self.assertEqual(self.app.read_retry_seconds, delay)
        self.remote.auto_collect = False
        self.fire_poll()
        self.app.stop()
        future, args = self.remote.collection_futures[-1]
        self.remote.totals['unattended-0'] = Decimal(8)
        future.set_result(self.remote.result(args))
        self.drive(lambda: not self.app.busy)
        self.assertEqual(self.remote.submitted, [])
        self.assertEqual(self.store.read_evaluation()[0]['spent'], Decimal(8))
        self.assertFalse(self.app.observing)
        self.assertIsNone(self.app.timer)

    def test_candidate_confirmation_order_survives_restart_and_partial_read(self):
        self.platform([1, 1], [2, 2])
        first, late = reversed(self.store.read_evaluation())
        scope = ('synthetic-period', 'synthetic-account', 'workbook-1')
        rank = self.store.candidate_order([first, late], [first], scope=scope)
        self.assertEqual(rank, {first['tracking_id']: 1})
        reopened = DataStore(self.folder)
        missing = dict(first, status='incomplete', complete=False)
        self.assertEqual(reopened.candidate_order([missing, late], [late], scope=scope),
                         {late['tracking_id']: 2})
        ranks = reopened.candidate_order([late, first], [late, first], scope=scope)
        queue = self.app.candidate_queue
        queue.sync([late, first], scope=scope, now=1, ranks=ranks)
        self.assertEqual(queue.select(now=1)['tracking_id'], first['tracking_id'])
        self.assertEqual(reopened.candidate_order([late, first], [late, first], scope=('new-period',)),
                         dict.fromkeys([first['tracking_id'], late['tracking_id']], 1))

    def test_cancelled_folder_and_new_list_dialog_preserve_current_wait(self):
        self.platform([9], [1])
        self.app.start()
        self.wait_for_poll()
        original = self.app.timer
        with patch('quota_guard.ui.filedialog.askdirectory', return_value=''):
            self.app.choose_folder()
        self.app.setup()
        dialog, = [widget for widget in self.root.winfo_children() if isinstance(widget, tk.Toplevel)]
        dialog.destroy()
        self.assertTrue(self.app.automatic)
        self.assertEqual(self.app.timer, original)
        self.fire_poll()
        self.wait_for_poll()
        self.assertEqual([op for op, _ in self.remote.calls], ['collect', 'collect'])

    def test_repeated_fee_failure_is_counted_and_last_success_remains_visible(self):
        self.platform([9], [1])
        self.app.start()
        self.wait_for_poll()
        last_read = self.app.last_fee_read_at
        self.assertTrue(last_read)
        self.assertEqual(DataStore(self.folder).last_fee_read_at(), last_read)
        self.remote.read_failures.extend(OperatorCollectionError('AI_TIMEOUT') for _ in range(3))
        with patch.object(self.app, '_diagnostic') as diagnostic:
            for _ in range(3):
                self.fire_poll()
                self.wait_for_poll()
            self.assertIn(last_read, self.app.desktop.roster_summary.get())
            self.assertIn('累计 3 次', self.app.desktop.roster_summary.get())
            self.fire_poll()
            self.wait_for_poll()
        recovery = [(call.args[0], call.kwargs) for call in diagnostic.call_args_list
                    if call.args[0] in {'automatic_recovery_wait', 'automatic_recovery_summary'}]
        self.assertEqual([(name, data['count']) for name, data in recovery],
                         [('automatic_recovery_wait', 1), ('automatic_recovery_summary', 3)])
        self.assertEqual(recovery[-1][1]['outcome'], 'recovered')
        self.assertEqual(set(recovery[-1][1]), {'generation', 'stage', 'reason_code', 'count', 'outcome'})
        self.assertNotIn('等待复查', self.app.desktop.roster_summary.get())

    def test_recovery_diagnostic_emits_interval_total_and_ends_previous_reason(self):
        with patch('quota_guard.ui.time.monotonic', side_effect=[10, 20, 71, 80]), \
             patch.object(self.app, '_diagnostic') as diagnostic:
            for code in ['NETWORK_ERROR', 'NETWORK_ERROR', 'NETWORK_ERROR', 'AI_TIMEOUT']:
                self.app._recovery_failure('fee_read', code)
        self.assertEqual([(call.args[0], call.kwargs['count']) for call in diagnostic.call_args_list],
            [('automatic_recovery_wait', 1), ('automatic_recovery_wait', 3),
             ('automatic_recovery_summary', 3), ('automatic_recovery_wait', 1)])

    def test_fee_expiry_while_model_prepares_needs_fresh_read_before_another_grant(self):
        self.platform([1, 3], [2, 4], auto_complete=False)
        self.app.start()
        self.drive(lambda: bool(self.remote.revoke_futures))
        first = self.remote.revoke_futures[0]
        original = self.store.latest_action_record('unattended-0')['operation_id']
        self.assertFalse(first.args['permit'].decided.is_set())
        self.app.collection_observed_wall -= 301
        self.app.collection_observed_monotonic -= 301
        self.drive(lambda: first.args['permit'].decided.is_set())
        self.assertFalse(first.args['permit'].allowed)
        first.set_exception(GuardError('模拟页面在拒绝许可后返回错误'))
        self.remote.auto_collect = False
        self.drive(lambda: len(self.remote.collection_futures) == 2)
        self.assertTrue(self.app.observing)
        self.assertEqual(self.store.latest_action_record('unattended-0')['operation_id'], original)
        self.assertEqual(self.store.latest_action('unattended-0'), 'cancelled')
        self.assertEqual(self.store.unresolved_actions(), [])
        self.assertEqual(self.remote.submitted, [])
        fresh, args = self.remote.collection_futures[-1]
        fresh.set_result(self.remote.result(args))
        self.remote.auto_complete = True
        self.wait_for_poll()
        self.assertEqual(self.remote.submitted, ['unattended-0', 'unattended-1'])
