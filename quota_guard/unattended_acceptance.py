"""One uninterrupted desktop session against an exclusively owned loopback platform."""
from collections import Counter
from contextlib import ExitStack
import ctypes
from ctypes import wintypes
from datetime import datetime
from decimal import Decimal
import hashlib
import json
import math
import os
from pathlib import Path
from statistics import median
import sys
import tempfile
import time
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from . import __version__
from .core import DataStore, Person, TZ
from .diagnostics import DEFAULT_KEEP_FILES, DEFAULT_MAX_BYTES
from .offline_acceptance import _new_directory
from .operator_acceptance import _Driver, _check, _verify_initial_review
from .operator_fixture import COST, LIST, OfflinePlatform, envelope
from .operator_runtime import assets_directory, verify_assets
from .responsibility_gate import ResponsibilityGate, action_history


# Candidate soak budgets on Windows x64. Compare like-for-like warmed-up
# samples, not the first model load or an isolated collection/restart peak.
RESOURCE_GROWTH_LIMITS = {'desktop_rss_bytes': 256 * 1024**2, 'desktop_handles': 256,
                          'job_committed_bytes': 1024**3, 'job_processes': 8}
WINDOW_SECONDS = 15 * 60
POLL_RECOVERY_TIMEOUT = 32 * 60  # Two 600s rounds, 300s poll and retry, plus scheduling.
DIAGNOSTIC_DIRECTORY_LIMIT = (DEFAULT_KEEP_FILES + 2) * DEFAULT_MAX_BYTES


def _append(path, value):
    with path.open('a', encoding='utf-8') as out:
        out.write(json.dumps(value, ensure_ascii=False, default=str) + '\n')


def _report(path, value):
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, default=str, indent=2), encoding='utf-8')
    temporary.replace(path)


def _day_start():
    return int(datetime.now(TZ).replace(hour=0, minute=0, second=0, microsecond=0).timestamp())


class SoakPlatform(OfflinePlatform):
    """Keep a separate synthetic daily expense ledger across local midnight."""

    def __init__(self, folder):
        super().__init__(seed=uuid4().int, cost='0.80', names=('Cedar', 'Maple'), fault='response_drop')
        self.folder = folder
        self.charges = [(_day_start(), Decimal('0.80'))]
        self.read_fault = None
        self.counts = Counter()

    def event(self, kind, **fields):
        with self.lock:
            super().event(kind, wall=datetime.now(TZ).isoformat(), **fields)
            self.counts[kind] += 1
            _append(self.folder / 'platform-events.jsonl', self.events[-1])

    def cross_limit(self):
        with self.lock:
            self.charges.append((_day_start(), Decimal('0.25')))
            self.event('expense_posted', total='1.05')

    def handle(self, method, path, body=b'', source='browser'):
        parsed = urlsplit(path)
        with self.lock:
            self.today = datetime.now(TZ).date().isoformat()
            if parsed.path in ('/unrouted-http-probe','/unrouted-ws-probe'):
                self.event('unrouted_probe_received', path=parsed.path)
                return 403, 'application/json', b'{}'
            if method == 'GET' and self.read_fault:
                disconnected = self.read_fault == 'disconnected' and parsed.path in (LIST, COST)
                if disconnected or parsed.path == COST:
                    self.event('fault_delivered', fault=self.read_fault, path=parsed.path)
                    if disconnected:
                        return None, None, None
                    return int(self.read_fault), 'application/json', b'{}'
            if method == 'GET' and parsed.path == COST:
                query = parse_qs(parsed.query)
                ids = query.get('api_key_tracking_id', [])
                start, end = int(query['start'][0]), int(query['end'][0])
                buckets = Counter()
                for day, amount in self.charges:
                    if start <= day < end:
                        buckets[day] += amount
                amount = sum(buckets.values(), Decimal(0))
                crossing_in_range = len(self.charges) > 1 and start <= self.charges[-1][0] < end
                self.event('cost_read', ids=ids, source=source, start=start, end=end, amount=str(amount),
                           includes_crossing_charge=crossing_in_range)
                series = [{'api_key': {'tracking_id': key}, 'model': 'synthetic',
                           'buckets': [{'time': day, 'cost': str(value)}
                                       for day, value in (buckets.items() or [(start, Decimal(0))])]}
                          for key in ids]
                result = {'start': start, 'end': end, 'bucket': '1d',
                          'data': [{'currency': 'CNY', 'series': series, 'function_series': []}]}
                return 200, 'application/json', json.dumps(envelope(result)).encode()
            return super().handle(method, path, body, source)


