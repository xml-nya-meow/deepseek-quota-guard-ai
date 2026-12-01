"""Offline lifetime backfill, correction, exact-scope and receipt regressions."""
from datetime import datetime, timedelta
from decimal import Decimal
import time
import unittest
from unittest.mock import Mock

from quota_guard.core import DataStore, TZ
from quota_guard.lifetime_costs import creation_periods, decode_checkpoint, encode_checkpoint, read_lifetime_round
from quota_guard.platform_http import CostReadError
from quota_guard.ui import collection_receipt_is_current
from quota_guard.web_operator import AIConsoleCostReader
import test_lifetime_collection as synthetic
import test_lifetime_ui as lifetime_ui


class RollingHistoryTests(unittest.TestCase):
    def setUp(self):
        self.day = '2026-11-10'
        self.origins = {synthetic.A: synthetic.stamp('2000-01-01')}
        self.names = {synthetic.A: 'Alpha', synthetic.B: 'Beta'}
        self.account = 'synthetic-account'
        self.checkpoint = None
        self.reader = Mock()
        self.reader.read.side_effect = lambda start, end, tracking_ids: synthetic.payload(start, end, tracking_ids)

    def run_round(self, limit=256):
        wall = datetime.fromisoformat(self.day).replace(tzinfo=TZ, hour=12).timestamp()
        periods = creation_periods(self.origins, self.day, wall)
        totals, source, state, observed = read_lifetime_round(
            self.reader, periods, self.names, self.account, self.checkpoint, emit=lambda *a, **k: None,
            started_monotonic=time.monotonic(), max_requests=limit)
        self.checkpoint = state
        return totals, source, observed

    def test_over_256_segments_resume_and_audit_one_old_interval_each_round(self):
        self.reader.read.side_effect = lambda start, end, tracking_ids: synthetic.payload(start, end, tracking_ids)
        self.assertIsNone(self.run_round()[0])
        self.assertEqual(self.reader.read.call_count, 256)
        totals, _, observed = self.run_round()
        cells = self.checkpoint['records'][synthetic.A]['cells']
        self.assertEqual(totals, {synthetic.A: Decimal('1.3') * len(cells)})
        self.assertGreater(len(cells), 256)
        self.assertIsNotNone(observed)
        audited = set()
        for _ in range(4):
            self.reader.read.reset_mock()
            self.assertEqual(self.run_round()[0], totals)
            dates = [call.args for call in self.reader.read.call_args_list]
            self.assertEqual(len(dates), 2)
            archived, = [date for date in dates if date[1] != self.day]
            audited.add(archived)
            self.assertTrue(any(date[1] == self.day for date in dates))
        self.assertEqual(len(audited), 4)

    def test_fresh_subsets_rotate_single_select_keys_and_cannot_replay_old_source(self):
        self.origins = dict.fromkeys(self.names, synthetic.stamp(self.day))
        self.reader.read.side_effect = lambda start, end, tracking_ids: synthetic.payload(start, end, tracking_ids)
        first, first_source, _ = self.run_round(1)
        second, _, _ = self.run_round(1)
        third, third_source, _ = self.run_round(1)
        self.assertEqual(list(first), [synthetic.A])
        self.assertEqual(list(second), [synthetic.B])
        self.assertEqual(first, third)
        self.assertNotEqual(first_source, third_source)
        self.assertTrue(all(len(call.kwargs['tracking_ids']) == 1 for call in self.reader.read.call_args_list))
        full, source, _ = self.run_round()
        self.assertEqual(full, {key: Decimal('1.3') for key in self.names})
        self.assertEqual(self.run_round()[1], source)

    def test_incomplete_key_cannot_use_missing_history_or_a_cached_live_amount(self):
        self.origins = dict.fromkeys(self.names, synthetic.stamp('2026-09-11'))
        def read(start, end, tracking_ids):
            missing = [synthetic.A] if start == '2026-09-11' else []
            return synthetic.payload(start, end, tracking_ids, missing=missing)
        self.reader.read.side_effect = read
        self.assertEqual(self.run_round()[0], {synthetic.B: Decimal('3.9')})
        self.reader.read.side_effect = lambda start, end, tracking_ids: synthetic.payload(
            start, end, tracking_ids, missing=list(tracking_ids) if end == self.day else ())
        self.assertIsNone(self.run_round()[0])

    def test_refresh_observes_historical_edits_and_keeps_recent_week_in_one_read(self):
        self.origins = {synthetic.A: synthetic.stamp('2026-09-01')}
        self.reader.read.side_effect = lambda start, end, tracking_ids: synthetic.payload(start, end, tracking_ids)
        baseline = self.run_round()[0][synthetic.A]
        def revised(start, end, tracking_ids):
            url, data = synthetic.payload(start, end, tracking_ids)
            if start == '2026-09-01':
                data['data']['biz_data']['data'][0]['series'][0]['buckets'][0]['cost'] = '3.1'
            if end == self.day:
                self.assertGreaterEqual((datetime.fromisoformat(end) - datetime.fromisoformat(start)).days, 7)
            return url, data
        self.reader.read.side_effect = revised
        for _ in range(4):
            if self.run_round()[0][synthetic.A] == baseline + 2:
                break
        else:
            self.fail('historical correction was not observed')

    def test_mixed_creation_days_and_late_recent_charge_recompute_from_exact_new_response(self):
        self.origins = {synthetic.A: synthetic.stamp(self.day), synthetic.B: synthetic.stamp('2026-09-01')}
        first, _, _ = self.run_round(1)
        self.assertEqual(first, {synthetic.A: Decimal('1.3')})
        baseline = self.run_round()[0][synthetic.B]
        last_week = synthetic.stamp(self.day) - 5 * 86400
        def late_read(start, end, tracking_ids):
            url, data = synthetic.payload(start, end, tracking_ids)
            if tracking_ids == [synthetic.B] and end == self.day:
                self.assertLessEqual(synthetic.stamp(start), last_week)
                data['data']['biz_data']['data'][0]['series'][0]['buckets'].append(
                    {'time': last_week, 'cost': '9.7'})
            return url, data
        self.reader.read.side_effect = late_read
        current, edited_source, _ = self.run_round()
        self.assertEqual(current[synthetic.B], baseline + Decimal('9.7'))
        self.reader.read.side_effect = lambda start, end, tracking_ids: synthetic.payload(
            start, end, tracking_ids, missing=[synthetic.B] if end == self.day else ())
        reduced, reduced_source, _ = self.run_round()
        self.assertEqual(reduced, {synthetic.A: Decimal('1.3')})
        self.assertNotEqual(edited_source, reduced_source)
        self.reader.read.side_effect = late_read
        recovered, new_source, _ = self.run_round()
        self.assertEqual(recovered, current)
        self.assertNotIn(new_source, (edited_source, reduced_source))

    def test_rollover_rechecks_newly_closed_interval_and_changed_account_or_creation(self):
        self.origins = {synthetic.A: synthetic.stamp('2026-10-12')}
        self.reader.read.side_effect = lambda start, end, tracking_ids: synthetic.payload(start, end, tracking_ids)
        self.assertEqual(self.run_round()[0], {synthetic.A: Decimal('1.3')})
        self.day = '2026-11-11'
        self.assertIsNone(self.run_round(1)[0])
        self.assertEqual(self.reader.read.call_args.args, ('2026-10-12', '2026-11-03'))
        self.assertEqual(self.run_round()[0], {synthetic.A: Decimal('2.6')})
        self.account = 'other-account'
        self.assertIsNone(self.run_round(1)[0])
        self.assertEqual(self.run_round()[0], {synthetic.A: Decimal('2.6')})
        self.origins[synthetic.A] += 1
        self.assertIsNone(self.run_round(1)[0])

    def test_scope_mismatch_aborts_without_mutating_previous_checkpoint(self):
        self.origins = {synthetic.A: synthetic.stamp(self.day)}
        self.reader.read.side_effect = lambda start, end, tracking_ids: synthetic.payload(start, end, tracking_ids)
        self.run_round()
        prior = str(self.checkpoint)
        self.reader.read.side_effect = lambda start, end, tracking_ids: synthetic.payload(start, end, [synthetic.B])
        with self.assertRaises(CostReadError):
            self.run_round()
        self.assertEqual(str(self.checkpoint), prior)

    def test_100_same_day_keys_all_receive_fresh_scoped_reads_without_history_needed(self):
        self.names = {'synthetic-key-%03d' % index: 'name-%03d' % index for index in range(100)}
        self.origins = dict.fromkeys(self.names, synthetic.stamp(self.day))
        covered = set()
        for _ in range(10):
            totals, _, _ = self.run_round(10)
            self.assertTrue(covered.isdisjoint(totals))
            covered.update(totals)
        self.assertEqual(covered, set(self.names))
        self.assertEqual(self.reader.read.call_count, 100)

    def test_managed_roster_can_exceed_one_http_filter_without_a_wider_request(self):
        self.names = {'synthetic-key-%04d' % index: 'name-%04d' % index for index in range(1000)}
        self.origins = dict.fromkeys(self.names, synthetic.stamp(self.day))
        totals, _, _ = self.run_round(2)
        self.assertEqual(len(totals), 2)
        page = Mock()
        model_reader = AIConsoleCostReader(page.context, page=page, runtime=Mock())
        model_reader.prepare(page, tracking_ids=list(self.names))
        self.assertTrue(all(len(call.kwargs['tracking_ids']) == 1 for call in self.reader.read.call_args_list))


