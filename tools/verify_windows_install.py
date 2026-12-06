"""Exercise two real Windows setup packages in a new, isolated user installation."""
import argparse
import ctypes
from ctypes import wintypes
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import time
from zipfile import ZipFile

from packaging.version import Version

SOURCE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SOURCE))
APP = 'DeepSeekQuotaGuardAI.exe'
TITLE = 'DeepSeek 额度管理'
MARKER = 'Synthetic installer upgrade fixture v1'
DEV11_DESKTOP = frozenset({
    'quota_guard/assets/whale-icon.ico', 'quota_guard/assets/whale-icon.png', 'quota_guard/assets/whale-banner.png',
    'third_party/deepseek-gateway/upstream.zip', 'third_party/deepseek-gateway/LICENSE',
    'third_party/deepseek-gateway/requirements-local.txt', 'third_party/deepseek-gateway/启动本机网关.cmd',
})
DEV12_DESKTOP = DEV11_DESKTOP | {'quota_guard/assets/feiyu-mesh.json.gz'}


def check(condition, message):
    if not condition:
        raise RuntimeError(message)


def verify_executable_icon(executable, icon):
    """Compare every ICO frame to the primary icon that Windows loads from the PE."""
    from win32ctypes.pywin32 import win32api

    data = icon.read_bytes()
    reserved, kind, count = struct.unpack_from('<HHH', data)
    check((reserved, kind) == (0, 1) and count > 0, 'Invalid application icon')
    expected = {}
    for index in range(count):
        width, height, _, _, _, _, length, offset = struct.unpack_from('<BBBBHHII', data, 6 + index * 16)
        expected[(width or 256, height or 256)] = data[offset:offset + length]
    # Map resources only. The installer can carry a multi-gigabyte ZIP overlay.
    module = win32api.LoadLibraryEx(str(executable), 0, 0x20 | 2)
    def resource(kind, name):
        language = win32api.EnumResourceLanguages(module, kind, name)[0]
        return win32api.LoadResource(module, kind, name, language)
    try:
        group = resource(14, win32api.EnumResourceNames(module, 14)[0])
        check(struct.unpack_from('<HHH', group) == (0, 1, count), 'Embedded icon frame count changed')
        actual = {}
        for index in range(count):
            width, height, _, _, _, _, _, frame = struct.unpack_from('<BBBBHHIH', group, 6 + index * 14)
            actual[(width or 256, height or 256)] = resource(3, frame)
        check(actual == expected, 'Embedded icon differs from the portable artwork')
        return [width for width, _ in sorted(expected)]
    finally:
        win32api.FreeLibrary(module)


def new_sandbox(path):
    if not path.is_absolute() or '..' in path.parts or not path.name.startswith('offline-acceptance-upgrade-'):
        raise ValueError('Choose a new absolute offline-acceptance-upgrade-* directory.')
    for part in (path, *path.parents):
        if part.is_symlink() or part.is_junction():
            raise ValueError('Choose a plain directory outside links or junctions.')
    path.mkdir()
    (path / 'OFFLINE-FIXTURE.txt').write_text(MARKER, encoding='utf-8')
    return path.resolve()


def test_environment(root):
    env = dict(os.environ)
    for name, suffix in {'TEMP': 'Temp', 'TMP': 'Temp', 'LOCALAPPDATA': 'Profile/AppData/Local',
                         'APPDATA': 'Profile/AppData/Roaming', 'USERPROFILE': 'Profile'}.items():
        folder = root / suffix
        folder.mkdir(parents=True, exist_ok=True)
        env[name] = str(folder)
    (root / 'Profile' / 'Desktop').mkdir(exist_ok=True)
    return env


