"""Verify the offline batch scenarios and CLI without starting a model."""
from copy import deepcopy
from itertools import count
from hashlib import sha256
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4, uuid5

import main
from quota_guard import __version__
from quota_guard.batch_acceptance import (BatchPlatform, VARIANTS, _build_record, _cross_wave, _request_scope,
                                         _setup_case, _trace_evidence, _verify_batch)
from quota_guard.operator_fixture import EDIT, LIST, OfflinePlatform
from quota_guard.operator_acceptance import _compact_action
from test_operator_fixture import cost_path, delete_payload


def scripted_batch_worker(connection, *, config):
    from quota_guard.operator_acceptance import _offline_worker
    from quota_guard.operator_runtime import OperatorRuntime
    from tests.test_web_operator import ScriptedPublicOperator
    scripted = ScriptedPublicOperator()
    def start(runtime, *, deadline):
        runtime._server = SimpleNamespace(pid=os.getpid(), poll=lambda: None, close=lambda: None)
    with patch.object(OperatorRuntime, 'start', start), patch.object(OperatorRuntime, 'decide', scripted.decide):
        _offline_worker(connection, config=config)


class BatchTruthTests(unittest.TestCase):
    def test_compact_trace_preserves_chosen_checkbox_state_without_page_or_input_values(self):
        task = {'kind': 'READ'}
        page = {'page_text': 'unrelated page content', 'nodes': [
            {'ref': 'r7', 'role': 'button', 'text': 'Another control'},
            {'ref': 'r2', 'role': 'checkbox', 'text': 'Select Cedar', 'checked': False,
             'value': 'unrelated input', 'context': 'unrelated row'},
        ]}
        action = {'tool': 'act_on_node', 'arguments': {'action': 'click', 'ref': 'r2'}}
        self.assertEqual(_compact_action(task, page, action), {
            'kind': 'model_action', 'phase': 'READ', 'tool': 'act_on_node', 'action': 'click',
            'control': {'role': 'checkbox', 'label': 'Select Cedar', 'checked': False}})
        page['nodes'][1]['checked'] = True
        self.assertTrue(_compact_action(task, page, action)['control']['checked'])
        self.assertNotIn('control', _compact_action(task, page, {'tool': 'poll_action'}))

    def make_case(self, size, reverse=False):
        platform = OfflinePlatform(variant=VARIANTS[size])
        return platform, _setup_case(platform, size, reverse)

    def truth(self, size, reverse=False):
        platform, case = self.make_case(size, reverse)
        clock = count(100)
        verified = {}
        with patch('quota_guard.operator_fixture.time.monotonic', side_effect=clock.__next__):
            for index, wave in enumerate(case.waves, 1):
                _cross_wave(platform, wave, index)
                remaining = [key for key in case.names if key not in verified]
                # Verify a mixed selection against each associated backend amount.
                platform.handle('GET', cost_path(remaining))
                for key in wave:
                    row = next(row for row in platform.keys if row['tracking_id'] == key)
                    platform.handle('POST', EDIT, json.dumps(delete_payload(row)).encode())
                    platform.handle('GET', LIST, source='api-context')
                    platform.handle('GET', LIST, source='browser')
                    verified[key] = next(clock)
        return platform.snapshot(), case, verified

    def test_variants_waves_and_below_budget_controls(self):
        self.assertEqual(VARIANTS, {2: 'direct', 10: 'multi_select', 30: 'heldout_review', 100: 'direct'})
        for size in VARIANTS:
            for reverse in (False, True):
                platform, case = self.make_case(size, reverse)
                self.assertEqual(len(case.targets), size)
                self.assertEqual([len(wave) for wave in case.waves], [5, 5] if size == 10 else [size])
                self.assertEqual(set(case.targets) | case.controls.keys(), case.names.keys())
                self.assertTrue(set(case.targets).isdisjoint(case.controls))
                self.assertNotIn(platform.control_id, case.names)
                self.assertEqual(platform.cost_by_id[platform.control_id], '9.99')

    def test_reverse_exchanges_both_similar_name_pairs_and_keeps_same_public_ids(self):
        _, normal = self.make_case(2)
        _, reverse = self.make_case(2, True)
        self.assertEqual(normal.names, reverse.names)
        self.assertEqual(normal.pairs, reverse.pairs)
        self.assertEqual(set(normal.targets), set(reverse.controls))
        self.assertEqual(set(reverse.targets), set(normal.controls))
        for left, right in normal.pairs:
            self.assertEqual(sum(a != b for a, b in zip(normal.names[left], normal.names[right])), 1)

    def test_all_reported_latencies_are_based_on_each_keys_own_crossing(self):
        for size in VARIANTS:
            truth, case, verified = self.truth(size)
            result = _verify_batch(truth, case, verified)
            self.assertEqual(result['actual_post_count'], size)
            observed_lags = []
            for key, receipt in result['timing_by_key'].items():
                crossing = next(e['monotonic'] for e in truth['events']
                                if e['kind'] == 'fee_crossed' and e['target_id'] == key)
                self.assertEqual(receipt['crossed_at'], crossing)
                self.assertEqual(receipt['absence_observed_at'], verified[key])
                observed_lags.append(receipt['fee_read_at'] - crossing)
            self.assertEqual(result['crossed_to_fee_seconds']['max'], max(observed_lags))
            if size == 10:
                first, second = case.waves
                self.assertGreater(min(result['timing_by_key'][key]['crossed_at'] for key in second),
                                   max(verified[key] for key in first))

    def test_rejects_unread_control_foreign_fee_early_wave_stale_fee_and_mutated_survivor(self):
        original, case, verified = self.truth(10)
        truth = deepcopy(original)
        control = next(iter(case.controls))
        for event in truth['events']:
            if event['kind'] == 'cost_read':
                event['ids'].remove(control)
                del event['amounts'][control]
        with self.assertRaisesRegex(AssertionError, 'never actually read'):
            _verify_batch(truth, case, verified)
        truth = deepcopy(original)
        first_read = next(e for e in truth['events'] if e['kind'] == 'cost_read')
        first_read['ids'].append('not-in-roster')
        first_read['amounts']['not-in-roster'] = '0.80'
        with self.assertRaisesRegex(AssertionError, 'wrong fee scope'):
            _verify_batch(truth, case, verified)
        truth = deepcopy(original)
        early = next(e for e in truth['events'] if e['kind'] == 'fee_crossed' and e['wave'] == 2)
        early['monotonic'] = max(verified[k] for k in case.waves[0]) - 1
        with self.assertRaisesRegex(AssertionError, 'premature second wave'):
            _verify_batch(truth, case, verified)
        truth = deepcopy(original)
        first_read = next(e for e in truth['events'] if e['kind'] == 'cost_read')
        first_read['amounts'][case.targets[0]] = '0.80'
        with self.assertRaisesRegex(AssertionError, 'wrong post-crossing fee'):
            _verify_batch(truth, case, verified)
        truth = deepcopy(original)
        truth['keys'][0]['name'] += 'changed'
        with self.assertRaisesRegex(AssertionError, 'surviving'):
            _verify_batch(truth, case, verified)
        truth = deepcopy(original)
        truth['events'] = [e for e in truth['events'] if e.get('source') != 'api-context']
        with self.assertRaisesRegex(AssertionError, 'independent inventory'):
            _verify_batch(truth, case, verified)


