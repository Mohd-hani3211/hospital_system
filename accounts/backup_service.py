import base64
import binascii
import json
import os
import re
import shutil
import sqlite3
import struct
import subprocess
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from django.conf import settings
from django.core import serializers
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import connections, transaction
from django.utils import timezone


BACKUP_FILENAME_RE = re.compile(r'^backup_\d{4}_\d{2}_\d{2}_\d{6}(?:_\d+)?\.(?:json|json\.enc|enc)$')
BACKUP_FILENAME_SORT_RE = re.compile(r'^backup_(\d{4}_\d{2}_\d{2}_\d{6})(?:_(\d+))?\.')
BACKUP_MAGIC_HEADER = b'HMMSBK01'
BACKUP_MAGIC_HEADER_V1 = BACKUP_MAGIC_HEADER
BACKUP_MAGIC_HEADER_V2 = b'HMMSBK02'
NONCE_SIZE = 12
GCM_TAG_SIZE = 16
DEFAULT_BACKUP_CHUNK_SIZE = 2 * 1024 * 1024  # 2 MiB chunks
MAX_BACKUP_CHUNK_SIZE = 16 * 1024 * 1024  # 16 MiB safety cap
PGDMP_MAGIC = b'PGDMP'
SQLITE_MAGIC = b'SQLite format 3\x00'
REQUIRED_JSON_MODELS = {'auth.user', 'accounts.profile'}
REQUIRED_SQLITE_TABLES = {'django_migrations', 'auth_user', 'accounts_profile'}
REQUIRED_PGDUMP_TABLES = {'django_migrations', 'auth_user', 'accounts_profile'}


@dataclass(frozen=True)
class BackupFile:
    filename: str
    created_at: object
    size_bytes: int
    size_display: str
    is_encrypted: bool = False


def get_backup_root() -> Path:
    backup_root = Path(settings.BACKUP_ROOT)
    backup_root.mkdir(mode=0o750, parents=True, exist_ok=True)
    return backup_root


def is_valid_backup_filename(filename: str) -> bool:
    return bool(filename and BACKUP_FILENAME_RE.match(Path(filename).name))


def get_backup_path(filename: str) -> Path | None:
    if not filename:
        return None
    safe_filename = Path(filename).name
    if filename != safe_filename or not is_valid_backup_filename(safe_filename):
        return None

    backup_root = get_backup_root().resolve()
    backup_path = (backup_root / safe_filename).resolve()
    if backup_root not in backup_path.parents:
        return None
    if not backup_path.exists() or not backup_path.is_file():
        return None
    return backup_path


def format_size(size_bytes: int) -> str:
    if size_bytes < 1024:
        return f"{size_bytes} B"
    if size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    return f"{size_bytes / (1024 * 1024):.1f} MB"


def _get_backup_encryption_key() -> bytes:
    """Decode and validate the 256-bit BACKUP_ENCRYPTION_KEY from Django settings."""
    raw_key = (getattr(settings, 'BACKUP_ENCRYPTION_KEY', '') or '').strip()
    if not raw_key:
        raise ValidationError("مفتاح تشفير النسخ الاحتياطية غير مهيأ (BACKUP_ENCRYPTION_KEY).")

    key_bytes: bytes | None = None
    if len(raw_key) == 64:
        try:
            key_bytes = bytes.fromhex(raw_key)
        except ValueError:
            key_bytes = None

    if key_bytes is None:
        try:
            key_bytes = base64.urlsafe_b64decode(raw_key.encode('ascii'))
        except (ValueError, binascii.Error):
            key_bytes = None

    if key_bytes is None or len(key_bytes) != 32:
        raise ValidationError("مفتاح تشفير النسخ الاحتياطية غير صالح؛ يجب أن يكون مفتاح 256-bit (32 بايت).")

    return key_bytes


def _v2_chunk_aad(*, chunk_size: int, chunk_index: int, is_final: int) -> bytes:
    """Bind HMMSBK02 header, chunk size, sequential chunk index, and finality flag into AEAD AAD."""
    return BACKUP_MAGIC_HEADER_V2 + struct.pack('>IQB', chunk_size, chunk_index, is_final)


