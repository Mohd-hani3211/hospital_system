import base64
import contextlib
import fcntl
import hashlib
import json
import os
import platform
import socket
import tempfile
import threading
import uuid
from datetime import datetime, timedelta, timezone as dt_timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, padding, rsa
from django.db import connection


class SecurityLicenseException(RuntimeError):
    """Raised when system identity or license state no longer matches the trusted record."""


def _secure_directory(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)


_CLOCK_LOCKS_GUARD = threading.Lock()
_CLOCK_THREAD_LOCKS: Dict[Path, threading.RLock] = {}
_CLOCK_LOCK_STATE: Dict[Path, list[Any]] = {}


def _safe_write_bytes(path: Path, payload: bytes, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f'.{path.name}.',
        suffix='.tmp',
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, 'wb') as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


@contextlib.contextmanager
def _clock_state_lock(clock_path: Path) -> Iterator[None]:
    """Acquire a re-entrant thread lock and cross-process advisory flock for clock state."""
    lock_path = clock_path.parent / f'{clock_path.name}.lock'
    lock_path.parent.mkdir(parents=True, exist_ok=True)

    with _CLOCK_LOCKS_GUARD:
        rlock = _CLOCK_THREAD_LOCKS.setdefault(lock_path, threading.RLock())

    rlock.acquire()
    try:
        state = _CLOCK_LOCK_STATE.get(lock_path)
        if state is None:
            lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                os.chmod(lock_path, 0o600)
            except OSError:
                pass
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX)
            except Exception:
                os.close(lock_fd)
                raise
            _CLOCK_LOCK_STATE[lock_path] = [lock_fd, 1]
        else:
            state[1] += 1

        try:
            yield
        finally:
            state = _CLOCK_LOCK_STATE[lock_path]
            state[1] -= 1
            if state[1] == 0:
                lock_fd = state[0]
                del _CLOCK_LOCK_STATE[lock_path]
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                finally:
                    os.close(lock_fd)
    finally:
        rlock.release()


def _read_text_candidates(candidates: Iterable[str]) -> str:
    for path in candidates:
        try:
            with open(path, 'r', encoding='utf-8', errors='ignore') as handle:
                value = handle.read().strip()
                if value:
                    return value
        except OSError:
            continue
    return ''


def _collect_linux_identity() -> Dict[str, str]:
    values: Dict[str, str] = {}
    machine_id = _read_text_candidates([
        '/etc/machine-id',
        '/var/lib/dbus/machine-id',
    ])
    if machine_id:
        values['machine_id'] = machine_id

    product_uuid = _read_text_candidates([
        '/sys/class/dmi/id/product_uuid',
        '/sys/devices/virtual/dmi/id/product_uuid',
    ])
    if product_uuid:
        values['product_uuid'] = product_uuid

    bios_uuid = _read_text_candidates([
        '/sys/class/dmi/id/bios_uuid',
    ])
    if bios_uuid:
        values['bios_uuid'] = bios_uuid

    if not values:
        values['fallback'] = socket.gethostname() or 'unknown-host'

    return values


def _collect_windows_identity() -> Dict[str, str]:
    values: Dict[str, str] = {}
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r'SOFTWARE\Microsoft\Cryptography') as key:
            try:
                machine_guid, _ = winreg.QueryValueEx(key, 'MachineGuid')
                values['machine_guid'] = str(machine_guid)
            except FileNotFoundError:
                pass

        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r'SYSTEM\CurrentControlSet\Control\SystemInformation') as key:
            try:
                bios_uuid, _ = winreg.QueryValueEx(key, 'SystemUUID')
                values['bios_uuid'] = str(bios_uuid)
            except FileNotFoundError:
                pass
    except Exception:
        values['fallback'] = socket.gethostname() or 'unknown-host'

    if not values:
        values['fallback'] = socket.gethostname() or 'unknown-host'

    return values


def _collect_hardware_identity() -> Dict[str, str]:
    if platform.system() == 'Linux':
        return _collect_linux_identity()
    if platform.system() == 'Windows':
        return _collect_windows_identity()
    return {'platform': platform.platform(), 'hostname': socket.gethostname() or 'unknown-host'}


def generate_system_id() -> str:
    return str(uuid.uuid4())


