import base64
import hashlib
import json
import os
from datetime import datetime, timedelta, timezone as dt_timezone
from typing import Any
from uuid import UUID

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction

from .models import ActiveLicense, LicenseRequest, SystemIntegrity
from .selectors import get_active_license
from .system_init import (
    generate_encryption_keypair,
    get_secure_storage_paths,
    validate_system_clock_state,
)

LICENSE_STATUS_CACHE_KEY = 'licensing:system_status:valid'
LICENSE_STATUS_CACHE_TIMEOUT = 7200

LICENSE_REQUEST_DURATION_DAYS = {
    LicenseRequest.LICENSE_TRIAL: 30,
    LicenseRequest.LICENSE_WEEKLY: 7,
    LicenseRequest.LICENSE_MONTHLY: 30,
    LicenseRequest.LICENSE_3_MONTHS: 90,
    LicenseRequest.LICENSE_6_MONTHS: 180,
    LicenseRequest.LICENSE_YEARLY: 365,
    LicenseRequest.LICENSE_LIFETIME: 3650,
}


def get_server_public_key_pem() -> str:
    """Return the server public key PEM, generating the keypair if absent."""
    key_paths = get_secure_storage_paths()
    if key_paths['public_key_path'].exists():
        return key_paths['public_key_path'].read_text(encoding='utf-8')
    key_material = generate_encryption_keypair()
    return key_material['public_key'].decode('utf-8')


def build_request_payload(
    *,
    record: SystemIntegrity,
    request_type: str,
    organization_name: str = '',
) -> dict[str, Any]:
    """Construct and hash a license request payload for the active system."""
    if record is None:
        raise ValueError('لا يوجد سجل نظام نشط لاستحداث طلب الترخيص.')

    request_payload: dict[str, Any] = {
        'system_id': str(record.system_id),
        'server_fingerprint': record.fingerprint,
        'license_type': request_type,
        'requested_at': datetime.now(dt_timezone.utc).isoformat(),
        'server_public_key': get_server_public_key_pem().strip(),
    }
    if organization_name:
        request_payload['organization_name'] = organization_name

    request_hash = hashlib.sha256(
        json.dumps(request_payload, sort_keys=True, separators=(',', ':')).encode('utf-8')
    ).hexdigest()
    request_payload['request_hash'] = request_hash
    return request_payload


def encrypt_payload_for_vendor(*, payload: dict[str, Any]) -> dict[str, Any]:
    """Encrypt a license request payload with the configured developer public key."""
    vendor_key_text = (settings.DEVELOPER_PUBLIC_KEY or '').strip()
    if not vendor_key_text:
        return {'format': 'plain_json', 'payload': payload}

    try:
        public_key = serialization.load_pem_public_key(vendor_key_text.encode('utf-8'))
        if not hasattr(public_key, 'encrypt'):
            return {'format': 'plain_json', 'payload': payload}

        aes_key = os.urandom(32)
        nonce = os.urandom(12)
        encrypted = AESGCM(aes_key).encrypt(
            nonce,
            json.dumps(payload, ensure_ascii=False, sort_keys=True).encode('utf-8'),
            None,
        )
        wrapped_key = public_key.encrypt(
            aes_key,
            padding.OAEP(
                mgf=padding.MGF1(algorithm=hashes.SHA256()),
                algorithm=hashes.SHA256(),
                label=None,
            ),
        )
        return {
            'format': 'vendor_encrypted',
            'wrapped_key': base64.b64encode(wrapped_key).decode('ascii'),
            'nonce': base64.b64encode(nonce).decode('ascii'),
            'encrypted_data': base64.b64encode(encrypted).decode('ascii'),
            'enc_algorithm': 'RSA-OAEP-AESGCM',
            'vendor_public_key': vendor_key_text,
        }
    except Exception:
        return {'format': 'plain_json', 'payload': payload}


