"""Build a Windows portable candidate in a fresh staging directory."""
from __future__ import annotations

import argparse
from importlib.metadata import PackageNotFoundError, distribution
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile


ROOT = Path(__file__).resolve().parent
APP_NAME = "DeepSeekQuotaGuardAI"
PYTHON_VERSIONS = {"3.12.14", "3.13.17"}
BROWSER_COMPONENTS = ("chromium", "ffmpeg", "winldd")
DESKTOP_FILES = (
    "quota_guard/assets/whale-icon.ico", "quota_guard/assets/whale-icon.png",
    "quota_guard/assets/whale-banner.png", "quota_guard/assets/feiyu-mesh.json.gz",
    "third_party/deepseek-gateway/upstream.zip",
    "third_party/deepseek-gateway/LICENSE", "third_party/deepseek-gateway/requirements-local.txt",
    "third_party/deepseek-gateway/启动本机网关.cmd",
)
BROWSER_DATA_NAMES = {
    ".links", "%systemdrive%", "%userprofile%", "%appdata%", "%localappdata%", "%programdata%", "programdata",
    "user data", "default", "guest profile", "system profile", "local state", "preferences", "secure preferences",
    "bookmarks", "bookmarks.bak", "cache", "cache_data", "cachestorage", "code cache", "gpucache", "shadercache",
    "crashpad", "crash reports", "sessions", "session storage", "sessionstorage", "local storage", "indexeddb",
    "service worker", "devtoolsactiveport", "network persistent state", "transportsecurity", "visited links",
    "top sites", "log", "log.old",
}
BROWSER_DATA_FILENAME = re.compile(
    r"profile \d+|(?:cookies|history|login data(?: for account)?|web data)(?:-(?:journal|wal|shm))?"
    r"|.+\.(?:db|sqlite3?)(?:-(?:journal|wal|shm))?|.+\.log(?:\.\d+|\.old)?"
    r"|(?:storage|browser)[_-]state[^/]*\.json|.+\.(?:ldb|har|dmp|jsonl|xlsx?)"
)


def locked_dependencies() -> dict[str, str]:
    versions = {}
    for line in (ROOT / "requirements.lock").read_text(encoding="utf-8").splitlines():
        requirement = line.split("#", 1)[0].strip()
        if not requirement:
            continue
        match = re.fullmatch(r"([A-Za-z0-9_.-]+)==([A-Za-z0-9_.+!-]+)", requirement)
        if not match:
            raise RuntimeError("requirements.lock must contain exact package==version pins.")
        name, expected = match.groups()
        try:
            actual = distribution(name).version
        except PackageNotFoundError:
            raise RuntimeError(f"Missing dependency: {name}. Install requirements.lock first.") from None
        if actual != expected:
            raise RuntimeError(f"Dependency mismatch: {name}; expected {expected}, found {actual}.")
        versions[name] = actual
    if not versions:
        raise RuntimeError("requirements.lock is empty.")
    return versions


def validate_browser_runtime(root: Path) -> None:
    """Check only the browser assets going into the bundle, including empty profile directories."""
    pending = [root]
    while pending:
        item = pending.pop()
        name = item.name.casefold()
        if item.is_symlink() or item.is_junction():
            raise RuntimeError("Browser runtime contains a filesystem link. Supply a clean Playwright installation.")
        if name in BROWSER_DATA_NAMES or BROWSER_DATA_FILENAME.fullmatch(name):
            raise RuntimeError(f"Browser runtime contains local data at {item.relative_to(root)}. "
                               "Supply a clean Playwright installation.")
        if item.is_dir():
            pending.extend(item.iterdir())


