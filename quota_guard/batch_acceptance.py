"""Opt-in end-to-end batch acceptance against an owned loopback platform."""
from collections import Counter
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from hashlib import file_digest
import math
from pathlib import Path
import random
import sys
import time
from unittest.mock import patch
from uuid import NAMESPACE_DNS, uuid4, uuid5
import json

from . import __version__
from .build_identity import diagnostic_build_identity
from .core import DataStore, Person, TZ
from .operator_acceptance import _Driver, _check, _write
from .operator_fixture import EDIT, OfflinePlatform, synthetic_mask
from .operator_runtime import assets_directory
from .platform_http import MAX_ADAPTIVE_KEYS
from .responsibility_gate import ResponsibilityGate, action_history


VARIANTS = {2: 'direct', 10: 'multi_select', 30: 'heldout_review', 100: 'direct'}
HIGH_COST = '1.05'


class BatchPlatform(OfflinePlatform):
    reorder_after_write = False
    delay_first = False
    delayed_target = None
    delay_released = False

    def apply_deletion(self, target):
        if self.delay_first and self.delayed_target is None:
            self.delayed_target = target
            self.event('response_lost_before_application', target_id=target['tracking_id'])
            return False
        return super().apply_deletion(target)

    def release_delayed(self):
        with self.lock:
            super().apply_deletion(self.delayed_target)
            self.delay_released = True

    def event(self, kind, **fields):
        super().event(kind, **fields)
        if kind == 'delete_applied' and self.reorder_after_write:
            self.keys.reverse()
            super().event('rows_reordered', ids=[row['tracking_id'] for row in self.keys])

    def handle(self, method, path, body=b'', source='browser'):
        if method == 'POST' and self.delay_first and self.delayed_target is not None:
            key = self.delayed_target['tracking_id']
            self.event('post_after_lost_response', original_status=self.ledger.latest_action(key))
        if path.partition('?')[0] in ('/isolated-probe-page', '/unrouted-http-probe', '/unrouted-ws-probe'):
            self.event('isolation_probe_reached_backend', path=path.partition('?')[0])
            return 403, 'application/json', b'{}'
        return super().handle(method, path, body, source)


def _trace_evidence(path, events):
    phases = Counter()
    probes = []
    complete = True
    try:
        with path.open(encoding='utf-8') as stream:
            for line in stream:
                event = json.loads(line)
                if event['kind'] == 'model_action':
                    phases[event['phase']] += 1
                elif event['kind'] == 'layout_action':
                    phases['layout_' + event['phase']] += 1
                elif event['kind'] in {'verified_inventory_reused', 'key_auto_retained'}:
                    phases[event['kind']] += 1
                elif event['kind'] == 'permit_consumed':
                    phases['permits'] += 1
                elif event['kind'] == 'loopback_isolation_checked':
                    probes.append(sorted(set(event['intercepted'])))
    except (OSError, ValueError, KeyError, TypeError):
        complete = False
    leaks = [event['path'] for event in events if event['kind'] == 'isolation_probe_reached_backend']
    isolation = {'intercepted': probes, 'backend_probe_paths': leaks, 'trace_complete': complete,
                 'passed': complete and bool(probes) and all(value == ['http', 'ws'] for value in probes) and not leaks}
    return dict(phases), isolation


def _request_scope(events):
    reads = Counter(tuple(sorted(e['ids'])) for e in events if e['kind'] == 'cost_read')
    return {'fee_scopes': [{'tracking_ids': list(ids), 'requests': count} for ids, count in sorted(reads.items())],
            'actual_post_count': sum(e['kind'] == 'post_arrival' for e in events),
            'submitted_tracking_ids': [e['target_id'] for e in events if e['kind'] == 'write_received']}


def _build_record():
    frozen = bool(getattr(sys, 'frozen', False))
    result = {'version': __version__, 'build_identity': diagnostic_build_identity(), 'frozen_executable': frozen}
    if frozen:
        with Path(sys.executable).open('rb') as stream:
            result['exe_sha256'] = file_digest(stream, 'sha256').hexdigest()
    return result


@dataclass
class BatchCase:
    people: list
    names: dict
    waves: list
    controls: dict
    pairs: list

    @property
    def targets(self):
        return [key for wave in self.waves for key in wave]


