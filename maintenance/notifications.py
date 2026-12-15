from django.conf import settings
from django.contrib.auth.models import User
from django.db import connection, transaction
from django.db.models import Q
from django.urls import reverse

from accounts.models import JobTitlePermission
from .access import user_can_view_complete_report, user_can_view_spare_part_request
from .models import Notification


PERMISSION_ALIASES = {
    'can_accept_maintenance_request': 'can_approve_maintenance',
    'can_approve_spare_part_request': ('can_approve_store_requisition', 'can_approve_purchase_order'),
    'can_approve_complete_report': 'can_approve_achievement_report',
    'can_issue_from_stor': 'can_issue_from_store',
}


def maintenance_detail_url(maintenance_request):
    if not maintenance_request:
        return ''
    return reverse('request_maintenance_details', kwargs={'pk': maintenance_request.pk})


def _permission_fields(permission_codename):
    mapped = PERMISSION_ALIASES.get(permission_codename, permission_codename)
    if isinstance(mapped, (tuple, list)):
        return tuple(mapped)
    return (mapped,)


def get_users_with_permission(permission_codename):
    fields = _permission_fields(permission_codename)
    query = Q()
    for field in fields:
        query |= Q(**{f'profile__job_title__permissions__{field}': True})

    role_users = User.objects.filter(is_active=True).filter(query)
    auth_users = User.objects.filter(is_active=True).filter(
        Q(user_permissions__codename=permission_codename)
        | Q(groups__permissions__codename=permission_codename)
        | Q(is_superuser=True)
    )
    return (role_users | auth_users).distinct()


def _default_url(maintenance_request=None, spare_part_request=None, complete_report=None):
    if maintenance_request:
        return maintenance_detail_url(maintenance_request)
    if spare_part_request:
        return maintenance_detail_url(spare_part_request.maintenance_request)
    if complete_report:
        return maintenance_detail_url(complete_report.maintenance_request)
    return reverse('notifications_list')


def create_notification(
    recipient,
    title,
    message,
    notification_type='general',
    maintenance_request=None,
    spare_part_request=None,
    complete_report=None,
    url=None,
    deduplicate=True,
):
    if not recipient:
        return None

    url = url or _default_url(maintenance_request, spare_part_request, complete_report)
    if deduplicate:
        duplicate_qs = Notification.objects.filter(
            recipient=recipient,
            notification_type=notification_type,
            related_maintenance_request=maintenance_request,
            related_spare_part_request=spare_part_request,
            related_complete_report=complete_report,
            is_read=False,
        )
        if duplicate_qs.exists():
            return None

    return Notification.objects.create(
        recipient=recipient,
        title=title,
        message=message,
        notification_type=notification_type,
        related_maintenance_request=maintenance_request,
        related_spare_part_request=spare_part_request,
        related_complete_report=complete_report,
        url=url,
    )


def notify_users(
    users,
    title,
    message,
    notification_type='general',
    maintenance_request=None,
    spare_part_request=None,
    complete_report=None,
    url=None,
    deduplicate=True,
):
    unique_users = []
    seen_ids = set()
    for user in users or ():
        user_id = getattr(user, 'pk', None)
        if not user_id or user_id in seen_ids:
            continue
        seen_ids.add(user_id)
        unique_users.append(user)

    if not unique_users:
        return []

    resolved_url = url or _default_url(maintenance_request, spare_part_request, complete_report)
    user_ids = [user.pk for user in unique_users]

    def _dispatch_notifications():
        if deduplicate:
            existing_recipient_ids = set(
                Notification.objects.filter(
                    recipient_id__in=user_ids,
                    notification_type=notification_type,
                    related_maintenance_request=maintenance_request,
                    related_spare_part_request=spare_part_request,
                    related_complete_report=complete_report,
                    is_read=False,
                ).values_list('recipient_id', flat=True)
            )
            recipients_to_notify = [user for user in unique_users if user.pk not in existing_recipient_ids]
        else:
            recipients_to_notify = unique_users

        if not recipients_to_notify:
            return []

        notifications = [
            Notification(
                recipient=user,
                title=title,
                message=message,
                notification_type=notification_type,
                related_maintenance_request=maintenance_request,
                related_spare_part_request=spare_part_request,
                related_complete_report=complete_report,
                url=resolved_url,
            )
            for user in recipients_to_notify
        ]
        return Notification.objects.bulk_create(notifications)

    if connection.in_atomic_block and not getattr(settings, 'RUNNING_TESTS', False):
        transaction.on_commit(_dispatch_notifications)
        return []
    return _dispatch_notifications()


