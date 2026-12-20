from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.core.cache import cache
from django.http import HttpResponse, HttpResponseBadRequest, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse, reverse_lazy
from django.views import View
from django.views.decorators.http import require_POST
from django.views.generic import CreateView, DeleteView, DetailView, ListView, TemplateView, UpdateView

from . import selectors, services
from .idempotency import (
    InvalidIdempotencyKey,
    begin_idempotency,
    build_idempotency_cache_key,
    complete_idempotency,
    release_idempotency,
    replay_idempotency_response,
)
from Servicing.http_cache import (
    apply_partial_conditional_response,
    build_strong_etag,
)
from .forms import MaintenanceRequestForm, SparePartRequestForm, SparePartsFormSet
from .models import MaintenanceRequest, SparePartRequest
from .selectors import (
    ACTIVE_MAINTENANCE_STATUSES,
    ACTIVE_SPARE_PART_STATUSES,
    APPROVAL_CONFIRMATION_WORKFLOW_LABELS,
    APPROVAL_MODE_DELEGATED,
    APPROVAL_MODE_NORMAL,
    APPROVAL_PROGRESS_LABELS,
    APPROVAL_TRACKING_LABELS,
    FINAL_MAINTENANCE_STATUSES,
    FINAL_SPARE_PART_STATUSES,
    MAINTENANCE_HISTORY_SORT_LABELS,
    MAINTENANCE_HISTORY_SORT_OPTIONS,
    MAINTENANCE_REPORT_WAITING_STATUS,
    MAINTENANCE_SORT_LABELS,
    MAINTENANCE_SORT_OPTIONS,
    REPORT_WAITING_STATUS,
    SPARE_PART_APPROVAL_WORKFLOWS,
    SPARE_PART_HISTORY_SORT_LABELS,
    SPARE_PART_HISTORY_SORT_OPTIONS,
    SPARE_PART_SORT_LABELS,
    SPARE_PART_SORT_OPTIONS,
    SPARE_PART_WAITING_STATUS,
    VALID_APPROVAL_MODES,
)


# ---------------------------------------------------------------------------
# Compatibility wrappers for external callers & tests
# ---------------------------------------------------------------------------


def get_profile(user):
    return selectors.get_profile(user=user)


def get_permissions(user):
    return selectors.get_permissions(user=user)


def get_workflow_max_order(workflow_type):
    return selectors.get_workflow_max_order(workflow_type=workflow_type)


def get_next_approval_level(workflow_type, current_order):
    return selectors.get_next_approval_level(
        workflow_type=workflow_type,
        current_order=current_order,
    )


def is_workflow_complete(current_order, workflow_type):
    return selectors.is_workflow_complete(
        current_order=current_order,
        workflow_type=workflow_type,
    )


def approval_progress_percent(current_order, workflow_type):
    return selectors.approval_progress_percent(
        current_order=current_order,
        workflow_type=workflow_type,
    )


def build_card_approval_summary(
    workflow_type,
    current_order,
    is_waiting_for_approval,
    employee_cache=None,
):
    return selectors.build_card_approval_summary(
        workflow_type=workflow_type,
        current_order=current_order,
        is_waiting_for_approval=is_waiting_for_approval,
        employee_cache=employee_cache,
    )


def build_spare_part_card_summary(spare_request, employee_cache=None):
    return selectors.build_spare_part_card_summary(
        spare_request=spare_request,
        employee_cache=employee_cache,
    )


def build_report_card_summary(report, employee_cache=None):
    return selectors.build_report_card_summary(
        report=report,
        employee_cache=employee_cache,
    )


def resolve_approval_level_authorization(permissions, approval_level, requested_mode=None):
    return selectors.resolve_approval_level_authorization(
        permissions=permissions,
        approval_level=approval_level,
        requested_mode=requested_mode,
    )


def can_approve_level(permissions, approval_level):
    return selectors.can_approve_level(
        permissions=permissions,
        approval_level=approval_level,
    )


def approval_record_metadata(authorization):
    return selectors.approval_record_metadata(authorization=authorization)


def get_approval_authorization(current_order, permissions, workflow_type):
    return selectors.get_approval_authorization(
        current_order=current_order,
        permissions=permissions,
        workflow_type=workflow_type,
    )


def get_spare_part_approval_settings(spare_part_request, permissions=None):
    return selectors.get_spare_part_approval_settings(
        spare_part_request=spare_part_request,
        permissions=permissions,
    )


def build_approval_tracking_section(
    workflow_type,
    subject,
    subject_label,
    current_order,
    is_waiting_for_approval,
):
    return selectors.build_approval_tracking_section(
        workflow_type=workflow_type,
        subject=subject,
        subject_label=subject_label,
        current_order=current_order,
        is_waiting_for_approval=is_waiting_for_approval,
    )


def build_maintenance_approval_tracking_sections(
    _maintenance_request,
    spare_part_requests,
    latest_report,
):
    return selectors.build_maintenance_approval_tracking_sections(
        maintenance_request=_maintenance_request,
        spare_part_requests=spare_part_requests,
        latest_report=latest_report,
    )


def can_user_approve_spare_part_request(spare_part_request, permissions):
    return selectors.can_user_approve_spare_part_request(
        spare_part_request=spare_part_request,
        permissions=permissions,
    )


def can_user_approve_complete_report(report, permissions):
    return selectors.can_user_approve_complete_report(
        report=report,
        permissions=permissions,
    )


def get_pending_maintenance_actions_count(user):
    return selectors.get_pending_maintenance_actions_count(user=user)


def get_pending_spare_part_actions_count(user):
    return selectors.get_pending_spare_part_actions_count(user=user)


def spare_part_approval_titles(order_kind):
    return selectors.spare_part_approval_titles(order_kind=order_kind)


# ---------------------------------------------------------------------------
# HTTP / UI / form helpers
# ---------------------------------------------------------------------------


def maintenance_navigation_context(
    current_label,
    parent_label=None,
    parent_url_name=None,
    show_back_button=False,
    back_url_name=None,
    back_url_kwargs=None,
):
    if current_label == 'لوحة التحكم' and not parent_label:
        breadcrumbs = [{'label': 'لوحة التحكم'}]
    else:
        breadcrumbs = [{'label': 'لوحة التحكم', 'url': reverse('home_redirect')}]
    if parent_label:
        breadcrumbs.append({
            'label': parent_label,
            'url': reverse(parent_url_name) if parent_url_name else None,
        })
    breadcrumbs.append({'label': current_label})
    context = {'breadcrumbs': breadcrumbs}
    if show_back_button:
        context['show_back_button'] = True
        if back_url_name:
            context['back_url'] = reverse(back_url_name, kwargs=back_url_kwargs or {})
    return context


def _require_permission(request, permission_name, message):
    user_perms = selectors.get_permissions(user=request.user)
    if user_perms is None:
        raise PermissionDenied("لا توجد صلاحيات مرتبطة بحسابك. الرجاء التواصل مع مدير النظام.")
    if not getattr(user_perms, permission_name, False):
        raise PermissionDenied(message)
    return user_perms