class _ProcessMemory(ctypes.Structure):
    _fields_ = [('cb', wintypes.DWORD), ('faults', wintypes.DWORD)] + [
        (name, ctypes.c_size_t) for name in ('peak_rss', 'rss', 'peak_paged', 'paged',
                                              'peak_nonpaged', 'nonpaged', 'pagefile', 'peak_pagefile')]


def _resources(driver):
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    psapi = ctypes.WinDLL('psapi', use_last_error=True)
    process = wintypes.HANDLE(-1)
    handles, memory = wintypes.DWORD(), _ProcessMemory()
    memory.cb = ctypes.sizeof(memory)
    if not (kernel.GetProcessHandleCount(process, ctypes.byref(handles))
            and psapi.GetProcessMemoryInfo(process, ctypes.byref(memory), memory.cb)):
        raise ctypes.WinError(ctypes.get_last_error())
    result = {'desktop_rss_bytes': memory.rss, 'desktop_handles': handles.value}
    job = driver.transport._job
    if job and job.handle:
        accounting = job._accounting()
        usage = (ctypes.c_uint64 * 2)()
        for number, data in ((1, accounting), (28, usage)):
            if not job.api.QueryInformationJobObject(job.handle, number, ctypes.byref(data), ctypes.sizeof(data), None):
                raise ctypes.WinError(ctypes.get_last_error())
        result.update(job_processes=accounting.ActiveProcesses, job_committed_bytes=usage[0],
                      job_peak_committed_bytes=usage[1])
    return result


def _distribution(values):
    if not values:
        return {'count': 0}
    ordered = sorted(values)
    return {'count': len(ordered), 'p50': ordered[math.ceil(len(ordered) * .50) - 1],
            'p95': ordered[math.ceil(len(ordered) * .95) - 1], 'maximum': ordered[-1]}


def _resource_growth(samples):
    """Compare medians of minutes 15–30 with the most recent 15 minutes."""
    end = samples[-1]['elapsed']
    if end < 3 * WINDOW_SECONDS:
        return {'status': 'warming_up'}
    baseline = [r for r in samples if WINDOW_SECONDS <= r['elapsed'] < 2 * WINDOW_SECONDS]
    current = [r for r in samples if end - WINDOW_SECONDS < r['elapsed'] <= end]
    deltas = {}
    for key in RESOURCE_GROWTH_LIMITS:
        first = [r[key] for r in baseline if key in r]
        last = [r[key] for r in current if key in r]
        _check(first and last, 'MISSING_WARM_RESOURCE_SAMPLES_' + key)
        deltas[key] = median(last) - median(first)
    exceeded = [key for key, limit in RESOURCE_GROWTH_LIMITS.items() if deltas[key] > limit]
    return {'status': 'exceeded' if exceeded else 'within_budget', 'median_growth': deltas, 'exceeded': exceeded}


def _log_usage(folder):
    total = 0
    directories = Counter()
    for path in (*folder.glob('运行日志-*.jsonl'), *folder.rglob('diagnostic-*.jsonl')):
        try:
            size = path.stat().st_size
        except FileNotFoundError:
            continue  # The diagnostic writer can rotate files during sampling.
        total += size
        if path.name.startswith('diagnostic-'):
            directories[path.parent] += size
    return {'log_bytes': total, 'largest_diagnostic_directory_bytes': max(directories.values(), default=0)}


