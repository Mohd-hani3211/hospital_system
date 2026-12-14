import json
import logging

from cryptography.exceptions import InvalidSignature
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.http import HttpResponse
from django.shortcuts import render

from accounts.permissions import require_system_setup_permission
from licensing import selectors, services
from licensing.models import LicenseRequest
from licensing.system_init import SecurityLicenseException

logger = logging.getLogger(__name__)


def _verify_uploaded_license(payload):
    """Compatibility wrapper for existing imports in tests."""
    return services.verify_uploaded_license(payload=payload)


@login_required
def license_status_view(request):
    status_summary = selectors.get_license_status_summary()
    context = {
        **status_summary,
        'support_phone': getattr(settings, 'DEVELOPER_SUPPORT_PHONE', ''),
        'support_email': getattr(settings, 'DEVELOPER_SUPPORT_EMAIL', ''),
        'support_whatsapp': getattr(settings, 'DEVELOPER_SUPPORT_WHATSAPP', ''),
        'page_title': 'حالة الترخيص',
    }
    return render(request, 'licensing/status.html', context)


@login_required
def license_request_view(request):
    require_system_setup_permission(request)
    record = selectors.get_active_system_integrity()
    if record is None:
        messages.error(request, 'لا يوجد سجل نظام رئيسي. قم بتهيئة النظام أولاً.')
        return render(request, 'licensing/request.html', {'record': None, 'page_title': 'طلب ترخيص'})

    trial_exists = selectors.has_used_trial_request(hwid_hash=record.fingerprint)
    context = {
        'record': record,
        'trial_exists': trial_exists,
        'request_types': LicenseRequest.LICENSE_TYPE_CHOICES,
        'support_phone': getattr(settings, 'DEVELOPER_SUPPORT_PHONE', ''),
        'support_email': getattr(settings, 'DEVELOPER_SUPPORT_EMAIL', ''),
        'support_whatsapp': getattr(settings, 'DEVELOPER_SUPPORT_WHATSAPP', ''),
        'page_title': 'طلب ترخيص',
    }

    if request.method == 'POST':
        request_type = request.POST.get('request_type', LicenseRequest.LICENSE_MONTHLY)
        organization_name = request.POST.get('organization_name', '').strip()

        if request_type == LicenseRequest.LICENSE_TRIAL and trial_exists:
            messages.error(request, 'تم استخدام التجربة المجانية لهذا الجهاز سابقًا، ولا يمكن طلبها مرة أخرى.')
            return render(request, 'licensing/request.html', {**context, 'trial_exists': True})

        try:
            encrypted_bundle, file_name, _ = services.create_license_request_bundle(
                record=record,
                request_type=request_type,
                organization_name=organization_name,
            )
        except ValidationError as exc:
            error_message = exc.messages[0] if getattr(exc, 'messages', None) else str(exc)
            messages.error(request, error_message)
            return render(
                request,
                'licensing/request.html',
                {
                    **context,
                    'trial_exists': selectors.has_used_trial_request(hwid_hash=record.fingerprint),
                },
            )

        response = HttpResponse(
            json.dumps(encrypted_bundle, ensure_ascii=False, indent=2),
            content_type='application/octet-stream',
        )
        response['Content-Disposition'] = f'attachment; filename="{file_name}"'
        messages.success(request, 'تم إنشاء ملف طلب الترخيص بنجاح، ويمكنك إرفاقه مع طلب الدعم.')
        return response

    return render(request, 'licensing/request.html', context)


@login_required
def license_activation_view(request):
    require_system_setup_permission(request)
    if request.method == 'POST' and request.FILES.get('license_file'):
        uploaded = request.FILES['license_file']
        content = uploaded.read().decode('utf-8-sig', errors='ignore').strip()

        try:
            payload = json.loads(content)
            record, active_license = services.activate_license_from_payload(payload=payload)
            end_date = active_license.end_date if active_license else None
            messages.success(
                request,
                f'تم تفعيل النظام بنجاح. تاريخ الانتهاء: {end_date.isoformat() if end_date else "غير محدود"}',
            )
            return render(request, 'licensing/activate.html', {
                'page_title': 'تفعيل الترخيص',
                'received_payload': payload,
                'record': record,
                'active_license': active_license,
            })
        except (
            json.JSONDecodeError,
            ValueError,
            TypeError,
            InvalidSignature,
            SecurityLicenseException,
            ValidationError,
        ) as exc:
            logger.warning(
                'License activation rejected (%s) for user=%s: %s',
                type(exc).__name__,
                getattr(request.user, 'username', 'anonymous'),
                exc,
            )
            if isinstance(exc, ValidationError) and getattr(exc, 'messages', None):
                error_message = exc.messages[0]
            else:
                error_message = 'ملف الترخيص غير صالح أو تم التلاعب بمحتواه أو تم تغيير الوقت النظام.'
            messages.error(request, error_message)
            return render(request, 'licensing/activate.html', {
                'page_title': 'تفعيل الترخيص',
                'received_payload': {'raw_content': content},
                'record': selectors.get_active_system_integrity(),
                'upload_error': error_message,
            })

    return render(request, 'licensing/activate.html', {
        'page_title': 'تفعيل الترخيص',
        'record': selectors.get_active_system_integrity(),
    })