def _require_pending_status(
    obj,
    message="لا يمكن تعديل أو حذف هذا العنصر لأنه لم يعد في حالة الانتظار.",
):
    if obj.status != 'pending':
        raise PermissionDenied(message)


def _require_spare_part_pending_status(obj):
    if obj.status not in (SPARE_PART_WAITING_STATUS, 'rejected'):
        raise PermissionDenied("لا يمكن تعديل أو حذف طلب قطع الغيار لأنه لم يعد في حالة الانتظار.")


def _query_string_without(params, *keys):
    query = params.copy()
    for key in keys:
        query.pop(key, None)
    query.pop('page', None)
    return query.urlencode()


def _choice_label(choices, value):
    return dict(choices).get(value, value)


def _validation_error_text(error):
    if isinstance(error, ValidationError):
        if hasattr(error, 'error_dict'):
            for field_messages in error.message_dict.values():
                if field_messages:
                    return field_messages[0]
        if hasattr(error, 'messages') and error.messages:
            return error.messages[0]
    return str(error)


def _attach_validation_error_to_form(form, error, *, skip_fields=()):
    if hasattr(error, 'error_dict'):
        for field, field_messages in error.message_dict.items():
            if field in skip_fields:
                continue
            target_field = field if field in form.fields else None
            for msg in field_messages:
                form.add_error(target_field, msg)
        return
    for msg in error.messages:
        form.add_error(None, msg)


def _request_is_ajax(request):
    return (
        request.headers.get('X-Requested-With') == 'XMLHttpRequest'
        or 'application/json' in request.headers.get('Accept', '')
    )


def _begin_mutation_idempotency(
    request,
    *,
    route,
    object_id,
    action_mode='',
):
    raw_key = request.headers.get('X-Idempotency-Key') or request.POST.get('_idempotency_key')
    if not raw_key:
        return None, None
    try:
        cache_key = build_idempotency_cache_key(
            route=route,
            user_id=request.user.pk,
            object_id=object_id,
            idempotency_key=raw_key,
            action_mode=action_mode,
        )
    except InvalidIdempotencyKey as error:
        if _request_is_ajax(request):
            return JsonResponse({'detail': str(error), 'code': 'invalid_idempotency_key'}, status=400), None
        return HttpResponseBadRequest(str(error)), None

    state = begin_idempotency(cache_key=cache_key)
    if state['outcome'] == 'processing':
        if _request_is_ajax(request):
            return JsonResponse(
                {'detail': 'يجري تنفيذ الطلب بالفعل. لا أعد إرسال الطلب.', 'code': 'processing'},
                status=409,
            ), None
        return HttpResponse(
            'يجري تنفيذ الطلب بالفعل. لا أعد إرسال النموذج.',
            status=409,
            content_type='text/plain; charset=utf-8',
        ), None
    if state['outcome'] == 'completed':
        payload = state['payload']
        if payload.get('safe_message'):
            messages.success(request, payload['safe_message'])
        return replay_idempotency_response(payload, is_ajax=_request_is_ajax(request)), None
    return None, cache_key


def _complete_mutation_idempotency(
    *,
    request,
    cache_key,
    response,
    object_id,
    safe_message='',
):
    if not cache_key:
        return response
    if 200 <= response.status_code < 400:
        redirect_url = response.get('Location') or '/'
        complete_idempotency(
            cache_key=cache_key,
            status=response.status_code,
            redirect_url=redirect_url,
            object_id=object_id,
            safe_message=safe_message,
        )
    else:
        release_idempotency(cache_key=cache_key)
    return response


def _run_mutation_idempotency(
    request,
    *,
    route,
    object_id,
    action_mode='',
    callback,
):
    idempotency_response, cache_key = _begin_mutation_idempotency(
        request,
        route=route,
        object_id=object_id,
        action_mode=action_mode,
    )
    if idempotency_response is not None:
        return idempotency_response
    if cache_key is None:
        result = callback()
        if isinstance(result, tuple):
            return result[0]
        return result
    try:
        result = callback()
        if not isinstance(result, tuple) or len(result) < 2:
            return result
        response = result[0]
        successful = bool(result[1])
        safe_message = str(result[2] if len(result) > 2 else '')
        if successful:
            return _complete_mutation_idempotency(
                request=request,
                cache_key=cache_key,
                response=response,
                object_id=object_id,
                safe_message=safe_message,
            )
        release_idempotency(cache_key=cache_key)
        return response
    except Exception:
        release_idempotency(cache_key=cache_key)
        raise


def _redirect_after_maintenance_action(request, maintenance_request):
    if request.POST.get('next') == 'detail':
        return redirect('request_maintenance_details', pk=maintenance_request.pk)
    return redirect('request_list')


def _redirect_after_spare_part_action(redirect_to, spare_part_request):
    if redirect_to == 'maintenance_detail':
        return redirect('request_maintenance_details', pk=spare_part_request.maintenance_request_id)
    return redirect(redirect_to)


def _build_active_filters(
    params,
    filter_options,
    *,
    allowed_statuses,
    status_choices,
    sort_labels,
    include_priority=False,
    include_order_kind=False,
    include_only_my_actions=False,
):
    department_labels = {str(option['id']): option['name'] for option in filter_options['departments']}
    engineer_labels = {
        str(engineer.pk): engineer.user.get_full_name() or engineer.user.username
        for engineer in filter_options['engineers']
    }
    filters = []
    q = (params.get('q') or '').strip()
    if q:
        filters.append({'label': 'بحث', 'value': q, 'remove_query': _query_string_without(params, 'q')})
    status = params.get('status')
    if status in allowed_statuses:
        filters.append({
            'label': 'الحالة',
            'value': _choice_label(status_choices, status),
            'remove_query': _query_string_without(params, 'status'),
        })
    if include_order_kind:
        order_kind = params.get('order_kind')
        if order_kind in dict(SparePartRequest.order_kinds_choices):
            filters.append({
                'label': 'نوع الطلب',
                'value': _choice_label(SparePartRequest.order_kinds_choices, order_kind),
                'remove_query': _query_string_without(params, 'order_kind'),
            })
    department = params.get('department')
    if department:
        filters.append({
            'label': 'القسم',
            'value': department_labels.get(department, department),
            'remove_query': _query_string_without(params, 'department'),
        })
    engineer = params.get('engineer')
    if engineer:
        filters.append({
            'label': 'المهندس',
            'value': engineer_labels.get(engineer, engineer),
            'remove_query': _query_string_without(params, 'engineer'),
        })
    if include_priority:
        priority = params.get('priority')
        if priority in dict(MaintenanceRequest.PRIORITY_CHOICES):
            filters.append({
                'label': 'الأولوية',
                'value': _choice_label(MaintenanceRequest.PRIORITY_CHOICES, priority),
                'remove_query': _query_string_without(params, 'priority'),
            })
    if params.get('created_from'):
        filters.append({
            'label': 'من تاريخ',
            'value': params.get('created_from'),
            'remove_query': _query_string_without(params, 'created_from'),
        })
    if params.get('created_to'):
        filters.append({
            'label': 'إلى تاريخ',
            'value': params.get('created_to'),
            'remove_query': _query_string_without(params, 'created_to'),
        })
    if include_only_my_actions and params.get('only_my_actions') == '1':
        filters.append({
            'label': 'إجراء مني',
            'value': 'نعم',
            'remove_query': _query_string_without(params, 'only_my_actions'),
        })
    sort = params.get('sort')
    if sort in sort_labels and sort != 'newest':
        filters.append({
            'label': 'الترتيب',
            'value': sort_labels.get(sort, 'الأحدث أولاً'),
            'remove_query': _query_string_without(params, 'sort'),
        })
    return filters