def get_secure_storage_paths() -> Dict[str, Path]:
    base_dir = Path(__file__).resolve().parent.parent
    root_dir = Path(os.environ.get('SERVICING_KEY_DIR', str(base_dir / '.secure')))
    key_dir = root_dir / 'keys'
    public_key_path = key_dir / 'public_key.pem'
    private_key_path = key_dir / 'private_key.pem'
    return {
        'root_dir': root_dir,
        'key_dir': key_dir,
        'private_key_path': private_key_path,
        'public_key_path': public_key_path,
    }


def get_clock_state_path(system_id: str | None = None, fingerprint: str | None = None) -> Path:
    root_dir = get_secure_storage_paths()['root_dir']
    identity = str(system_id or 'default-system')
    if fingerprint:
        identity = f'{identity}:{fingerprint}'
    file_name = f'system_clock_state_{hashlib.sha256(identity.encode("utf-8")).hexdigest()[:16]}.json'
    return root_dir / file_name


def _sign_payload(payload: Dict[str, Any], private_key_bytes: bytes) -> str:
    private_key = serialization.load_pem_private_key(private_key_bytes, password=None)
    canonical = json.dumps(payload, sort_keys=True, separators=(',', ':')).encode('utf-8')

    if isinstance(private_key, ed25519.Ed25519PrivateKey):
        signature = private_key.sign(canonical)
    else:
        signature = private_key.sign(canonical, padding.PKCS1v15(), hashes.SHA256())
    return base64.b64encode(signature).decode('ascii')


def _verify_signed_payload(payload: Dict[str, Any], signature: str, public_key_bytes: bytes) -> bool:
    public_key = serialization.load_pem_public_key(public_key_bytes)
    canonical = json.dumps(payload, sort_keys=True, separators=(',', ':')).encode('utf-8')
    signature_bytes = base64.b64decode(signature)

    if isinstance(public_key, ed25519.Ed25519PublicKey):
        public_key.verify(signature_bytes, canonical)
    else:
        public_key.verify(signature_bytes, canonical, padding.PKCS1v15(), hashes.SHA256())
    return True


def write_system_clock_state(system_id: str, fingerprint: str, last_seen: datetime | None = None) -> Dict[str, Any]:
    paths = get_secure_storage_paths()
    _secure_directory(paths['root_dir'])
    _secure_directory(paths['key_dir'])
    if not paths['private_key_path'].exists() or not paths['public_key_path'].exists():
        generate_encryption_keypair(force=True)

    if last_seen is None:
        last_seen = datetime.now(dt_timezone.utc)

    payload = {
        'system_id': str(system_id),
        'fingerprint': str(fingerprint),
        'last_seen_utc': last_seen.astimezone(dt_timezone.utc).isoformat(),
        'state_version': 1,
    }
    payload['signature'] = _sign_payload(payload, paths['private_key_path'].read_bytes())
    clock_path = get_clock_state_path(system_id, fingerprint)
    serialized = json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2).encode('utf-8')
    with _clock_state_lock(clock_path):
        _safe_write_bytes(clock_path, serialized, 0o600)
    return payload


def validate_system_clock_state(system_id: str, fingerprint: str, *, now: datetime | None = None, max_skew_seconds: int = 21600) -> bool:
    current_time = (now or datetime.now(dt_timezone.utc)).astimezone(dt_timezone.utc)
    clock_path = get_clock_state_path(system_id, fingerprint)

    with _clock_state_lock(clock_path):
        if not clock_path.exists():
            write_system_clock_state(system_id, fingerprint, current_time)
            return True

        try:
            state = json.loads(clock_path.read_text(encoding='utf-8'))
        except (TypeError, ValueError, OSError):
            raise SecurityLicenseException('System clock integrity state is corrupted.')

        if state.get('system_id') != str(system_id) or state.get('fingerprint') != str(fingerprint):
            raise SecurityLicenseException('System clock integrity check failed: device identity mismatch.')

        signature = state.get('signature')
        if not signature:
            raise SecurityLicenseException('System clock integrity state is missing a valid signature.')

        public_key_bytes = get_secure_storage_paths()['public_key_path'].read_bytes()
        payload_for_verification = {key: value for key, value in state.items() if key != 'signature'}
        _verify_signed_payload(payload_for_verification, signature, public_key_bytes)

        last_seen = datetime.fromisoformat(state['last_seen_utc']).astimezone(dt_timezone.utc)
        delta_seconds = abs((current_time - last_seen).total_seconds())
        if delta_seconds > max_skew_seconds:
            raise SecurityLicenseException(
                'System time tampering detected. The system clock changed beyond the offline safety limit and the license has been suspended.'
            )

        write_system_clock_state(system_id, fingerprint, current_time)
        return True