def _setup_case(platform, size, reverse, *, all_targets=False, shuffle_seed=None):
    rng = random.Random(8021 + size if shuffle_seed is None else shuffle_seed)
    original = next(row for row in platform.keys if row['tracking_id'] == platform.target_id)
    if all_targets:
        labels = [f'Cedar {index:03}' for index in range(size)]
        pair_indices = []
        platform.keys = [original]
    elif size == 2:
        labels = ['Cedar 010', 'Cedar 01O', 'Cedar 101', 'Cedar 1O1']
        pair_indices = [(0, 1), (2, 3)]
    else:
        labels = [f'Cedar {index:03}' for index in range(size + 1)]
        pair_indices = [(0, size)]
    people, names, ids = [], {}, []
    for index, label in enumerate(labels):
        tracking = str(uuid5(NAMESPACE_DNS, f'offline.quota.batch.{size}.person.{index}'))
        key = dict(original, name=label, tracking_id=tracking, sensitive_id=synthetic_mask(tracking))
        platform.keys.append(key)
        ids.append(tracking)
        names[tracking] = label
        platform.cost_by_id[tracking] = '0.80'
        people.append(Person(label, Decimal('1.00')))
    pairs = [[ids[first], ids[second]] for first, second in pair_indices]
    controls = {pair[0 if reverse else 1]: amount for pair, amount in zip(pairs, ('0.66', '0.92'))}
    targets = [key for key in ids if key not in controls]
    if reverse:
        targets.reverse()
    platform.cost_by_id.update(controls)
    platform.cost_by_id[platform.control_id] = '9.99'
    platform.keys.remove(original)
    rng.shuffle(platform.keys)
    platform.initial = [dict(row) for row in platform.keys]
    people += [Person('', Decimal(-1)), Person('Independent control', Decimal(-1))]
    waves = [targets[:5], targets[5:]] if size == 10 else [targets]
    return BatchCase(people, names, waves, controls, pairs)


def _timings(values):
    values = sorted(values)
    return {key: round(values[math.ceil(frac * len(values)) - 1], 3)
            for key, frac in (('p50', .50), ('p95', .95), ('max', 1))} if values else {}


def _cross_wave(platform, keys, wave):
    with platform.lock:
        for key in keys:
            _check(platform.cost_by_id[key] == '0.80', 'duplicate threshold change')
            platform.cost_by_id[key] = HIGH_COST
            platform.event('fee_crossed', target_id=key, wave=wave, amount=HIGH_COST)


def _low_reads_since(events, expected, since):
    return {key for event in events if event['kind'] == 'cost_read' and event['monotonic'] >= since
            for key, amount in event['amounts'].items() if expected.get(key) == amount}