def _extract_maintenance_filter_state(params, *, include_only_my_actions=False):
    state = {
        'q': params.get('q', ''),
        'status': params.get('status', ''),
        'department': params.get('department', ''),
        'engineer': params.get('engineer', ''),
        'priority': params.get('priority', ''),
        'created_from': params.get('created_from', ''),
        'created_to': params.get('created_to', ''),
        'sort': params.get('sort', 'newest'),
    }
    if include_only_my_actions:
        state['only_my_actions'] = params.get('only_my_actions') == '1'
    return state


def _extract_spare_part_filter_state(params, *, include_only_my_actions=False):
    state = {
        'q': params.get('q', ''),
        'status': params.get('status', ''),
        'order_kind': params.get('order_kind', ''),
        'department': params.get('department', ''),
        'engineer': params.get('engineer', ''),
        'created_from': params.get('created_from', ''),
        'created_to': params.get('created_to', ''),
        'sort': params.get('sort', 'newest'),
    }
    if include_only_my_actions:
        state['only_my_actions'] = params.get('only_my_actions') == '1'
    return state


# ---------------------------------------------------------------------------
# Notification views (referenced in Servicing/urls.py)
# ---------------------------------------------------------------------------


@login_required
def notifications_list(request):
    queryset, status_filter = selectors.user_notifications_queryset(
        user=request.user,
        status=request.GET.get('status', 'all'),
    )
    paginator = Paginator(queryset, 15)
    page_obj = paginator.get_page(request.GET.get('page'))
    return render(request, 'notifications_list.html', {
        'page_obj': page_obj,
        'notifications': page_obj.object_list,
        'status_filter': status_filter,
    })


@login_required
@require_POST
def mark_notification_as_read(request, pk):
    notification = selectors.get_user_notification_or_404(user=request.user, pk=pk)

    def mark_read():
        try:
            services.mark_notification_as_read(notification=notification, actor=request.user)
        except (ValidationError, PermissionDenied) as error:
            messages.error(request, _validation_error_text(error))
            return redirect('notifications_list'), False, ''
        if _request_is_ajax(request):
            return JsonResponse({'status': 'ok', 'notification_id': notification.pk}), True, "تم تعليم الإشعار كمقروء."
        messages.success(request, "تم تعليم الإشعار كمقروء.")
        return redirect('notifications_list'), True, "تم تعليم الإشعار كمقروء."

    response = _run_mutation_idempotency(
        request,
        route='notification_mark_read',
        object_id=pk,
        action_mode='mark_read',
        callback=mark_read,
    )
    return response


@login_required
@require_POST
def mark_all_notifications_as_read(request):
    services.mark_all_notifications_as_read(user=request.user)
    messages.success(request, "تم تعليم جميع الإشعارات كمقروءة.")
    return redirect('notifications_list')


@login_required
def notification_redirect(request, pk):
    notification = selectors.get_user_notification_or_404(user=request.user, pk=pk)
    services.mark_notification_as_read(notification=notification, actor=request.user)
    try:
        target_url = selectors.resolve_notification_redirect_url(
            user=request.user,
            notification=notification,
            allowed_hosts={request.get_host()},
        )
    except PermissionDenied as error:
        messages.error(request, str(error))
        raise
    return redirect(target_url)


# ---------------------------------------------------------------------------
# Maintenance dashboard, list, history, and detail views
# ---------------------------------------------------------------------------


class OwnerOrPendingEditorRequiredMixin(LoginRequiredMixin):
    def get_queryset(self):
        return selectors.get_visible_maintenance_requests(
            user=self.request.user,
            queryset=selectors.maintenance_queryset(),
        )

    def get_object(self, queryset=None):
        obj = super().get_object(queryset)
        _require_permission(
            self.request,
            'can_edit_pending_maintenance',
            "عذراً، لا تمتلك صلاحية تعديل أو حذف طلبات الصيانة المعلقة.",
        )
        _require_pending_status(
            obj,
            "لا يمكن تعديل أو حذف طلب الصيانة لأنه لم يعد في حالة الانتظار.",
        )
        return obj


class MaintenanceDashboardView(LoginRequiredMixin, TemplateView):
    template_name = 'maintenance_dashboard.html'

    def dispatch(self, request, *args, **kwargs):
        if not selectors.user_can_view_dashboard(user=request.user):
            raise PermissionDenied("عذراً، لا تمتلك صلاحية عرض لوحة التحكم.")
        return super().dispatch(request, *args, **kwargs)

    def get(self, request, *args, **kwargs):
        section = request.GET.get('section', '')
        if request.headers.get('HX-Request') == 'true' and section in (
            'kpis',
            'charts',
            'engineers',
            'latest_activity',
        ):
            context = self.get_context_data(**kwargs)
            dashboard_context = selectors.build_maintenance_dashboard_context(
                user=request.user,
                period=request.GET.get('period', 'last_30_days'),
                from_date=request.GET.get('from_date'),
                to_date=request.GET.get('to_date'),
            )
            context.update(dashboard_context)
            template_name = 'partials/dashboard_{}.html'.format(section)
            response = render(request, template_name, context)
            normalized_query = request.META.get('QUERY_STRING', '')
            etag = build_strong_etag(
                user=request.user,
                normalized_query=normalized_query,
                cache_version_key=selectors.DASHBOARD_GLOBAL_VERSION_KEY,
                extra='section={}'.format(section),
            )
            return apply_partial_conditional_response(request, response, etag)
        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        dashboard_context = selectors.build_maintenance_dashboard_context(
            user=self.request.user,
            period=self.request.GET.get('period', 'last_30_days'),
            from_date=self.request.GET.get('from_date'),
            to_date=self.request.GET.get('to_date'),
        )
        context.update({
            **maintenance_navigation_context('لوحة التحكم'),
            **dashboard_context,
        })
        return context