def browser_components(runtime: Path) -> tuple[list[Path], dict[str, str]]:
    import playwright

    package = Path(playwright.__file__).resolve().parent / "driver" / "package"
    manifest = json.loads((package / "browsers.json").read_text(encoding="utf-8"))
    entries = {item["name"]: item for item in manifest["browsers"]}
    folders, revisions = [], {}
    for name in BROWSER_COMPONENTS:
        entry = entries[name]
        revision = str(entry.get("revisionOverrides", {}).get("win64", entry["revision"]))
        folder = runtime / f"{name.replace('-', '_')}-{revision}"
        if not folder.is_dir() or not (folder / "INSTALLATION_COMPLETE").is_file():
            raise RuntimeError(f"Browser component missing or incomplete: {folder.name}. "
                               "Use --install-browser, or supply a matching --runtime directory.")
        validate_browser_runtime(folder)
        folders.append(folder)
        revisions[name] = revision

    # Resolve through the installed JS API without starting Python's async loop.
    # On Windows that loop needs a local TCP socketpair even for metadata reads.
    try:
        resolved = subprocess.run([
            str(package.parent / "node.exe"), "-e",
            "process.stdout.write(require(process.argv[1]).chromium.executablePath())",
            str(package),
        ], check=True, capture_output=True, text=True, encoding="utf-8", timeout=20)
        if not resolved.stdout.strip():
            raise RuntimeError("The installed driver returned no Chromium executable path.")
        executable = Path(resolved.stdout.strip()).resolve()
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError("The installed driver could not resolve its Chromium executable path.") from exc
    if not executable.is_relative_to(folders[0].resolve()) or not executable.is_file():
        raise RuntimeError("Chromium executable does not match the installed Playwright version.")
    return folders, revisions


def copy_notices(output: Path, versions: dict[str, str]) -> dict[str, str]:
    notices = output / "第三方许可"
    notices.mkdir()
    for name in versions:
        package = distribution(name)
        for file in package.files or ():
            parts = file.parts
            metadata_index = next((i for i, part in enumerate(parts) if part.endswith(".dist-info")), None)
            if metadata_index is None or not any(
                part.lower().startswith(("license", "licence", "copying", "notice")) for part in parts
            ):
                continue
            source = Path(package.locate_file(file))
            if source.is_file():
                target = notices / name / Path(*parts[metadata_index + 1:])
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)

    for name in ("LICENSE.txt", "LICENSE"):
        source = Path(sys.base_prefix) / name
        if source.is_file():
            shutil.copy2(source, notices / f"Python-{name}")
    for source in (Path(sys.base_prefix) / "tcl").glob("*/license.terms"):
        target = notices / source.parent.name / source.name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)

    import tkinter
    interpreter = tkinter.Tcl()
    tcl_version = interpreter.eval('info patchlevel')
    tcl_library = Path(interpreter.eval('info library'))
    tcl_license = tcl_library / 'license.terms'
    tcl_source = 'installed Tcl'
    if not tcl_license.is_file():
        combined = Path(sys.base_prefix) / 'Doc' / 'license.tcltk'
        if combined.is_file():
            tcl_license = combined
            tcl_source = 'Python Tcl/Tk notice'
        elif tcl_version in {'8.6.12', '8.6.15'}:
            tcl_license = ROOT / 'third_party' / f'tcl-{tcl_version}-license.terms'
            tcl_source = 'tcltk/tcl core-' + tcl_version.replace('.', '-')
        else:
            raise RuntimeError(f'Tcl {tcl_version} license missing; supply its matching upstream notice before publishing.')
    tcl_target = notices / 'Tcl' / 'license.terms'
    tcl_target.parent.mkdir(exist_ok=True)
    shutil.copy2(tcl_license, tcl_target)

    import playwright
    driver = Path(playwright.__file__).resolve().parent / "driver"
    for relative in ("LICENSE", "LICENSE.txt", "package/LICENSE", "package/NOTICE"):
        source = driver / relative
        if source.is_file():
            target = notices / "Playwright-driver" / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
    return {'tcl_version': tcl_version, 'tcl_license_source': tcl_source}


