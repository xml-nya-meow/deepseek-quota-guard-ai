"""Target-local failures, fresh evidence and a shrinking, shuffled positive-quota roster."""
from datetime import datetime
from decimal import Decimal
from pathlib import Path
import random
import tempfile
import time
import unittest
from unittest.mock import Mock

from quota_guard.core import DataStore, Person, TZ, eligible_for_automatic_action
from quota_guard.lifetime_costs import creation_periods, read_lifetime_round, read_scoped_period_round
from quota_guard.platform_http import CostReadError
from quota_guard.scheduler import CandidateQueue
from test_lifetime_collection import payload


class BatchFeeFairnessTests(unittest.TestCase):
    def setUp(self):
        self.names = {f'fee-batch-{i:03}': f'模拟{i:03}' for i in range(101)}
        self.today = datetime.now(TZ).date().isoformat()
        origin = int(datetime.fromisoformat(self.today).replace(tzinfo=TZ).timestamp())
        self.periods = creation_periods(dict.fromkeys(self.names, origin), self.today, time.time())
        self.reader = Mock()
        self.reader.read.side_effect = lambda start, end, tracking_ids: payload(start, end, tracking_ids)

    def test_retriable_target_failure_ends_the_round_but_next_round_reads_another_key(self):
        def get(start, end, tracking_ids):
            if tracking_ids == ['fee-batch-000']:
                raise CostReadError('模拟限定目标 429', reason_code='HTTP_ERROR', retryable=True, retry_after=180)
            return payload(start, end, tracking_ids)
        self.reader.read.side_effect = get
        for basis in ('period', 'key_lifetime'):
            with self.subTest(basis=basis):
                self.reader.read.reset_mock()
                rotation = {}
                def attempt():
                    if basis == 'period':
                        return read_scoped_period_round(self.reader, self.today, self.today, self.names,
                            rotation, started_monotonic=time.monotonic(), max_requests=1)[0]
                    return read_lifetime_round(self.reader, self.periods, self.names, 'test-account', None,
                        emit=lambda *a, **kw: None, started_monotonic=time.monotonic(), max_requests=1,
                        retry_turns=rotation)[0]
                with self.assertRaises(CostReadError) as caught:
                    attempt()
                self.assertEqual(caught.exception.retry_after_seconds, 180)
                self.reader.read.assert_called_once()
                self.assertEqual(set(attempt()), {'fee-batch-001'})

    def test_hundred_positive_targets_retire_once_from_partial_rotating_snapshots(self):
        # Every seventh partial batch leaves one crossed target waiting for a
        # later observation. No previously saved balance can authorize it then.
        with tempfile.TemporaryDirectory() as folder:
            store = DataStore(Path(folder))
            store.initialize(len(self.names), 9999, self.today, fee_basis='key_lifetime')
            targets = list(self.names)[:-1]
            roster = list(reversed(self.names.items()))
            store.save_people([Person(name, Decimal(1 if key in targets else 9)) for key, name in roster])
            keys = [{'name': self.names[key], 'tracking_id': key} for key in self.names]
            queue, prior, completed = CandidateQueue(), None, []
            for round_no in range(30):
                random.Random(round_no).shuffle(keys)
                store.bind_keys(keys, 'test-account')
                periods = {row['tracking_id']: self.periods[row['tracking_id']] for row in keys}
                totals, source, prior, _ = read_lifetime_round(self.reader, periods, self.names,
                    'test-account', prior, emit=lambda *a, **kw: None, started_monotonic=time.monotonic(),
                    max_requests=8)
                applied = store.apply_snapshot_result(totals, source, self.today, self.today,
                                                      fee_basis='key_lifetime', key_periods=periods)
                eligible = [row for row in applied.rows if eligible_for_automatic_action(row)]
                self.assertEqual({r['tracking_id'] for r in eligible}, set(totals).intersection(targets))
                queue.sync(eligible, scope='same-run')
                while eligible and (len(eligible) > 1 or round_no % 7):
                    key = queue.select()['tracking_id']
                    self.assertNotIn(key, completed)
                    self.assertTrue(store.action_evidence(self.names[key], key)['complete'])
                    store.record_action(self.names[key], key, 'absent_verified', '模拟观察到缺席')
                    keys = [row for row in keys if row['tracking_id'] != key]
                    eligible = [row for row in eligible if row['tracking_id'] != key]
                    queue.sync(eligible, scope='same-run')
                    completed.append(key)
                if set(completed) == set(targets):
                    break
            self.assertCountEqual(completed, targets)
            self.assertEqual(len(completed), 100)
            self.assertEqual(store.active_tracking_ids(), {list(self.names)[-1]})