def _user_display_name(user):
    return user.get_full_name() or user.username


def _active_users_with_job_title(job_title):
    if not job_title:
        return User.objects.none()
    return User.objects.filter(
        is_active=True,
        profile__job_title=job_title,
    ).select_related('profile', 'profile__job_title').distinct()


def notify_delegated_spare_part_approval(spare_part_request, approval):
    if not approval or approval.approval_mode != 'delegated' or not approval.required_job_title_id:
        return []

    approver_name = _user_display_name(approval.approver)
    if spare_part_request.order_kind == 'store_requisition':
        workflow_title = 'تعميد طلب صرف قطع الغيار'
        message = f"قام {approver_name} بتعميد طلب صرف قطع الغيار رقم #{spare_part_request.pk} نيابة عنك."
    else:
        workflow_title = 'تعميد طلب شراء قطع الغيار'
        message = f"قام {approver_name} بتعميد طلب شراء قطع الغيار رقم #{spare_part_request.pk} نيابة عنك."

    recipients = [
        user for user in _active_users_with_job_title(approval.required_job_title)
        if user.pk != approval.approver_id and user_can_view_spare_part_request(user, spare_part_request)
    ]
    return notify_users(
        recipients,
        f"{workflow_title} #{spare_part_request.pk}",
        message,
        'general',
        spare_part_request=spare_part_request,
        url=maintenance_detail_url(spare_part_request.maintenance_request),
        deduplicate=False,
    )


def notify_delegated_complete_report_approval(report, approval):
    if not approval or approval.approval_mode != 'delegated' or not approval.required_job_title_id:
        return []

    approver_name = _user_display_name(approval.approver)
    recipients = [
        user for user in _active_users_with_job_title(approval.required_job_title)
        if user.pk != approval.approver_id and user_can_view_complete_report(user, report)
    ]
    return notify_users(
        recipients,
        f"تعميد تقرير الإنجاز #{report.pk}",
        f"قام {approver_name} بتعميد تقرير الإنجاز رقم #{report.pk} نيابة عنك.",
        'general',
        maintenance_request=report.maintenance_request,
        complete_report=report,
        url=maintenance_detail_url(report.maintenance_request),
        deduplicate=False,
    )


def notify_maintenance_needs_acceptance(maintenance_request):
    notify_users(
        get_users_with_permission('can_approve_maintenance'),
        "طلب صيانة جديد يحتاج معالجة",
        f"تم إنشاء طلب صيانة جديد رقم {maintenance_request.pk} ويحتاج قبول الطلب وتكليف مهندس.",
        'maintenance_needs_acceptance',
        maintenance_request=maintenance_request,
    )


def notify_maintenance_assigned(maintenance_request):
    engineer = maintenance_request.assigned_technician
    if engineer and engineer.user_id:
        create_notification(
            engineer.user,
            f"تم تعيينك على طلب صيانة #{maintenance_request.pk}",
            f"تم تعيينك على طلب صيانة رقم {maintenance_request.pk}.",
            'maintenance_assigned',
            maintenance_request=maintenance_request,
        )


def notify_maintenance_rejected(maintenance_request):
    create_notification(
        maintenance_request.requester,
        f"تم رفض طلب الصيانة #{maintenance_request.pk}",
        f"تم رفض طلب الصيانة رقم {maintenance_request.pk}.",
        'maintenance_rejected',
        maintenance_request=maintenance_request,
    )


def notify_assignment_rejected(maintenance_request, engineer_user):
    engineer_name = engineer_user.get_full_name() or engineer_user.username
    notify_users(
        get_users_with_permission('can_approve_maintenance'),
        f"رفض تكليف طلب صيانة #{maintenance_request.pk}",
        f"المهندس {engineer_name} رفض التكليف على طلب الصيانة رقم {maintenance_request.pk} ويحتاج إعادة تعيين.",
        'assignment_rejected',
        maintenance_request=maintenance_request,
    )


def notify_maintenance_completed(maintenance_request):
    recipients = []
    if maintenance_request.requester_id:
        recipients.append(maintenance_request.requester)
    if maintenance_request.assigned_technician and maintenance_request.assigned_technician.user_id:
        recipients.append(maintenance_request.assigned_technician.user)
    notify_users(
        {user for user in recipients if user},
        f"اكتمل طلب الصيانة #{maintenance_request.pk}",
        f"تم إكمال طلب الصيانة رقم {maintenance_request.pk}.",
        'maintenance_completed',
        maintenance_request=maintenance_request,
    )