def _encrypt_stream_v2(*, src: BinaryIO, dst: BinaryIO, key: bytes, chunk_size: int = DEFAULT_BACKUP_CHUNK_SIZE) -> None:
    if chunk_size <= 0 or chunk_size > MAX_BACKUP_CHUNK_SIZE:
        raise ValidationError("حجم مقطع التشفير غير صالح.")

    aesgcm = AESGCM(key)
    dst.write(BACKUP_MAGIC_HEADER_V2)
    dst.write(struct.pack('>I', chunk_size))

    current = src.read(chunk_size)
    chunk_index = 0
    while True:
        nxt = src.read(chunk_size)
        is_final = 1 if not nxt else 0
        nonce = os.urandom(NONCE_SIZE)
        aad = _v2_chunk_aad(chunk_size=chunk_size, chunk_index=chunk_index, is_final=is_final)
        ciphertext = aesgcm.encrypt(nonce, current, aad)
        dst.write(struct.pack('>B', is_final))
        dst.write(nonce)
        dst.write(struct.pack('>I', len(ciphertext)))
        dst.write(ciphertext)
        if is_final:
            break
        current = nxt
        chunk_index += 1


def _read_exact(stream: BinaryIO, size: int) -> bytes:
    buf = stream.read(size)
    if len(buf) != size:
        raise ValidationError("ملف النسخة الاحتياطية غير مكتمل أو تالف.")
    return buf


def _decrypt_stream_v2_body(*, src: BinaryIO, dst: BinaryIO, key: bytes) -> None:
    chunk_size_bytes = _read_exact(src, 4)
    (chunk_size,) = struct.unpack('>I', chunk_size_bytes)
    if chunk_size <= 0 or chunk_size > MAX_BACKUP_CHUNK_SIZE:
        raise ValidationError("ترويسة النسخة الاحتياطية المشفرة غير صالحة.")

    aesgcm = AESGCM(key)
    chunk_index = 0
    seen_final = False
    while True:
        meta = src.read(1 + NONCE_SIZE + 4)
        if not meta:
            if not seen_final:
                raise ValidationError("ملف النسخة الاحتياطية مبتور أو تالف.")
            break
        if len(meta) != 1 + NONCE_SIZE + 4:
            raise ValidationError("ملف النسخة الاحتياطية مبتور أو تالف.")

        is_final = meta[0]
        if is_final not in (0, 1):
            raise ValidationError("تنسيق مقاطع النسخة الاحتياطية غير صالح.")
        nonce = meta[1:1 + NONCE_SIZE]
        (ct_len,) = struct.unpack('>I', meta[1 + NONCE_SIZE:])
        if ct_len < GCM_TAG_SIZE or ct_len > chunk_size + GCM_TAG_SIZE:
            raise ValidationError("طول مقطع النسخة الاحتياطية غير صالح.")

        ciphertext = _read_exact(src, ct_len)
        aad = _v2_chunk_aad(chunk_size=chunk_size, chunk_index=chunk_index, is_final=is_final)
        try:
            plaintext_chunk = aesgcm.decrypt(nonce, ciphertext, aad)
        except InvalidTag as exc:
            raise ValidationError(
                "فشل التحقق من سلامة النسخة الاحتياطية: الملف تالف أو تم التلاعب به أو مفتاح التشفير غير مطابق."
            ) from exc

        dst.write(plaintext_chunk)
        if is_final == 1:
            seen_final = True
            if src.read(1):
                raise ValidationError("توجد بيانات زائدة غير موثقة في نهاية ملف النسخة الاحتياطية.")
            break
        chunk_index += 1


def _decrypt_stream_v1_body(*, src: BinaryIO, dst: BinaryIO, key: bytes) -> None:
    rest = src.read()
    if len(rest) < NONCE_SIZE + GCM_TAG_SIZE:
        raise ValidationError("ملف النسخة الاحتياطية غير مشفر أو تالف.")
    nonce = rest[:NONCE_SIZE]
    ciphertext = rest[NONCE_SIZE:]
    try:
        plaintext = AESGCM(key).decrypt(nonce, ciphertext, BACKUP_MAGIC_HEADER_V1)
    except InvalidTag as exc:
        raise ValidationError(
            "فشل التحقق من سلامة النسخة الاحتياطية: الملف تالف أو تم التلاعب به أو مفتاح التشفير غير مطابق."
        ) from exc
    dst.write(plaintext)