class SlowReceiptTests(unittest.TestCase):
    def setUp(self):
        lifetime_ui.LifetimeUiTests.setUp(self)
        self.keys = [dict(item, tracking_id='lifetime-round-' + item['tracking_id']) for item in self.keys]

    tearDown = lifetime_ui.LifetimeUiTests.tearDown
    result = lifetime_ui.LifetimeUiTests.result
    read = lifetime_ui.LifetimeUiTests.read
    pump = lifetime_ui.LifetimeUiTests.pump
    def valid_collection(self, **overrides):
        overrides.setdefault('totals', {item['tracking_id']: Decimal(5) for item in self.keys})
        return lifetime_ui.LifetimeUiTests.valid_collection(self, **overrides)

    def clock_fields(self):
        wall, mono = time.time(), time.monotonic()
        return dict(collection_started_wall=wall - 330, collection_started_monotonic=mono - 330,
                    collection_finished_wall=wall, collection_finished_monotonic=mono)

    def test_slow_completed_read_books_fees_without_renewing_obsolete_action_authority(self):
        clocks = self.clock_fields()
        self.read(**clocks)
        self.assertEqual(self.app.store.current_snapshot_id(), 'valid-fixture')
        self.assertFalse(self.app._collection_is_current())
        self.assertFalse(self.app.collection_has_fees)
        self.assertIn('已入账', self.app.status_var.get())

    def test_recent_live_query_after_long_setup_can_drive_current_receipt(self):
        clocks = self.clock_fields()
        self.read(**clocks, fee_observed_wall=clocks['collection_finished_wall'] - 10,
                  fee_observed_monotonic=clocks['collection_finished_monotonic'] - 10)
        self.assertTrue(self.app._collection_is_current())
        self.assertTrue(self.app.collection_has_fees)

    def test_delayed_delivery_clock_jump_bad_interval_and_cross_day_are_rejected(self):
        clocks = self.clock_fields()
        old = {name: value - 301 for name, value in clocks.items()}
        self.assertFalse(collection_receipt_is_current(self.result(**old)))
        clocks['collection_finished_monotonic'] -= 21
        self.assertFalse(collection_receipt_is_current(self.result(**clocks)))
        clocks = self.clock_fields()
        self.assertFalse(collection_receipt_is_current(self.result(**clocks,
            fee_observed_wall=clocks['collection_finished_wall'] + 50,
            fee_observed_monotonic=clocks['collection_finished_monotonic'] + 50)))
        yesterday = (datetime.now(TZ).date() - timedelta(days=1)).isoformat()
        self.assertFalse(collection_receipt_is_current(self.result(**clocks, end_date=yesterday)))

    def test_incomplete_checkpoint_survives_ledger_reopen_and_does_not_book_fees(self):
        result = self.result()
        reader = Mock()
        reader.read.side_effect = lambda start, end, tracking_ids: synthetic.payload(
            start, end, tracking_ids, missing=tracking_ids)
        _, _, state, _ = read_lifetime_round(reader, result['key_periods'],
            {item['tracking_id']: item['name'] for item in self.keys}, result['account_id'], {},
            emit=lambda *a, **k: None, started_monotonic=time.monotonic(), max_requests=1)
        blob = encode_checkpoint(state)
        self.read(totals=None, lifetime_checkpoint=blob, reason_code='LIFETIME_PERIOD_INCOMPLETE',
                  retryable=True, source_id='')
        reopened = DataStore(self.app.folder)
        self.assertEqual(decode_checkpoint(reopened.lifetime_checkpoint()), state)
        self.assertEqual(reopened.current_snapshot_id(), '')
        self.assertFalse(self.app.collection_has_fees)
        browser = self.read()
        self.assertEqual(browser.calls[0][1]['lifetime_checkpoint'], blob)


