import base64
import hashlib
import json
import os
from datetime import datetime, timedelta, timezone as dt_timezone

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.http import HttpResponse
from django.shortcuts import render
from django.utils import timezone as django_timezone

from accounts.permissions import require_system_setup_permission
from licensing.models import ActiveLicense, LicenseRequest, SystemIntegrity
from licensing.system_init import (
    SecurityLicenseException,
    build_server_fingerprint,
    generate_encryption_keypair,
    get_secure_storage_paths,
    sign_system_payload,
    validate_system_clock_state,
)


def _system_record():
    return SystemIntegrity.objects.filter(is_active=True).order_by('-created_at').first()


def _get_public_key_pem():
    key_paths = get_secure_storage_paths()
    if key_paths['public_key_path'].exists():
        return key_paths['public_key_path'].read_text(encoding='utf-8')
    key_material = generate_encryption_keypair()
    return key_material['public_key'].decode('utf-8')


def _build_request_payload(request_type, organization_name=''):
    record = _system_record()
    if record is None:
        raise ValueError('لا يوجد سجل نظام نشط لاستحداث طلب الترخيص.')

    fingerprint_data = build_server_fingerprint(system_id=str(record.system_id))
    request_payload = {
        'system_id': str(record.system_id),
        'server_fingerprint': fingerprint_data['sha256_fingerprint'],
        'license_type': request_type,
        'requested_at': datetime.now(dt_timezone.utc).isoformat(),
        'server_public_key': _get_public_key_pem().strip(),
    }
    if organization_name:
        request_payload['organization_name'] = organization_name

    request_hash = hashlib.sha256(
        json.dumps(request_payload, sort_keys=True, separators=(',', ':')).encode('utf-8')
    ).hexdigest()
    request_payload['request_hash'] = request_hash
    return request_payload


def _encrypt_for_vendor(payload):
    vendor_key_text = (settings.DEVELOPER_PUBLIC_KEY or '').strip()
    if not vendor_key_text:
        return {'format': 'plain_json', 'payload': payload}

    try:
        public_key = serialization.load_pem_public_key(vendor_key_text.encode('utf-8'))
        if not hasattr(public_key, 'encrypt'):
            return {'format': 'plain_json', 'payload': payload}

        aes_key = os.urandom(32)
        nonce = os.urandom(12)
        encrypted = AESGCM(aes_key).encrypt(nonce, json.dumps(payload, ensure_ascii=False, sort_keys=True).encode('utf-8'), None)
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


def _decrypt_if_needed(payload):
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


def _verify_uploaded_license(payload):
    payload = _decrypt_if_needed(payload)
    public_key_text = (getattr(settings, 'DEVELOPER_PUBLIC_KEY', '') or '').strip()
    if not public_key_text:
        raise ValueError('مفتاح المطور العام غير مُعد في إعدادات النظام.')

    signature_field = 'developer_signature' if 'developer_signature' in payload else 'signature'
    signature = payload.get(signature_field)
    if not signature:
        raise ValueError('ملف الترخيص غير صالح أو تم التلاعب بمحتواه.')

    payload_to_verify = {
        key: value for key, value in payload.items()
        if key not in {'signature', 'signature_algorithm', 'developer_signature', 'format', 'payload', 'enc_algorithm'}
    }
    message = json.dumps(payload_to_verify, sort_keys=True, separators=(',', ':')).encode('utf-8')
    signature_bytes = base64.b64decode(signature)
    public_key = serialization.load_pem_public_key(public_key_text.encode('utf-8'))
    public_key.verify(signature_bytes, message, padding.PKCS1v15(), hashes.SHA256())
    return payload_to_verify


def _format_remaining_time(seconds_left: float | int | None):
    if seconds_left is None:
        return 'غير محدد'

    total_seconds = max(int(seconds_left), 0)
    days, remainder = divmod(total_seconds, 86400)
    hours, remainder = divmod(remainder, 3600)
    minutes, _ = divmod(remainder, 60)

    if days > 0:
        return f'{days} يوم و {hours} ساعة و {minutes} دقيقة'
    if hours > 0:
        return f'{hours} ساعة و {minutes} دقيقة'
    if minutes > 0:
        return f'{minutes} دقيقة'
    return 'أقل من دقيقة'