class Monitor:
    def __init__(self, folder, driver, platform, report, smoke):
        self.folder, self.driver, self.platform, self.report = folder, driver, platform, report
        self.sample_interval = 5 if smoke else 60
        self.last_sample = self.last_success = self.started = time.monotonic()
        self.last_sample -= self.sample_interval
        self.last_observed = None
        self.successes = []
        self.resources = []
        self.allow_settled = False

    def observe(self):
        app = self.driver.app
        now = time.monotonic()
        if not self.allow_settled:
            # During an outage the UI deliberately pauses write eligibility.
            # Polling must remain active and recover without a second Start.
            _check(app.observing, 'AUTOMATIC_SESSION_STOPPED: ' + app.status_var.get())
            _check(self.platform.counts['post_arrival'] == 0, 'PREMATURE_WRITE')
            _check(now - self.last_success <= POLL_RECOVERY_TIMEOUT, 'NO_FRESH_COMPLETED_READ_WITHIN_RECOVERY_WINDOW')
        observed = app.collection_observed_monotonic
        if observed is not None and app.collection_has_fees and observed != self.last_observed:
            self.last_observed = observed
            self.last_success = now
            with self.platform.lock:
                expected = sum(value for _, value in self.platform.charges)
            row = next(row for row in app.store.read_evaluation() if row['name'] == 'Cedar')
            _check(row['spent'] == expected, 'FRESH_FEE_DIFFERS_FROM_BACKEND')
            entry = {'at': now, 'wall': datetime.now(TZ).isoformat(), 'observed': observed,
                     'end_date': app.collection_end_date, 'snapshot': app.store.current_snapshot_id(),
                     'ledger_amount': str(row['spent']), 'backend_amount': str(expected)}
            self.successes.append(entry)
            _append(self.folder / 'completed-reads.jsonl', entry)
        if now - self.last_sample >= self.sample_interval:
            self.last_sample = now
            sample = dict(elapsed=round(now-self.started, 3), wall=datetime.now(TZ).isoformat(),
                          status=app.status_var.get(), completed_reads=len(self.successes),
                          **_log_usage(app.store.folder), **_resources(self.driver))
            self.resources.append(sample)
            growth = _resource_growth(self.resources)
            self.report['resource_growth'] = growth
            _append(self.folder / 'resources.jsonl', sample)
            _report(self.folder / 'progress.json', dict(sample, phase=self.report['phase'],
                                                       resource_growth=growth, platform_counts=dict(self.platform.counts)))
            _check(growth['status'] != 'exceeded', 'SUSTAINED_RESOURCE_GROWTH_' + ','.join(growth.get('exceeded', [])))
            _check(sample['largest_diagnostic_directory_bytes'] <= DIAGNOSTIC_DIRECTORY_LIMIT,
                   'DIAGNOSTIC_DIRECTORY_EXCEEDED_RETENTION_BUDGET')

    def wait(self, predicate, timeout):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.driver.root.update()
            _check(not self.driver.errors, 'TK_CALLBACK_FAILED: ' + str(self.driver.errors))
            self.observe()
            if predicate():
                return
            time.sleep(.05)
        raise AssertionError('TIMEOUT_' + self.report['phase'] + ': ' + self.driver.app.status_var.get())

    def healthy_read_after(self, mark, timestamp):
        return (self.platform.counts['cost_read'] > mark and self.successes
                and self.successes[-1]['observed'] > timestamp)


