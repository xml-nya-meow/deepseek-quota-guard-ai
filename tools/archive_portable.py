"""Publish a new ZIP64 only after an independent extraction and SHA-256 comparison."""
import argparse
import errno
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
from zipfile import BadZipFile, ZIP_DEFLATED, ZipFile, ZipInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from build import validate_bundle


ARCHIVE_ROOT = 'DeepSeekQuotaGuardAI'


def _windows_length(path):
    return len(os.fspath(path).encode('utf-16-le')) // 2


def _plain(path):
    if path.is_symlink() or path.is_junction():
        raise ValueError(f'Filesystem link in archive input or destination: {path}')


def _inventory(root):
    """Use trailing slashes to distinguish directories, including empty ones."""
    entries = {}
    pending = [root]
    while pending:
        parent = pending.pop()
        for item in parent.iterdir():
            _plain(item)
            name = item.relative_to(root).as_posix()
            if item.is_dir():
                entries[name + '/'] = item
                pending.append(item)
            elif item.is_file():
                entries[name] = item
            else:
                raise ValueError(f'Expected a regular file: {item}')
    return entries


def _sha(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def _compare(label, actual, expected):
    mismatched = set(actual).symmetric_difference(expected)
    if mismatched:
        raise ValueError(f'{label} mismatch: {min(mismatched)}')


def _write_zip(path, root, entries):
    with ZipFile(path, 'w', compression=ZIP_DEFLATED, allowZip64=True) as output:
        output.write(root, ARCHIVE_ROOT + '/')
        for name, source in sorted(entries.items()):
            target = ARCHIVE_ROOT + '/' + name
            if name.endswith('/'):
                output.write(source, target)
            else:
                info = ZipInfo.from_file(source, target)
                info.compress_type = ZIP_DEFLATED
                with source.open('rb') as incoming, output.open(info, 'w', force_zip64=True) as outgoing:
                    shutil.copyfileobj(incoming, outgoing, length=1024 * 1024)


def archive_portable(bundle, reference_browser, archive, evidence):
    bundle, reference_browser, archive, evidence = (Path(p).absolute() for p in
                                                    (bundle, reference_browser, archive, evidence))
    for path in (bundle, reference_browser, archive, evidence):
        for ancestor in (path, *path.parents):
            _plain(ancestor)
    bundle = bundle.resolve(strict=True)
    reference_browser = reference_browser.resolve(strict=True)
    archive, evidence = archive.resolve(), evidence.resolve()
    for destination in (archive, evidence):
        destination.parent.resolve(strict=True)
        if destination.exists():
            raise FileExistsError(f'Expected a new destination: {destination}')
        if any(destination.is_relative_to(root) or root.is_relative_to(destination)
               for root in (bundle, reference_browser)):
            raise ValueError('Keep archive and evidence outside the input directories.')
    if (archive.suffix.lower() != '.zip' or archive.is_relative_to(evidence) or evidence.is_relative_to(archive)
            or reference_browser.is_relative_to(bundle) or bundle.is_relative_to(reference_browser)):
        raise ValueError('Choose distinct bundle, reference browser, ZIP and evidence locations.')
    if not (bundle/'DeepSeekQuotaGuardAI.exe').is_file() or not (bundle/'BUILD-INFO.json').is_file():
        raise ValueError('Expected a frozen candidate directory with its executable and BUILD-INFO.json.')

    evidence.mkdir()
    extracted_root = evidence/ARCHIVE_ROOT
    report = {'passed':False, 'archive':str(archive), 'extracted_bundle':str(extracted_root),
              'reference_browser':str(reference_browser), 'stage':'validate_bundle'}
    try:
        entries = _inventory(bundle)
        longest = max((extracted_root/name for name in entries), key=_windows_length)
        report.update(longest_extracted_path=str(longest), longest_extracted_path_utf16_units=_windows_length(longest))
        validate_bundle(bundle)
        prefix = '_internal/browser-runtime/'
        browser_entries = _inventory(reference_browser)
        if not any(not name.endswith('/') for name in browser_entries):
            raise ValueError('Empty reference browser runtime.')
        candidate_browser = {name[len(prefix):]: source for name, source in entries.items()
                             if name.startswith(prefix) and name != prefix}
        _compare('Browser paths', set(candidate_browser), set(browser_entries))
        with tempfile.TemporaryDirectory(prefix='.portable-zip-', dir=archive.parent) as staging:
            temporary = Path(staging)/'candidate.zip'
            report['stage'] = 'write_zip64'
            _write_zip(temporary, bundle, entries)
            report['stage'] = 'check_zip_and_extract'
            with ZipFile(temporary) as zipped:
                names = zipped.namelist()
                expected = {ARCHIVE_ROOT + '/' + name for name in entries} | {ARCHIVE_ROOT + '/'}
                if len(names) != len(set(names)):
                    raise ValueError('Duplicate ZIP member.')
                _compare('ZIP members', set(names), expected)
                bad = zipped.testzip()
                if bad is not None:
                    raise ValueError(f'ZIP CRC failed: {bad}')
                try:
                    zipped.extractall(evidence)
                except OSError as exc:
                    # Some Windows APIs surface MAX_PATH as ENOENT instead of
                    # ERROR_FILENAME_EXCED_RANGE. Do not reject a long name preemptively.
                    missing_long_path = (os.name == 'nt' and exc.errno == errno.ENOENT and exc.filename
                                         and _windows_length(exc.filename) >= 260)
                    if getattr(exc, 'winerror', None) == 206 or missing_long_path:
                        raise OSError(f'{exc}. Windows extraction failed on a long path. '
                                      f'Longest destination ({_windows_length(longest)} UTF-16 units): {longest}. '
                                      'Retry with a shorter, new --evidence directory.') from exc
                    raise
            report['stage'] = 'compare_extracted_files'
            extracted = _inventory(extracted_root)
            _compare('Extracted paths', set(extracted), set(_inventory(bundle)))
            manifest = hashlib.sha256()
            files = source_bytes = browser_files = 0
            for name, target in sorted(extracted.items()):
                if name.endswith('/'):
                    continue
                digest = _sha(target)
                if _sha(bundle/name) != digest:
                    raise ValueError(f'Extracted file SHA-256 mismatch: {name}')
                if name.startswith(prefix):
                    if _sha(browser_entries[name[len(prefix):]]) != digest:
                        raise ValueError(f'Reference browser SHA-256 mismatch: {name}')
                    browser_files += 1
                manifest.update(name.encode('utf-8') + b'\0' + bytes.fromhex(digest))
                files += 1
                source_bytes += target.stat().st_size
            _compare('Reference browser paths', set(_inventory(reference_browser)), set(browser_entries))
            report.update(zip_sha256=_sha(temporary), zip_bytes=temporary.stat().st_size,
                          all_files_sha256=manifest.hexdigest(), file_count=files, source_bytes=source_bytes,
                          browser_files_compared=browser_files)
            report['stage'] = 'publish_verified_archive'
            if os.name == 'nt':
                temporary.rename(archive)  # Windows refuses a concurrent destination.
            else:
                os.link(temporary, archive)  # Exclusive publication on the same filesystem.
        report.update(passed=True, stage='complete')
    except (BadZipFile, OSError, RuntimeError, ValueError) as exc:
        report['error'] = str(exc)
        raise
    finally:
        (evidence/'archive-verification.json').write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('bundle', 'reference-browser', 'archive', 'evidence'):
        parser.add_argument('--' + name, type=Path, required=True)
    args = parser.parse_args()
    try:
        result = archive_portable(args.bundle, args.reference_browser, args.archive, args.evidence)
    except (BadZipFile, OSError, RuntimeError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
