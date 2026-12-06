"""Reopen a known synthetic installer fixture using the product GUI and no browser."""
from contextlib import ExitStack
from datetime import date
from decimal import Decimal
import json
from pathlib import Path
import socket
import stat
import time
import tkinter as tk
from unittest.mock import patch
from uuid import uuid4

from . import __version__
from .core import DataStore, Person
from .responsibility_gate import ResponsibilityGate, action_history
from .responsibility_registry import RegistryError, account_scope_for
from .workspace import POINTER, current_ledger, save_current_ledger


MARKER = 'Synthetic installer upgrade fixture v1'
LEDGER = Path('账本') / '安装验收'
TARGET = 'installer-fixture-target'
KEYS = [{'name': 'Installer target', 'tracking_id': TARGET},
        {'name': 'Installer control', 'tracking_id': 'installer-fixture-control'}]


def _require(ok):
    if not ok:
        raise ValueError('Unexpected installer fixture')


def _plain(path):
    info = path.lstat()
    _require(not getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
             and (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode) and info.st_nlink == 1))


def _locations(home):
    home = Path(home).absolute()
    _require(home.is_dir() and '..' not in home.parts)
    root = next((p for p in home.parents if p.name.startswith('offline-acceptance-upgrade-')), None)
    _require(root is not None)
    for path in (home, *home.parents, root / 'OFFLINE-FIXTURE.txt'):
        _plain(path)
    _require((root / 'OFFLINE-FIXTURE.txt').read_text(encoding='utf-8-sig').strip() == MARKER)
    # Only the fixture data home is inspected. The install root may contain a
    # multi-gigabyte payload or unrelated files alongside it.
    for folder, dirs, files in home.walk():
        for name in (*dirs, *files):
            _plain(folder / name)
    return root, home.resolve()


def seed_upgrade_fixture(home):
    """QA prepares this only after closing the initial GUI. Never replace a ledger."""
    _, home = _locations(home)
    store = DataStore(home / LEDGER)
    registry = home / 'offline-registry'
    gate = ResponsibilityGate(registry)
    _require(all(not path.exists() for path in (home / POINTER, store.folder, registry,
                                                gate.registry.anchor_path)))
    store.initialize(2, '20', date.today().isoformat())
    store.save_people([Person(k['name'], Decimal(1)) for k in KEYS])
    from .browser_service import key_fingerprint
    account = key_fingerprint(KEYS)
    store.bind_keys(KEYS, account)
    gate.initialize([store])
    op = uuid4().hex
    receipt = gate.claim(store, op, TARGET, account_scope=account_scope_for(account))
    def record(status, **kwargs):
        store.record_action(KEYS[0]['name'], TARGET, status, 'synthetic installer test',
                            operation_id=op, **kwargs)
    record('pending', responsibility=receipt.to_dict())
    _require(gate.possible_send(store, receipt, write_requested=lambda: record('requested',
             recovery_evidence={'schema': 1, 'account_id': account, 'target_tracking_id': TARGET,
                                'known_tracking_ids': [k['tracking_id'] for k in KEYS],
                                'source': 'prepared_http_inventory_v1'})))
    record('unknown_result', continuation=True)
    save_current_ledger(home, store.folder)
    return dict(operation_id=op, tracking_id=TARGET, period_id=store.load().period_id,
                ledger=str(store.folder), registry=str(registry), registry_anchor=str(gate.registry.anchor_path))