def encrypt_backup_file(
    *,
    source_path: Path,
    dest_path: Path,
    chunk_size: int = DEFAULT_BACKUP_CHUNK_SIZE,
) -> Path:
    """Stream-encrypt a backup file using chunked AES-256-GCM (HMMSBK02) directly to dest_path."""
    key = _get_backup_encryption_key()
    try:
        with source_path.open('rb') as src, dest_path.open('wb') as dst:
            _encrypt_stream_v2(src=src, dst=dst, key=key, chunk_size=chunk_size)
    except Exception:
        dest_path.unlink(missing_ok=True)
        raise
    return dest_path


def decrypt_backup_file(*, source_path: Path, dest_path: Path) -> Path:
    """Stream-decrypt an encrypted backup file (HMMSBK02 or legacy HMMSBK01) directly to dest_path."""
    key = _get_backup_encryption_key()
    try:
        with source_path.open('rb') as src, dest_path.open('wb') as dst:
            magic = src.read(len(BACKUP_MAGIC_HEADER_V2))
            if magic == BACKUP_MAGIC_HEADER_V2:
                _decrypt_stream_v2_body(src=src, dst=dst, key=key)
            elif magic == BACKUP_MAGIC_HEADER_V1:
                _decrypt_stream_v1_body(src=src, dst=dst, key=key)
            else:
                raise ValidationError("ملف النسخة الاحتياطية غير مشفر أو تالف.")
    except Exception:
        dest_path.unlink(missing_ok=True)
        raise
    return dest_path


def encrypt_backup_bytes(*, plaintext: bytes) -> bytes:
    """Encrypt backup bytes with AES-256-GCM (HMMSBK01) for in-memory callers and compatibility."""
    key = _get_backup_encryption_key()
    nonce = os.urandom(NONCE_SIZE)
    ciphertext = AESGCM(key).encrypt(nonce, plaintext, BACKUP_MAGIC_HEADER_V1)
    return BACKUP_MAGIC_HEADER_V1 + nonce + ciphertext


def decrypt_backup_bytes(*, encrypted_bytes: bytes) -> bytes:
    """Verify header and AES-256-GCM tag (HMMSBK01 or HMMSBK02), returning decrypted backup bytes."""
    import io

    if len(encrypted_bytes) < len(BACKUP_MAGIC_HEADER_V1) + NONCE_SIZE + GCM_TAG_SIZE:
        raise ValidationError("ملف النسخة الاحتياطية غير مشفر أو تالف.")

    key = _get_backup_encryption_key()
    if encrypted_bytes.startswith(BACKUP_MAGIC_HEADER_V2):
        src = io.BytesIO(encrypted_bytes[len(BACKUP_MAGIC_HEADER_V2):])
        dst = io.BytesIO()
        _decrypt_stream_v2_body(src=src, dst=dst, key=key)
        return dst.getvalue()

    if encrypted_bytes.startswith(BACKUP_MAGIC_HEADER_V1):
        nonce_start = len(BACKUP_MAGIC_HEADER_V1)
        nonce_end = nonce_start + NONCE_SIZE
        nonce = encrypted_bytes[nonce_start:nonce_end]
        ciphertext = encrypted_bytes[nonce_end:]
        try:
            return AESGCM(key).decrypt(nonce, ciphertext, BACKUP_MAGIC_HEADER_V1)
        except InvalidTag as exc:
            raise ValidationError(
                "فشل التحقق من سلامة النسخة الاحتياطية: الملف تالف أو تم التلاعب به أو مفتاح التشفير غير مطابق."
            ) from exc

    raise ValidationError("ملف النسخة الاحتياطية غير مشفر أو تالف.")


def _backup_sort_key(path: Path) -> tuple[int, str, int, str]:
    stat = path.stat()
    match = BACKUP_FILENAME_SORT_RE.match(path.name)
    timestamp_part = match.group(1) if match else ''
    counter_part = int(match.group(2)) if match and match.group(2) else 0
    return (stat.st_mtime_ns, timestamp_part, counter_part, path.name)


def list_backups() -> list[BackupFile]:
    backups: list[BackupFile] = []
    for path in get_backup_root().iterdir():
        if not path.is_file() or not is_valid_backup_filename(path.name):
            continue
        stat = path.stat()
        backups.append(BackupFile(
            filename=path.name,
            created_at=timezone.datetime.fromtimestamp(stat.st_mtime, tz=timezone.get_current_timezone()),
            size_bytes=stat.st_size,
            size_display=format_size(stat.st_size),
            is_encrypted=path.name.endswith('.enc'),
        ))
    return sorted(backups, key=lambda backup: (backup.created_at, backup.filename), reverse=True)


