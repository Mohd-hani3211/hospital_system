from django.contrib import messages
from django.core.cache import cache
from django.shortcuts import redirect
from django.utils import timezone

from licensing.selectors import get_active_license, get_active_system_integrity
from licensing.services import (
    LICENSE_STATUS_CACHE_KEY,
    LICENSE_STATUS_CACHE_TIMEOUT,
    deactivate_system_licenses,
)
from licensing.system_init import (
    SecurityLicenseException,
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
    '/static/pwa/',
    '/media/',
    '/manifest.webmanifest',
    '/sw.js',
    '/offline/',
)


LICENSE_EXPIRES_CACHE_KEY = 'licensing:system_status:expires_at'


def _license_cache_key():
    return LICENSE_STATUS_CACHE_KEY


def _license_expires_cache_key():
    return LICENSE_EXPIRES_CACHE_KEY


def validate_license_state():
    cached_value = cache.get(_license_cache_key())
    if cached_value is not None:
        if bool(cached_value):
            cached_expires_at = cache.get(_license_expires_cache_key())
            if cached_expires_at is not None and timezone.now().timestamp() >= float(cached_expires_at):
                cache.delete(_license_cache_key())
                cache.delete(_license_expires_cache_key())
            else:
                return True
        else:
            return False

    try:
        record = get_active_system_integrity()
        if record is None:
            raise SecurityLicenseException('System is not initialized.')

        key_paths = get_secure_storage_paths()
        if not key_paths['private_key_path'].exists() or not key_paths['public_key_path'].exists():
            raise SecurityLicenseException('System keys are missing.')

        public_key_bytes = key_paths['public_key_path'].read_bytes()
        local_public_key = public_key_bytes.decode('utf-8').strip()
        if record.public_key.strip() != local_public_key:
            raise SecurityLicenseException('Public key mismatch.')

        verify_signature(str(record.system_id), record.fingerprint, record.signature, public_key_bytes)
        validate_system_clock_state(str(record.system_id), record.fingerprint)

        active_license = get_active_license(system_id=record.system_id, active_only=True)
        if active_license is None:
            raise SecurityLicenseException('No active license found.')
        now = timezone.now()
        if active_license.end_date and now >= active_license.end_date:
            raise SecurityLicenseException('License expired.')

        if active_license.end_date is not None:
            seconds_until_expiry = (active_license.end_date - now).total_seconds()
            cache_ttl = min(LICENSE_STATUS_CACHE_TIMEOUT, max(1, int(seconds_until_expiry)))
            cache.set(_license_cache_key(), True, timeout=cache_ttl)
            cache.set(_license_expires_cache_key(), active_license.end_date.timestamp(), timeout=cache_ttl)
        else:
            cache.delete(_license_expires_cache_key())
            cache.set(_license_cache_key(), True, timeout=LICENSE_STATUS_CACHE_TIMEOUT)
        return True
    except (SecurityLicenseException, ValueError, TypeError):
        try:
            record = get_active_system_integrity()
            if record is not None:
                deactivate_system_licenses(system_id=record.system_id)
        except Exception:
            pass
        cache.delete(_license_expires_cache_key())
        cache.set(_license_cache_key(), False, timeout=LICENSE_STATUS_CACHE_TIMEOUT)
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
