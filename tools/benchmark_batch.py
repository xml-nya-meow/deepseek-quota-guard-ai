"""Measure a frozen Windows offline batch using a Job that includes its descendant processes."""
import argparse
from collections import Counter
from contextlib import ExitStack
import ctypes
from datetime import datetime, timezone
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import subprocess
import sys
import time

if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def _accounting(job):
    info = job._accounting()
    if not job.api.QueryInformationJobObject(job.handle, 1, ctypes.byref(info), ctypes.sizeof(info), None):
        raise ctypes.WinError(ctypes.get_last_error())
    return info


def _measure_process(command):
    import _winapi
    from quota_guard.browser_process import _WindowsJob

    started = datetime.now(timezone.utc).isoformat()
    wall = time.perf_counter()
    startup = subprocess.STARTUPINFO()
    startup.dwFlags = subprocess.STARTF_USESHOWWINDOW
    startup.wShowWindow = subprocess.SW_HIDE
    with ExitStack() as handles:
        # Bind the process before running its first instruction so even short-lived children count.
        proc, thread, pid, _ = _winapi.CreateProcess(
            command[0], subprocess.list2cmdline(command), None, None, False,
            0x00000004 | subprocess.CREATE_NO_WINDOW, None, None, startup)
        handles.callback(_winapi.CloseHandle, proc)
        handles.callback(_winapi.CloseHandle, thread)
        try:
            job = _WindowsJob(pid, name=None)
        except BaseException:
            _winapi.TerminateProcess(proc, 1)
            raise
        handles.callback(job.close)
        resume = ctypes.WinDLL('kernel32', use_last_error=True).ResumeThread
        resume.argtypes, resume.restype = [ctypes.c_void_p], ctypes.c_uint32
        if resume(thread) != 1:
            raise ctypes.WinError(ctypes.get_last_error())
        while _winapi.WaitForSingleObject(proc, 1000) == _winapi.WAIT_TIMEOUT:
            pass
        seconds = time.perf_counter() - wall
        code = _winapi.GetExitCodeProcess(proc)
        deadline = time.monotonic() + 10
        accounting = _accounting(job)
        while accounting.ActiveProcesses and time.monotonic() < deadline:
            time.sleep(.05)
            accounting = _accounting(job)
        user = accounting.TotalUserTime / 10_000_000
        kernel = accounting.TotalKernelTime / 10_000_000
        return {'started_utc': started, 'exit_code': code, 'wall_seconds': round(seconds, 3),
                'cpu_user_seconds': round(user, 3), 'cpu_kernel_seconds': round(kernel, 3),
                'cpu_total_seconds': round(user + kernel, 3), 'total_processes': accounting.TotalProcesses,
                'remaining_processes': accounting.ActiveProcesses}


def _digest(path):
    with path.open('rb') as stream:
        return file_digest(stream, 'sha256').hexdigest()


