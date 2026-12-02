"""Checks for the offline frozen-candidate batch benchmark."""
from copy import deepcopy
import os
import sys
import unittest

from tools.benchmark_batch import _measure_process, _workload_digest


class BatchBenchmarkTests(unittest.TestCase):
    def test_workload_fingerprint_preserves_order_controls_and_threshold_waves_across_dates(self):
        result = {'variant': 'direct', 'reverse': False, 'waves': [['t']], 'below_budget_controls': {'c': '0.66'}}
        keys = [{'name': 'target', 'tracking_id': 't', 'created_at': 100},
                {'name': 'control', 'tracking_id': 'c', 'created_at': 100}]
        digest = _workload_digest(keys, result)
        next_day = [dict(row, created_at=86500) for row in keys]
        self.assertEqual(_workload_digest(next_day, result), digest)
        self.assertNotEqual(_workload_digest(keys[::-1], result), digest)
        changed_control = deepcopy(result)
        changed_control['below_budget_controls']['c'] = '1.05'
        self.assertNotEqual(_workload_digest(keys, changed_control), digest)
        changed_targets = dict(result, waves=[['c']])
        self.assertNotEqual(_workload_digest(keys, changed_targets), digest)

    @unittest.skipUnless(os.name == 'nt', 'Windows Job accounting')
    def test_cpu_measurement_includes_completed_descendants_and_propagates_exit_code(self):
        # The measured root only waits. Its child spends a quarter of a CPU second and exits first.
        cpu_work = 'import time\nstart=time.process_time()\nwhile time.process_time()-start < .25: pass'
        waiter = ('import subprocess,sys; subprocess.run([sys.executable, "-B", "-c", '
                  + repr(cpu_work) + '], check=True); sys.exit(7)')
        metrics = _measure_process([sys.executable, '-B', '-c', waiter])
        self.assertEqual(metrics['exit_code'], 7)
        self.assertEqual(metrics['remaining_processes'], 0)
        self.assertGreaterEqual(metrics['total_processes'], 2)
        self.assertGreaterEqual(metrics['cpu_total_seconds'], .24)