def decrypt_license_payload(*, payload: dict[str, Any]) -> dict[str, Any]:
    """Decrypt an uploaded license bundle using the server private key if encrypted."""
    if not isinstance(payload, dict):
        return payload

    nested_payload = payload.get('payload')
    if isinstance(nested_payload, dict):
        payload = nested_payload

    if payload.get('format') in {'server_encrypted', 'vendor_encrypted'}:
        private_key_path = get_secure_storage_paths()['private_key_path']
        if not private_key_path.exists():
            raise ValueError('لا يوجد مفتاح السيرفر الخاص لتفكيك ملف الترخيص.')
        private_key = serialization.load_pem_private_key(private_key_path.read_bytes(), password=None)

        if 'wrapped_key' in payload and 'encrypted_data' in payload:
            wrapped_key = base64.b64decode(payload['wrapped_key'])
            nonce = base64.b64decode(payload.get('nonce', ''))
            encrypted_data = base64.b64decode(payload['encrypted_data'])
            aes_key = private_key.decrypt(
                wrapped_key,
                padding.OAEP(
                    mgf=padding.MGF1(algorithm=hashes.SHA256()),
                    algorithm=hashes.SHA256(),
                    label=None,
                ),
            )
            return json.loads(AESGCM(aes_key).decrypt(nonce, encrypted_data, None).decode('utf-8'))

        encrypted = base64.b64decode(payload.get('payload', ''))
        decrypted = private_key.decrypt(
            encrypted,
            padding.OAEP(
                mgf=padding.MGF1(algorithm=hashes.SHA256()),
                algorithm=hashes.SHA256(),
                label=None,
            ),
        )
        return json.loads(decrypted.decode('utf-8'))
    return payload


def verify_uploaded_license(*, payload: dict[str, Any]) -> dict[str, Any]:
    """Decrypt (if needed) and verify the developer RSA signature of an uploaded license."""
    payload = decrypt_license_payload(payload=payload)
    public_key_text = (getattr(settings, 'DEVELOPER_PUBLIC_KEY', '') or '').strip()
    if not public_key_text:
        raise ValueError('مفتاح المطور العام غير مُعد في إعدادات النظام.')

    signature_field = 'developer_signature' if 'developer_signature' in payload else 'signature'
    signature = payload.get(signature_field)
    if not signature:
        raise ValueError('ملف الترخيص غير صالح أو تم التلاعب بمحتواه.')

    payload_to_verify = {
        key: value
        for key, value in payload.items()
        if key not in {'signature', 'signature_algorithm', 'developer_signature', 'format', 'payload', 'enc_algorithm'}
    }
    message = json.dumps(payload_to_verify, sort_keys=True, separators=(',', ':')).encode('utf-8')
    signature_bytes = base64.b64decode(signature)
    public_key = serialization.load_pem_public_key(public_key_text.encode('utf-8'))
    public_key.verify(signature_bytes, message, padding.PKCS1v15(), hashes.SHA256())
    return payload_to_verify