def _evidence(home):
    # Validate the literal relative pointer before resolving/opening any
    # referenced ledger. The registry may contain paths as well; require just
    # this one registered member before allowing the GUI's reconciliation.
    pointer = json.loads((home / POINTER).read_text(encoding='utf-8'))
    _require(Path(pointer['folder']) == LEDGER)
    store = DataStore(current_ledger(home))
    gate = ResponsibilityGate(home / 'offline-registry')
    registry = gate.registry
    state = registry.snapshot()
    _require(state['phase'] == 'ready' and
             [row['path'] for row in state['ledgers']] == [str(store.folder)])
    history = action_history(store)
    obligations = state['open_obligations']
    scope = account_scope_for(store.load().account_id)
    _require(len(obligations) == 1 and obligations[0]['phase'] == 'possible_send'
             and obligations[0]['account_scope'] == scope)
    try:
        gate.check_available(store, account_scope=scope)
    except RegistryError as exc:
        _require(exc.reason_code == 'REGISTRY_ACCOUNT_PENDING')
    else:
        raise ValueError('Original obligation failed to block new sends')
    op = obligations[0]['receipt']['operation_id']
    _require([e['status'] for e in history] == ['pending', 'requested', 'unknown_result'] and
             all(e['tracking_id'] == TARGET and e['operation_id'] == op for e in history) and
             store.read_people() == [Person(k['name'], Decimal(1)) for k in KEYS] and
             store.load().period_id == pointer['period_id'])
    return dict(operation_id=op, tracking_id=TARGET, period_id=pointer['period_id'], ledger=str(store.folder),
                registry=str(registry.directory), registry_anchor=str(registry.anchor_path), status='unknown_result')


def check_upgrade_fixture(home):
    root_dir, home = _locations(home)
    result_file = root_dir / 'upgrade-reopen.json'
    if result_file.exists() or result_file.is_symlink():
        _plain(result_file)
    from .ui import App
    with ExitStack() as stack:
        unexpected = AssertionError('Offline upgrade validation must stay inside its fixture')
        browser = stack.enter_context(patch.object(App, '_new_browser', side_effect=unexpected))
        for method in ('connect', 'connect_ex'):
            stack.enter_context(patch.object(socket.socket, method, side_effect=unexpected))
        stack.enter_context(patch('quota_guard.responsibility_registry.default_registry_directory', side_effect=unexpected))
        stack.enter_context(patch('tkinter.messagebox.showerror', side_effect=unexpected))
        before = _evidence(home)
        window = tk.Tk()
        window.withdraw()
        errors = []
        window.report_callback_exception = lambda *unused: errors.append(True)
        app = None
        try:
            app = App(window, current_ledger(home), home_folder=home, responsibility_directory=home/'offline-registry')
            deadline = time.monotonic() + 10
            while app.initial_load_pending and time.monotonic() < deadline:
                window.update()
                time.sleep(.01)
            _require(not app.initial_load_pending and app.config is not None and not app.open_ledger_failed
                     and not app.needs_scope_recovery and not app.observing and app.browser is None
                     and app.store.folder == Path(before['ledger'])
                     and app.config.period_id == before['period_id']
                     and len(app.tree.get_children()) == len(KEYS))
            deck = app.desktop.deck
            routes = list(deck.pages)
            for route in routes:
                app.desktop.go(route)
                window.update_idletasks()
                _require(deck.current == route)
            app.desktop.go('fees')
            deck.toggle_window()
            _require(deck.frames['fees'].winfo_manager() == 'wm')
            app.desktop.go('activity')
            deck.toggle_window()
            _require(deck.detached == {'fees', 'activity'})
            app.desktop.go('gateway')
            deck.dock('fees')
            _require(deck.current == 'gateway' and deck.detached == {'activity'} and not app.observing)
            app.close()
            deadline = time.monotonic() + 10
            while not app.window_destroyed and time.monotonic() < deadline:
                window.update()
                time.sleep(.01)
            _require(app.window_destroyed and not errors and browser.call_count == 0 and _evidence(home) == before)
        finally:
            if app is None or not app.window_destroyed:
                if app is not None:
                    app.folder_lock.close()
                window.destroy()
        result_file.write_text(json.dumps(dict(passed=True, app_version=__version__, **before,
            workspace_pages=routes, detached_and_docked=True, simultaneous_detached_pages=2,
            real_requests=0, browser_starts=browser.call_count, window_destroyed=True), ensure_ascii=False, indent=2), encoding='utf-8')
    return True