class BoundedServiceTests(unittest.TestCase):
    setUp = synthetic.LifetimeServiceTests.setUp
    collect = synthetic.LifetimeServiceTests.collect

    def test_legacy_period_ledger_uses_individual_ai_filter_on_its_configured_dates(self):
        self.reader = Mock(spec=AIConsoleCostReader)
        self.reader.page, self.reader.runtime = self.service.page, Mock()
        self.reader.read.side_effect = lambda start, end, tracking_ids: synthetic.payload(start, end, tracking_ids)
        result = self.collect(fee_basis='period', managed_names=['Alpha', 'Beta'])
        self.assertEqual(result['totals'], {synthetic.A: Decimal('1.3'), synthetic.B: Decimal('1.3')})
        self.assertEqual([call.kwargs['tracking_ids'] for call in self.reader.read.call_args_list],
                         [[synthetic.A], [synthetic.B]])
        self.assertTrue(all(call.args == ('2026-11-10', '2026-11-10') for call in self.reader.read.call_args_list))
        self.assertEqual(result['source_id'], self.collect(fee_basis='period',
                         managed_names=['Alpha', 'Beta'])['source_id'])

    def test_transient_second_segment_discards_unverified_read_then_can_checkpoint_one(self):
        self.origins = {synthetic.A: synthetic.stamp('2025-09-01')}
        def limited(start, end, tracking_ids):
            if self.reader.read.call_count > 1:
                raise CostReadError('synthetic limit', reason_code='HTTP_ERROR', retryable=True)
            return synthetic.payload(start, end, tracking_ids)
        self.reader.read.side_effect = limited
        result = self.collect()
        self.assertEqual(result['reason_code'], 'HTTP_ERROR')
        self.assertNotIn('lifetime_checkpoint', result)
        self.assertEqual(self.reader.read.call_count, 2)
        self.assertEqual(self.manager.read_creation_times.call_count, 1)
        self.reader.read.reset_mock()
        result = self.collect()
        self.assertEqual(result['reason_code'], 'LIFETIME_PERIOD_INCOMPLETE')
        self.assertEqual(self.reader.read.call_count, 1)
        self.assertEqual(decode_checkpoint(result['lifetime_checkpoint'])['sequence'], 1)


if __name__ == '__main__':
    unittest.main()