def notify_spare_part_needs_approval(spare_part_request):
    permission = (
        'can_approve_purchase_order'
        if spare_part_request.order_kind == 'purchase_requisition'
        else 'can_approve_store_requisition'
    )
    notify_users(
        get_users_with_permission(permission),
        f"طلب قطع غيار يحتاج تعميد #{spare_part_request.pk}",
        f"يوجد طلب قطع غيار رقم {spare_part_request.pk} يحتاج تعميدك.",
        'spare_part_needs_approval',
        spare_part_request=spare_part_request,
    )


def notify_spare_part_rejected(spare_part_request):
    engineer = spare_part_request.engineer
    reason = spare_part_request.rejected_reason or spare_part_request.cause or 'غير محدد'
    if engineer and engineer.user_id:
        create_notification(
            engineer.user,
            f"تم رفض طلب قطع الغيار #{spare_part_request.pk}",
            f"تم رفض طلب قطع الغيار رقم {spare_part_request.pk}. السبب: {reason}",
            'spare_part_rejected',
            spare_part_request=spare_part_request,
        )


def notify_spare_part_purchase_ready(spare_part_request):
    notify_users(
        get_users_with_permission('can_issue_from_store'),
        f"طلب قطع غيار بانتظار التوفير #{spare_part_request.pk}",
        f"طلب قطع الغيار رقم {spare_part_request.pk} تم تعميده وينتظر توفير القطع.",
        'spare_part_purchase_ready',
        spare_part_request=spare_part_request,
    )


def notify_spare_part_ready_to_issue(spare_part_request):
    notify_users(
        get_users_with_permission('can_issue_from_store'),
        f"طلب قطع غيار جاهز للصرف #{spare_part_request.pk}",
        f"طلب قطع الغيار رقم {spare_part_request.pk} جاهز للصرف من المخزن.",
        'spare_part_ready_to_issue',
        spare_part_request=spare_part_request,
    )


def notify_spare_part_waiting_confirmation(spare_part_request):
    engineer = spare_part_request.engineer
    if engineer and engineer.user_id:
        create_notification(
            engineer.user,
            f"طلب قطع غيار ينتظر تأكيدك #{spare_part_request.pk}",
            f"طلب قطع الغيار رقم {spare_part_request.pk} ينتظر تأكيد استلامك/صرفك للقطع.",
            'spare_part_waiting_confirmation',
            spare_part_request=spare_part_request,
        )


def notify_spare_part_issued(spare_part_request):
    engineer = spare_part_request.engineer
    if engineer and engineer.user_id:
        create_notification(
            engineer.user,
            f"تم صرف قطع الغيار #{spare_part_request.pk}",
            f"تم تأكيد صرف قطع الغيار لطلب رقم {spare_part_request.pk}.",
            'spare_part_issued',
            spare_part_request=spare_part_request,
        )


def notify_complete_report_needs_approval(report):
    notify_users(
        get_users_with_permission('can_approve_achievement_report'),
        f"تقرير إنجاز يحتاج تعميد #{report.pk}",
        f"يوجد تقرير إنجاز رقم {report.pk} يحتاج تعميدك.",
        'complete_report_needs_approval',
        complete_report=report,
    )


def notify_complete_report_rejected(report):
    engineer = report.maintenance_request.assigned_technician
    reason = report.rejected_reason or report.cause or 'غير محدد'
    if engineer and engineer.user_id:
        create_notification(
            engineer.user,
            f"تم رفض تقرير الإنجاز #{report.pk}",
            f"تم رفض تقرير الإنجاز رقم {report.pk}. السبب: {reason}",
            'complete_report_rejected',
            complete_report=report,
        )


def notify_complete_report_accepted(report):
    maintenance_request = report.maintenance_request
    recipients = []
    if maintenance_request.requester_id:
        recipients.append(maintenance_request.requester)
    if maintenance_request.assigned_technician and maintenance_request.assigned_technician.user_id:
        recipients.append(maintenance_request.assigned_technician.user)
    notify_users(
        {user for user in recipients if user},
        f"تم اعتماد تقرير الإنجاز #{report.pk}",
        f"تم اعتماد تقرير الإنجاز وإكمال طلب الصيانة رقم {maintenance_request.pk}.",
        'maintenance_completed',
        complete_report=report,
        maintenance_request=maintenance_request,
    )