def _reconcile(platform, store, registry, trace, monitor, *, smoke):
    truth = platform.snapshot()
    events = truth['events']
    posts = [e for e in events if e['kind'] == 'post_arrival']
    applied = [e for e in events if e['kind'] == 'delete_applied']
    target, control = platform.target_id, platform.control_id
    _check(len(posts) == len(applied) == 1 and posts[0]['source'] == 'browser'
           and applied[0]['target_id'] == target, 'BACKEND_WRITE_MISMATCH')
    _check({k['tracking_id'] for k in truth['keys']} ==
           {k['tracking_id'] for k in truth['initial_keys']} - {target}, 'CONTROL_INVENTORY_CHANGED')
    _check(all(k in truth['keys'] for k in truth['initial_keys'] if k['tracking_id'] != target),
           'CONTROL_FIELDS_CHANGED')
    cross = next(e for e in events if e['kind'] == 'expense_posted')
    reads = [e for e in events if e['kind'] == 'cost_read']
    _check(all(e['ids'] == [target] for e in reads), 'COST_SCOPE_MISMATCH')
    _check(any(cross['monotonic'] < e['monotonic'] < applied[0]['monotonic']
               and e['includes_crossing_charge'] for e in reads), 'NO_CROSSING_READ_BEFORE_WRITE')
    receipts = [e for e in events if e['kind'] == 'identity_read' and e['source'] in ('browser','api-context')
                and e['monotonic'] > applied[0]['monotonic'] and target not in e['ids'] and control in e['ids']]
    history = action_history(store)
    states = [e['status'] for e in history]
    record = store.latest_action_record(target)
    _check(record and record['status'] == 'absent_verified' and receipts, 'NO_AUTOMATIC_ABSENCE_RECEIPT')
    _check(states.count('requested') == 1 and 'unknown_result' in states
           and states.index('requested') < states.index('unknown_result') < states.index('absent_verified')
           and len({e['operation_id'] for e in history}) == 1, 'UNSETTLED_OR_REPEATED_OPERATION')
    _check(not registry.open_obligations(), 'OPEN_RESPONSIBILITY')
    with store._connect() as db:
        amount = Decimal(db.execute('SELECT amount FROM costs WHERE tracking_id=?', (target,)).fetchone()[0])
        exported = [json.loads(line) for path in sorted(store.folder.glob('运行日志-*.jsonl'))
                    for line in path.read_text(encoding='utf-8').splitlines()]
        audit = [{'id': number, 'created': created, 'kind': kind, **json.loads(payload)}
                 for number, created, kind, payload in db.execute('SELECT id,created,kind,payload FROM events ORDER BY id')]
    _check(exported == audit and amount == Decimal('1.05'), 'AUDIT_EXPORT_OR_FEE_MISMATCH')
    phases = [json.loads(line) for line in trace.read_text(encoding='utf-8').splitlines()]
    exits = [e for e in phases if e['kind'] == 'owned_model_exit']
    actions = [e for e in phases if e['kind'] == 'model_action']
    _check(any(e['kind'] == 'loopback_isolation_checked' for e in phases)
           and not any(e['kind'] == 'unrouted_probe_received' for e in events), 'NETWORK_ISOLATION_UNVERIFIED')
    _check(len(exits) == 1 and any(e['pid'] != exits[0]['pid'] and e['at'] > exits[0]['at']
                                   for e in actions), 'MODEL_PROCESS_NOT_REPLACED')
    _check(sum(e['kind'] == 'permit_consumed' for e in phases) == 1, 'PERMIT_COUNT_MISMATCH')
    days = sorted({datetime.fromtimestamp(e['end'] - 1, TZ).date().isoformat() for e in reads})
    observed_days = sorted({r['end_date'] for r in monitor.successes})
    _check(smoke or (len(days) >= 2 and len(observed_days) >= 2), 'NO_CROSS_MIDNIGHT_READ_EVIDENCE')
    gaps = [b['at'] - a['at'] for a,b in zip(monitor.successes,monitor.successes[1:])]
    starts, ends = {}, {}
    for log in (store.folder / 'diagnostics').glob('diagnostic-*.jsonl'):
        for line in log.read_text(encoding='utf-8').splitlines():
            event = json.loads(line)
            data = event['data']
            if data.get('action') == 'collect' and 'worker_pid' in data and 'task_id' in data:
                key = (data['session'], data['task_id'])
                if event['event'] == 'browser_action_started':
                    starts[key] = event['elapsed_ms']
                elif event['event'] == 'browser_action_finished':
                    ends[key] = event['elapsed_ms']
    latencies = [(ends[key] - starts[key]) / 1000 for key in ends.keys() & starts.keys()]
    _check(latencies, 'MISSING_COLLECTION_LATENCY')
    return {'requests_received': len(posts), 'backend_deletions': len(applied), 'fresh_absence_receipts':len(receipts),
            'saved_spending': str(amount), 'operation_states': states, 'audit_records_reconciled':len(audit),
            'crossing_to_apply_seconds': applied[0]['monotonic'] - cross['monotonic'],
            'apply_to_first_absence_seconds': receipts[0]['monotonic'] - applied[0]['monotonic'],
            'completed_read_gap_seconds': _distribution(gaps), 'retained_diagnostic_collection_seconds': _distribution(latencies),
            'model_decision_seconds': _distribution(
                [e['elapsed'] for e in actions]), 'query_dates_utc8':days, 'applied_dates_utc8':observed_days,
            'owned_model_exit_pid':exits[0]['pid'], 'successful_model_pids': sorted({e['pid'] for e in actions})}