def generate_encryption_keypair(force: bool = False) -> Dict[str, Any]:
    paths = get_secure_storage_paths()
    _secure_directory(paths['root_dir'])
    _secure_directory(paths['key_dir'])

    private_path = paths['private_key_path']
    public_path = paths['public_key_path']

    if private_path.exists() and public_path.exists() and not force:
        return {
            'private_key_path': private_path,
            'public_key_path': public_path,
            'private_key': private_path.read_bytes(),
            'public_key': public_path.read_bytes(),
        }

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_key = private_key.public_key()
    private_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    public_pem = public_key.public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )

    _safe_write_bytes(private_path, private_pem, 0o600)
    _safe_write_bytes(public_path, public_pem, 0o600)

    return {
        'private_key_path': private_path,
        'public_key_path': public_path,
        'private_key': private_pem,
        'public_key': public_pem,
    }


def build_server_fingerprint(system_id: str | None = None) -> Dict[str, Any]:
    system_id = system_id or generate_system_id()
    identity = {'mode': 'system_id', 'system_id': system_id}
    payload = {
        'system_id': system_id,
        'hardware_identity': identity,
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(',', ':'))
    fingerprint = hashlib.sha256(canonical.encode('utf-8')).hexdigest()
    return {
        'system_id': system_id,
        'hardware_identity': identity,
        'sha256_fingerprint': fingerprint,
        'fingerprint_payload': payload,
    }


def sign_system_payload(system_id: str, fingerprint: str, private_key_bytes: bytes) -> str:
    private_key = serialization.load_pem_private_key(private_key_bytes, password=None)
    payload = f'{system_id}:{fingerprint}'.encode('utf-8')

    if isinstance(private_key, ed25519.Ed25519PrivateKey):
        signature = private_key.sign(payload)
    else:
        signature = private_key.sign(payload, padding.PKCS1v15(), hashes.SHA256())
    return base64.b64encode(signature).decode('ascii')


def verify_signature(system_id: str, fingerprint: str, signature: str, public_key_bytes: bytes) -> bool:
    try:
        public_key = serialization.load_pem_public_key(public_key_bytes)
        payload = f'{system_id}:{fingerprint}'.encode('utf-8')
        signature_bytes = base64.b64decode(signature)
        if isinstance(public_key, ed25519.Ed25519PublicKey):
            public_key.verify(signature_bytes, payload)
        else:
            public_key.verify(signature_bytes, payload, padding.PKCS1v15(), hashes.SHA256())
        return True
    except (ValueError, TypeError, InvalidSignature) as exc:
        raise SecurityLicenseException('Digital signature verification failed. License integrity invalid.') from exc


def get_system_record_from_db():
    from licensing.models import SystemIntegrity

    return SystemIntegrity.objects.filter(is_active=True).order_by('-created_at').first()


def verify_system_integrity() -> bool:
    try:
        tables = connection.introspection.table_names()
    except Exception:
        return False

    if 'licensing_systemintegrity' not in tables:
        print('System is not initialized. Run: python manage.py init_system')
        raise SecurityLicenseException('System is not initialized. Run python manage.py init_system first.')

    from licensing.models import SystemIntegrity

    record = SystemIntegrity.objects.filter(is_active=True).order_by('-created_at').first()
    if record is None:
        print('System is not initialized. Run: python manage.py init_system')
        raise SecurityLicenseException('System is not initialized. Run python manage.py init_system first.')

    paths = get_secure_storage_paths()
    if not paths['private_key_path'].exists() or not paths['public_key_path'].exists():
        print('Key files are missing. Run: python manage.py init_system')
        raise SecurityLicenseException('Security keys are missing. Run python manage.py init_system first.')

    public_key_bytes = paths['public_key_path'].read_bytes()

    stored_public_key = record.public_key.strip()
    local_public_key = public_key_bytes.decode('utf-8').strip()
    if stored_public_key != local_public_key:
        raise SecurityLicenseException(
            'Public key mismatch detected. Existing system metadata is inconsistent. '
            'Re-run: python manage.py init_system --force'
        )

    verify_signature(str(record.system_id), record.fingerprint, record.signature, public_key_bytes)
    return True


def initialize_system_integrity() -> bool:
    return verify_system_integrity()
