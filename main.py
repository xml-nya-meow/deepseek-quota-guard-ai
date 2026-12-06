"""Portable entry point. No system configuration changes."""
import argparse
import json
from pathlib import Path
import subprocess
import sys
import tkinter as tk
from tkinter import messagebox


def demo_launcher(root):
    process = None

    def launch():
        nonlocal process
        if process is not None and process.poll() is None:
            messagebox.showinfo('示例账本已打开', '请切换到“示例账本”窗口，关闭后可重新体验。', parent=root)
            return
        command = [sys.executable]
        if not getattr(sys, 'frozen', False):
            command.append(str(Path(__file__).resolve()))
        try:
            process = subprocess.Popen(command + ['--demo'],
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        except OSError:
            messagebox.showerror('示例未打开', '无法启动示例窗口，请确认已完整解压程序目录。', parent=root)
    return launch


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--data-dir', type=Path)
    parser.add_argument('--batch-reverse', action='store_true',
                        help='Swap the matched below-budget controls and crossing targets in a batch acceptance run')
    parser.add_argument('--batch-seed', type=int,
                        help='Replay the fixture_seed from an offline batch acceptance result')
    parser.add_argument('--batch-all-targets', action='store_true',
                        help='Cross every ordinary key and verify automatic management preserves the last one')
    parser.add_argument('--batch-fresh-inventory', action='store_true',
                        help='Offline comparison only: disable reuse of a verified post-deletion inventory')
    parser.add_argument('--batch-reorder', action='store_true',
                        help='Reverse the remaining synthetic rows after each deletion')
    parser.add_argument('--batch-delay-first', action='store_true',
                        help='Drop the first synthetic delete response and apply its write after two checks')
    parser.add_argument('--batch-layout', choices=('direct', 'multi_select', 'heldout_review'),
                        help='Use this offline layout and shuffle rows using the fixture seed')
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--demo', action='store_true', help='Open the full desktop app with a temporary local example account')
    modes.add_argument('--smoke', action='store_true', help='Open then close UI using isolated local test data')
    modes.add_argument('--offline-upgrade-check', action='store_true',
                       help='Reopen the tagged synthetic installer-upgrade fixture without a platform connection')
    modes.add_argument('--browser-smoke', action='store_true', help='Check bundled Chromium using about:blank only')
    modes.add_argument('--batch-operator-acceptance', type=int, choices=(2, 10, 30, 100), metavar='SIZE',
                       help='Check simultaneous or staggered quota crossings on the offline platform')
    modes.add_argument('--ai-smoke', action='store_true', help='Run one offline teaching case using the bundled model')
    modes.add_argument('--offline-acceptance', action='store_true', help='Check local workflows with synthetic transport in a NEW offline-acceptance-* directory')
    modes.add_argument('--operator-acceptance', action='store_true', help='Run bundled 4B/browser offline acceptance in an explicitly new isolated directory')
    modes.add_argument('--portable-operator-acceptance', action='store_true', help='Check the packaged 4B on synthetic read and quota-crossing cases')
    modes.add_argument('--unattended-acceptance', action='store_true', help='Run a 24-hour loopback desktop/4B soak in a NEW offline-acceptance-* directory')
    modes.add_argument('--unattended-smoke', action='store_true', help='Run the short loopback desktop/4B fault scenarios in a NEW offline-acceptance-* directory')
    args = parser.parse_args()
    if (args.batch_reverse or args.batch_seed is not None or args.batch_all_targets or args.batch_layout
            or args.batch_fresh_inventory or args.batch_reorder or args.batch_delay_first) and args.batch_operator_acceptance is None:
        parser.error('Batch options require --batch-operator-acceptance SIZE.')
    if args.offline_upgrade_check:
        if args.data_dir is None:
            parser.error('The offline upgrade check requires its explicit synthetic data directory.')
        from quota_guard.installer_fixture import check_upgrade_fixture
        try:
            return 0 if check_upgrade_fixture(args.data_dir) else 1
        except Exception:
            return 1
    if args.unattended_acceptance or args.unattended_smoke:
        if args.data_dir is None:
            parser.error('The unattended check requires a new explicit --data-dir.')
        try:
            from quota_guard.unattended_acceptance import run_unattended_acceptance
            result = run_unattended_acceptance(args.data_dir, smoke=args.unattended_smoke)
            return 0 if (result.get('passed') is True and type(result.get('real_requests')) is int
                         and result['real_requests'] == 0) else 1
        except Exception:
            return 1
    if args.batch_operator_acceptance:
        if args.data_dir is None:
            parser.error('Batch acceptance requires a new --data-dir.')
        from quota_guard.batch_acceptance import run_batch_acceptance
        try:
            options = {}
            if args.batch_all_targets:
                options['all_targets'] = True
            if args.batch_layout:
                options['layout'] = args.batch_layout
            if args.batch_fresh_inventory:
                options['reuse_inventory'] = False
            if args.batch_reorder:
                options['reorder'] = True
            if args.batch_delay_first:
                options['delay_first'] = True
            result = run_batch_acceptance(args.data_dir, args.batch_operator_acceptance,
                                          reverse=args.batch_reverse, seed=args.batch_seed, **options)
        except Exception:
            return 1
        return 0 if (result.get('passed') is True and type(result.get('real_requests')) is int
                     and result['real_requests'] == 0) else 1
    if args.demo:
        if args.data_dir is not None:
            parser.error('The example always creates its own temporary ledger.')
        from quota_guard.demo_workspace import run_demo
        return run_demo()
    if (args.offline_acceptance or args.operator_acceptance or args.portable_operator_acceptance or args.smoke) and args.data_dir is None:
        parser.error('This test mode requires an explicit --data-dir.')
    if args.operator_acceptance or args.portable_operator_acceptance:
        try:
            if args.portable_operator_acceptance:
                from quota_guard.operator_acceptance import run_portable_operator_acceptance as run_acceptance
            else:
                from quota_guard.operator_acceptance import run_operator_acceptance as run_acceptance
            result = run_acceptance(args.data_dir)
        except Exception:
            return 1  # Never enter a real session or GUI after an offline failure.
        return 0 if (isinstance(result, dict) and result.get('passed') is True
                     and type(result.get('real_requests')) is int
                     and result['real_requests'] == 0) else 1
    if args.offline_acceptance:
        from quota_guard.offline_acceptance import run_offline_acceptance
        try:
            result = run_offline_acceptance(args.data_dir)
        except Exception:
            return 1  # Never fall through to the real application or an error dialog.
        return 0 if result['passed'] is True else 1
    if args.data_dir is not None:
        home = args.data_dir.resolve()
    elif getattr(sys, 'frozen', False):
        from quota_guard.workspace import portable_home
        home = portable_home(Path(sys.executable).resolve().parent)
    else:
        home = Path(__file__).resolve().parent / 'data'
    folder = home
    if args.smoke:
        try:
            # Ordinary startup retains its normal behavior. The test must never
            # reopen an existing ledger or default per-user responsibility scope.
            from quota_guard.offline_acceptance import _new_directory
            home = folder = _new_directory(args.data_dir)
        except Exception:
            return 1
    if args.ai_smoke:
        from quota_guard.local_ai_assistant import EXAMPLES, topics_for
        from quota_guard.local_ai_runtime import rank_topics
        case = EXAMPLES[0]
        topics = tuple(topics_for(case))
        result = {'model_ran': False}
        try:
            selected = rank_topics(case.model_json(), topics)
            if not selected or not set(selected) <= set(topics):
                raise ValueError('invalid ranking')
            result = {'model_ran': True, 'topics': list(selected)}
        except Exception:
            pass  # Never serialize raw native output or exception text.
        folder.mkdir(parents=True, exist_ok=True)
        (folder / 'ai-smoke.json').write_text(json.dumps(result), encoding='utf-8')
        return 0 if result['model_ran'] else 1
    if args.browser_smoke:
        from quota_guard.browser_process import IsolatedBrowserService as BrowserService
        browser = None
        result = {'browser_started': False, 'reason_code': 'BROWSER_SMOKE_FAILED'}
        try:
            folder.mkdir(parents=True, exist_ok=True)
            browser = BrowserService(diagnostics_dir=folder / '临时诊断日志')
            result = browser.submit('selftest').result(timeout=45)
        except Exception:
            # Windowed self-tests must exit without an exception dialog.
            # SDK exceptions can contain credentials and must not be serialized.
            result = {'browser_started': False, 'reason_code': 'BROWSER_SMOKE_FAILED'}
        finally:
            if browser is not None:
                try:
                    browser.close()
                except Exception:
                    result = {'browser_started': False, 'reason_code': 'BROWSER_SMOKE_CLEANUP_FAILED'}
        try:
            (folder / 'browser-smoke.json').write_text(json.dumps(result), encoding='utf-8')
        except OSError:
            return 1
        return 0 if result.get('browser_started') is True else 1
    root = tk.Tk()
    callback_errors = []
    if args.smoke:
        root.withdraw()
        root.report_callback_exception = lambda *unused: callback_errors.append('TK_CALLBACK_FAILED')
    try:
        from quota_guard.ui import App
        from quota_guard.workspace import current_ledger
        folder = current_ledger(home)
        app = App(root, folder, home_folder=home,
                  on_demo=None if args.smoke else demo_launcher(root),
                  responsibility_directory=home / 'registry' if args.smoke else None)
        if args.smoke:
            root.after(1500, app.close)
        root.mainloop()
        if args.smoke:
            result = {'passed': bool(app.window_destroyed and app.store is not None and not callback_errors
                      and all(getattr(app, name) is None for name in
                              ('workbook_timer', 'theme_timer', 'initial_load_timer'))),
                      'callback_errors': len(callback_errors)}
            (home / 'ui-smoke.json').write_text(json.dumps(result), encoding='utf-8')
            return 0 if result['passed'] else 1
    except Exception as exc:
        if args.smoke:
            try:
                root.destroy()
            except tk.TclError:
                pass
            return 1
        from quota_guard.core import GuardError
        detail = str(exc) if isinstance(exc, GuardError) else '请确认文件夹完整、目录可写且没有其他实例；保留数据文件，请勿清空统计。'
        messagebox.showerror('启动未完成', detail)
        root.destroy()
        raise

if __name__ == '__main__':
    from multiprocessing import freeze_support
    freeze_support()
    raise SystemExit(main())