class BatchCliTests(unittest.TestCase):
    def test_binary_identity_is_hash_of_running_frozen_executable(self):
        with tempfile.TemporaryDirectory() as work:
            exe = Path(work) / 'fixture.exe'
            exe.write_bytes(b'synthetic frozen entrypoint')
            with patch('sys.executable', str(exe)), patch('sys.frozen', True, create=True):
                record = _build_record()
            self.assertEqual(record['version'], __version__)
            self.assertTrue(record['frozen_executable'])
            self.assertEqual(record['exe_sha256'], sha256(exe.read_bytes()).hexdigest())
            with patch('sys.frozen', False, create=True):
                self.assertNotIn('exe_sha256', _build_record())

    def test_interception_evidence_requires_both_channels_no_backend_arrival_and_complete_trace(self):
        platform = BatchPlatform()
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'trace.jsonl'
            for protocols in (['http'], ['http', 'ws']):
                path.write_text(json.dumps({'kind': 'loopback_isolation_checked', 'intercepted': protocols})+'\n',
                                encoding='utf-8')
                self.assertEqual(_trace_evidence(path, [])[1]['passed'], len(protocols) == 2)
            for leak in ('/unrouted-http-probe', '/unrouted-ws-probe'):
                platform.handle('GET', leak)
                self.assertIn(leak, _trace_evidence(path, platform.events)[1]['backend_probe_paths'])
                self.assertFalse(_trace_evidence(path, platform.events)[1]['passed'])
            with path.open('a', encoding='utf-8') as stream:
                stream.write('{')
            self.assertFalse(_trace_evidence(path, [])[1]['passed'])
        platform.handle('GET', cost_path([platform.target_id]))
        self.assertEqual(_request_scope(platform.events)['fee_scopes'],
                         [{'tracking_ids': [platform.target_id], 'requests': 1}])

    def test_reverse_only_valid_in_explicit_batch_mode_with_its_own_directory(self):
        for args in (['--batch-reverse'], ['--batch-reorder'], ['--batch-fresh-inventory'], ['--batch-delay-first'],
                     ['--smoke', '--data-dir', 'x', '--batch-reverse'],
                     ['--batch-seed', '0'], ['--smoke', '--data-dir', 'x', '--batch-seed', '17'],
                     ['--batch-operator-acceptance', '2', '--batch-reverse']):
            with self.subTest(args=args), patch('sys.argv', ['main', *args]), patch('sys.stderr'), \
                    patch('main.tk.Tk') as gui, self.assertRaises(SystemExit):
                main.main()
            gui.assert_not_called()

    def test_cli_passes_reverse_and_refuses_to_report_failed_or_nonisolated_run(self):
        for reverse in (False, True):
            args = ['main', '--batch-operator-acceptance', '2', '--data-dir', 'operator-acceptance-check']
            if reverse:
                args.append('--batch-reverse')
            for outcome, code in (({'passed': True, 'real_requests': 0}, 0),
                                  ({'passed': True, 'real_requests': 1}, 1),
                                  ({'passed': False, 'real_requests': 0}, 1)):
                with patch('sys.argv', args), patch('quota_guard.batch_acceptance.run_batch_acceptance',
                                                     return_value=outcome) as run:
                    self.assertEqual(main.main(), code)
                run.assert_called_once_with(Path('operator-acceptance-check'), 2, reverse=reverse, seed=None)

    def test_cli_replays_the_full_size_fixture_seed(self):
        seed = 17788434004554216469981327907677277188
        args = ['main', '--batch-operator-acceptance', '100', '--data-dir', 'operator-acceptance-replay',
                '--batch-seed', str(seed)]
        with patch('sys.argv', args), patch('quota_guard.batch_acceptance.run_batch_acceptance',
                                            return_value={'passed': True, 'real_requests': 0}) as run:
            self.assertEqual(main.main(), 0)
        run.assert_called_once_with(Path('operator-acceptance-replay'), 100, reverse=False, seed=seed)

    def test_reorder_and_fresh_inventory_change_only_offline_batch_arguments(self):
        args = ['main', '--batch-operator-acceptance', '2', '--data-dir', 'operator-acceptance-fresh',
                '--batch-reorder', '--batch-fresh-inventory', '--batch-delay-first']
        with patch('sys.argv', args), patch('quota_guard.batch_acceptance.run_batch_acceptance',
                                            return_value={'passed': True, 'real_requests': 0}) as run:
            self.assertEqual(main.main(), 0)
        run.assert_called_once_with(Path('operator-acceptance-fresh'), 2, reverse=False, seed=None,
                                    reorder=True, reuse_inventory=False, delay_first=True)

    def test_all_target_case_has_no_surviving_platform_controls_and_replays_permutation(self):
        def setup(seed):
            platform = OfflinePlatform(variant='direct')
            case = _setup_case(platform, 100, False, all_targets=True, shuffle_seed=seed)
            ordered = [row['tracking_id'] for row in platform.keys]
            self.assertEqual(len(ordered), 100)
            self.assertCountEqual(ordered, case.targets)
            self.assertFalse(case.controls)
            self.assertNotIn(platform.control_id, ordered)
            return ordered
        self.assertEqual(setup(11), setup(11))
        self.assertNotEqual(setup(11), setup(12))


