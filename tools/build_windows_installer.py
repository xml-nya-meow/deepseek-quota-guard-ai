"""Wrap a verified portable ZIP in a per-user Windows installer, without changing the ZIP."""
import argparse
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from zipfile import ZipFile


WINDOWS = Path(__file__).resolve().parents[1] / 'packaging' / 'windows'
PORTABLE_ROOT = 'DeepSeekQuotaGuardAI/'
MAX_SETUP_SIZE = 4_200_000_000
ASSET_PREFIXES = ('operator-ai/', 'local-ai/', '_internal/browser-runtime/')


def read_package(archive, report):
    record = json.loads(report.read_text(encoding='utf-8'))
    size = archive.stat().st_size
    digest = record.get('zip_sha256', '')
    if (record.get('passed') is not True or record.get('stage') != 'complete'
            or record.get('zip_bytes') != size or not re.fullmatch('[a-f0-9]{64}', digest)):
        raise ValueError('The portable archive needs a matching passed archive verification report.')
    with ZipFile(archive) as zipped:
        build = zipped.getinfo(PORTABLE_ROOT + 'BUILD-INFO.json')
        if build.file_size > 65536:
            raise ValueError('Unexpected build metadata size.')
        meta = json.loads(zipped.read(build))
        for name in ('DeepSeekQuotaGuardAI.exe', 'operator-ai/asset-lock.json', 'local-ai/asset-lock.json'):
            zipped.getinfo(PORTABLE_ROOT + name)
    version = meta.get('application_version', '')
    commit = meta.get('build_commit', '')
    if (not re.fullmatch(r'[0-9][0-9A-Za-z._-]{0,47}', version)
            or not re.fullmatch('[a-f0-9]{40}', commit)):
        raise ValueError('Expected a release version and a pinned runtime commit.')
    return size, digest, version, f'{version}-{commit[:9]}-{digest[:12]}'


def write_asset_hashes(archive, destination):
    """Use bytes from the actual ZIP so a previous release can supply identical assets."""
    with ZipFile(archive) as zipped, destination.open('x', encoding='utf-8', newline='\n') as manifest:
        for entry in zipped.infolist():
            if entry.is_dir() or not entry.filename.startswith(PORTABLE_ROOT):
                continue
            name = entry.filename[len(PORTABLE_ROOT):]
            if not name.startswith(ASSET_PREFIXES):
                continue
            if any(ch in name for ch in '\t\r\n'):
                raise ValueError('Unexpected control character in asset name.')
            with zipped.open(entry) as payload:
                checksum = file_digest(payload, 'sha256').hexdigest()
            manifest.write(f'{checksum}\t{name}\n')


def build_installer(archive, report, output):
    if os.name != 'nt':
        raise RuntimeError('Build the Windows installer on Windows x64.')
    archive = archive.resolve(strict=True)
    report = report.resolve(strict=True)
    output = output.absolute()
    if output.suffix.lower() != '.exe' or output.exists():
        raise ValueError('Choose a new .exe output path.')
    size, digest, version, release_id = read_package(archive, report)
    compiler = Path(os.environ['SystemRoot']) / 'Microsoft.NET/Framework64/v4.0.30319/csc.exe'
    if not compiler.is_file():
        raise RuntimeError('The Windows x64 .NET Framework compiler is required on the build machine.')
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent, prefix='.setup-build-') as work:
        work = Path(work)
        info = work / 'BuildInfo.cs'
        info.write_text(
            'using System.Reflection;\n'
            '[assembly: AssemblyTitle("DeepSeek 额度管理安装程序")]\n'
            '[assembly: AssemblyProduct("DeepSeek 额度管理")]\n'
            f'[assembly: AssemblyInformationalVersion("{version}")]\n'
            'namespace DeepSeekQuotaSetup { internal static class BuildInfo {\n'
            f'public const long PayloadLength = {size}L;\n'
            f'public const string ZipSha256 = "{digest}";\n'
            f'public const string Version = "{version}";\n'
            f'public const string ReleaseId = "{release_id}";\n'
            '} }\n', encoding='utf-8-sig')
        setup = work / 'Setup.exe'
        hashes = work / 'asset-hashes.tsv'
        write_asset_hashes(archive, hashes)
        # A historical portable ZIP may predate branding. New installers always
        # take their icon from their own payload, even when built from another checkout.
        icon_args = []
        with ZipFile(archive) as zipped:
            member = PORTABLE_ROOT + '_internal/quota_guard/assets/whale-icon.ico'
            if member in zipped.namelist():
                icon = work / 'app.ico'
                icon.write_bytes(zipped.read(member))
                icon_args = ['/win32icon:' + str(icon), '/resource:' + str(icon) + ',app.ico']
        subprocess.run([str(compiler), '/nologo', '/target:winexe', '/platform:x64', '/optimize+',
                        '/codepage:65001', '/utf8output', '/out:' + str(setup),
                        *icon_args,
                        '/resource:' + str(hashes) + ',asset-hashes.tsv',
                        '/win32manifest:' + str(WINDOWS / 'setup.manifest'),
                        '/r:System.Windows.Forms.dll', '/r:System.Drawing.dll',
                        '/r:System.IO.Compression.dll', '/r:Microsoft.CSharp.dll',
                        str(WINDOWS / 'Setup.cs'), str(info)], check=True)
        if setup.stat().st_size + size >= MAX_SETUP_SIZE:
            raise ValueError('The complete installer exceeds the supported single Windows EXE size.')
        actual = sha256()
        with archive.open('rb') as source, setup.open('ab') as target:
            while block := source.read(4 * 1024 * 1024):
                actual.update(block)
                target.write(block)
        if actual.hexdigest() != digest:
            raise ValueError('Portable ZIP contents do not match the verification report.')
        # On Windows rename refuses to overwrite a file that appeared during the build.
        setup.rename(output)
    return {'installer': str(output), 'version': version, 'release_id': release_id,
            'zip_sha256': digest, 'installer_bytes': output.stat().st_size}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archive', type=Path, required=True)
    parser.add_argument('--verification', type=Path, required=True,
                        help='archive-verification.json produced by archive_portable.py')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(build_installer(args.archive, args.verification, args.output), ensure_ascii=False))


if __name__ == '__main__':
    main()