@login_required
def license_status_view(request):
    record = _system_record()
    active_license = None
    warning = False
    warning_message = ''
    remaining_text = 'غير متوفر'

    if record is not None:
        try:
            validate_system_clock_state(str(record.system_id), build_server_fingerprint(system_id=str(record.system_id))['sha256_fingerprint'])
        except SecurityLicenseException:
            active_license = None
            status_valid = False
            warning = True
            warning_message = 'تم اكتشاف تلاعب في وقت النظام، وتم تعطيل الترخيص بسبب تجاوز حدود السلامة المحلية.'
        else:
            active_license = ActiveLicense.objects.filter(system_id=record.system_id, is_active=True).order_by('-issued_at').first()
            status_valid = bool(active_license is not None and (active_license.end_date is None or active_license.end_date > django_timezone.now()))

    if record is None:
        status_valid = False

    if active_license:
        end_date = active_license.end_date or None
        if end_date is not None:
            remaining_seconds = (end_date - django_timezone.now()).total_seconds()
            remaining_text = _format_remaining_time(remaining_seconds)
            warning = remaining_seconds <= (7 * 86400)
            if remaining_seconds <= 0:
                warning_message = 'انتهت صلاحية الترخيص وسيتم حظر الوصول حسب السياسة.'
            elif remaining_seconds <= (7 * 86400):
                warning_message = 'تنبيه: صلاحية الترخيص على وشك الانتهاء خلال 7 أيام.'
        else:
            remaining_text = 'غير محدود'
            warning = False

    show_trial_hint = not LicenseRequest.objects.filter(
        hwid_hash=build_server_fingerprint(system_id=str(record.system_id))['sha256_fingerprint'] if record else '',
        request_type=LicenseRequest.LICENSE_TRIAL,
    ).exists() if record else True

    context = {
        'license_valid': status_valid,
        'record': record,
        'active_license': active_license,
        'warning': warning,
        'warning_message': warning_message,
        'remaining_text': remaining_text,
        'support_phone': getattr(settings, 'DEVELOPER_SUPPORT_PHONE', ''),
        'support_email': getattr(settings, 'DEVELOPER_SUPPORT_EMAIL', ''),
        'support_whatsapp': getattr(settings, 'DEVELOPER_SUPPORT_WHATSAPP', ''),
        'trial_available': show_trial_hint,
        'page_title': 'حالة الترخيص',
    }
    return render(request, 'licensing/status.html', context)


@login_required
def license_request_view(request):
    require_system_setup_permission(request)
    record = _system_record()
    if record is None:
        messages.error(request, 'لا يوجد سجل نظام رئيسي. قم بتهيئة النظام أولاً.')
        return render(request, 'licensing/request.html', {'record': None, 'page_title': 'طلب ترخيص'})

    hardware_hash = build_server_fingerprint(system_id=str(record.system_id))['sha256_fingerprint']
    trial_exists = LicenseRequest.objects.filter(hwid_hash=hardware_hash, request_type=LicenseRequest.LICENSE_TRIAL).exists()

    if request.method == 'POST':
        request_type = request.POST.get('request_type', LicenseRequest.LICENSE_MONTHLY)
        organization_name = request.POST.get('organization_name', '').strip()

        if request_type == LicenseRequest.LICENSE_TRIAL and trial_exists:
            messages.error(request, 'تم استخدام التجربة المجانية لهذا الجهاز سابقًا، ولا يمكن طلبها مرة أخرى.')
            return render(request, 'licensing/request.html', {'record': record, 'page_title': 'طلب ترخيص', 'trial_exists': True})

        payload = _build_request_payload(request_type=request_type, organization_name=organization_name)
        encrypted_bundle = _encrypt_for_vendor(payload)
        file_name = f"servicing_licreq_{record.system_id}_{request_type}.licreq"
        response = HttpResponse(json.dumps(encrypted_bundle, ensure_ascii=False, indent=2), content_type='application/octet-stream')
        response['Content-Disposition'] = f'attachment; filename="{file_name}"'

        expires_at = None
        if request_type == LicenseRequest.LICENSE_TRIAL:
            expires_at = datetime.now(dt_timezone.utc) + timedelta(days=30)
        elif request_type == LicenseRequest.LICENSE_WEEKLY:
            expires_at = datetime.now(dt_timezone.utc) + timedelta(days=7)
        elif request_type == LicenseRequest.LICENSE_MONTHLY:
            expires_at = datetime.now(dt_timezone.utc) + timedelta(days=30)
        elif request_type == LicenseRequest.LICENSE_3_MONTHS:
            expires_at = datetime.now(dt_timezone.utc) + timedelta(days=90)
        elif request_type == LicenseRequest.LICENSE_6_MONTHS:
            expires_at = datetime.now(dt_timezone.utc) + timedelta(days=180)
        elif request_type == LicenseRequest.LICENSE_YEARLY:
            expires_at = datetime.now(dt_timezone.utc) + timedelta(days=365)
        elif request_type == LicenseRequest.LICENSE_LIFETIME:
            expires_at = datetime.now(dt_timezone.utc) + timedelta(days=3650)

        LicenseRequest.objects.create(
            system_id=record.system_id,
            hwid_hash=hardware_hash,
            request_type=request_type,
            organization_name=organization_name,
            expires_at=expires_at,
            notes='Generated via licensing request flow.',
            is_trial_used=(request_type == LicenseRequest.LICENSE_TRIAL),
        )

        messages.success(request, 'تم إنشاء ملف طلب الترخيص بنجاح، ويمكنك إرفاقه مع طلب الدعم.')
        return response

    context = {
        'record': record,
        'trial_exists': trial_exists,
        'request_types': LicenseRequest.LICENSE_TYPE_CHOICES,
        'support_phone': getattr(settings, 'DEVELOPER_SUPPORT_PHONE', ''),
        'support_email': getattr(settings, 'DEVELOPER_SUPPORT_EMAIL', ''),
        'support_whatsapp': getattr(settings, 'DEVELOPER_SUPPORT_WHATSAPP', ''),
        'page_title': 'طلب ترخيص',
    }
    return render(request, 'licensing/request.html', context)


