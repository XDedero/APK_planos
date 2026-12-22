"""Shared company-scoped read-only PDF binary cache for fast cross-session opens."""
import hashlib
import json
import os
import re
import time
from pathlib import Path
from uuid import uuid4

_SAFE_DRIVE_ID = re.compile(r'^[A-Za-z0-9_-]{4,128}$')
_MAX_CACHE_BYTES = 250 * 1024 * 1024


def _valid_drive_id(drive_file_id):
    return isinstance(drive_file_id, str) and bool(_SAFE_DRIVE_ID.match(drive_file_id))


def cache_root(company_id):
    from . import engine

    if not company_id or not engine.data_root:
        return None
    bucket = hashlib.sha256(str(company_id).encode('utf-8')).hexdigest()
    root = Path(engine.data_root) / 'shared-pdf-cache' / bucket
    root.mkdir(parents=True, exist_ok=True)
    return root


def _paths(root, drive_file_id):
    return root / f'{drive_file_id}.pdf', root / f'{drive_file_id}.json'


def _replace_atomic(src, dst):
    last_error = None
    for attempt in range(5):
        try:
            os.replace(src, dst)
            return
        except PermissionError as exc:
            last_error = exc
            time.sleep(0.05 * (attempt + 1))
    raise last_error


def _file_md5_and_size(path):
    digest = hashlib.md5()
    size = 0
    with path.open('rb') as stream:
        while chunk := stream.read(256 * 1024):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def _prune(root, max_bytes=_MAX_CACHE_BYTES):
    entries = []
    total = 0
    for pdf_path in root.glob('*.pdf'):
        try:
            stat = pdf_path.stat()
        except OSError:
            continue
        entries.append((stat.st_mtime, stat.st_size, pdf_path))
        total += stat.st_size
    if total <= max_bytes:
        return
    entries.sort(key=lambda item: item[0])
    for _, size, pdf_path in entries:
        if total <= max_bytes:
            break
        meta_path = pdf_path.with_suffix('.json')
        try:
            pdf_path.unlink(missing_ok=True)
            meta_path.unlink(missing_ok=True)
            total -= size
        except OSError:
            continue


def get_cached_pdf(company_id, drive_file_id, *, expected_md5='', expected_size=0):
    if not _valid_drive_id(drive_file_id):
        return None
    root = cache_root(company_id)
    if root is None:
        return None
    pdf_path, meta_path = _paths(root, drive_file_id)
    if not pdf_path.is_file():
        return None
    try:
        meta = json.loads(meta_path.read_text(encoding='utf-8')) if meta_path.is_file() else {}
        stat = pdf_path.stat()
    except (OSError, ValueError, TypeError):
        return None
    expected_md5 = str(expected_md5 or '').lower()
    expected_size = int(expected_size or 0)
    if expected_size and stat.st_size != expected_size:
        return None
    try:
        with pdf_path.open('rb') as stream:
            if stream.read(5) != b'%PDF-':
                return None
    except OSError:
        return None
    cached_md5 = str(meta.get('md5') or '').lower()
    if expected_md5:
        if cached_md5 and cached_md5 == expected_md5:
            pass
        else:
            try:
                actual_md5, actual_size = _file_md5_and_size(pdf_path)
            except OSError:
                return None
            if actual_md5 != expected_md5 or (expected_size and actual_size != expected_size):
                return None
    try:
        os.utime(pdf_path, None)
    except OSError:
        pass
    return pdf_path


def put_cached_pdf(company_id, drive_file_id, source, *, md5='', size=0):
    if not _valid_drive_id(drive_file_id):
        return None
    root = cache_root(company_id)
    if root is None:
        return None
    pdf_path, meta_path = _paths(root, drive_file_id)
    tmp_pdf = root / f'.{drive_file_id}.{uuid4().hex}.tmp'
    tmp_meta = root / f'.{drive_file_id}.{uuid4().hex}.meta.tmp'
    try:
        digest = hashlib.md5()
        total = 0
        head = b''
        if isinstance(source, (bytes, bytearray, memoryview)):
            data = bytes(source)
            head = data[:5]
            if head != b'%PDF-':
                return None
            digest.update(data)
            total = len(data)
            tmp_pdf.write_bytes(data)
        else:
            src_path = Path(source)
            if not src_path.is_file():
                return None
            with src_path.open('rb') as src, tmp_pdf.open('wb') as dst:
                while chunk := src.read(256 * 1024):
                    if not head:
                        head = chunk[:5]
                        if head != b'%PDF-':
                            return None
                    digest.update(chunk)
                    total += len(chunk)
                    dst.write(chunk)
        actual_md5 = digest.hexdigest()
        expected_md5 = str(md5 or '').lower()
        expected_size = int(size or 0)
        if (expected_md5 and actual_md5 != expected_md5) or (expected_size and total != expected_size):
            return None
        _replace_atomic(tmp_pdf, pdf_path)
        meta = {'drive_file_id': drive_file_id, 'md5': actual_md5, 'size': total, 'updated_at': time.time()}
        tmp_meta.write_text(json.dumps(meta), encoding='utf-8')
        _replace_atomic(tmp_meta, meta_path)
        _prune(root)
        return pdf_path
    except OSError:
        return None
    finally:
        tmp_pdf.unlink(missing_ok=True)
        tmp_meta.unlink(missing_ok=True)


def evict_cached_pdf(company_id, drive_file_id):
    if not _valid_drive_id(drive_file_id):
        return False
    root = cache_root(company_id)
    if root is None:
        return False
    pdf_path, meta_path = _paths(root, drive_file_id)
    removed = False
    for path in (pdf_path, meta_path):
        try:
            if path.exists():
                path.unlink(missing_ok=True)
                removed = True
        except OSError:
            pass
    return removed