def sha(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def installed_desktop_resources(folder, metadata):
    version = Version(metadata['application_version'])
    declared = metadata.get('desktop_resources_sha256')
    if version < Version('0.2.0a3.dev11') and declared is None:
        return None
    required = DEV11_DESKTOP if version < Version('0.2.0a3.dev12') else DEV12_DESKTOP
    check(isinstance(declared, dict) and set(declared) == required,
          'Installed desktop resource manifest is incomplete or unexpected for ' + str(version))
    installed = {name: sha(folder / '_internal' / name) for name in sorted(required)}
    check(installed == declared, 'Installed artwork or gateway resources changed')
    return installed


def plain_descendant(path, root):
    check(path.resolve().is_relative_to(root) and path.resolve() != root,
          'Unexpected path outside the isolated installation')
    for ancestor in (path, *path.parents):
        if ancestor == root:
            return path
        check(not ancestor.is_junction() and not ancestor.is_symlink(), 'Unexpected linked path')
    raise RuntimeError('Missing isolated ancestor')


def active_build(root):
    install = root / 'Programs' / 'DeepSeekQuotaGuardAI'
    pointer = plain_descendant(install / 'current.txt', root)
    release = pointer.read_text(encoding='utf-8-sig').strip()
    check(re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,150}', release), 'Invalid active release pointer')
    folder = plain_descendant(install / 'versions' / release, root)
    metadata = json.loads((folder / 'BUILD-INFO.json').read_text(encoding='utf-8-sig'))
    check((folder / APP).is_file(), 'Active release is missing its application')
    build = {'release':release, 'version':metadata['application_version'], 'commit':metadata['build_commit'],
             'build_id':metadata['build_id'], 'exe_sha256':sha(folder / APP)}
    resources = installed_desktop_resources(folder, metadata)
    if resources is not None:
        build['desktop_resources_sha256'] = resources
    return folder, build


def resource_identities(folder):
    """A re-extraction/replacement changes timestamps or Windows file IDs even for identical model bytes."""
    inventory = {}
    for part in ('local-ai', 'operator-ai', '_internal/browser-runtime'):
        base = folder / part
        digest = hashlib.sha256()
        count = 0
        has_payload = False
        for path in sorted(base.rglob('*')):
            if not path.is_file():
                continue
            stat = path.stat()
            check(stat.st_ino, 'Volume does not supply a file identity')
            name = path.relative_to(base).as_posix()
            digest.update(json.dumps([name, stat.st_ino, stat.st_size, stat.st_mtime_ns],
                                     separators=(',', ':')).encode())
            count += 1
            if part == '_internal/browser-runtime':
                has_payload |= path.name.casefold() == 'chrome.exe'
            elif path.suffix.casefold() == '.gguf':
                has_payload |= stat.st_size > 100_000_000
        check(has_payload, f'Missing runtime payload under {part}')
        inventory[part] = {'files':count, 'identity_sha256':digest.hexdigest()}
    return inventory


def large_assets(folder):
    paths = {}
    for part, pattern in [('local-ai', '*.gguf'), ('operator-ai', '*.gguf'),
                          ('_internal/browser-runtime', 'chrome.exe')]:
        matches = list((folder / part).rglob(pattern))
        check(len(matches) == 1, f'Expected one primary payload under {part}')
        path = matches[0]
        stat = path.stat()
        paths[part] = {'path':path.relative_to(folder).as_posix(), 'file_id':stat.st_ino,
                       'device':stat.st_dev, 'size':stat.st_size, 'mtime_ns':stat.st_mtime_ns, 'sha256':sha(path)}
    return paths


class Windows:
    """Only send messages to a verified QA process and its own visible window."""
    def __init__(self):
        self.user = ctypes.WinDLL('user32', use_last_error=True)
        self.kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        self.callback = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        self.user.EnumWindows.argtypes = [self.callback, wintypes.LPARAM]
        self.user.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        self.user.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        self.user.IsWindowVisible.argtypes = [wintypes.HWND]
        self.user.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        self.kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        self.kernel.OpenProcess.restype = wintypes.HANDLE
        self.kernel.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
        self.kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        self.kernel.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
        self.kernel.CloseHandle.argtypes = [wintypes.HANDLE]

    def windows(self):
        found = []
        callback = self.callback(lambda handle, _: found.append(handle) is None)
        self.user.EnumWindows(callback, 0)
        return found

    def pid(self, window):
        pid = wintypes.DWORD()
        self.user.GetWindowThreadProcessId(window, ctypes.byref(pid))
        return pid.value

    def caption(self, window):
        buf = ctypes.create_unicode_buffer(512)
        self.user.GetWindowTextW(window, buf, len(buf))
        return buf.value

    def process_image(self, process):
        if not process:
            return None
        buf = ctypes.create_unicode_buffer(32768)
        size = wintypes.DWORD(len(buf))
        if self.kernel.QueryFullProcessImageNameW(process, 0, buf, ctypes.byref(size)):
            return Path(buf.value)
        return None

    def see_setup(self, setup):
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            check(setup.poll() is None, 'Setup exited before its progress window appeared')
            for window in self.windows():
                if (self.pid(window) == setup.pid and self.user.IsWindowVisible(window)
                        and self.caption(window) == '安装 DeepSeek 额度管理'):
                    return self.caption(window)
            time.sleep(.1)
        raise TimeoutError('Test setup never showed its installation window')

    def find_app(self, exe, ledger):
        from quota_guard.core import GuardError
        from quota_guard.instance import FolderLock
        deadline = time.monotonic() + 45
        owned = {}
        while time.monotonic() < deadline:
            for window in self.windows():
                if not self.user.IsWindowVisible(window):
                    continue
                pid = self.pid(window)
                handle = self.kernel.OpenProcess(0x1000, False, pid)
                try:
                    if self.process_image(handle) != exe:
                        continue
                finally:
                    if handle:
                        self.kernel.CloseHandle(handle)
                caption = self.caption(window)
                owned[pid] = caption
                if caption == '启动未完成':
                    self.abort_failed_launch(exe, owned)
                    raise RuntimeError('Installed application showed its startup error dialog')
                if not caption.startswith(TITLE):
                    continue
                # Do not create files when looking for evidence of the app binding its data path.
                if not (ledger / '.运行锁').is_file():
                    continue
                try:
                    lock = FolderLock(ledger)
                except GuardError:
                    return window, pid, self.caption(window)
                lock.close()
            time.sleep(.15)
        self.abort_failed_launch(exe, owned)
        raise TimeoutError(f'Installed GUI did not own the expected ledger lock. Observed titles: {owned}')

    def abort_failed_launch(self, exe, owned):
        for pid in owned:
            handle = self.kernel.OpenProcess(0x101001, False, pid)
            try:
                if self.process_image(handle) == exe:
                    self.kernel.TerminateProcess(handle, 1)
                    self.kernel.WaitForSingleObject(handle, 5000)
            finally:
                if handle:
                    self.kernel.CloseHandle(handle)

    def close_app(self, exe, owned):
        window, pid, _ = owned
        handle = self.kernel.OpenProcess(0x101000, False, pid)
        try:
            check(self.pid(window) == pid and self.process_image(handle) == exe, 'Window owner changed')
            check(self.user.PostMessageW(window, 0x0010, 0, 0), 'Could not close the test window')
            check(self.kernel.WaitForSingleObject(handle, 45000) == 0, 'App failed to exit normally')
        finally:
            if handle:
                self.kernel.CloseHandle(handle)


def shortcut(root, env):
    links = list((root / 'Desktop').glob('*.lnk'))
    check(len(links) == 1, 'Expected exactly one test desktop shortcut')
    link = plain_descendant(links[0], root)
    # Explorer's property system reads the actual Unicode filename independently of the
    # installer's IShellLinkW code, including for Chinese names on a Western locale.
    command = ("$ErrorActionPreference='Stop'; [Console]::OutputEncoding=[Text.UTF8Encoding]::new($false); "
               "$d=(New-Object -ComObject Shell.Application).NameSpace([IO.Path]::GetDirectoryName($env:DQG_QA_LINK)); "
               "$s=$d.ParseName([IO.Path]::GetFileName($env:DQG_QA_LINK)); "
               "@{target=$s.ExtendedProperty('System.Link.TargetParsingPath'); "
               "arguments=$s.ExtendedProperty('System.Link.Arguments')} | ConvertTo-Json -Compress")
    values = json.loads(subprocess.check_output(['powershell.exe', '-NoProfile', '-NonInteractive',
        '-Command', command], env={**env, 'DQG_QA_LINK':str(link)}, encoding='utf-8-sig', timeout=30))
    expected = root / 'Programs' / 'DeepSeekQuotaGuardAI' / 'Launch.exe'
    check(values['target'] and Path(values['target']).resolve(strict=True) == expected.resolve(strict=True)
          and values['arguments'] == '--launch-installed', 'Shortcut bypasses the stable launcher')
    return link


def reopen_shortcut(ui, link, exe, ledger, env):
    subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command',
                    'Start-Process -FilePath $env:DQG_QA_LINK'], env={**env, 'DQG_QA_LINK':str(link)},
                   check=True, timeout=30)
    owned = ui.find_app(exe, ledger)
    ui.close_app(exe, owned)
    return owned[2]