def prune_old_backups(
    *,
    retention_count: int | None = None,
    protected_paths: Iterable[Path] = (),
) -> list[str]:
    """Delete oldest backup files beyond BACKUP_RETENTION_COUNT, sparing protected paths."""
    if retention_count is None:
        retention_count = getattr(settings, 'BACKUP_RETENTION_COUNT', 20)
    try:
        retention_limit = int(retention_count)
    except (TypeError, ValueError):
        retention_limit = 20
    if retention_limit <= 0:
        return []

    protected_resolved = {Path(path).resolve() for path in protected_paths if path is not None}
    valid_paths = [
        path
        for path in get_backup_root().iterdir()
        if path.is_file() and is_valid_backup_filename(path.name)
    ]
    valid_paths.sort(key=_backup_sort_key, reverse=True)

    deleted_names: list[str] = []
    for candidate in valid_paths[retention_limit:]:
        if candidate.resolve() in protected_resolved:
            continue
        candidate.unlink(missing_ok=True)
        deleted_names.append(candidate.name)
    return deleted_names


def _next_backup_path(*, extension: str = 'json.enc') -> Path:
    now = timezone.localtime()
    base_stem = f"backup_{now:%Y_%m_%d_%H%M%S}"
    backup_root = get_backup_root()
    candidate = backup_root / f"{base_stem}.{extension}"
    counter = 1
    while candidate.exists():
        candidate = backup_root / f"{base_stem}_{counter}.{extension}"
        counter += 1
    return candidate


def _is_postgres_engine() -> bool:
    engine = str(settings.DATABASES['default'].get('ENGINE', '')).lower()
    return 'postgresql' in engine or 'postgis' in engine


def _postgres_cli_env_and_conn_args() -> tuple[dict[str, str], list[str], str]:
    db_cfg = settings.DATABASES['default']
    env = os.environ.copy()
    password = db_cfg.get('PASSWORD')
    if password:
        env['PGPASSWORD'] = str(password)
    options = db_cfg.get('OPTIONS') or {}
    if isinstance(options, dict) and options.get('sslmode'):
        env['PGSSLMODE'] = str(options['sslmode'])

    conn_args: list[str] = []
    if db_cfg.get('HOST'):
        conn_args.extend(['-h', str(db_cfg['HOST'])])
    if db_cfg.get('PORT'):
        conn_args.extend(['-p', str(db_cfg['PORT'])])
    if db_cfg.get('USER'):
        conn_args.extend(['-U', str(db_cfg['USER'])])
    db_name = str(db_cfg.get('NAME') or '')
    return env, conn_args, db_name


def create_database_backup(
    *,
    protected_paths: Iterable[Path] = (),
    prune: bool = True,
) -> Path:
    """Stream-dump the database to a temp file, chunk-encrypt with HMMSBK02, and prune old backups."""
    _get_backup_encryption_key()
    use_pg_dump = _is_postgres_engine() and bool(shutil.which('pg_dump'))
    extension = 'enc' if use_pg_dump else 'json.enc'
    raw_suffix = '.dump' if use_pg_dump else '.json'

    raw_fd, raw_name = tempfile.mkstemp(suffix=raw_suffix, prefix='backup_raw_')
    raw_path = Path(raw_name)
    os.close(raw_fd)
    os.chmod(raw_path, 0o600)

    backup_root = get_backup_root()
    enc_fd, enc_name = tempfile.mkstemp(dir=str(backup_root), prefix='.tmp_backup_')
    enc_temp_path = Path(enc_name)
    os.close(enc_fd)

    try:
        if use_pg_dump:
            env, conn_args, db_name = _postgres_cli_env_and_conn_args()
            cmd = [
                'pg_dump',
                '-Fc',
                '--no-owner',
                '--no-acl',
                '-f',
                str(raw_path),
                *conn_args,
                db_name,
            ]
            proc = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)
            if proc.returncode != 0:
                detail = (proc.stderr or proc.stdout or '').strip()
                raise ValidationError(f"فشل إنشاء نسخة PostgreSQL الاحتياطية: {detail or 'خطأ غير معروف'}")
        else:
            with raw_path.open('w', encoding='utf-8') as handle:
                call_command(
                    'dumpdata',
                    '--natural-foreign',
                    '--natural-primary',
                    '--indent',
                    '2',
                    stdout=handle,
                )

        encrypt_backup_file(source_path=raw_path, dest_path=enc_temp_path)
        os.chmod(enc_temp_path, 0o640)
        backup_path = _next_backup_path(extension=extension)
        os.replace(enc_temp_path, backup_path)
    except Exception:
        enc_temp_path.unlink(missing_ok=True)
        raise
    finally:
        raw_path.unlink(missing_ok=True)

    if prune:
        prune_old_backups(protected_paths=[backup_path, *protected_paths])

    return backup_path