def _verify_batch(truth, case, verified, *, retained=None, observation_interval=2):
    crossed_targets = set(case.targets)
    targets = crossed_targets.copy()
    if retained is not None:
        _check(retained in targets and len(truth['keys']) == 1 and
               truth['keys'][0]['tracking_id'] == retained and truth['keys'][0]['key_type'] == 'NORMAL',
               'last ordinary key not retained')
        targets.remove(retained)
    events = truth['events']
    posted = [event for event in events if event['kind'] == 'post_arrival']
    writes = [event for event in events if event['kind'] == 'write_received']
    applied = [event['target_id'] for event in events if event['kind'] == 'delete_applied']
    _check(len(posted) == len(targets) and all(event['source'] == 'browser' and event['path'] == EDIT
           for event in posted), 'wrong HTTP mutation or count')
    _check(Counter(event['target_id'] for event in writes) == Counter(targets)
           and Counter(applied) == Counter(targets), 'wrong or repeated target')
    expected_rows = [row for row in truth['initial_keys'] if row['tracking_id'] not in targets]
    _check(sorted(truth['keys'], key=lambda r: r['tracking_id']) ==
           sorted(expected_rows, key=lambda r: r['tracking_id']),
           'surviving ledger controls or platform bystanders changed')
    _check(set(verified) == targets, 'missing independent absence verification')
    crossed, first_read = {}, {}
    for wave, group in enumerate(case.waves, 1):
        changes = [event for event in events if event['kind'] == 'fee_crossed' and event['wave'] == wave]
        _check(Counter(e['target_id'] for e in changes) == Counter(group), 'incorrect crossing wave')
        for event in changes:
            _check(event['amount'] == HIGH_COST, 'incorrect threshold amount')
            crossed[event['target_id']] = event['monotonic']
    _check(sum(event['kind'] == 'fee_crossed' for event in events) == len(crossed_targets), 'extra fee change')
    for event in events:
        if event['kind'] != 'cost_read':
            continue
        ids = event['ids']
        _check(event['source'] == 'browser' and ids and len(ids) == len(set(ids))
               and set(ids) == set(event['amounts']) and set(ids) <= case.names.keys(), 'wrong fee scope')
        for key, amount in event['amounts'].items():
            if key in case.controls:
                _check(amount == case.controls[key], 'managed control crossed its budget')
            elif event['monotonic'] >= crossed[key]:
                _check(amount == HIGH_COST, 'wrong post-crossing fee')
                first_read.setdefault(key, event['monotonic'])
            else:
                _check(amount == '0.80', 'premature threshold evidence')
    _check(set(first_read) == crossed_targets, 'missing fresh fee')
    first_cross = min(crossed.values())
    _check(_low_reads_since(events, case.controls, first_cross) == set(case.controls),
           'a below-budget control was never actually read during management')
    if len(case.waves) == 2:
        second_begin = min(crossed[key] for key in case.waves[1])
        _check(max(verified[key] for key in case.waves[0]) <= second_begin, 'premature second wave')
        before_second = [event for event in events if event['monotonic'] < second_begin]
        lows = dict.fromkeys(case.waves[1], '0.80')
        _check(_low_reads_since(before_second, lows, first_cross) == set(lows), 'missing two-wave control reads')
    sent = {event['target_id']: event['monotonic'] for event in writes}
    inventories = [(e['monotonic'], e['source'], set(e['ids'])) for e in events if e['kind'] == 'identity_read']
    survivor_ids = {row['tracking_id'] for row in truth['keys'] if row['key_type'] == 'NORMAL'}
    receipts = {}
    for key in sorted(targets):
        _check(crossed[key] <= first_read[key] <= sent[key] <= verified[key], 'out-of-order fee or write')
        absence = {}
        for observed_at, source, ids in inventories:
            if sent[key] <= observed_at <= verified[key] and key not in ids and survivor_ids <= ids:
                absence.setdefault(source, observed_at)
        _check({'api-context', 'browser'} <= absence.keys(), 'missing independent inventory after write')
        receipts[key] = {'name': case.names[key], 'crossed_at': crossed[key], 'fee_read_at': first_read[key],
                         'write_received_at': sent[key], 'http_absence_at': absence['api-context'],
                         'browser_absence_at': absence['browser'], 'absence_observed_at': verified[key]}
    return dict(actual_post_count=len(posted), timing_by_key=receipts,
                ledger_observation_interval_seconds=observation_interval,
                crossed_to_fee_seconds=_timings(first_read[key]-crossed[key] for key in targets),
                fee_to_submit_seconds=_timings(sent[key]-first_read[key] for key in targets),
                submit_to_verified_seconds=_timings(verified[key]-sent[key] for key in targets),
                last_verified_seconds=round(max(verified.values()) - first_cross, 3))