def fixture_state(root, home, fixture):
    from quota_guard.core import DataStore
    from quota_guard.responsibility_gate import ResponsibilityGate
    from quota_guard.responsibility_registry import RegistryError
    from quota_guard.workspace import POINTER, current_ledger
    ledger = plain_descendant(Path(fixture['ledger']), home)
    check(current_ledger(home) == ledger, 'Installed data home lost the selected ledger')
    store = DataStore(ledger)
    config = store.load()
    check(config.period_id == fixture['period_id'], 'Original ledger period changed')
    operations = store.unresolved_actions()
    check(len(operations) == 1 and operations[0]['operation_id'] == fixture['operation_id']
          and operations[0]['tracking_id'] == fixture['tracking_id'], 'Original operation no longer pending')
    registry = plain_descendant(Path(fixture['registry']), root)
    gate = ResponsibilityGate(registry)
    obligations = gate.registry.open_obligations()
    check(len(obligations) == 1 and obligations[0]['phase'] == 'possible_send'
          and obligations[0]['receipt']['operation_id'] == fixture['operation_id'],
          'Shared registry no longer holds the original operation')
    scope = obligations[0]['account_scope']
    try:
        gate.check_available(store, account_scope=scope)
    except RegistryError as exc:
        check(exc.reason_code == 'REGISTRY_ACCOUNT_PENDING', 'Account is blocked for an unrelated reason')
    else:
        raise RuntimeError('Unresolved account unexpectedly permits another delete')
    files = [home / POINTER, ledger / store.CONFIG, ledger / store.WORKBOOK, ledger / store.DATABASE,
             gate.registry.db_path, gate.registry.anchor_path]
    return {str(p.relative_to(root)):sha(p) for p in files}