def _exercise(path, report, assets, chromium, smoke):
    platform = SoakPlatform(path).start()
    with ExitStack() as cleanup:
        cleanup.callback(platform.close)
        report['fixture_seed'] = platform.seed
        _report(path / 'summary.json', report)
        store = DataStore(path / 'ledger')
        store.initialize(2, '10', datetime.now(TZ).date().isoformat(), fee_basis='key_lifetime')
        store.save_people([Person('Cedar', Decimal('1.00')), Person('Maple', Decimal(-1))])
        registry = path / 'registry'
        ResponsibilityGate(registry).initialize([store])
        trace, trigger = path / 'model-trace.jsonl', path / 'model-exit.arm'
        config = {'origin': platform.origin, 'assets': str(assets), 'chromium': str(chromium),
                  'model_state': str(path / 'model-state'), 'trace': str(trace),
                  'model_exit_trigger': str(trigger), 'compact_trace': True, 'probe_isolation': True}
        for name in ('showerror','showinfo','showwarning'):
            def record_dialog(title, message, *, kind=name, **unused):
                _append(path / 'dialogs.jsonl', {'kind': kind, 'title': title, 'message': message})
            cleanup.enter_context(patch('quota_guard.ui.messagebox.' + name, side_effect=record_dialog))
        cleanup.enter_context(patch('quota_guard.ui.messagebox.askyesno', return_value=True))
        driver = _Driver(store, registry, config)
        cleanup.callback(driver.close)
        app = driver.app
        app.poll_interval_var.set('1' if smoke else '300')
        app.apply_poll_interval()
        opening_day = datetime.now(TZ).date()
        driver.login_and_read()
        if opening_day != datetime.now(TZ).date() and not app._collection_is_current():
            app.collect()
            driver.idle()
            report['initial_read_repeated_after_midnight'] = True
        report['initial_review'] = _verify_initial_review(app, store, platform, '0.80', allow_split_reads=True)
        app.fee_review.start_button.invoke()
        monitor = Monitor(path, driver, platform, report, smoke)
        duration = 0 if smoke else 24 * 60 * 60
        report['started_management_utc8'] = datetime.now(TZ).isoformat()
        report['poll_interval_seconds'] = app.poll_interval_seconds
        report['faults'] = []
        phases = [('disconnected', .04), ('429', .23), ('503', .41), ('dom_reorder', .60), ('model_exit', .79)]
        report['scheduled_fault_seconds'] = {name: round(duration*fraction) for name, fraction in phases}
        for phase, fraction in phases:
            report['phase'] = 'poll_before_' + phase
            monitor.wait(lambda: time.monotonic() >= monitor.started + duration*fraction and not app.busy,
                         duration*fraction + POLL_RECOVERY_TIMEOUT)
            report['phase'] = phase
            began = time.monotonic()
            if phase in ('disconnected','429','503'):
                delivered = platform.counts['fault_delivered']
                with platform.lock:
                    platform.read_fault = phase
                monitor.wait(lambda: platform.counts['fault_delivered'] > delivered and not app.busy, POLL_RECOVERY_TIMEOUT)
                with platform.lock:
                    platform.read_fault = None
            elif phase == 'dom_reorder':
                with platform.lock:
                    platform.keys.reverse()
                    order = [key['tracking_id'] for key in platform.keys]
                    platform.event('dom_reordered', ids=order)
            else:
                trigger.touch(exist_ok=False)
                monitor.wait(lambda: not trigger.exists(), POLL_RECOVERY_TIMEOUT)
            mark = platform.counts['cost_read']
            resumed = time.monotonic()
            monitor.wait(lambda: monitor.healthy_read_after(mark, resumed), POLL_RECOVERY_TIMEOUT)
            if phase == 'dom_reorder':
                _check(any(e['kind']=='identity_read' and e['monotonic'] > began and e['source']=='browser'
                           and e['ids']==order for e in platform.snapshot()['events']), 'REORDER_NOT_OBSERVED')
            report['faults'].append({'fault': phase, 'automatic_recovery_seconds':time.monotonic()-began})
            _report(path / 'summary.json', report)
        report['phase'] = 'day_boundary_and_duration'
        initial_day = report['started_management_utc8'][:10]
        monitor.wait(lambda: time.monotonic() >= monitor.started+duration and not app.busy
                     and (smoke or any(r['end_date'] > initial_day for r in monitor.successes)), duration+POLL_RECOVERY_TIMEOUT)
        report['managed_before_crossing_seconds'] = time.monotonic()-monitor.started
        report['phase'] = 'expense_crossing_and_dropped_response'
        monitor.allow_settled = True
        platform.cross_limit()
        # Read the database only when the fixture has acknowledged the write.
        def settled():
            if platform.counts['delete_applied'] != 1 or app.busy:
                return False
            record = store.latest_action_record(platform.target_id)
            return record and record['status'] == 'absent_verified'
        monitor.wait(settled, POLL_RECOVERY_TIMEOUT)
        report['phase'] = 'reconciliation'
        report['checks'] = _reconcile(platform,store,app.responsibility_gate.registry,trace,monitor,smoke=smoke)
        report['resources'] = {key: {'first':monitor.resources[0].get(key),
                                     'last':monitor.resources[-1].get(key),
                                     'peak':max((r[key] for r in monitor.resources if key in r),default=None)}
                               for key in ('desktop_rss_bytes','desktop_handles','job_processes','job_committed_bytes',
                                           'job_peak_committed_bytes','log_bytes','largest_diagnostic_directory_bytes')}
        _report(path / 'fixture-inventory.json', {'initial': platform.initial, 'final': platform.keys})
    report['clean_shutdown'] = True