@login_required
def license_activation_view(request):
    require_system_setup_permission(request)
    if request.method == 'POST' and request.FILES.get('license_file'):
        uploaded = request.FILES['license_file']
        content = uploaded.read().decode('utf-8', errors='ignore')

        try:
            payload = json.loads(content)
            verified_payload = _verify_uploaded_license(payload)

            record = _system_record()
            if record is None:
                raise ValueError('لا يوجد سجل نظام نشط لتفعيل الترخيص عليه.')

            system_id = str(record.system_id)
            current_hwid = build_server_fingerprint(system_id=system_id)['sha256_fingerprint']
            validate_system_clock_state(system_id, current_hwid)
            if verified_payload.get('system_id') != system_id:
                raise ValueError('ملف الترخيص غير مطابق لهذا السيرفر.')
            if verified_payload.get('server_fingerprint') and verified_payload.get('server_fingerprint') != current_hwid:
                raise ValueError('ملف الترخيص غير مطابق لهوية هذا السيرفر.')
            if verified_payload.get('hwid_hash') and verified_payload.get('hwid_hash') != current_hwid:
                raise ValueError('ملف الترخيص غير مطابق لهوية هذا السيرفر.')

            start_date = datetime.fromisoformat(verified_payload['start_date'])
            end_date = datetime.fromisoformat(verified_payload['end_date']) if verified_payload.get('end_date') else None

            if start_date and end_date and end_date < start_date:
                raise ValueError('تاريخ انتهاء الترخيص غير صالح.')
            if end_date and end_date <= datetime.now(dt_timezone.utc):
                raise ValueError('تم انتهاء صلاحية ملف الترخيص.')

            ActiveLicense.objects.update_or_create(
                system_id=record.system_id,
                defaults={
                    'hwid_hash': current_hwid,
                    'license_type': verified_payload.get('license_type', LicenseRequest.LICENSE_MONTHLY),
                    'organization_name': verified_payload.get('organization_name', ''),
                    'start_date': start_date,
                    'end_date': end_date,
                    'signature': verified_payload.get('signature', ''),
                    'is_active': True,
                    'raw_payload': verified_payload,
                },
            )

            cache.set('licensing:system_status:valid', True, timeout=7200)
            messages.success(request, f'تم تفعيل النظام بنجاح. تاريخ الانتهاء: {end_date.isoformat() if end_date else "غير محدود"}')
            return render(request, 'licensing/activate.html', {
                'page_title': 'تفعيل الترخيص',
                'received_payload': payload,
                'record': record,
                'active_license': ActiveLicense.objects.filter(system_id=record.system_id).order_by('-issued_at').first(),
            })
        except (json.JSONDecodeError, ValueError, TypeError, InvalidSignature, SecurityLicenseException):
            messages.error(request, 'ملف الترخيص غير صالح أو تم التلاعب بمحتواه أو تم تغيير الوقت النظام.')
            return render(request, 'licensing/activate.html', {
                'page_title': 'تفعيل الترخيص',
                'received_payload': {'raw_content': content},
                'record': _system_record(),
                'upload_error': 'ملف الترخيص غير صالح أو تم التلاعب بمحتواه أو تم تغيير الوقت النظام.',
            })

    return render(request, 'licensing/activate.html', {
        'page_title': 'تفعيل الترخيص',
        'record': _system_record(),
    })
