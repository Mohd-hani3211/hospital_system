from datetime import timedelta

from django.contrib import messages
from django.core.cache import cache
from django.shortcuts import redirect
from django.utils import timezone

from licensing.models import ActiveLicense, SystemIntegrity
from licensing.system_init import (
    SecurityLicenseException,
    build_server_fingerprint,
    get_secure_storage_paths,
    validate_system_clock_state,
    verify_signature,
)

EXEMPT_PATH_PREFIXES = (
    '/licensing/status/',
    '/licensing/request/',
    '/licensing/activate/',
    '/accounts/login/',
    '/accounts/logout/',
    '/admin/login/',
    '/static/',
    '/media/',
)


def _license_cache_key():
    return 'licensing:system_status:valid'


def validate_license_state():
    cached_value = cache.get(_license_cache_key())
    if cached_value is not None:
        return bool(cached_value)

    try:
        record = SystemIntegrity.objects.filter(is_active=True).order_by('-created_at').first()
        if record is None:
            raise SecurityLicenseException('System is not initialized.')

        key_paths = get_secure_storage_paths()
        if not key_paths['private_key_path'].exists() or not key_paths['public_key_path'].exists():
            raise SecurityLicenseException('System keys are missing.')

        current_fingerprint = build_server_fingerprint(system_id=str(record.system_id))
        if record.fingerprint != current_fingerprint['sha256_fingerprint']:
            raise SecurityLicenseException('Hardware fingerprint mismatch.')

        public_key_bytes = key_paths['public_key_path'].read_bytes()
        local_public_key = public_key_bytes.decode('utf-8').strip()
        if record.public_key.strip() != local_public_key:
            raise SecurityLicenseException('Public key mismatch.')

        verify_signature(str(record.system_id), record.fingerprint, record.signature, public_key_bytes)
        validate_system_clock_state(str(record.system_id), record.fingerprint)

        active_license = ActiveLicense.objects.filter(system_id=record.system_id, is_active=True).order_by('-issued_at').first()
        if active_license is None:
            raise SecurityLicenseException('No active license found.')
        if active_license.end_date and timezone.now() >= active_license.end_date:
            raise SecurityLicenseException('License expired.')

        cache.set(_license_cache_key(), True, timeout=7200)
        return True
    except (SecurityLicenseException, ValueError, TypeError):
        try:
            record = SystemIntegrity.objects.filter(is_active=True).order_by('-created_at').first()
            if record is not None:
                ActiveLicense.objects.filter(system_id=record.system_id, is_active=True).update(is_active=False)
        except Exception:
            pass
        cache.set(_license_cache_key(), False, timeout=7200)
        return False


class LicenseCheckMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        path = request.path
        if any(path.startswith(prefix) for prefix in EXEMPT_PATH_PREFIXES):
            return self.get_response(request)

        if not getattr(request, 'user', None) or not request.user.is_authenticated:
            return self.get_response(request)

        if not validate_license_state():
            messages.error(request, 'النظام غير مرخص أو انتهت صلاحيته. الرجاء مراجعة صفحة حالة الترخيص.')
            return redirect('licensing_status')

        return self.get_response(request)