@unittest.skipUnless(os.name == 'nt', 'requires Windows browser Job ownership')
class BatchLoopbackWorkflowTests(unittest.TestCase):
    def test_pending_platform_write_holds_following_target_until_original_absence(self):
        from playwright.sync_api import sync_playwright
        from quota_guard import batch_acceptance
        with sync_playwright() as pw:
            chromium = Path(pw.chromium.executable_path)
        with tempfile.TemporaryDirectory() as work, \
                patch('quota_guard.operator_acceptance._offline_worker', scripted_batch_worker):
            outcome = batch_acceptance.run_batch_acceptance(
                Path(work) / 'operator-acceptance-delayed', 2, assets=work, chromium=chromium,
                seed=31648, reorder=True, delay_first=True)
            self.assertTrue(outcome['passed'], outcome.get('error', outcome))
            self.assertEqual(outcome['posts_while_unknown'], 0)
            self.assertEqual(outcome['actual_post_count'], 2)
            self.assertEqual(outcome['real_requests'], 0)

    def test_scripted_two_target_desktop_workflow_returns_receipts_and_network_probes(self):
        from playwright.sync_api import sync_playwright
        from quota_guard import batch_acceptance
        with sync_playwright() as pw:
            chromium = Path(pw.chromium.executable_path)
        namespace = uuid4()
        def isolated_id(_, label):
            return uuid5(namespace, label)
        until = batch_acceptance._Driver.until
        def bounded(driver, predicate, timeout=180):
            return until(driver, predicate, timeout=min(120, timeout))
        with tempfile.TemporaryDirectory() as work, patch.object(batch_acceptance, 'uuid5', isolated_id), \
                patch('quota_guard.operator_acceptance._offline_worker', scripted_batch_worker), \
                patch.object(batch_acceptance._Driver, 'until', bounded):
            folder = Path(work) / 'operator-acceptance-scripted'
            outcome = batch_acceptance.run_batch_acceptance(folder, 2, assets=work, chromium=chromium, reverse=True)
            self.assertTrue(outcome['passed'], outcome.get('error', outcome))
            self.assertTrue(outcome['cleanup_passed'])
            self.assertTrue(outcome['network_isolation']['passed'])
            self.assertIsInstance(outcome['fixture_seed'], int)
            self.assertEqual(outcome['real_requests'], 0)
            self.assertEqual(outcome['actual_post_count'], 2)
            self.assertCountEqual(outcome['timing_by_key'], outcome['submitted_tracking_ids'])


if __name__ == '__main__':
    unittest.main()