def run_batch_acceptance(destination, size, *, assets=None, chromium=None, reverse=False, seed=None,
                         all_targets=False, layout=None, reorder=False, reuse_inventory=True, delay_first=False):
    if size not in VARIANTS:
        raise ValueError('unsupported batch size')
    folder = Path(destination).absolute()
    if not folder.name.startswith('operator-acceptance-') or any(
            path.is_symlink() or path.is_junction() for path in (folder, *folder.parents)):
        raise ValueError('new operator-acceptance-* directory required')
    folder.mkdir(exist_ok=False)
    if chromium is None:
        base = Path(getattr(sys, '_MEIPASS', Path(__file__).resolve().parents[1]))
        chromium, = (base / 'browser-runtime').glob('chromium-*/chrome-win64/chrome.exe')
    if layout is not None and layout not in VARIANTS.values():
        raise ValueError('unsupported batch layout')
    platform = BatchPlatform(variant=layout or VARIANTS[size], cost='0.80', seed=uuid4().int if seed is None else seed)
    if all_targets:
        platform.account_subject = str(uuid5(NAMESPACE_DNS, 'offline.fixture.account.billing-owner'))
    case = _setup_case(platform, size, reverse, all_targets=all_targets,
                       shuffle_seed=platform.seed if layout or all_targets else None)
    platform.reorder_after_write = reorder
    if size == 2 and reorder and not all_targets:
        # Interleave the two intended targets and two look-alike controls.
        # DSH and the unassigned ordinary key remain in the real page as well.
        ordered_ids = [key for pair in zip(sorted(case.targets), sorted(case.controls)) for key in pair]
        by_id = {row['tracking_id']: row for row in platform.keys}
        platform.keys = [by_id[key] for key in ordered_ids] + [
            row for row in platform.keys if row['tracking_id'] not in ordered_ids]
        platform.initial = [dict(row) for row in platform.keys]
    targets = case.targets
    store = DataStore(folder / 'ledger')
    store.initialize(len(case.people), '15000', datetime.now(TZ).date().isoformat(), fee_basis='key_lifetime')
    store.save_people(case.people)
    platform.delay_first = delay_first
    platform.ledger = store
    registry = folder / 'responsibilities'
    ResponsibilityGate(registry).initialize([store])
    result = {'passed': False, 'batch_size': size, 'targets': targets, 'platform': 'loopback',
              **_build_record(),
              'variant': platform.variant, 'fixture_seed': platform.seed, 'reverse': reverse,
              'all_targets': all_targets, 'reorder_after_write': reorder, 'reuse_inventory': reuse_inventory,
              'delay_first': delay_first,
              'waves': case.waves, 'names': case.names,
              'control_pairs': case.pairs, 'below_budget_controls': case.controls,
              'excluded_paid_control': platform.control_id}
    driver = None
    trace_path = folder / 'model-trace.jsonl'
    platform.start()
    try:
        with ExitStack() as stack:
            for modal in ('showerror', 'showinfo', 'showwarning'):
                stack.enter_context(patch('quota_guard.ui.messagebox.' + modal, return_value=None))
            stack.enter_context(patch('quota_guard.ui.messagebox.askyesno', return_value=True))
            config = {'origin': platform.origin, 'assets': str(assets or assets_directory()),
                      'chromium': str(chromium), 'trace': str(trace_path), 'compact_trace': True, 'probe_isolation': True,
                      'model_state': str(folder / 'model-state'), 'reuse_inventory_receipts': reuse_inventory}
            driver = _Driver(store, registry, config)
            driver.login_and_read()
            _check(driver.app.collection_has_fees, 'initial fees: ' + driver.app.status_var.get())
            started = time.monotonic()
            _cross_wave(platform, case.waves[0], 1)
            driver.app.start()
            _check(driver.app.observing, 'start: ' + driver.app.status_var.get())
            target_set = set(targets)
            verified = {}
            retained = None
            last_check = 0
            launched = 1
            observation_interval = 0.25 if size == 2 else 2
            def finished():
                nonlocal last_check, launched, retained
                now = time.monotonic()
                if now - last_check < observation_interval:
                    return False
                last_check = now
                history = action_history(store)
                if delay_first and platform.delayed_target and not platform.delay_released:
                    original = platform.delayed_target['tracking_id']
                    present = [e for e in history if e['tracking_id'] == original and e['status'] == 'present_verified']
                    # Keep A listed through two genuine reconciliation rounds while B is already over quota.
                    if len(present) >= 2:
                        _check(len({e['operation_id'] for e in present}) == 1, 'original operation replaced')
                        platform.release_delayed()
                for event in history:
                    if event['status'] in ('not_submitted', 'prepare_failed'):
                        _check(all_targets and event['status'] == 'not_submitted' and
                               'KEY_LAST_NORMAL_RETAINED' in event.get('detail', '') and
                               retained in (None, event['tracking_id']),
                               'unexpected preparation failure')
                        retained = event['tracking_id']
                    if event['status'] == 'absent_verified':
                        verified.setdefault(event['tracking_id'], now)
                _check(verified.keys() <= target_set, 'unexpected verified target')
                with platform.lock:
                    events = list(platform.events)
                if delay_first:
                    _check(not any(e['kind'] == 'post_after_lost_response' and
                                   e['original_status'] != 'absent_verified' for e in events),
                           'new submission during unresolved response')
                launched_keys = {key for wave in case.waves[:launched] for key in wave}
                sent = [event['target_id'] for event in events if event['kind'] == 'write_received']
                _check(set(sent) <= launched_keys and len(sent) == len(set(sent)),
                       'wrong or duplicate submission before the next wave')
                if launched < len(case.waves) and set(case.waves[launched - 1]) <= verified.keys():
                    next_wave = case.waves[launched]
                    if _low_reads_since(events, dict.fromkeys(next_wave, '0.80'), started) == set(next_wave):
                        launched += 1
                        _cross_wave(platform, next_wave, launched)
                _write(folder / 'progress.json', {'elapsed_seconds': int(now - started), 'launched_waves': launched,
                       'settled': len(verified), 'planned': size, 'status': driver.app.status_var.get()})
                return (verified.keys() == target_set - ({retained} if retained else set()) and
                        bool(retained) == all_targets and
                        _low_reads_since(events, case.controls, started) == set(case.controls))
            driver.until(finished, timeout=300 + size * 180)
            driver.app.stop(quiet=True)
            driver.idle()
            truth = platform.snapshot()
            history = action_history(store)
            _check(all(event['tracking_id'] in target_set and event['name'] == case.names[event['tracking_id']]
                       for event in history), 'wrong local name or Tracking ID in a revocation operation')
            _check(Counter(event['tracking_id'] for event in history if event['status'] == 'absent_verified')
                   == Counter(verified.keys()), 'unexpected terminal ledger events')
            _check(not driver.app.responsibility_gate.registry.open_obligations(), 'unresolved local responsibility')
            result.update(_verify_batch(truth, case, verified, retained=retained,
                                        observation_interval=observation_interval))
            if delay_first:
                extra = [e for e in truth['events'] if e['kind'] == 'post_after_lost_response']
                result['posts_while_unknown'] = sum(e['original_status'] != 'absent_verified' for e in extra)
                _check(platform.delay_released and len(extra) == len(verified) - 1 and
                       result['posts_while_unknown'] == 0, 'new submission during unresolved response')
            result['retained_tracking_id'] = retained
            if reorder:
                _check(sum(e['kind'] == 'rows_reordered' for e in truth['events']) == len(verified),
                       'missing post-deletion reorder')
            result['first_verified_seconds'] = round(min(verified.values()) - min(
                e['monotonic'] for e in truth['events'] if e['kind'] == 'fee_crossed'), 3)
            result['within_600_seconds'] = result['last_verified_seconds'] <= 600
            result['passed'] = True
    except Exception as exc:
        result['error'] = str(exc)
    finally:
        try:
            if driver is not None:
                try:
                    driver.close()
                    result['cleanup_passed'] = True
                except Exception as exc:
                    result.update(passed=False, cleanup_passed=False, cleanup_error=str(exc))
        finally:
            truth = platform.snapshot()
            platform.close()
            result.update(_request_scope(truth['events']))
            if delay_first:
                result['posts_while_unknown'] = sum(e['kind'] == 'post_after_lost_response' and
                    e['original_status'] != 'absent_verified' for e in truth['events'])
            phases, isolation = _trace_evidence(trace_path, truth['events'])
            result.update(model_actions=phases, network_isolation=isolation)
            if result['passed']:
                if not isolation['passed']:
                    result.update(passed=False, error='offline route probe failed')
                elif not (phases.get('READ', 0) > 0 and phases.get('DELETE', 0) >= math.ceil(len(verified) / MAX_ADAPTIVE_KEYS)
                          and phases.get('DELETE', 0) + phases.get('layout_DELETE', 0) >= len(verified)
                          and phases.get('permits') == len(verified)
                          and (not all_targets or phases.get('key_auto_retained', 0) > 0)):
                    result.update(passed=False, error='missing model actions or once-only permits')
            if isolation['passed']:
                result['real_requests'] = 0
            _write(folder / 'backend-truth.json', truth)
            _write(folder / 'result.json', result)
    return result