@transaction.atomic
def create_license_request_bundle(
    *,
    record: SystemIntegrity,
    request_type: str,
    organization_name: str = '',
) -> tuple[dict[str, Any], str, LicenseRequest]:
    """Create a LicenseRequest row and return the encrypted .licreq bundle and filename."""
    if record is None:
        raise ValueError('لا يوجد سجل نظام نشط لاستحداث طلب الترخيص.')

    locked_record = SystemIntegrity.objects.select_for_update().filter(pk=record.pk).first()
    if locked_record is not None:
        record = locked_record

    if request_type == LicenseRequest.LICENSE_TRIAL and (
        LicenseRequest.objects.select_for_update()
        .filter(hwid_hash=record.fingerprint, request_type=LicenseRequest.LICENSE_TRIAL)
        .exists()
    ):
        raise ValidationError('تم استخدام التجربة المجانية لهذا الجهاز سابقًا، ولا يمكن طلبها مرة أخرى.')

    payload = build_request_payload(
        record=record,
        request_type=request_type,
        organization_name=organization_name,
    )
    encrypted_bundle = encrypt_payload_for_vendor(payload=payload)
    file_name = f"servicing_licreq_{record.system_id}_{request_type}.licreq"

    duration_days = LICENSE_REQUEST_DURATION_DAYS.get(request_type)
    expires_at = (
        datetime.now(dt_timezone.utc) + timedelta(days=duration_days)
        if duration_days is not None
        else None
    )

    try:
        with transaction.atomic():
            license_request = LicenseRequest.objects.create(
                system_id=record.system_id,
                hwid_hash=record.fingerprint,
                request_type=request_type,
                organization_name=organization_name,
                expires_at=expires_at,
                notes='Generated via licensing request flow.',
                is_trial_used=(request_type == LicenseRequest.LICENSE_TRIAL),
            )
    except IntegrityError as exc:
        if request_type == LicenseRequest.LICENSE_TRIAL:
            raise ValidationError(
                'تم استخدام التجربة المجانية لهذا الجهاز سابقًا، ولا يمكن طلبها مرة أخرى.'
            ) from exc
        raise ValidationError('تعذر إنشاء طلب الترخيص بسبب تعارض في البيانات. يرجى المحاولة مرة أخرى.') from exc
    return encrypted_bundle, file_name, license_request


@transaction.atomic
def activate_license_from_payload(
    *,
    payload: dict[str, Any],
) -> tuple[SystemIntegrity, ActiveLicense | None]:
    """Verify an uploaded license payload, activate it in DB, and update status cache."""
    verified_payload = verify_uploaded_license(payload=payload)

    record = (
        SystemIntegrity.objects.select_for_update()
        .filter(is_active=True)
        .order_by('-created_at')
        .first()
    )
    if record is None:
        raise ValueError('لا يوجد سجل نظام نشط لتفعيل الترخيص عليه.')

    system_id = str(record.system_id)
    validate_system_clock_state(system_id, record.fingerprint)
    if verified_payload.get('system_id') != system_id:
        raise ValueError('ملف الترخيص غير مطابق لهذا السيرفر.')

    start_date = datetime.fromisoformat(verified_payload['start_date'])
    if start_date.tzinfo is None:
        start_date = start_date.replace(tzinfo=dt_timezone.utc)
    end_date = datetime.fromisoformat(verified_payload['end_date']) if verified_payload.get('end_date') else None
    if end_date is not None and end_date.tzinfo is None:
        end_date = end_date.replace(tzinfo=dt_timezone.utc)

    if start_date and end_date and end_date < start_date:
        raise ValueError('تاريخ انتهاء الترخيص غير صالح.')
    if end_date and end_date <= datetime.now(dt_timezone.utc):
        raise ValueError('تم انتهاء صلاحية ملف الترخيص.')

    try:
        with transaction.atomic():
            ActiveLicense.objects.select_for_update().update_or_create(
                system_id=record.system_id,
                defaults={
                    'hwid_hash': record.fingerprint,
                    'license_type': verified_payload.get('license_type', LicenseRequest.LICENSE_MONTHLY),
                    'organization_name': verified_payload.get('organization_name', ''),
                    'start_date': start_date,
                    'end_date': end_date,
                    'signature': verified_payload.get('signature', ''),
                    'is_active': True,
                    'raw_payload': verified_payload,
                },
            )
    except IntegrityError as exc:
        raise ValidationError('تعذر تفعيل الترخيص بسبب تفعيل متزامن لنفس النظام. يرجى المحاولة مرة أخرى.') from exc

    cache.set(LICENSE_STATUS_CACHE_KEY, True, timeout=LICENSE_STATUS_CACHE_TIMEOUT)
    active_license = get_active_license(system_id=record.system_id, active_only=False)
    return record, active_license


def deactivate_system_licenses(*, system_id: UUID | str) -> int:
    """Deactivate all active licenses for the given system_id."""
    return ActiveLicense.objects.filter(system_id=system_id, is_active=True).update(is_active=False)