def _workload_digest(keys, result):
    # A replay on another local date has a different midnight timestamp on every fixture key.
    workload = {'variant': result['variant'], 'reverse': result['reverse'], 'waves': result['waves'],
                'protected_fees': result['below_budget_controls'], 'initial_keys': [
                    {k: v for k, v in row.items() if k != 'created_at'} for row in keys]}
    if result.get('reorder_after_write'):
        workload['reorder_after_write'] = True
    if result.get('delay_first'):
        workload['delay_first'] = True
    payload = json.dumps(workload, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()
    return sha256(payload).hexdigest()


def _metrics(folder, result):
    truth = json.loads((folder / 'backend-truth.json').read_text(encoding='utf-8'))
    counts = Counter(e['kind'] for e in truth['events'])
    inventory_reads = Counter(e['source'] for e in truth['events'] if e['kind'] == 'identity_read')
    attempts, decisions, latency = Counter(), Counter(), Counter()
    with (folder / 'model-trace.jsonl').open(encoding='utf-8') as trace:
        for line in trace:
            event = json.loads(line)
            if event['kind'] == 'inference_start':
                attempts[event['phase']] += 1
            elif event['kind'] == 'model_action':
                decisions[event['phase']] += 1
                latency[event['phase']] += event['elapsed']
    return {'fixture_seed': str(result['fixture_seed']), 'batch_size': result['batch_size'],
            'workload_sha256': _workload_digest(truth['initial_keys'], result),
            'crossed_to_last_verified_seconds': result.get('last_verified_seconds'),
            'cost_reads': counts['cost_read'], 'inventory_reads': counts['identity_read'],
            'browser_inventory_reads': inventory_reads['browser'],
            'independent_http_inventory_reads': inventory_reads['api-context'],
            'inventory_receipts_reused': result.get('model_actions', {}).get('verified_inventory_reused', 0),
            'actual_posts': counts['post_arrival'], 'deletions': counts['delete_applied'],
            'posts_while_unknown': result.get('posts_while_unknown'),
            'real_requests': result.get('real_requests'), 'inference_attempts': dict(attempts),
            'model_decisions': dict(decisions), 'model_decision_wall_seconds': {
                phase: round(seconds, 3) for phase, seconds in latency.items()}}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--executable', type=Path, required=True)
    parser.add_argument('--data-dir', type=Path, required=True,
                        help='New operator-acceptance-* directory with an existing parent')
    parser.add_argument('--size', type=int, required=True, choices=(2, 10, 30, 100))
    parser.add_argument('--seed', type=int, help='Reuse the decimal fixture_seed from a previous run')
    parser.add_argument('--reverse', action='store_true')
    parser.add_argument('--all-targets', action='store_true')
    parser.add_argument('--fresh-inventory', action='store_true')
    parser.add_argument('--reorder', action='store_true')
    parser.add_argument('--delay-first', action='store_true')
    parser.add_argument('--layout', choices=('direct', 'multi_select', 'heldout_review'))
    parser.add_argument('--deadline', type=int, help='Maximum threshold-to-last-verification seconds')
    args = parser.parse_args(argv)
    exe = args.executable.resolve(strict=True)
    folder = args.data_dir.absolute()
    if (os.name != 'nt' or exe.name.casefold() != 'deepseekquotaguardai.exe'
            or folder.exists() or not folder.parent.is_dir() or not folder.name.startswith('operator-acceptance-')
            or any(p.is_symlink() or p.is_junction() for p in (folder, *folder.parents))):
        parser.error('Use the frozen Windows EXE and a new operator-acceptance-* directory under a plain directory.')
    command = [str(exe), '--batch-operator-acceptance', str(args.size), '--data-dir', str(folder)]
    if args.seed is not None:
        command.extend(['--batch-seed', str(args.seed)])
    if args.reverse:
        command.append('--batch-reverse')
    if args.all_targets:
        command.append('--batch-all-targets')
    if args.fresh_inventory:
        command.append('--batch-fresh-inventory')
    if args.reorder:
        command.append('--batch-reorder')
    if args.delay_first:
        command.append('--batch-delay-first')
    if args.layout:
        command.extend(['--batch-layout', args.layout])
    sha = _digest(exe)
    measurements = _measure_process(command)
    report = {'executable_sha256': sha, **measurements, 'passed': False}
    result_file = folder / 'result.json'
    if result_file.is_file():
        try:
            result = json.loads(result_file.read_text(encoding='utf-8'))
            report.update(_metrics(folder, result))
            report['passed'] = (measurements['exit_code'] == 0 and measurements['remaining_processes'] == 0
                                and result.get('passed') is True and result.get('frozen_executable') is True
                                and result.get('exe_sha256') == sha and result.get('cleanup_passed') is True
                                and type(result.get('real_requests')) is int and result['real_requests'] == 0
                                and report['batch_size'] == args.size
                                and report['actual_posts'] == report['deletions'] == args.size - int(args.all_targets)
                                and result['reverse'] is args.reverse
                                and bool(result.get('all_targets')) is args.all_targets
                                and bool(result.get('retained_tracking_id')) == args.all_targets
                                and bool(result.get('reorder_after_write')) == args.reorder
                                and bool(result.get('delay_first')) == args.delay_first
                                and (not args.delay_first or result.get('posts_while_unknown') == 0)
                                and result.get('reuse_inventory', True) != args.fresh_inventory
                                and (args.layout is None or result['variant'] == args.layout)
                                and (args.deadline is None or result['last_verified_seconds'] <= args.deadline)
                                and (args.seed is None or args.seed == result['fixture_seed']))
        except (OSError, ValueError, KeyError, TypeError) as exc:
            report['evidence_error'] = type(exc).__name__
    if folder.is_dir():
        with (folder / 'benchmark.json').open('x', encoding='utf-8') as out:
            json.dump(report, out, ensure_ascii=False, indent=2)
            out.write('\n')
    print(json.dumps(report, ensure_ascii=False))
    return 0 if report['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