def run_unattended_acceptance(destination, *, smoke=False, assets=None, chromium=None):
    """The CLI always selects bundled assets and leaves the normal portable home untouched."""
    path = _new_directory(destination)
    report = {'version':__version__, 'profile':'smoke' if smoke else '24h',
              'requested_management_seconds':0 if smoke else 86400, 'passed':False,
              'frozen_executable':bool(getattr(sys,'frozen',False)), 'real_requests':0,
              'network':'owned loopback fixture and isolated browser proxy', 'phase':'asset_verification',
              'max_successful_read_gap_seconds':POLL_RECOVERY_TIMEOUT, 'resource_growth_limits':RESOURCE_GROWTH_LIMITS,
              'diagnostic_retention_budget_per_directory_bytes':DIAGNOSTIC_DIRECTORY_LIMIT}
    started = time.monotonic()
    try:
        _report(path / 'summary.json', report)
        assets = Path(assets) if assets is not None else assets_directory()
        report['assets'] = verify_assets(assets)
        if chromium is None:
            bundle = Path(getattr(sys,'_MEIPASS',Path(__file__).resolve().parents[1]))/'browser-runtime'
            matches = list(bundle.glob('chromium-*/chrome-win64/chrome.exe'))
            _check(len(matches) == 1, 'BUNDLED_CHROMIUM_REQUIRED')
            chromium = matches[0]
        if report['frozen_executable']:
            with Path(sys.executable).open('rb') as executable:
                report['exe_sha256'] = hashlib.file_digest(executable, 'sha256').hexdigest()
        temporary = path / 'temp'
        temporary.mkdir()
        with patch.object(tempfile, 'tempdir', str(temporary)), patch.dict(os.environ,
                {key: str(temporary) for key in ('TEMP','TMP','TMPDIR')}):
            report['phase'] = 'desktop_login_and_review'
            _exercise(path, report, assets, chromium, smoke)
        report.update(passed=True, phase='completed')
    except Exception as exc:
        report.update(error_type=type(exc).__name__, error=str(exc))
    finally:
        report['elapsed_seconds'] = round(time.monotonic()-started,3)
        report['finished_utc8'] = datetime.now(TZ).isoformat()
        _report(path / 'summary.json', report)
    return report