class maintenanceRequestListView(LoginRequiredMixin, ListView):
    model = MaintenanceRequest
    template_name = 'requests_maintenance_list.html'
    context_object_name = 'objects'
    paginate_by = 12

    def get(self, request, *args, **kwargs):
        if request.headers.get('HX-Request') == 'true':
            response = super().get(request, *args, **kwargs)
            if response.status_code != 200:
                return response
            context = self.object_list
            context = getattr(response, 'context_data', None)
            if context is None:
                return response
            partial = render(
                request,
                'partials/maintenance_list_results.html',
                context,
            )
            user_version_key = '{}:{}'.format(
                selectors.SIDEBAR_COUNTS_USER_VERSION_KEY_PREFIX,
                request.user.pk,
            )
            extra = 'user_version={};{}'.format(
                cache.get(user_version_key) or 1,
                request.META.get('QUERY_STRING', ''),
            )
            etag = build_strong_etag(
                user=request.user,
                normalized_query=request.META.get('QUERY_STRING', ''),
                cache_version_key=selectors.SIDEBAR_COUNTS_GLOBAL_VERSION_KEY,
                extra=extra,
            )
            return apply_partial_conditional_response(request, partial, etag)
        return super().get(request, *args, **kwargs)

    def get_queryset(self):
        self.base_queryset = selectors.get_active_maintenance_requests(
            user=self.request.user,
            queryset=selectors.maintenance_queryset(),
        )
        queryset = selectors.apply_maintenance_filters(
            queryset=self.base_queryset,
            user=self.request.user,
            q=self.request.GET.get('q', ''),
            status=self.request.GET.get('status', ''),
            department=self.request.GET.get('department', ''),
            engineer=self.request.GET.get('engineer', ''),
            priority=self.request.GET.get('priority', ''),
            created_from=self.request.GET.get('created_from'),
            created_to=self.request.GET.get('created_to'),
            only_my_actions=self.request.GET.get('only_my_actions') == '1',
        )
        return selectors.apply_maintenance_sorting(
            queryset=queryset,
            sort=self.request.GET.get('sort', 'newest'),
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        permissions = selectors.get_permissions(user=self.request.user)
        base_queryset = getattr(
            self,
            'base_queryset',
            selectors.get_active_maintenance_requests(
                user=self.request.user,
                queryset=selectors.maintenance_queryset(),
            ),
        )
        filter_options = selectors.get_maintenance_filter_options(
            base_queryset=base_queryset,
            user=self.request.user,
        )
        active_filters = _build_active_filters(
            self.request.GET,
            filter_options,
            allowed_statuses=ACTIVE_MAINTENANCE_STATUSES,
            status_choices=MaintenanceRequest.STATUS_CHOICES,
            sort_labels=MAINTENANCE_SORT_LABELS,
            include_priority=True,
            include_only_my_actions=True,
        )
        objects, show_spare_part_reject_modals = selectors.build_maintenance_list_items(
            objects=context['objects'],
            user=self.request.user,
        )
        context.update({
            'permissions': permissions,
            'objects': objects,
            'object_list': objects,
            'show_spare_part_reject_modals': show_spare_part_reject_modals,
            'filter_options': filter_options,
            'active_filters': active_filters,
            'filter_query_string': _query_string_without(self.request.GET),
            'filters': _extract_maintenance_filter_state(
                self.request.GET,
                include_only_my_actions=True,
            ),
            'result_count': context['paginator'].count if context.get('is_paginated') else len(objects),
            'list_title': 'طلبات الصيانة النشطة',
            'list_description': 'طلبات الصيانة النشطة التي لم تكتمل بعد',
            **maintenance_navigation_context('الطلبات النشطة'),
        })
        if permissions.can_add_maintenance:
            context['formNRmaintenance'] = MaintenanceRequestForm(user=self.request.user)
        if permissions.can_approve_maintenance:
            context['engineers'] = selectors.get_assignable_engineers()
        if permissions.can_add_spare_parts:
            context['formRSPart'] = SparePartRequestForm()
            context['formRSParts'] = SparePartsFormSet(prefix='spare_parts')
        return context


class maintenanceRequestHistoryView(LoginRequiredMixin, ListView):
    model = MaintenanceRequest
    template_name = 'requests_maintenance_history.html'
    context_object_name = 'objects'
    paginate_by = 12

    def get_queryset(self):
        self.base_queryset = selectors.get_final_maintenance_requests(
            user=self.request.user,
            queryset=selectors.maintenance_queryset(),
        )
        queryset = selectors.apply_maintenance_history_filters(
            queryset=self.base_queryset,
            q=self.request.GET.get('q', ''),
            status=self.request.GET.get('status', ''),
            department=self.request.GET.get('department', ''),
            engineer=self.request.GET.get('engineer', ''),
            priority=self.request.GET.get('priority', ''),
            created_from=self.request.GET.get('created_from'),
            created_to=self.request.GET.get('created_to'),
        )
        return selectors.apply_maintenance_history_sorting(
            queryset=queryset,
            sort=self.request.GET.get('sort', 'newest'),
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        base_queryset = getattr(
            self,
            'base_queryset',
            selectors.get_final_maintenance_requests(
                user=self.request.user,
                queryset=selectors.maintenance_queryset(),
            ),
        )
        filter_options = selectors.get_maintenance_history_filter_options(base_queryset=base_queryset)
        active_filters = _build_active_filters(
            self.request.GET,
            filter_options,
            allowed_statuses=FINAL_MAINTENANCE_STATUSES,
            status_choices=MaintenanceRequest.STATUS_CHOICES,
            sort_labels=MAINTENANCE_HISTORY_SORT_LABELS,
            include_priority=True,
        )
        objects = list(context['objects'])
        context.update({
            'permissions': selectors.get_permissions(user=self.request.user),
            'objects': objects,
            'object_list': objects,
            'filter_options': filter_options,
            'active_filters': active_filters,
            'filter_query_string': _query_string_without(self.request.GET),
            'filters': _extract_maintenance_filter_state(self.request.GET),
            'result_count': context['paginator'].count if context.get('is_paginated') else len(objects),
            'list_title': 'سجل طلبات الصيانة المكتملة والمرفوضة',
            'list_description': 'يعرض هذا السجل الطلبات التي انتهت بحالة مكتملة أو مرفوضة فقط',
            **maintenance_navigation_context('سجل طلبات الصيانة'),
        })
        return context


class maintenanceRequestDetails(LoginRequiredMixin, DetailView):
    model = MaintenanceRequest
    template_name = 'request_maintenance_details.html'
    context_object_name = 'objects'

    def get_queryset(self):
        return selectors.get_visible_maintenance_requests(
            user=self.request.user,
            queryset=selectors.maintenance_queryset(),
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        maintenance_request = context['object']
        detail_context = selectors.build_maintenance_detail_context(
            maintenance_request=maintenance_request,
            user=self.request.user,
        )
        context.update(detail_context)
        if detail_context['permissions'].can_add_spare_parts:
            context['formRSPart'] = SparePartRequestForm()
            context['formRSParts'] = SparePartsFormSet(prefix='spare_parts')
        context.update(maintenance_navigation_context(
            f'تفاصيل طلب صيانة #{maintenance_request.pk}',
            parent_label='الطلبات النشطة',
            parent_url_name='request_list',
            show_back_button=True,
            back_url_name='request_list',
        ))
        return context


# ---------------------------------------------------------------------------
# Maintenance CRUD & workflow action views
# ---------------------------------------------------------------------------


class maintenanceRequestCreateView(LoginRequiredMixin, CreateView):
    model = MaintenanceRequest
    form_class = MaintenanceRequestForm
    template_name = 'add.html'
    success_url = reverse_lazy('request_list')

    def dispatch(self, request, *args, **kwargs):
        _require_permission(
            request,
            'can_add_maintenance',
            "عذراً، لا تمتلك صلاحية إضافة طلب صيانة.",
        )
        return super().dispatch(request, *args, **kwargs)

    def get_initial(self):
        initial = super().get_initial()
        profile = selectors.get_profile(user=self.request.user)
        if profile and profile.managing_department:
            initial['department'] = profile.managing_department
        return initial

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['user'] = self.request.user
        return kwargs

    def form_valid(self, form):
        def create_request():
            try:
                self.object = services.maintenance_request_create(
                    actor=self.request.user,
                    description=form.cleaned_data['description'],
                    required_specialty=form.cleaned_data['required_specialty'],
                    department=form.cleaned_data.get('department'),
                    priority=form.cleaned_data.get('priority', 'medium'),
                    request=self.request,
                )
            except ValidationError as error:
                if hasattr(error, 'error_dict') and '__all__' in error.message_dict:
                    for msg in error.message_dict['__all__']:
                        messages.error(self.request, msg)
                _attach_validation_error_to_form(form, error, skip_fields=('__all__',))
                return self.form_invalid(form), False, ''
            except PermissionDenied as error:
                messages.error(self.request, str(error))
                return redirect(self.get_success_url()), False, ''
            return redirect(self.get_success_url()), True, "تم إنشاء طلب الصيانة بنجاح."

        return _run_mutation_idempotency(
            self.request,
            route='maintenance_request_create',
            object_id='create',
            action_mode='create',
            callback=create_request,
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['title'] = 'تقديم طلب صيانة جديد'
        context['username'] = self.request.user.get_full_name() or self.request.user.username
        context.update(maintenance_navigation_context(
            'إضافة طلب صيانة',
            parent_label='الطلبات النشطة',
            parent_url_name='request_list',
            show_back_button=True,
            back_url_name='request_list',
        ))
        return context


class maintenanceRequestEditView(OwnerOrPendingEditorRequiredMixin, UpdateView):
    model = MaintenanceRequest
    form_class = MaintenanceRequestForm
    template_name = 'edit.html'
    success_url = reverse_lazy('request_list')

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['user'] = self.request.user
        return kwargs

    def form_valid(self, form):
        maintenance_request = self.get_object()

        def update_request():
            try:
                self.object = services.maintenance_request_update(
                    maintenance_request=maintenance_request,
                    actor=self.request.user,
                    description=form.cleaned_data['description'],
                    department=form.cleaned_data['department'],
                    required_specialty=form.cleaned_data['required_specialty'],
                    priority=form.cleaned_data['priority'],
                    request=self.request,
                )
            except ValidationError as error:
                _attach_validation_error_to_form(form, error)
                return self.form_invalid(form), False, ''
            except PermissionDenied as error:
                messages.error(self.request, str(error))
                return redirect(self.get_success_url()), False, ''
            return redirect(self.get_success_url()), True, "تم تعديل طلب الصيانة بنجاح."

        return _run_mutation_idempotency(
            self.request,
            route='maintenance_request_update',
            object_id=maintenance_request.pk,
            action_mode='update',
            callback=update_request,
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(maintenance_navigation_context(
            f'تعديل طلب صيانة #{self.object.pk}',
            parent_label='الطلبات النشطة',
            parent_url_name='request_list',
            show_back_button=True,
            back_url_name='request_maintenance_details',
            back_url_kwargs={'pk': self.object.pk},
        ))
        return context


class maintenanceRequestDeleteView(OwnerOrPendingEditorRequiredMixin, DeleteView):
    model = MaintenanceRequest
    success_url = reverse_lazy('request_list')

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()

        def delete_request():
            try:
                services.maintenance_request_delete(
                    maintenance_request=self.object,
                    actor=request.user,
                    request=request,
                )
            except (ValidationError, PermissionDenied) as error:
                messages.error(request, _validation_error_text(error))
                return redirect(self.get_success_url()), False, ''
            messages.success(request, "تم حذف الطلب بنجاح")
            return redirect(self.get_success_url()), True, "تم حذف الطلب بنجاح"

        return _run_mutation_idempotency(
            request,
            route='maintenance_request_delete',
            object_id=self.object.pk,
            action_mode='delete',
            callback=delete_request,
        )


class MaintenanceRequestApproveView(LoginRequiredMixin, View):
    def post(self, request, pk):
        maintenance_request = selectors.get_visible_maintenance_request_or_404(
            user=request.user,
            pk=pk,
        )

        def approve_request():
            try:
                approved_request = services.maintenance_request_approve(
                    maintenance_request=maintenance_request,
                    actor=request.user,
                    engineer_id=request.POST.get('assigned_to'),
                    request=request,
                )
            except (ValidationError, PermissionDenied) as error:
                messages.error(request, _validation_error_text(error))
                return _redirect_after_maintenance_action(request, maintenance_request), False, ''
            safe_message = f"تم تعيين المهندس {approved_request.assigned_technician.user.first_name} بنجاح"
            messages.success(request, safe_message)
            return _redirect_after_maintenance_action(request, approved_request), True, safe_message

        return _run_mutation_idempotency(
            request,
            route='maintenance_request_approve',
            object_id=pk,
            action_mode='assign',
            callback=approve_request,
        )


class MaintenanceRequestExcuteView(LoginRequiredMixin, View):
    def post(self, request, pk):
        maintenance_request = selectors.get_visible_maintenance_request_or_404(
            user=request.user,
            pk=pk,
        )
        action = request.POST.get('action', 'accept_assignment')

        def execute_request():
            try:
                updated_request = services.maintenance_request_execute_assignment(
                    maintenance_request=maintenance_request,
                    actor=request.user,
                    action=action,
                    request=request,
                )
            except (ValidationError, PermissionDenied) as error:
                messages.error(request, _validation_error_text(error))
                return _redirect_after_maintenance_action(request, maintenance_request), False, ''
            if action == 'reject_assignment':
                safe_message = f"تم رفض تكليف طلب الصيانة {updated_request.id}"
                messages.warning(request, safe_message)
            else:
                safe_message = f"تم قبول التكليف وبدء تنفيذ طلب الصيانة {updated_request.id} بنجاح"
                messages.success(request, safe_message)
            return _redirect_after_maintenance_action(request, updated_request), True, safe_message

        return _run_mutation_idempotency(
            request,
            route='maintenance_request_execute',
            object_id=pk,
            action_mode=action,
            callback=execute_request,
        )


class MaintenanceRequestRejectedView(LoginRequiredMixin, View):
    def post(self, request, pk):
        maintenance_request = selectors.get_visible_maintenance_request_or_404(
            user=request.user,
            pk=pk,
        )

        def reject_request():
            try:
                rejected_request = services.maintenance_request_reject(
                    maintenance_request=maintenance_request,
                    actor=request.user,
                    cause=request.POST.get('cause', ''),
                    request=request,
                )
            except ValidationError as error:
                messages.error(request, _validation_error_text(error))
                return redirect('request_list'), False, ''
            except PermissionDenied as error:
                messages.error(request, str(error))
                return _redirect_after_maintenance_action(request, maintenance_request), False, ''
            messages.success(request, "تم رفض الطلب بنجاح")
            return _redirect_after_maintenance_action(request, rejected_request), True, "تم رفض الطلب بنجاح"

        return _run_mutation_idempotency(
            request,
            route='maintenance_request_reject',
            object_id=pk,
            action_mode='reject',
            callback=reject_request,
        )


class MaintenanceRequestCompleteView(LoginRequiredMixin, View):
    def post(self, request, pk):
        maintenance_request = selectors.get_visible_maintenance_request_or_404(
            user=request.user,
            pk=pk,
        )
        has_report_submission = 'complete_report' in request.POST
        complete_report_text = (request.POST.get('complete_report') or '').strip()
        action = request.POST.get(
            'action',
            'submit_report' if has_report_submission else 'approve_report',
        )

        def complete_request():
            if action == 'submit_report' or (
                has_report_submission and action not in ('approve_report', 'reject_report')
            ):
                try:
                    services.complete_report_submit(
                        maintenance_request=maintenance_request,
                        actor=request.user,
                        complete_report_text=complete_report_text,
                        request=request,
                    )
                except (ValidationError, PermissionDenied) as error:
                    messages.error(request, _validation_error_text(error))
                    return _redirect_after_maintenance_action(request, maintenance_request), False, ''
                safe_message = "تم إرسال تقرير الإنجاز بنجاح"
                messages.success(request, safe_message)
                return _redirect_after_maintenance_action(request, maintenance_request), True, safe_message

            if action == 'reject_report':
                try:
                    services.complete_report_reject(
                        actor=request.user,
                        cause=request.POST.get('cause', ''),
                        maintenance_request=maintenance_request,
                        approval_mode=request.POST.get('approval_mode'),
                        request=request,
                    )
                except ValidationError as error:
                    messages.error(request, _validation_error_text(error))
                    return redirect('request_list'), False, ''
                except PermissionDenied as error:
                    messages.error(request, str(error))
                    return _redirect_after_maintenance_action(request, maintenance_request), False, ''
                safe_message = "تم رفض تقرير الإنجاز وإعادته للمهندس للتعديل"
                messages.warning(request, safe_message)
                return _redirect_after_maintenance_action(request, maintenance_request), True, safe_message

            try:
                services.complete_report_approve(
                    actor=request.user,
                    maintenance_request=maintenance_request,
                    approval_mode=request.POST.get('approval_mode'),
                    request=request,
                )
            except (ValidationError, PermissionDenied) as error:
                messages.error(request, _validation_error_text(error))
                return _redirect_after_maintenance_action(request, maintenance_request), False, ''
            safe_message = "تم تعميد تقرير الإنجاز بنجاح"
            messages.success(request, safe_message)
            return _redirect_after_maintenance_action(request, maintenance_request), True, safe_message

        return _run_mutation_idempotency(
            request,
            route='maintenance_request_complete',
            object_id=pk,
            action_mode=request.POST.get('approval_mode') or action,
            callback=complete_request,
        )


# ---------------------------------------------------------------------------
# Spare part list, history, detail, and formset views
# ---------------------------------------------------------------------------


class SparePartRequestListView(LoginRequiredMixin, ListView):
    model = SparePartRequest
    template_name = 'requests_spare_part_list.html'
    context_object_name = 'objects'
    paginate_by = 10

    def get(self, request, *args, **kwargs):
        if request.headers.get('HX-Request') == 'true':
            response = super().get(request, *args, **kwargs)
            if response.status_code != 200:
                return response
            context = getattr(response, 'context_data', None)
            if context is None:
                return response
            partial = render(
                request,
                'partials/spare_part_list_results.html',
                context,
            )
            user_version_key = '{}:{}'.format(
                selectors.SIDEBAR_COUNTS_USER_VERSION_KEY_PREFIX,
                request.user.pk,
            )
            extra = 'user_version={};{}'.format(
                cache.get(user_version_key) or 1,
                request.META.get('QUERY_STRING', ''),
            )
            etag = build_strong_etag(
                user=request.user,
                normalized_query=request.META.get('QUERY_STRING', ''),
                cache_version_key=selectors.SIDEBAR_COUNTS_GLOBAL_VERSION_KEY,
                extra=extra,
            )
            return apply_partial_conditional_response(request, partial, etag)
        return super().get(request, *args, **kwargs)

    def get_queryset(self):
        self.base_queryset = selectors.get_active_spare_part_requests(
            user=self.request.user,
            queryset=selectors.spare_part_request_queryset(),
        )
        queryset = selectors.apply_spare_part_filters(
            queryset=self.base_queryset,
            user=self.request.user,
            q=self.request.GET.get('q', ''),
            status=self.request.GET.get('status', ''),
            order_kind=self.request.GET.get('order_kind', ''),
            department=self.request.GET.get('department', ''),
            engineer=self.request.GET.get('engineer', ''),
            created_from=self.request.GET.get('created_from'),
            created_to=self.request.GET.get('created_to'),
            only_my_actions=self.request.GET.get('only_my_actions') == '1',
        )
        return selectors.apply_spare_part_sorting(
            queryset=queryset,
            sort=self.request.GET.get('sort', 'newest'),
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        base_queryset = getattr(
            self,
            'base_queryset',
            selectors.get_active_spare_part_requests(
                user=self.request.user,
                queryset=selectors.spare_part_request_queryset(),
            ),
        )
        filter_options = selectors.get_spare_part_filter_options(
            base_queryset=base_queryset,
            user=self.request.user,
        )
        active_filters = _build_active_filters(
            self.request.GET,
            filter_options,
            allowed_statuses=ACTIVE_SPARE_PART_STATUSES,
            status_choices=SparePartRequest.STATUS_CHOICES,
            sort_labels=SPARE_PART_SORT_LABELS,
            include_order_kind=True,
            include_only_my_actions=True,
        )
        objects = selectors.build_spare_part_list_items(
            objects=context['objects'],
            user=self.request.user,
        )
        context.update({
            'objects': objects,
            'object_list': objects,
            'permissions': selectors.get_permissions(user=self.request.user),
            'filter_options': filter_options,
            'active_filters': active_filters,
            'filter_query_string': _query_string_without(self.request.GET),
            'filters': _extract_spare_part_filter_state(
                self.request.GET,
                include_only_my_actions=True,
            ),
            'result_count': context['paginator'].count if context.get('is_paginated') else len(objects),
            'list_title': 'طلبات قطع الغيار النشطة',
            'list_description': 'طلبات قطع الغيار النشطة التي لم تكتمل بعد',
            'show_spare_part_actions': True,
            **maintenance_navigation_context('طلبات قطع الغيار'),
        })
        return context


class SparePartRequestHistoryView(LoginRequiredMixin, ListView):
    model = SparePartRequest
    template_name = 'requests_spare_part_history.html'
    context_object_name = 'objects'
    paginate_by = 10

    def get_queryset(self):
        self.base_queryset = selectors.get_final_spare_part_requests(
            user=self.request.user,
            queryset=selectors.spare_part_request_queryset(),
        )
        queryset = selectors.apply_spare_part_history_filters(
            queryset=self.base_queryset,
            q=self.request.GET.get('q', ''),
            status=self.request.GET.get('status', ''),
            order_kind=self.request.GET.get('order_kind', ''),
            department=self.request.GET.get('department', ''),
            engineer=self.request.GET.get('engineer', ''),
            created_from=self.request.GET.get('created_from'),
            created_to=self.request.GET.get('created_to'),
        )
        return selectors.apply_spare_part_history_sorting(
            queryset=queryset,
            sort=self.request.GET.get('sort', 'newest'),
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        base_queryset = getattr(
            self,
            'base_queryset',
            selectors.get_final_spare_part_requests(
                user=self.request.user,
                queryset=selectors.spare_part_request_queryset(),
            ),
        )
        filter_options = selectors.get_spare_part_history_filter_options(base_queryset=base_queryset)
        active_filters = _build_active_filters(
            self.request.GET,
            filter_options,
            allowed_statuses=FINAL_SPARE_PART_STATUSES,
            status_choices=SparePartRequest.STATUS_CHOICES,
            sort_labels=SPARE_PART_HISTORY_SORT_LABELS,
            include_order_kind=True,
        )
        objects = selectors.build_spare_part_history_items(objects=context['objects'])
        context.update({
            'objects': objects,
            'object_list': objects,
            'permissions': selectors.get_permissions(user=self.request.user),
            'filter_options': filter_options,
            'active_filters': active_filters,
            'filter_query_string': _query_string_without(self.request.GET),
            'filters': _extract_spare_part_filter_state(self.request.GET),
            'result_count': context['paginator'].count if context.get('is_paginated') else len(objects),
            'list_title': 'سجل طلبات قطع الغيار المكتملة والمرفوضة',
            'list_description': 'يعرض هذا السجل طلبات قطع الغيار التي انتهت بالصرف المؤكد أو الرفض فقط',
            'show_spare_part_actions': False,
            **maintenance_navigation_context('سجل طلبات القطع'),
        })
        return context


class SparePartRequestDetails(LoginRequiredMixin, DetailView):
    model = SparePartRequest
    template_name = 'request_spare_part_details.html'
    context_object_name = 'part_request'

    def get_queryset(self):
        return selectors.get_visible_spare_part_requests(
            user=self.request.user,
            queryset=selectors.spare_part_request_queryset(),
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        part_request = context['part_request']
        context.update(selectors.build_spare_part_detail_context(
            part_request=part_request,
            user=self.request.user,
        ))
        context.update(maintenance_navigation_context(
            f'تفاصيل طلب قطع غيار #{part_request.pk}',
            parent_label='طلبات قطع الغيار',
            parent_url_name='spare_part_list',
            show_back_button=True,
            back_url_name='spare_part_list',
        ))
        return context


class SparePartRequestFormsetMixin(LoginRequiredMixin):
    model = SparePartRequest
    form_class = SparePartRequestForm
    formset_class = SparePartsFormSet
    success_url = reverse_lazy('request_list')

    def get_queryset(self):
        return selectors.get_visible_spare_part_requests(
            user=self.request.user,
            queryset=selectors.spare_part_request_queryset(),
        )

    def get_success_url(self):
        return self.success_url

    def get_formset(self):
        return self.formset_class(
            self.request.POST or None,
            instance=getattr(self, 'object', None),
            prefix='spare_parts',
        )

    def form_invalid_response(self, form, formset, maintenance_request=None):
        list_view = maintenanceRequestListView()
        list_view.setup(self.request)
        list_view.object_list = list_view.get_queryset()
        context = list_view.get_context_data()
        context.update({
            'formRSPart': form,
            'formRSParts': formset,
            'spare_part_modal_open': True,
            'spare_part_request_id': maintenance_request.pk if maintenance_request else '',
            'modal_form_action': self.request.path,
        })
        return render(self.request, 'requests_maintenance_list.html', context)


class SparePartRequestCreateView(SparePartRequestFormsetMixin, View):
    def dispatch(self, request, *args, **kwargs):
        self.maintenance_request = selectors.get_visible_maintenance_request_or_404(
            user=request.user,
            pk=kwargs['pk'],
        )
        profile = selectors.get_profile(user=request.user)
        _require_permission(
            request,
            'can_add_spare_parts',
            "عذراً، لا تمتلك صلاحية إضافة طلب قطع غيار.",
        )
        if not profile or self.maintenance_request.assigned_technician != profile:
            raise PermissionDenied("لا يمكن إضافة طلب قطع غيار لطلب صيانة غير مسند إليك.")
        if self.maintenance_request.status != 'accept_assignment_start_progress':
            raise PermissionDenied("لا يمكن إضافة طلب قطع غيار لهذا الطلب في حالته الحالية.")
        return super().dispatch(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        self.object = None
        form = self.form_class(request.POST)
        formset = self.get_formset()

        def create_spare_request():
            if not (form.is_valid() and formset.is_valid()):
                return self.form_invalid_response(form, formset, self.maintenance_request), False, ''
            try:
                self.object = services.spare_part_request_create(
                    maintenance_request=self.maintenance_request,
                    actor=request.user,
                    order_kind=form.cleaned_data['order_kind'],
                    description=form.cleaned_data['description'],
                    formset=formset,
                    request=request,
                )
            except ValidationError as error:
                _attach_validation_error_to_form(form, error)
                return self.form_invalid_response(form, formset, self.maintenance_request), False, ''
            except PermissionDenied as error:
                messages.error(request, str(error))
                return redirect(self.get_success_url()), False, ''
            messages.success(request, "تم إرسال طلب قطع الغيار بنجاح.")
            return redirect(self.get_success_url()), True, "تم إرسال طلب قطع الغيار بنجاح."

        return _run_mutation_idempotency(
            request,
            route='spare_part_request_create',
            object_id=self.maintenance_request.pk,
            action_mode='create',
            callback=create_spare_request,
        )


class SparePartRequestUpdateView(SparePartRequestFormsetMixin, UpdateView):
    template_name = 'requests_maintenance_list.html'

    def dispatch(self, request, *args, **kwargs):
        _require_permission(
            request,
            'can_edit_delete_pending_parts',
            "عذراً، لا تمتلك صلاحية تعديل طلبات قطع الغيار المعلقة.",
        )
        self.object = self.get_object()
        _require_spare_part_pending_status(self.object)
        if self.object.engineer != selectors.get_profile(user=request.user):
            raise PermissionDenied("لا يمكن تعديل طلب قطع غيار لم تقم بإنشائه.")
        if self.object.status != 'rejected' and self.object.maintenance_request.status != 'awaiting_parts':
            raise PermissionDenied("لا يمكن تعديل طلب قطع الغيار في حالة طلب الصيانة الحالية.")
        return super().dispatch(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        form = self.form_class(request.POST, instance=self.object)
        formset = self.get_formset()

        def update_spare_request():
            if not (form.is_valid() and formset.is_valid()):
                return self.form_invalid_response(form, formset, self.object.maintenance_request), False, ''
            try:
                self.object = services.spare_part_request_update(
                    spare_part_request=self.get_object(),
                    actor=request.user,
                    order_kind=form.cleaned_data['order_kind'],
                    description=form.cleaned_data['description'],
                    formset=formset,
                    request=request,
                )
            except ValidationError as error:
                _attach_validation_error_to_form(form, error)
                return self.form_invalid_response(form, formset, self.object.maintenance_request), False, ''
            except PermissionDenied as error:
                messages.error(request, str(error))
                return redirect(self.get_success_url()), False, ''
            messages.success(request, "تم تحديث طلب قطع الغيار بنجاح.")
            return redirect(self.get_success_url()), True, "تم تحديث طلب قطع الغيار بنجاح."

        return _run_mutation_idempotency(
            request,
            route='spare_part_request_update',
            object_id=self.object.pk,
            action_mode='update',
            callback=update_spare_request,
        )


SparePartRequestCreatView = SparePartRequestCreateView.as_view()


# ---------------------------------------------------------------------------
# Spare part & complete report action views
# ---------------------------------------------------------------------------


_SPARE_PART_APPROVE_SUCCESS_MESSAGES = {
    'mark_available': "تم تسجيل توفير قطع الغيار بنجاح.",
    'issue': "تم إصدار أمر الصرف من المخازن.",
    'confirm_issuance': "تم تأكيد استلام قطع الغيار وتحديث طلب الصيانة.",
}


def _handle_spare_part_approve(request, pk, *, redirect_to='spare_part_list', forced_action=None):
    spare_part_request = selectors.get_visible_spare_part_request_or_404(
        user=request.user,
        pk=pk,
    )
    action = forced_action or request.POST.get('action', 'approve')
    action_mode = request.POST.get('approval_mode') or action

    def approve_spare():
        try:
            updated_request = services.approve_spare_part_request(
                spare_part_request=spare_part_request,
                actor=request.user,
                action=action,
                approval_mode=request.POST.get('approval_mode'),
                request=request,
            )
        except (ValidationError, PermissionDenied) as error:
            messages.error(request, _validation_error_text(error))
            return _redirect_after_spare_part_action(redirect_to, spare_part_request), False, ''
        safe_message = _SPARE_PART_APPROVE_SUCCESS_MESSAGES.get(
            action,
            "تم تعميد طلب قطع الغيار بنجاح",
        )
        messages.success(request, safe_message)
        return _redirect_after_spare_part_action(redirect_to, updated_request), True, safe_message

    return _run_mutation_idempotency(
        request,
        route='spare_part_request_action',
        object_id=pk,
        action_mode=action_mode,
        callback=approve_spare,
    )


def _handle_spare_part_reject(request, pk, *, redirect_to='spare_part_list'):
    spare_part_request = selectors.get_visible_spare_part_request_or_404(
        user=request.user,
        pk=pk,
    )
    action_mode = request.POST.get('approval_mode') or 'reject'

    def reject_spare():
        try:
            updated_request = services.reject_spare_part_request(
                spare_part_request=spare_part_request,
                actor=request.user,
                cause=request.POST.get('cause', ''),
                rejected_part_ids=request.POST.getlist('rejected_part_ids'),
                approval_mode=request.POST.get('approval_mode'),
                request=request,
            )
        except (ValidationError, PermissionDenied) as error:
            messages.error(request, _validation_error_text(error))
            return _redirect_after_spare_part_action(redirect_to, spare_part_request), False, ''
        safe_message = "تم تحديث حالة قطع الغيار بنجاح"
        messages.success(request, safe_message)
        return _redirect_after_spare_part_action(redirect_to, updated_request), True, safe_message

    return _run_mutation_idempotency(
        request,
        route='spare_part_request_reject',
        object_id=pk,
        action_mode=action_mode,
        callback=reject_spare,
    )


@login_required
@require_POST
def SparePartRequestAcceptance(request, pk):
    return _handle_spare_part_approve(request, pk, redirect_to='spare_part_list')


@login_required
@require_POST
def SparePartRequestRejected(request, pk):
    return _handle_spare_part_reject(request, pk, redirect_to='spare_part_list')


@login_required
@require_POST
def SparePartRequestApproveFromCard(request, pk):
    return _handle_spare_part_approve(request, pk, redirect_to='request_list')


@login_required
@require_POST
def SparePartRequestRejectFromCard(request, pk):
    return _handle_spare_part_reject(request, pk, redirect_to='request_list')


@login_required
@require_POST
def SparePartRequestApproveFromDetail(request, pk):
    return _handle_spare_part_approve(request, pk, redirect_to='maintenance_detail')


@login_required
@require_POST
def SparePartRequestRejectFromDetail(request, pk):
    return _handle_spare_part_reject(request, pk, redirect_to='maintenance_detail')


@login_required
@require_POST
def SparePartRequestMarkPurchaseAvailableFromDetail(request, pk):
    return _handle_spare_part_approve(
        request,
        pk,
        redirect_to='maintenance_detail',
        forced_action='mark_available',
    )


@login_required
@require_POST
def SparePartRequestIssueFromStoreFromDetail(request, pk):
    return _handle_spare_part_approve(
        request,
        pk,
        redirect_to='maintenance_detail',
        forced_action='issue',
    )


@login_required
@require_POST
def SparePartRequestConfirmIssuanceFromDetail(request, pk):
    return _handle_spare_part_approve(
        request,
        pk,
        redirect_to='maintenance_detail',
        forced_action='confirm_issuance',
    )


@login_required
@require_POST
def CompleteReportApproveFromDetail(request, pk):
    report = selectors.get_visible_complete_report_or_404(user=request.user, pk=pk)

    def approve_report():
        try:
            services.complete_report_approve(
                actor=request.user,
                report=report,
                approval_mode=request.POST.get('approval_mode'),
                request=request,
            )
        except (ValidationError, PermissionDenied) as error:
            messages.error(request, _validation_error_text(error))
            return redirect('request_maintenance_details', pk=report.maintenance_request_id), False, ''
        safe_message = "تم تعميد تقرير الإنجاز بنجاح"
        messages.success(request, safe_message)
        return redirect('request_maintenance_details', pk=report.maintenance_request_id), True, safe_message

    return _run_mutation_idempotency(
        request,
        route='complete_report_action',
        object_id=pk,
        action_mode=request.POST.get('approval_mode') or 'approve',
        callback=approve_report,
    )


@login_required
@require_POST
def CompleteReportRejectFromDetail(request, pk):
    report = selectors.get_visible_complete_report_or_404(user=request.user, pk=pk)

    def reject_report():
        try:
            services.complete_report_reject(
                actor=request.user,
                cause=request.POST.get('cause', ''),
                report=report,
                approval_mode=request.POST.get('approval_mode'),
                request=request,
            )
        except ValidationError as error:
            messages.error(request, _validation_error_text(error))
            return redirect('request_list'), False, ''
        except PermissionDenied as error:
            messages.error(request, str(error))
            return redirect('request_maintenance_details', pk=report.maintenance_request_id), False, ''
        safe_message = "تم رفض تقرير الإنجاز وإعادته للمهندس للتعديل"
        messages.warning(request, safe_message)
        return redirect('request_maintenance_details', pk=report.maintenance_request_id), True, safe_message

    return _run_mutation_idempotency(
        request,
        route='complete_report_action',
        object_id=pk,
        action_mode=request.POST.get('approval_mode') or 'reject',
        callback=reject_report,
    )