def delete_backup_file(filename: str) -> bool:
    backup_path = get_backup_path(filename)
    if backup_path is None:
        return False
    backup_path.unlink()
    return True


def _validate_sqlite_file(*, sqlite_path: Path) -> str:
    if 'sqlite' not in settings.DATABASES['default']['ENGINE']:
        raise ValidationError("لا يمكن استعادة نسخة SQLite على محرك قاعدة البيانات الحالي.")

    try:
        conn = sqlite3.connect(f'file:{sqlite_path}?mode=ro', uri=True)
        try:
            integrity = conn.execute('PRAGMA integrity_check;').fetchall()
            if integrity != [('ok',)]:
                raise ValidationError("فشل فحص سلامة ملف قاعدة بيانات SQLite.")
            tables = {
                row[0]
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            if not REQUIRED_SQLITE_TABLES.issubset(tables):
                raise ValidationError("نسخة SQLite تفتقد الجداول الأساسية للنظام.")
        finally:
            conn.close()
    except sqlite3.DatabaseError as exc:
        raise ValidationError("ملف SQLite المفكوك تالف أو غير صالح.") from exc
    return 'sqlite'


def _validate_pgdump_file(*, dump_path: Path) -> str:
    if not _is_postgres_engine():
        raise ValidationError("لا يمكن استعادة نسخة PostgreSQL على محرك قاعدة البيانات الحالي.")
    if not shutil.which('pg_restore'):
        raise ValidationError("أداة pg_restore غير متوفرة في النظام لاستعادة نسخة PostgreSQL.")

    proc = subprocess.run(
        ['pg_restore', '--list', str(dump_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise ValidationError("ملف نسخة PostgreSQL الاحتياطية تالف أو غير صالح.")

    toc_text = proc.stdout or ''
    if not all(table_name in toc_text for table_name in REQUIRED_PGDUMP_TABLES):
        raise ValidationError("نسخة PostgreSQL تفتقد الجداول الأساسية للنظام.")
    return 'pgdump'


def _validate_json_file(*, json_path: Path) -> str:
    try:
        with json_path.open('r', encoding='utf-8') as handle:
            parsed = json.load(handle)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValidationError("محتوى النسخة الاحتياطية غير صالح أو لا يمثل ملف JSON سليماً.") from exc

    if not isinstance(parsed, list) or not parsed:
        raise ValidationError("النسخة الاحتياطية فارغة أو بنيتها غير صالحة للاستعادة.")

    models_present: set[str] = set()
    for item in parsed:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get('model'), str)
            or not isinstance(item.get('fields'), dict)
        ):
            raise ValidationError("تنسيق سجلات النسخة الاحتياطية غير صالح.")
        models_present.add(item['model'].lower())

    if not REQUIRED_JSON_MODELS.issubset(models_present):
        raise ValidationError("النسخة الاحتياطية لا تحتوي على بيانات المستخدمين والملفات الأساسية المطلوبة.")

    del parsed

    try:
        with json_path.open('r', encoding='utf-8') as handle:
            for _ in serializers.deserialize('json', handle):
                pass
    except Exception as exc:
        if isinstance(exc, ValidationError):
            raise
        raise ValidationError("تعذر قراءة بيانات النسخة الاحتياطية؛ المخطط غير متوافق أو تالف.") from exc

    return 'json'


def _validate_staged_file(*, staged_path: Path) -> str:
    if not staged_path.exists() or staged_path.stat().st_size == 0:
        raise ValidationError("النسخة الاحتياطية فارغة.")

    with staged_path.open('rb') as handle:
        header = handle.read(len(SQLITE_MAGIC))

    if header.startswith(PGDMP_MAGIC):
        return _validate_pgdump_file(dump_path=staged_path)
    if header.startswith(SQLITE_MAGIC):
        return _validate_sqlite_file(sqlite_path=staged_path)

    # Reject pure-whitespace payloads cleanly before JSON parsing
    has_non_whitespace = False
    with staged_path.open('rb') as handle:
        while chunk := handle.read(65536):
            if chunk.strip():
                has_non_whitespace = True
                break
    if not has_non_whitespace:
        raise ValidationError("النسخة الاحتياطية فارغة.")

    return _validate_json_file(json_path=staged_path)


def decrypt_and_stage_backup(*, backup_path: Path) -> tuple[str, Path]:
    """Stream-decrypt an encrypted backup directly to a secure temp file and validate it."""
    temp_fd, temp_name = tempfile.mkstemp(prefix='restore_val_')
    temp_path = Path(temp_name)
    os.close(temp_fd)
    os.chmod(temp_path, 0o600)
    try:
        decrypt_backup_file(source_path=backup_path, dest_path=temp_path)
        payload_kind = _validate_staged_file(staged_path=temp_path)
        ext_map = {'json': '.json', 'sqlite': '.sqlite3', 'pgdump': '.dump'}
        target_suffix = ext_map.get(payload_kind, '')
        if target_suffix and not temp_path.name.endswith(target_suffix):
            renamed_path = temp_path.with_name(f"{temp_path.name}{target_suffix}")
            os.replace(temp_path, renamed_path)
            temp_path = renamed_path
    except Exception:
        temp_path.unlink(missing_ok=True)
        raise
    return payload_kind, temp_path


def validate_and_stage_backup_payload(*, plaintext: bytes) -> tuple[str, Path]:
    """Validate decrypted backup bytes in a secure temporary file before touching the live DB."""
    if not plaintext or not plaintext.strip():
        raise ValidationError("النسخة الاحتياطية فارغة.")

    suffix = '.sqlite3' if plaintext.startswith(SQLITE_MAGIC) else ('.dump' if plaintext.startswith(PGDMP_MAGIC) else '.json')
    temp_fd, temp_name = tempfile.mkstemp(suffix=suffix, prefix='restore_val_')
    temp_path = Path(temp_name)
    try:
        with os.fdopen(temp_fd, 'wb') as handle:
            handle.write(plaintext)
        os.chmod(temp_path, 0o600)
        payload_kind = _validate_staged_file(staged_path=temp_path)
    except Exception:
        temp_path.unlink(missing_ok=True)
        raise
    return payload_kind, temp_path


def apply_staged_backup(*, payload_kind: str, staged_path: Path) -> None:
    """Apply a pre-validated staged backup atomically (with automatic rollback on failure)."""
    if payload_kind == 'json':
        with transaction.atomic():
            call_command('flush', '--no-input', verbosity=0)
            call_command('loaddata', str(staged_path), verbosity=0)
        return

    if payload_kind == 'sqlite':
        db_name = str(settings.DATABASES['default']['NAME'])
        if db_name == ':memory:' or db_name.startswith('file:'):
            raise ValidationError("لا يمكن استبدال ملف قاعدة بيانات SQLite في الذاكرة مباشرة.")
        connections.close_all()
        src = sqlite3.connect(str(staged_path))
        dst = sqlite3.connect(db_name)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        return

    if payload_kind == 'pgdump':
        if not _is_postgres_engine() or not shutil.which('pg_restore'):
            raise ValidationError("تعذر استعادة نسخة PostgreSQL في البيئة الحالية.")
        connections.close_all()
        env, conn_args, db_name = _postgres_cli_env_and_conn_args()
        cmd = [
            'pg_restore',
            '--clean',
            '--if-exists',
            '--no-owner',
            '--no-acl',
            '--single-transaction',
            '--exit-on-error',
            '-d',
            db_name,
            *conn_args,
            str(staged_path),
        ]
        proc = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or '').strip()
            raise ValidationError(f"فشلت استعادة قاعدة بيانات PostgreSQL: {detail or 'خطأ غير معروف'}")
        return

    raise ValidationError("نوع النسخة الاحتياطية غير مدعوم للاستعادة.")
