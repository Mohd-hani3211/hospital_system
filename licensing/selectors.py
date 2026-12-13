from datetime import datetime
from typing import Any
from uuid import UUID

from django.utils import timezone as django_timezone

from .models import ActiveLicense, LicenseRequest, SystemIntegrity
from .system_init import SecurityLicenseException, validate_system_clock_state


def get_active_system_integrity() -> SystemIntegrity | None:
    """Return the latest active SystemIntegrity record, if any."""
    return SystemIntegrity.objects.filter(is_active=True).order_by('-created_at').first()


def get_active_license(
    *,
    system_id: UUID | str,
    active_only: bool = True,
) -> ActiveLicense | None:
    """Return the latest ActiveLicense for the given system_id."""
    queryset = ActiveLicense.objects.filter(system_id=system_id)
    if active_only:
        queryset = queryset.filter(is_active=True)
    return queryset.order_by('-issued_at').first()


def has_used_trial_request(*, hwid_hash: str) -> bool:
    """Return whether a trial license request already exists for the given hardware hash."""
    if not hwid_hash:
        return False
    return LicenseRequest.objects.filter(
        hwid_hash=hwid_hash,
        request_type=LicenseRequest.LICENSE_TRIAL,
    ).exists()


def format_remaining_time(*, seconds_left: float | int | None) -> str:
    """Format remaining license seconds into a human-readable Arabic duration."""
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


def get_license_status_summary(*, now: datetime | None = None) -> dict[str, Any]:
    """Build the licensing status summary for display in the status view."""
    current_time = now or django_timezone.now()
    record = get_active_system_integrity()
    active_license = None
    warning = False
    warning_message = ''
    remaining_text = 'غير متوفر'

    if record is not None:
        try:
            validate_system_clock_state(str(record.system_id), record.fingerprint)
        except SecurityLicenseException:
            active_license = None
            status_valid = False
            warning = True
            warning_message = 'تم اكتشاف تلاعب في وقت النظام، وتم تعطيل الترخيص بسبب تجاوز حدود السلامة المحلية.'
        else:
            active_license = get_active_license(system_id=record.system_id, active_only=True)
            status_valid = bool(
                active_license is not None
                and (active_license.end_date is None or active_license.end_date > current_time)
            )
    else:
        status_valid = False

    if active_license:
        end_date = active_license.end_date or None
        if end_date is not None:
            remaining_seconds = (end_date - current_time).total_seconds()
            remaining_text = format_remaining_time(seconds_left=remaining_seconds)
            warning = remaining_seconds <= (7 * 86400)
            if remaining_seconds <= 0:
                warning_message = 'انتهت صلاحية الترخيص وسيتم حظر الوصول حسب السياسة.'
            elif remaining_seconds <= (7 * 86400):
                warning_message = 'تنبيه: صلاحية الترخيص على وشك الانتهاء خلال 7 أيام.'
        else:
            remaining_text = 'غير محدود'
            warning = False

    show_trial_hint = (
        not has_used_trial_request(hwid_hash=record.fingerprint)
        if record
        else True
    )

    return {
        'license_valid': status_valid,
        'record': record,
        'active_license': active_license,
        'warning': warning,
        'warning_message': warning_message,
        'remaining_text': remaining_text,
        'trial_available': show_trial_hint,
    }
