import base64
import binascii
import io
import json
import os
import re
import sqlite3
import tempfile
from dataclasses import dataclass
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from django.conf import settings
from django.core import serializers
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import connections, transaction
from django.utils import timezone


BACKUP_FILENAME_RE = re.compile(r'^backup_\d{4}_\d{2}_\d{2}_\d{6}(?:_\d+)?\.(?:json|json\.enc|enc)$')
BACKUP_MAGIC_HEADER = b'HMMSBK01'
NONCE_SIZE = 12
REQUIRED_JSON_MODELS = {'auth.user', 'accounts.profile'}
REQUIRED_SQLITE_TABLES = {'django_migrations', 'auth_user', 'accounts_profile'}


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


def encrypt_backup_bytes(*, plaintext: bytes) -> bytes:
    """Encrypt backup bytes with AES-256-GCM and prepend format header + random nonce."""
    key = _get_backup_encryption_key()
    nonce = os.urandom(NONCE_SIZE)
    ciphertext = AESGCM(key).encrypt(nonce, plaintext, BACKUP_MAGIC_HEADER)
    return BACKUP_MAGIC_HEADER + nonce + ciphertext


def decrypt_backup_bytes(*, encrypted_bytes: bytes) -> bytes:
    """Verify header and AES-256-GCM tag, returning decrypted backup bytes."""
    min_length = len(BACKUP_MAGIC_HEADER) + NONCE_SIZE + 16
    if len(encrypted_bytes) < min_length or not encrypted_bytes.startswith(BACKUP_MAGIC_HEADER):
        raise ValidationError("ملف النسخة الاحتياطية غير مشفر أو تالف.")

    key = _get_backup_encryption_key()
    nonce_start = len(BACKUP_MAGIC_HEADER)
    nonce_end = nonce_start + NONCE_SIZE
    nonce = encrypted_bytes[nonce_start:nonce_end]
    ciphertext = encrypted_bytes[nonce_end:]
    try:
        return AESGCM(key).decrypt(nonce, ciphertext, BACKUP_MAGIC_HEADER)
    except InvalidTag as exc:
        raise ValidationError("فشل التحقق من سلامة النسخة الاحتياطية: الملف تالف أو تم التلاعب به أو مفتاح التشفير غير مطابق.") from exc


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


def create_database_backup() -> Path:
    """Dump the database to JSON, encrypt with AES-256-GCM, and write to BACKUP_ROOT."""
    buffer = io.StringIO()
    call_command(
        'dumpdata',
        '--natural-foreign',
        '--natural-primary',
        '--indent',
        '2',
        stdout=buffer,
    )
    encrypted_bytes = encrypt_backup_bytes(plaintext=buffer.getvalue().encode('utf-8'))

    backup_path = _next_backup_path(extension='json.enc')
    temp_fd, temp_name = tempfile.mkstemp(dir=str(get_backup_root()), prefix='.tmp_backup_')
    try:
        with os.fdopen(temp_fd, 'wb') as handle:
            handle.write(encrypted_bytes)
        os.chmod(temp_name, 0o640)
        os.replace(temp_name, backup_path)
    except Exception:
        Path(temp_name).unlink(missing_ok=True)
        raise
    return backup_path


def delete_backup_file(filename: str) -> bool:
    backup_path = get_backup_path(filename)
    if backup_path is None:
        return False
    backup_path.unlink()
    return True


def _validate_and_stage_sqlite_payload(*, plaintext: bytes) -> tuple[str, Path]:
    if 'sqlite' not in settings.DATABASES['default']['ENGINE']:
        raise ValidationError("لا يمكن استعادة نسخة SQLite على محرك قاعدة البيانات الحالي.")

    temp_fd, temp_name = tempfile.mkstemp(suffix='.sqlite3', prefix='restore_val_')
    temp_path = Path(temp_name)
    try:
        with os.fdopen(temp_fd, 'wb') as handle:
            handle.write(plaintext)
        os.chmod(temp_path, 0o600)

        conn = sqlite3.connect(f'file:{temp_path}?mode=ro', uri=True)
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
        temp_path.unlink(missing_ok=True)
        raise ValidationError("ملف SQLite المفكوك تالف أو غير صالح.") from exc
    except Exception:
        temp_path.unlink(missing_ok=True)
        raise
    return 'sqlite', temp_path


def _validate_and_stage_json_payload(*, plaintext: bytes) -> tuple[str, Path]:
    try:
        text = plaintext.decode('utf-8')
        parsed = json.loads(text)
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

    temp_fd, temp_name = tempfile.mkstemp(suffix='.json', prefix='restore_val_')
    temp_path = Path(temp_name)
    try:
        with os.fdopen(temp_fd, 'w', encoding='utf-8') as handle:
            handle.write(text)
        os.chmod(temp_path, 0o600)

        with temp_path.open('r', encoding='utf-8') as handle:
            list(serializers.deserialize('json', handle))
    except Exception as exc:
        temp_path.unlink(missing_ok=True)
        if isinstance(exc, ValidationError):
            raise
        raise ValidationError("تعذر قراءة بيانات النسخة الاحتياطية؛ المخطط غير متوافق أو تالف.") from exc

    return 'json', temp_path


def validate_and_stage_backup_payload(*, plaintext: bytes) -> tuple[str, Path]:
    """Validate decrypted backup bytes in a secure temporary file before touching the live DB."""
    if not plaintext or not plaintext.strip():
        raise ValidationError("النسخة الاحتياطية فارغة.")
    if plaintext.startswith(b'SQLite format 3\x00'):
        return _validate_and_stage_sqlite_payload(plaintext=plaintext)
    return _validate_and_stage_json_payload(plaintext=plaintext)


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

    raise ValidationError("نوع النسخة الاحتياطية غير مدعوم للاستعادة.")