def validate_bundle(output: Path) -> None:
    forbidden_names = {"管理设置.json", "当前账本.json", "界面偏好.json", "外观偏好.json", "账本", "人员额度.xlsx", "状态.db", ".运行锁",
                       ".初始化中", "browser-smoke.json", "ai-smoke.json", "acceptance.json",
                       "operator-acceptance.json", "operator-smoke.json",
                       "OFFLINE-FIXTURE.txt", "ui-smoke.json", "responsibility.sqlite3", "responsibility.anchor.json"}
    forbidden_prefixes = ("运行日志-", "运行摘要-", "状态.db-", "responsibility.sqlite3-")
    for item in output.rglob("*"):
        if item.name.casefold() == "browser-runtime":
            validate_browser_runtime(item)
        if item.name in forbidden_names or item.name.startswith(forbidden_prefixes):
            raise RuntimeError("Build contains application data; the output was not published.")


def copy_operator_assets(source: Path, bundle: Path) -> str:
    """Copy the pinned 4B manifest only, never downloads, profiles or logs."""
    from hashlib import sha256
    from quota_guard.operator_runtime import verify_assets
    source = source.expanduser().resolve()
    verify_assets(source)
    lock_bytes = (source / 'asset-lock.json').read_bytes()
    manifest = json.loads(lock_bytes)
    target = bundle / 'operator-ai'
    target.mkdir(exist_ok=False)
    (target / 'asset-lock.json').write_bytes(lock_bytes)
    for relative in manifest['files']:
        src, dst = source / relative, target / relative
        if not src.resolve().is_relative_to(source) or not dst.resolve().is_relative_to(target.resolve()):
            raise RuntimeError('Invalid 4B asset path.')
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
    verify_assets(target)
    return sha256(lock_bytes).hexdigest()