def verify(old_setup, setup, root, results):
    from quota_guard.installer_fixture import seed_upgrade_fixture
    env = test_environment(root)
    probe = ('from quota_guard.responsibility_registry import default_registry_directory; '
             'import json; print(json.dumps(str(default_registry_directory())))')
    target = Path(json.loads(subprocess.check_output([sys.executable, '-B', '-c', probe],
                                                     env=env, cwd=SOURCE, timeout=15)))
    known = plain_descendant(target, root)
    check(known == Path(env['LOCALAPPDATA']) / 'DeepSeekQuotaGuardAI' / 'responsibility',
          'Windows returned a shared responsibility folder outside the synthetic profile')
    results['isolated_windows_registry_directory'] = str(known)
    ui = Windows()
    home = root / 'Data'
    setup_args = ['--test-root', str(root)]
    check(old_setup != setup, 'Use two distinct setup artifacts')
    results['setup_artifacts'] = {stage: {'file': path.name, 'sha256': sha(path)} for stage, path in
                                  [('previous', old_setup), ('upgrade', setup)]}
    initial = subprocess.Popen([str(old_setup), *setup_args], env=env)
    results['setup_window'] = ui.see_setup(initial)
    check(initial.wait(timeout=600) == 0, 'Initial install failed')
    old_folder, first = active_build(root)
    owned = ui.find_app(old_folder / APP, home)
    results['initial_install_launched'] = owned[2]
    try:
        busy = subprocess.run([str(setup), *setup_args, '--quiet', '--no-launch'], env=env, timeout=60)
        check(busy.returncode != 0 and active_build(root)[1] == first,
              'Upgrade replaced an active application')
        results['running_upgrade_refused'] = True
    finally:
        ui.close_app(old_folder / APP, owned)
    old_assets = resource_identities(old_folder)
    old_large = large_assets(old_folder)
    link = shortcut(root, env)
    results['initial_shortcut_launch'] = reopen_shortcut(ui, link, old_folder / APP, home, env)
    check(resource_identities(old_folder) == old_assets, 'First release assets changed on ordinary startup')
    fixture = seed_upgrade_fixture(home)
    before = fixture_state(root, home, fixture)
    known.parent.mkdir(parents=True, exist_ok=True)
    anchor = known.parent / (known.name + '.anchor.json')
    check(not known.exists() and not anchor.exists(), 'Test profile already contains a shared registry')
    shutil.copytree(fixture['registry'], known)
    shutil.copyfile(fixture['registry_anchor'], anchor)
    normal_fixture = {**fixture, 'registry':str(known), 'registry_anchor':str(anchor)}
    before_normal = fixture_state(root, home, normal_fixture)
    subprocess.run([str(setup), *setup_args, '--quiet', '--no-launch'], env=env, check=True, timeout=600)
    folder, second = active_build(root)
    check(second['version'] != first['version'] and second['build_id'] != first['build_id']
          and second['exe_sha256'] != first['exe_sha256'], 'Upgrade did not switch to a distinct application build')
    new_large = large_assets(folder)
    check(old_large == new_large, 'Unchanged primary assets were rewritten across this same-volume upgrade')
    results['upgrade_reused_primary_assets'] = new_large
    check(fixture_state(root, home, fixture) == before, 'Upgrade changed original ledger or responsibility bytes')
    check(fixture_state(root, home, normal_fixture) == before_normal, 'Upgrade altered the profile registry')
    results['profile_evidence_after_upgrade'] = before_normal
    subprocess.run([str(folder / APP), '--offline-upgrade-check', '--data-dir', str(home)], env=env,
                   cwd=folder, check=True, timeout=120)
    reopened = json.loads((root / 'upgrade-reopen.json').read_text(encoding='utf-8-sig'))
    check(reopened['passed'] is True and reopened['operation_id'] == fixture['operation_id']
          and reopened['app_version'] == second['version'] and reopened['window_destroyed'] is True
          and reopened['real_requests'] == reopened['browser_starts'] == 0,
          'Packaged GUI did not reopen the original operation')
    results.update(first_build=first, upgraded_build=second, pending_operation=fixture['operation_id'],
                   unchanged_data_files=list(before), offline_reopen=reopened)
    new_assets = resource_identities(folder)
    installed_link = shortcut(root, env)
    captions = []
    for _ in range(2):
        captions.append(reopen_shortcut(ui, installed_link, folder / APP, Path(fixture['ledger']), env))
        fixture_state(root, home, normal_fixture)
        check(resource_identities(folder) == new_assets, 'Installed model or browser was re-extracted at startup')
    check(large_assets(folder) == new_large, 'Primary model or browser bytes changed during ordinary startup')
    results.update(upgraded_shortcut_launches=captions, ordinary_start_resources=new_assets,
                   ordinary_reopen_blocked_by='REGISTRY_ACCOUNT_PENDING')
    restored = fixture_state(root, home, normal_fixture)
    subprocess.run([str(setup), *setup_args, '--quiet', '--no-launch'], env=env, check=True, timeout=600)
    check(active_build(root)[1] == second and resource_identities(folder) == new_assets
          and fixture_state(root, home, normal_fixture) == restored, 'Same-build reinstallation changed assets or ledger')
    results['same_build_reinstall_preserved_data_and_assets'] = True


