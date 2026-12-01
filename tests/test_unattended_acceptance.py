"""Loopback-only soak checks. The short process test uses scripted model decisions."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from playwright.sync_api import sync_playwright

import main
from quota_guard import operator_acceptance, unattended_acceptance as soak
from quota_guard.operator_acceptance import _offline_worker
from quota_guard.operator_runtime import OperatorError, OperatorRuntime, _WindowsServer
from tests.test_web_operator import ScriptedPublicOperator


def scripted_worker(connection, *, config):
    choices = ScriptedPublicOperator()

    def start(runtime, **unused):
        if not runtime.ready:
            runtime._server = _WindowsServer()
            runtime._server.start([sys.executable, '-c', 'import time; time.sleep(600)'],
                                  str(Path(sys.executable).parent), dict(os.environ))
            runtime.ready = True

    def decide(runtime, task, observation, history, *, deadline):
        if runtime._server.poll() is not None:
            raise OperatorError('AI_TRANSPORT_FAILED')
        return choices.decide(task, observation, history, deadline=deadline)

    with patch.object(OperatorRuntime,'start',start), patch.object(OperatorRuntime,'decide',decide):
        _offline_worker(connection,config=config)


class UnattendedAcceptanceTests(unittest.TestCase):
    def test_cli_routes_only_explicit_new_acceptance_directory(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)/'offline-acceptance-used'
            path.mkdir()
            sentinel = path/'sentinel'
            sentinel.write_bytes(b'preserve')
            for flag in ('--unattended-smoke','--unattended-acceptance'):
                with patch.object(sys,'argv',['main', flag, '--data-dir',str(path)]):
                    self.assertEqual(main.main(),1)
            self.assertEqual(list(path.iterdir()),[sentinel])

    def test_daily_fixture_retains_old_spending_and_new_day_delta(self):
        with tempfile.TemporaryDirectory() as temp:
            platform = soak.SoakPlatform(Path(temp))
            day = platform.charges[0][0]
            with patch.object(soak,'_day_start',return_value=day+86400):
                platform.cross_limit()
            for start, end, expected in ((day,day+86400,'0.80'),(day+86400,day+172800,'0.25')):
                path = f'{soak.COST}?start={start}&end={end}&api_key_tracking_id={platform.target_id}'
                status, _, body = platform.handle('GET', path)
                self.assertEqual(status,200)
                series = json.loads(body)['data']['biz_data']['data'][0]['series'][0]
                self.assertEqual(series['buckets'],[{'time':start,'cost':expected}])
                self.assertEqual(platform.events[-1]['includes_crossing_charge'], start == day+86400)

    def test_resource_budget_ignores_one_spike_and_rejects_sustained_growth(self):
        samples = [{'elapsed': second, **dict.fromkeys(soak.RESOURCE_GROWTH_LIMITS, 100)}
                   for second in range(0, 3*soak.WINDOW_SECONDS+1, 60)]
        samples[-1]['desktop_handles'] += 1000
        self.assertEqual(soak._resource_growth(samples[:5]), {'status':'warming_up'})
        self.assertEqual(soak._resource_growth(samples)['status'], 'within_budget')
        for sample in samples:
            if sample['elapsed'] > 2*soak.WINDOW_SECONDS:
                sample['job_committed_bytes'] += soak.RESOURCE_GROWTH_LIMITS['job_committed_bytes'] + 1
        growth = soak._resource_growth(samples)
        self.assertEqual(growth['status'],'exceeded')
        self.assertEqual(growth['exceeded'],['job_committed_bytes'])

    def test_log_retention_applies_per_diagnostic_folder_and_preserves_audit_growth(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for name in ('worker', 'desktop'):
                folder = root/name
                folder.mkdir()
                (folder/'diagnostic-one.jsonl').write_bytes(b'a' * 8)
                (folder/'diagnostic-two.jsonl').write_bytes(b'b' * 3)
            (root/'运行日志-2026-12-01.jsonl').write_bytes(b'c' * 80)
            self.assertEqual(soak._log_usage(root),
                             {'log_bytes':102, 'largest_diagnostic_directory_bytes':11})

    @unittest.skipUnless(os.name == 'nt','exercises owned Windows Jobs')
    def test_short_scripted_run_observes_faults_then_settles_one_crossing(self):
        with sync_playwright() as playwright:
            browser = Path(playwright.chromium.executable_path)
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)/'offline-acceptance-short'
            with patch.object(soak,'verify_assets',return_value={'fixture':'scripted'}), \
                    patch.object(operator_acceptance,'_offline_worker',scripted_worker):
                result = soak.run_unattended_acceptance(path,smoke=True,assets=Path(temp),chromium=browser)
            self.assertTrue(result['passed'],result)
            self.assertEqual([f['fault'] for f in result['faults']],
                             ['disconnected','429','503','dom_reorder','model_exit'])
            self.assertTrue(result['clean_shutdown'])
            self.assertEqual(result['checks']['backend_deletions'],1)
            self.assertGreaterEqual(len(result['checks']['successful_model_pids']),2)
            self.assertEqual(result['checks']['saved_spending'],'1.05')
            trace = [json.loads(line) for line in (path/'model-trace.jsonl').read_text().splitlines()]
            self.assertIn(['http','ws'],[e['intercepted'] for e in trace if e['kind']=='loopback_isolation_checked'])
            self.assertNotIn('unrouted_probe_received',(path/'platform-events.jsonl').read_text(encoding='utf-8'))