def build(args: argparse.Namespace) -> Path:
    if sys.platform != "win32" or platform.machine().lower() not in {"amd64", "x86_64"}:
        raise RuntimeError("The portable build requires Windows x64.")
    python_version = platform.python_version()
    if python_version not in PYTHON_VERSIONS:
        raise RuntimeError(f"Use one of the supported Python versions: {', '.join(sorted(PYTHON_VERSIONS))}.")
    versions = locked_dependencies()
    from hashlib import sha256
    from quota_guard.local_ai_runtime import verify_assets
    ai_source = args.ai_assets.expanduser().resolve()
    ai_lock = (ROOT / 'local_ai' / 'asset-lock.json').read_bytes()
    verify_assets(ai_source)
    if (ai_source / 'asset-lock.json').read_bytes() != ai_lock:
        raise RuntimeError("AI assets must match the pinned release manifest.")
    from quota_guard.operator_runtime import verify_assets as verify_operator_assets
    operator_source = args.operator_assets.expanduser().resolve()
    verify_operator_assets(operator_source)
    from quota_guard.build_identity import source_build_identity
    build_identity = source_build_identity(ROOT)
    output = args.output.expanduser().resolve()
    runtime = args.runtime.expanduser().resolve()
    if output.exists():
        raise RuntimeError("The output path already exists. Choose a new --output; nothing was overwritten.")
    for resource in (runtime, ai_source, operator_source):
        if output == resource or output.is_relative_to(resource) or resource.is_relative_to(output):
            raise RuntimeError("Output and runtime/model inputs must be separate directories.")

    environment = os.environ.copy()
    environment["PLAYWRIGHT_BROWSERS_PATH"] = str(runtime)
    environment["PYTHONHASHSEED"] = "0"
    os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(runtime)
    if args.install_browser:
        subprocess.run([sys.executable, "-m", "playwright", "install", "chromium"],
                       cwd=ROOT, env=environment, check=True)
    components, revisions = browser_components(runtime)

    output.parent.mkdir(parents=True, exist_ok=True)
    # Only this unique child of the output parent is cleaned up afterwards.
    with tempfile.TemporaryDirectory(prefix=".quota-build-", dir=output.parent) as temporary:
        staging = Path(temporary).resolve()
        if not staging.is_relative_to(output.parent) or staging == output.parent:
            raise RuntimeError("Invalid staging directory.")
        template = ROOT / "templates" / "人员额度模板.xlsx"
        if not template.is_file():
            raise RuntimeError("The personnel workbook template is missing.")
        data_args = ["--add-data", f"{template};templates"]
        for name in DESKTOP_FILES:
            data_args.extend(["--add-data", f"{ROOT / name};{Path(name).parent.as_posix()}"])
        for component in components:
            # runtime/.links contains development paths and is never copied.
            data_args.extend(["--add-data", f"{component};browser-runtime/{component.name}"])
        subprocess.run([
            sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--windowed",
            "--icon", str(ROOT / "quota_guard/assets/whale-icon.ico"),
            "--name", APP_NAME, "--distpath", str(staging / "dist"),
            "--workpath", str(staging / "work"), "--specpath", str(staging / "spec"),
            *data_args, str(ROOT / "main.py"),
        ], cwd=ROOT, env=environment, check=True)
        bundle = staging / "dist" / APP_NAME
        desktop_hashes = {}
        for name in DESKTOP_FILES:
            data = (bundle / "_internal" / name).read_bytes()
            if data != (ROOT / name).read_bytes():
                raise RuntimeError(f"Packaged desktop resource differs from its source: {name}")
            desktop_hashes[name] = sha256(data).hexdigest()
        ai_target = bundle / 'local-ai'
        ai_target.mkdir()
        (ai_target / 'asset-lock.json').write_bytes(ai_lock)
        for relative in json.loads(ai_lock)['files']:
            target = ai_target / relative
            if not target.resolve().is_relative_to(ai_target):
                raise RuntimeError("Invalid AI asset path.")
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ai_source / relative, target)
        verify_assets(ai_target)
        operator_lock_hash = copy_operator_assets(operator_source, bundle)
        license_info = copy_notices(bundle, versions)
        (bundle / "templates").mkdir()
        shutil.copy2(template, bundle / "templates" / template.name)
        shutil.copy2(ROOT / "docs" / "desktop-quickstart.txt", bundle / "使用说明.txt")
        for name in ("THIRD-PARTY-NOTICES.md", "LICENSE", "NOTICE"):
            source = ROOT / name
            if source.is_file():
                shutil.copy2(source, bundle / name)
        (bundle / "BUILD-INFO.json").write_text(json.dumps({
            **build_identity,
            "application_version": __import__('quota_guard').__version__,
            "python": python_version, "platform": "Windows x64",
            "dependencies": versions, "browser_revisions": revisions,
            "desktop_resources_sha256": desktop_hashes,
            "local_ai_manifest_sha256": sha256(ai_lock).hexdigest(),
            "operator_ai_manifest_sha256": operator_lock_hash,
            "ai_roles": {"web_operator": "Qwen3-4B-Instruct-2507 Q4_K_M",
                         "diagnostic_suggestions": "Qwen2.5-0.5B-Instruct Q4_K_M"},
            **license_info,
        }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        validate_bundle(bundle)
        if output.exists():
            raise RuntimeError("The output path appeared during the build; nothing was overwritten.")
        # Same-filesystem Windows rename fails if a racing destination exists.
        bundle.rename(output)
    return output


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "dist" / APP_NAME,
                        help="New portable directory; an existing path is never overwritten")
    parser.add_argument("--runtime", type=Path, default=ROOT / "browser-runtime",
                        help="Playwright browser cache containing matching runtime components")
    parser.add_argument("--ai-assets", type=Path, default=ROOT / "local-ai",
                        help="Pinned Qwen and llama.cpp tree produced by tools/prepare_local_ai.py")
    parser.add_argument("--operator-assets", type=Path, default=ROOT / "operator-ai",
                        help="Pinned Qwen3 4B model, official template and llama-server tree; copied in full")
    parser.add_argument("--install-browser", action="store_true",
                        help="Download Chromium matching the installed Playwright version")
    args = parser.parse_args()
    try:
        output = build(args)
    except (RuntimeError, ValueError, OSError, subprocess.CalledProcessError) as exc:
        print(f"Build stopped: {exc}", file=sys.stderr)
        return 1
    print(f"Portable candidate created: {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