def verify_default(setup, root, result):
    """Run the actual zero-argument installer after validating both Windows known folders."""
    env = test_environment(root)
    local = Path(env['LOCALAPPDATA'])
    desktop = Path(env['USERPROFILE']) / 'Desktop'
    desktop.mkdir(exist_ok=True)
    command = ("[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false); "
               "@([Environment]::GetFolderPath('LocalApplicationData'),"
               "[Environment]::GetFolderPath('DesktopDirectory')) | ConvertTo-Json -Compress")
    reported = json.loads(subprocess.check_output(['powershell.exe', '-NoProfile', '-NonInteractive',
        '-Command', command], env=env, encoding='utf-8-sig', timeout=30))
    check([Path(p) for p in reported] == [local, desktop], 'Windows did not select the isolated profile')
    probe = ('import json; from quota_guard.responsibility_registry import default_registry_directory; '
             'print(json.dumps(str(default_registry_directory())))')
    registry = Path(json.loads(subprocess.check_output([sys.executable, '-B', '-c', probe],
                    env=env, cwd=SOURCE, encoding='ascii', timeout=30)))
    check(registry == local / 'DeepSeekQuotaGuardAI' / 'responsibility', 'Unexpected responsibility location')
    ui = Windows()
    process = subprocess.Popen([str(setup)], env=env)
    result['setup_window'] = ui.see_setup(process)
    check(process.wait(timeout=600) == 0, 'Zero-argument installation failed')
    folder, result['build'] = active_build(local)
    home = local / 'DeepSeekQuotaGuardAI' / '用户数据'
    owned = ui.find_app(folder / APP, home)
    try:
        result['initial_install_launched'] = owned[2]
        resources = result['build'].get('desktop_resources_sha256')
        if resources is not None:  # Older portable packages predate these resources.
            result['desktop_resources_sha256'] = resources
            icon = folder / '_internal/quota_guard/assets/whale-icon.ico'
            result['windows_icon_sizes'] = {role: verify_executable_icon(exe, icon)
                    for role, exe in [('application', folder / APP), ('installer', setup),
                                      ('launcher', folder.parent.parent / 'Launch.exe')]}
        # ZIP paths are independent of Windows' legacy MAX_PATH enumeration.
        with ZipFile(setup) as archive:
            member, = [name for name in archive.namelist()
                       if name.startswith('DeepSeekQuotaGuardAI/_internal/browser-runtime/')
                       and name.endswith('/gdocs_script.js')]
            resource = folder / Path(member).relative_to('DeepSeekQuotaGuardAI')
            name = str(resource)
            long_name = '//?/UNC/' + name[2:] if name.startswith('\\\\') else '//?/' + name
            check(Path(long_name).read_bytes() == archive.read(member), 'Chromium resource differs from the ZIP')
        result['chromium_resource_path_utf16_units'] = len(name.encode('utf-16-le')) // 2
        check(len(list(desktop.glob('*.lnk'))) == 1, 'Default installation did not create a desktop shortcut')
        check(not registry.exists() and not registry.with_suffix('.anchor.json').exists(),
              'First launch unexpectedly created management responsibility')
    finally:
        ui.close_app(folder / APP, owned)
    # These product entry points use a blank browser page and a local teaching example.
    smoke = root / 'installed-smoke'
    for mode, flag, field in [('browser', '--browser-smoke', 'browser_started'), ('ai', '--ai-smoke', 'model_ran')]:
        evidence = smoke / mode
        subprocess.run([str(folder / APP), flag, '--data-dir', str(evidence)], env=env,
                       cwd=folder, check=True, timeout=180)
        detail = json.loads((evidence / f'{mode}-smoke.json').read_text(encoding='utf-8'))
        check(detail[field] is True, 'Installed component smoke test failed')
        result[field] = True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument('--previous-setup', type=Path)
    modes.add_argument('--fresh-default', action='store_true',
                       help='Exercise the zero-argument installer with an isolated Windows profile')
    parser.add_argument('--setup', required=True, type=Path)
    parser.add_argument('--test-root', required=True, type=Path)
    args = parser.parse_args()
    if os.name != 'nt':
        parser.error('Windows desktop required')
    setup = args.setup.resolve(strict=True)
    previous = args.previous_setup.resolve(strict=True) if args.previous_setup else None
    root = new_sandbox(args.test_root)
    result = {'passed':False, 'real_platform':'not_performed'}
    try:
        if args.fresh_default:
            verify_default(setup, root, result)
        else:
            verify(previous, setup, root, result)
        result['passed'] = True
    except Exception as exc:
        result['error'] = f'{type(exc).__name__}: {exc}'
    path = root / 'install-upgrade-verification.json'
    path.write_text(json.dumps(result, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
    print(path)
    if not result['passed']:
        print(result['error'], file=sys.stderr)
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
