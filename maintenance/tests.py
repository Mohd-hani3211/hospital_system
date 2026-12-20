from datetime import datetime, timedelta
from unittest.mock import patch

from django.contrib.auth.models import User
from django.contrib.messages import get_messages
from django.contrib.messages.middleware import MessageMiddleware
from django.contrib.sessions.middleware import SessionMiddleware
from django.core.cache import cache
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, connection, transaction
from django.test import RequestFactory, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from accounts.models import (
    ApprovalDelegation,
    ApprovalLevel,
    ApprovalWorkflow,
    AuditLog,
    JobTitle,
    JobTitlePermission,
    Profile,
    Specialty,
)
from hospital_units.models import Building, Department, Floor
from maintenance import context_processors, notifications, selectors, services
from maintenance.models import (
    CompleteReportApproval,
    MaintenanceRequest,
    Notification,
    SparePartApproval,
    SparePartRequest,
    SpareParts,
    complete_report as CompleteReport,
)
from maintenance.notifications import notify_delegated_spare_part_approval
from maintenance.views import (
    approval_record_metadata,
    build_spare_part_card_summary,
    build_maintenance_approval_tracking_sections,
    can_user_approve_complete_report,
    can_user_approve_spare_part_request,
    get_next_approval_level,
    is_workflow_complete,
    resolve_approval_level_authorization,
)


class DynamicApprovalHierarchyTests(TestCase):
    def setUp(self):
        self.building = Building.objects.create(name='Main')
        self.floor = Floor.objects.create(building=self.building, name='Ground')
        self.department = Department.objects.create(floor=self.floor, name='ICU')
        self.specialty = Specialty.objects.create(name='Electrical')
        self.requester = User.objects.create_user(username='requester')
        self.engineer_user = User.objects.create_user(username='engineer')
        self.engineer_job = JobTitle.objects.create(title_name='Engineer')
        self.engineer_profile = Profile.objects.create(
            user=self.engineer_user,
            job_title=self.engineer_job,
            specialty=self.specialty,
            phone_number='700000001',
            employee_id='ENG-1',
        )
        self.maintenance_request = MaintenanceRequest.objects.create(
            description='Broken pump',
            requester=self.requester,
            department=self.department,
            required_specialty=self.specialty,
            assigned_technician=self.engineer_profile,
            status='awaiting_parts',
        )
        self.profile_counter = 100

    def make_permission(self, title, **permissions):
        job_title = JobTitle.objects.create(title_name=title)
        permission = JobTitlePermission.objects.create(job_title=job_title, **permissions)
        return job_title, permission

    def make_user_for_job(self, username, job_title):
        self.profile_counter += 1
        user = User.objects.create_user(username=username)
        Profile.objects.create(
            user=user,
            job_title=job_title,
            phone_number=f"700000{self.profile_counter}",
            employee_id=f"EMP-{self.profile_counter}",
        )
        return user

    def make_spare_request(self, order_kind='purchase_requisition', acceptance=0):
        return SparePartRequest.objects.create(
            maintenance_request=self.maintenance_request,
            engineer=self.engineer_profile,
            order_kind=order_kind,
            description='Need spare parts',
            status='awaiting_for_accepenace',
            acceptance=acceptance,
        )

    def test_normal_purchase_approver_can_approve_only_current_level(self):
        level_one_job, level_one_permission = self.make_permission(
            'Department Manager',
            can_approve_purchase_order=True,
        )
        level_two_job, level_two_permission = self.make_permission(
            'Finance Manager',
            can_approve_purchase_order=True,
        )
        ApprovalLevel.objects.create(
            workflow_type=ApprovalWorkflow.PURCHASE,
            order_number=1,
            job_title=level_one_job,
        )
        ApprovalLevel.objects.create(
            workflow_type=ApprovalWorkflow.PURCHASE,
            order_number=2,
            job_title=level_two_job,
        )
        spare_request = self.make_spare_request()

        self.assertTrue(can_user_approve_spare_part_request(spare_request, level_one_permission))
        self.assertFalse(can_user_approve_spare_part_request(spare_request, level_two_permission))

        spare_request.acceptance = 1
        spare_request.save(update_fields=['acceptance'])

        self.assertFalse(can_user_approve_spare_part_request(spare_request, level_one_permission))
        self.assertTrue(can_user_approve_spare_part_request(spare_request, level_two_permission))

    def test_delegation_is_exact_not_range_based(self):
        level_one_job, _ = self.make_permission('Department Manager', can_approve_purchase_order=True)
        level_two_job, _ = self.make_permission('Technical Manager', can_approve_purchase_order=True)
        level_three_job, _ = self.make_permission('Finance Manager', can_approve_purchase_order=True)
        delegate_job, delegate_permission = self.make_permission('General Manager', can_approve_purchase_order=True)

        level_one = ApprovalLevel.objects.create(
            workflow_type=ApprovalWorkflow.PURCHASE,
            order_number=1,
            job_title=level_one_job,
        )
        level_two = ApprovalLevel.objects.create(
            workflow_type=ApprovalWorkflow.PURCHASE,
            order_number=2,
            job_title=level_two_job,
        )
        ApprovalLevel.objects.create(
            workflow_type=ApprovalWorkflow.PURCHASE,
            order_number=3,
            job_title=level_three_job,
        )
        ApprovalDelegation.objects.create(source_job_title=delegate_job, approval_level=level_one)

        spare_request = self.make_spare_request()
        self.assertTrue(can_user_approve_spare_part_request(spare_request, delegate_permission))

        spare_request.acceptance = 1
        spare_request.save(update_fields=['acceptance'])
        self.assertFalse(can_user_approve_spare_part_request(spare_request, delegate_permission))

        ApprovalDelegation.objects.create(source_job_title=delegate_job, approval_level=level_two)
        self.assertTrue(can_user_approve_spare_part_request(spare_request, delegate_permission))

        spare_request.acceptance = 2
        spare_request.save(update_fields=['acceptance'])
        self.assertFalse(can_user_approve_spare_part_request(spare_request, delegate_permission))

    def test_authorization_mode_is_normal_for_required_job_title(self):
        required_job, required_permission = self.make_permission(
            'Required Approver',
            can_approve_purchase_order=True,
        )
        level = ApprovalLevel.objects.create(
            workflow_type=ApprovalWorkflow.PURCHASE,
            order_number=1,
            job_title=required_job,
        )

        authorization = resolve_approval_level_authorization(required_permission, level)

        self.assertTrue(authorization['allowed'])
        self.assertEqual(authorization['approval_mode'], 'normal')
        self.assertEqual(authorization['required_job_title'], required_job)
        self.assertIsNone(authorization['delegated_for_job_title'])

    def test_authorization_mode_is_delegated_only_for_exact_level(self):
        required_job, _ = self.make_permission('Required Level 1', can_approve_purchase_order=True)
        next_required_job, _ = self.make_permission('Required Level 2', can_approve_purchase_order=True)
        delegate_job, delegate_permission = self.make_permission('Delegate', can_approve_purchase_order=True)
        level_one = ApprovalLevel.objects.create(
            workflow_type=ApprovalWorkflow.PURCHASE,
            order_number=1,
            job_title=required_job,
        )
        level_two = ApprovalLevel.objects.create(
            workflow_type=ApprovalWorkflow.PURCHASE,
            order_number=2,
            job_title=next_required_job,
        )
        ApprovalDelegation.objects.create(source_job_title=delegate_job, approval_level=level_one)

        delegated_authorization = resolve_approval_level_authorization(delegate_permission, level_one)
        non_delegated_authorization = resolve_approval_level_authorization(delegate_permission, level_two)

        self.assertTrue(delegated_authorization['allowed'])
        self.assertEqual(delegated_authorization['approval_mode'], 'delegated')
        self.assertEqual(delegated_authorization['delegated_for_job_title'], required_job)
        self.assertFalse(non_delegated_authorization['allowed'])

    def test_requested_approval_mode_must_match_allowed_mode(self):
        required_job, required_permission = self.make_permission(
            'Required Direct Manager',
            can_approve_purchase_order=True,
        )
        delegate_job, delegate_permission = self.make_permission('Exact Delegate', can_approve_purchase_order=True)
        level = ApprovalLevel.objects.create(
            workflow_type=ApprovalWorkflow.PURCHASE,
            order_number=1,
            job_title=required_job,
        )
        ApprovalDelegation.objects.create(source_job_title=delegate_job, approval_level=level)

        normal_as_delegate = resolve_approval_level_authorization(delegate_permission, level, 'normal')
        delegated_as_required = resolve_approval_level_authorization(required_permission, level, 'delegated')
        delegated_as_delegate = resolve_approval_level_authorization(delegate_permission, level, 'delegated')

        self.assertFalse(normal_as_delegate['allowed'])
        self.assertFalse(delegated_as_required['allowed'])
        self.assertTrue(delegated_as_delegate['allowed'])
        self.assertEqual(delegated_as_delegate['approval_mode'], 'delegated')

    def test_delegation_still_requires_workflow_approval_permission(self):
        required_job, _ = self.make_permission('Required Manager', can_approve_purchase_order=True)
        delegate_job, delegate_permission = self.make_permission('Delegate Without Purchase Permission')
        level = ApprovalLevel.objects.create(
            workflow_type=ApprovalWorkflow.PURCHASE,
            order_number=1,
            job_title=required_job,
        )
        ApprovalDelegation.objects.create(source_job_title=delegate_job, approval_level=level)
        spare_request = self.make_spare_request()

        authorization = resolve_approval_level_authorization(delegate_permission, level)

        self.assertTrue(authorization['allowed'])
        self.assertEqual(authorization['approval_mode'], 'delegated')
        self.assertFalse(can_user_approve_spare_part_request(spare_request, delegate_permission))

    def test_spare_part_approval_record_stores_delegation_metadata(self):
        required_job, _ = self.make_permission('Required Manager', can_approve_purchase_order=True)
        delegate_job, delegate_permission = self.make_permission('General Manager', can_approve_purchase_order=True)
        delegate_user = self.make_user_for_job('delegate-approver', delegate_job)
        level = ApprovalLevel.objects.create(
            workflow_type=ApprovalWorkflow.PURCHASE,
            order_number=1,
            job_title=required_job,
        )
        ApprovalDelegation.objects.create(source_job_title=delegate_job, approval_level=level)
        spare_request = self.make_spare_request()
        authorization = resolve_approval_level_authorization(delegate_permission, level)

        approval = SparePartApproval.objects.create(
            request=spare_request,
            approver=delegate_user,
            approval_level=level,
            **approval_record_metadata(authorization),
            decision='accepted',
        )

        self.assertEqual(approval.approval_mode, 'delegated')
        self.assertEqual(approval.required_job_title, required_job)
        self.assertEqual(approval.delegated_for_job_title, required_job)

    def test_delegated_spare_part_approval_notifies_visible_required_job_users(self):
        required_job, _ = self.make_permission(
            'Visible Required Manager',
            can_approve_purchase_order=True,
            can_view_all_departments=True,
        )
        required_user = self.make_user_for_job('required-visible-user', required_job)
        delegate_job, delegate_permission = self.make_permission('Delegating Manager', can_approve_purchase_order=True)
        delegate_user = self.make_user_for_job('delegated-notifier', delegate_job)
        level = ApprovalLevel.objects.create(
            workflow_type=ApprovalWorkflow.PURCHASE,
            order_number=1,
            job_title=required_job,
        )
        ApprovalDelegation.objects.create(source_job_title=delegate_job, approval_level=level)
        spare_request = self.make_spare_request()
        authorization = resolve_approval_level_authorization(delegate_permission, level, 'delegated')
        approval = SparePartApproval.objects.create(
            request=spare_request,
            approver=delegate_user,
            approval_level=level,
            **approval_record_metadata(authorization),
            decision='accepted',
        )

        notifications = notify_delegated_spare_part_approval(spare_request, approval)

        self.assertEqual(len(notifications), 1)
        self.assertEqual(notifications[0].recipient, required_user)
        self.assertIn('نيابة عنك', notifications[0].message)
        self.assertEqual(Notification.objects.filter(recipient=required_user).count(), 1)

    def test_complete_report_approval_record_stores_normal_metadata(self):
        required_job, required_permission = self.make_permission(
            'Report Manager',
            can_approve_achievement_report=True,
        )
        approver = self.make_user_for_job('report-approver', required_job)
        level = ApprovalLevel.objects.create(
            workflow_type=ApprovalWorkflow.ACHIEVEMENT_REPORT,
            order_number=1,
            job_title=required_job,
        )
        report = CompleteReport.objects.create(
            maintenance_request=self.maintenance_request,
            complete_report='Done',
            status='awaiting_acceptenace',
        )
        authorization = resolve_approval_level_authorization(required_permission, level)

        approval = CompleteReportApproval.objects.create(
            report=report,
            approver=approver,
            approval_level=level,
            **approval_record_metadata(authorization),
            decision='accepted',
        )

        self.assertEqual(approval.approval_mode, 'normal')
        self.assertEqual(approval.required_job_title, required_job)
        self.assertIsNone(approval.delegated_for_job_title)

    def test_dynamic_workflow_length_can_increase_and_decrease(self):
        level_one_job, _ = self.make_permission('Level 1', can_approve_purchase_order=True)
        level_two_job, _ = self.make_permission('Level 2', can_approve_purchase_order=True)
        level_three_job, level_three_permission = self.make_permission('Level 3', can_approve_purchase_order=True)
        ApprovalLevel.objects.create(
            workflow_type=ApprovalWorkflow.PURCHASE,
            order_number=1,
            job_title=level_one_job,
        )
        ApprovalLevel.objects.create(
            workflow_type=ApprovalWorkflow.PURCHASE,
            order_number=2,
            job_title=level_two_job,
        )

        self.assertTrue(is_workflow_complete(2, ApprovalWorkflow.PURCHASE))

        level_three = ApprovalLevel.objects.create(
            workflow_type=ApprovalWorkflow.PURCHASE,
            order_number=3,
            job_title=level_three_job,
        )
        self.assertFalse(is_workflow_complete(2, ApprovalWorkflow.PURCHASE))
        self.assertEqual(get_next_approval_level(ApprovalWorkflow.PURCHASE, 2), level_three)
        self.assertTrue(can_user_approve_spare_part_request(self.make_spare_request(acceptance=2), level_three_permission))

        level_three.delete()
        self.assertTrue(is_workflow_complete(2, ApprovalWorkflow.PURCHASE))

    def test_store_issue_and_achievement_report_use_dynamic_levels(self):
        store_job, store_permission = self.make_permission('Store Manager', can_approve_store_requisition=True)
        report_job, report_permission = self.make_permission('Report Manager', can_approve_achievement_report=True)
        ApprovalLevel.objects.create(
            workflow_type=ApprovalWorkflow.STORE_ISSUE,
            order_number=1,
            job_title=store_job,
        )
        ApprovalLevel.objects.create(
            workflow_type=ApprovalWorkflow.ACHIEVEMENT_REPORT,
            order_number=1,
            job_title=report_job,
        )

        store_request = self.make_spare_request(order_kind='store_requisition')
        report = CompleteReport.objects.create(
            maintenance_request=self.maintenance_request,
            complete_report='Done',
            status='awaiting_acceptenace',
        )

        self.assertTrue(can_user_approve_spare_part_request(store_request, store_permission))
        self.assertTrue(can_user_approve_complete_report(report, report_permission))

    def test_approval_level_order_is_unique_per_workflow(self):
        first_job, _ = self.make_permission('First', can_approve_purchase_order=True)
        second_job, _ = self.make_permission('Second', can_approve_purchase_order=True)
        ApprovalLevel.objects.create(
            workflow_type=ApprovalWorkflow.PURCHASE,
            order_number=1,
            job_title=first_job,
        )

        duplicate = ApprovalLevel(
            workflow_type=ApprovalWorkflow.PURCHASE,
            order_number=1,
            job_title=second_job,
        )

        with self.assertRaises(ValidationError):
            duplicate.full_clean()

    def test_purchase_approval_tracking_marks_approved_and_pending_levels(self):
        level_one_job, _ = self.make_permission('Department Manager', can_approve_purchase_order=True)
        level_two_job, _ = self.make_permission('Finance Manager', can_approve_purchase_order=True)
        approver = self.make_user_for_job('department-manager', level_one_job)
        level_one = ApprovalLevel.objects.create(
            workflow_type=ApprovalWorkflow.PURCHASE,
            order_number=1,
            job_title=level_one_job,
        )
        ApprovalLevel.objects.create(
            workflow_type=ApprovalWorkflow.PURCHASE,
            order_number=2,
            job_title=level_two_job,
        )
        spare_request = self.make_spare_request(acceptance=1)
        SparePartApproval.objects.create(
            request=spare_request,
            approver=approver,
            approval_level=level_one,
            decision='accepted',
        )

        sections = build_maintenance_approval_tracking_sections(
            self.maintenance_request,
            [spare_request],
            None,
        )

        self.assertEqual(sections[0]['workflow_label'], 'تعميدات طلب الشراء')
        self.assertEqual(len(sections[0]['levels']), 2)
        self.assertTrue(sections[0]['levels'][0]['is_approved'])
        self.assertEqual(sections[0]['levels'][0]['approved_by_job_title'], 'Department Manager')
        self.assertFalse(sections[0]['levels'][0]['approved_by_delegation'])
        self.assertTrue(sections[0]['levels'][1]['is_current_pending_level'])

    def test_store_issue_approval_tracking_uses_dynamic_levels(self):
        store_job, _ = self.make_permission('Store Manager', can_approve_store_requisition=True)
        ApprovalLevel.objects.create(
            workflow_type=ApprovalWorkflow.STORE_ISSUE,
            order_number=1,
            job_title=store_job,
        )
        store_request = self.make_spare_request(order_kind='store_requisition')

        sections = build_maintenance_approval_tracking_sections(
            self.maintenance_request,
            [store_request],
            None,
        )

        self.assertEqual(sections[0]['workflow_label'], 'تعميدات طلب الصرف من المخازن')
        self.assertEqual(sections[0]['levels'][0]['required_job_title'], 'Store Manager')
        self.assertTrue(sections[0]['levels'][0]['is_current_pending_level'])

    def test_achievement_report_approval_tracking_uses_dynamic_levels(self):
        report_job, _ = self.make_permission('Report Manager', can_approve_achievement_report=True)
        ApprovalLevel.objects.create(
            workflow_type=ApprovalWorkflow.ACHIEVEMENT_REPORT,
            order_number=1,
            job_title=report_job,
        )
        report = CompleteReport.objects.create(
            maintenance_request=self.maintenance_request,
            complete_report='Done',
            status='awaiting_acceptenace',
        )

        sections = build_maintenance_approval_tracking_sections(
            self.maintenance_request,
            [],
            report,
        )

        self.assertEqual(sections[0]['workflow_label'], 'تعميدات تقرير الإنجاز')
        self.assertEqual(sections[0]['levels'][0]['required_job_title'], 'Report Manager')
        self.assertTrue(sections[0]['levels'][0]['is_current_pending_level'])

    def test_approval_tracking_marks_delegated_approval(self):
        required_job, _ = self.make_permission('Department Manager', can_approve_purchase_order=True)
        delegate_job, _ = self.make_permission('General Manager', can_approve_purchase_order=True)
        delegate_user = self.make_user_for_job('general-manager', delegate_job)
        required_level = ApprovalLevel.objects.create(
            workflow_type=ApprovalWorkflow.PURCHASE,
            order_number=1,
            job_title=required_job,
        )
        spare_request = self.make_spare_request(acceptance=1)
        SparePartApproval.objects.create(
            request=spare_request,
            approver=delegate_user,
            approval_level=required_level,
            decision='accepted',
        )

        sections = build_maintenance_approval_tracking_sections(
            self.maintenance_request,
            [spare_request],
            None,
        )

        self.assertTrue(sections[0]['levels'][0]['is_approved'])
        self.assertTrue(sections[0]['levels'][0]['approved_by_delegation'])
        self.assertEqual(sections[0]['levels'][0]['approved_by_job_title'], 'General Manager')

    def test_approval_tracking_omits_missing_workflows(self):
        sections = build_maintenance_approval_tracking_sections(
            self.maintenance_request,
            [],
            None,
        )

        self.assertEqual(sections, [])

    def test_existing_workflow_without_configured_levels_returns_empty_section(self):
        spare_request = self.make_spare_request()

        sections = build_maintenance_approval_tracking_sections(
            self.maintenance_request,
            [spare_request],
            None,
        )

        self.assertEqual(sections[0]['workflow_label'], 'تعميدات طلب الشراء')
        self.assertFalse(sections[0]['has_configured_levels'])
        self.assertEqual(sections[0]['levels'], [])

    def test_card_summary_shows_current_responsible_job_title_and_employees(self):
        manager_job, _ = self.make_permission('Maintenance Manager', can_approve_purchase_order=True)
        first_user = self.make_user_for_job('ahmed', manager_job)
        second_user = self.make_user_for_job('ali', manager_job)
        ApprovalLevel.objects.create(
            workflow_type=ApprovalWorkflow.PURCHASE,
            order_number=1,
            job_title=manager_job,
        )
        spare_request = self.make_spare_request()

        summary = build_spare_part_card_summary(spare_request)
        approval = summary['approval']

        self.assertEqual(approval['progress_label'], 'تقدم تعميد الشراء')
        self.assertEqual(approval['progress_current'], 0)
        self.assertEqual(approval['progress_total'], 1)
        self.assertEqual(approval['current_level_order'], 1)
        self.assertEqual(approval['current_required_job_title'], 'Maintenance Manager')
        self.assertEqual(approval['employee_label'], 'الموظفون')
        self.assertIn(first_user.username, approval['current_required_employees'])
        self.assertIn(second_user.username, approval['current_required_employees'])


class MaintenanceTestMixin:
    def init_maintenance_fixtures(self):
        selectors.invalidate_sidebar_counts()
        selectors.invalidate_dashboard_cache()
        self.building = Building.objects.create(name='Central Building')
        self.floor = Floor.objects.create(building=self.building, name='First Floor')
        self.department = Department.objects.create(floor=self.floor, name='Radiology')
        self.other_department = Department.objects.create(floor=self.floor, name='Laboratory')
        self.specialty = Specialty.objects.create(name='HVAC')
        self.counter = 200

        self.dept_manager_job = JobTitle.objects.create(title_name='Department Head')
        self.dept_manager_perm = JobTitlePermission.objects.create(
            job_title=self.dept_manager_job,
            is_department_manager=True,
            can_add_maintenance=True,
            can_edit_pending_maintenance=True,
            can_approve_store_requisition=True,
            can_approve_purchase_order=True,
            can_approve_achievement_report=True,
        )
        self.engineer_job = JobTitle.objects.create(title_name='Maintenance Engineer')
        self.engineer_perm = JobTitlePermission.objects.create(
            job_title=self.engineer_job,
            is_engineer=True,
            can_add_spare_parts=True,
            can_edit_delete_pending_parts=True,
            can_confirm_issuance=True,
            can_add_achievement_report=True,
            can_edit_delete_pending_report=True,
        )
        self.supervisor_job = JobTitle.objects.create(title_name='Maintenance Supervisor')
        self.supervisor_perm = JobTitlePermission.objects.create(
            job_title=self.supervisor_job,
            can_approve_maintenance=True,
            can_view_all_departments=True,
            can_view_dashboard=True,
            can_add_maintenance=True,
            can_edit_pending_maintenance=True,
            can_approve_purchase_order=True,
            can_approve_store_requisition=True,
            can_approve_achievement_report=True,
        )
        self.procurement_job = JobTitle.objects.create(title_name='Procurement Officer')
        self.procurement_perm = JobTitlePermission.objects.create(
            job_title=self.procurement_job,
            can_view_all_departments=True,
            can_register_spare_part_available=True,
            can_approve_purchase_order=True,
        )
        self.store_job = JobTitle.objects.create(title_name='Store Keeper')
        self.store_perm = JobTitlePermission.objects.create(
            job_title=self.store_job,
            can_view_all_departments=True,
            can_issue_from_store=True,
            can_approve_store_requisition=True,
        )
        self.plain_job = JobTitle.objects.create(title_name='Observer')
        self.plain_perm = JobTitlePermission.objects.create(job_title=self.plain_job)

        self.dept_manager = self.create_user_with_profile(
            'dept_mgr',
            self.dept_manager_job,
            first_name='Dept',
            last_name='Manager',
            managing_department=self.department,
        )
        self.other_dept_manager = self.create_user_with_profile(
            'other_dept_mgr',
            self.dept_manager_job,
            first_name='Other',
            last_name='Manager',
            managing_department=self.other_department,
        )
        self.engineer = self.create_user_with_profile(
            'eng_user',
            self.engineer_job,
            first_name='Eng',
            last_name='One',
            specialty=self.specialty,
        )
        self.supervisor = self.create_user_with_profile(
            'sup_user',
            self.supervisor_job,
            first_name='Sup',
            last_name='User',
        )
        self.procurement = self.create_user_with_profile(
            'proc_user',
            self.procurement_job,
            first_name='Proc',
            last_name='User',
        )
        self.store_keeper = self.create_user_with_profile(
            'store_user',
            self.store_job,
            first_name='Store',
            last_name='User',
        )
        self.plain_user = self.create_user_with_profile(
            'plain_user',
            self.plain_job,
            first_name='Plain',
            last_name='User',
        )

    def create_user_with_profile(
        self,
        username,
        job_title,
        *,
        first_name='',
        last_name='',
        specialty=None,
        managing_department=None,
    ):
        self.counter += 1
        user = User.objects.create_user(
            username=username,
            password='password123',
            first_name=first_name,
            last_name=last_name,
        )
        Profile.objects.create(
            user=user,
            job_title=job_title,
            specialty=specialty,
            managing_department=managing_department,
            phone_number=f'710000{self.counter}',
            employee_id=f'MNT-{self.counter}',
        )
        return user

    def setup_approval_levels(self):
        self.purchase_level_1 = ApprovalLevel.objects.create(
            workflow_type=ApprovalWorkflow.PURCHASE,
            order_number=1,
            job_title=self.supervisor_job,
        )
        self.purchase_level_2 = ApprovalLevel.objects.create(
            workflow_type=ApprovalWorkflow.PURCHASE,
            order_number=2,
            job_title=self.procurement_job,
        )
        self.store_level_1 = ApprovalLevel.objects.create(
            workflow_type=ApprovalWorkflow.STORE_ISSUE,
            order_number=1,
            job_title=self.store_job,
        )
        self.report_level_1 = ApprovalLevel.objects.create(
            workflow_type=ApprovalWorkflow.ACHIEVEMENT_REPORT,
            order_number=1,
            job_title=self.supervisor_job,
        )


class MaintenanceSelectorsTests(MaintenanceTestMixin, TestCase):
    def setUp(self):
        self.init_maintenance_fixtures()
        self.setup_approval_levels()
        self.pending_req = MaintenanceRequest.objects.create(
            description='AC leakage in Radiology',
            requester=self.dept_manager,
            department=self.department,
            required_specialty=self.specialty,
            priority='critical',
            status='pending',
        )
        self.active_req = MaintenanceRequest.objects.create(
            description='Chiller noise',
            requester=self.other_dept_manager,
            department=self.other_department,
            required_specialty=self.specialty,
            assigned_technician=self.engineer.profile,
            priority='low',
            status='awaiting_parts',
        )
        self.completed_req = MaintenanceRequest.objects.create(
            description='Fan repaired',
            requester=self.dept_manager,
            department=self.department,
            required_specialty=self.specialty,
            assigned_technician=self.engineer.profile,
            priority='medium',
            status='completed',
            completed_at=timezone.now(),
        )
        self.spare_req = SparePartRequest.objects.create(
            maintenance_request=self.active_req,
            engineer=self.engineer.profile,
            order_kind='purchase_requisition',
            description='Compressor belt',
            status='awaiting_for_accepenace',
        )
        SpareParts.objects.create(order=self.spare_req, part_name='V-Belt', quantity=2)
        self.issued_spare_req = SparePartRequest.objects.create(
            maintenance_request=self.completed_req,
            engineer=self.engineer.profile,
            order_kind='store_requisition',
            description='Air filter',
            status='avaliable_parts_issued',
            acceptance=1,
            completed_at=timezone.now(),
        )
        SpareParts.objects.create(order=self.issued_spare_req, part_name='Filter', quantity=1, acceptance=1)
        self.report = CompleteReport.objects.create(
            maintenance_request=self.completed_req,
            complete_report='Replaced fan motor',
            status='accepted',
            acceptance=1,
        )

    def test_visibility_and_or_404_selectors(self):
        self.assertTrue(selectors.user_has_all_departments_access(user=self.supervisor))
        self.assertFalse(selectors.user_has_all_departments_access(user=self.dept_manager))
        self.assertTrue(selectors.user_can_view_dashboard(user=self.supervisor))
        self.assertFalse(selectors.user_can_view_dashboard(user=self.dept_manager))

        dept_visible = list(selectors.get_visible_maintenance_requests(user=self.dept_manager))
        self.assertIn(self.pending_req, dept_visible)
        self.assertIn(self.completed_req, dept_visible)
        self.assertNotIn(self.active_req, dept_visible)

        active_sup = list(selectors.get_active_maintenance_requests(user=self.supervisor))
        self.assertEqual(set(active_sup), {self.pending_req, self.active_req})
        final_sup = list(selectors.get_final_maintenance_requests(user=self.supervisor))
        self.assertEqual(final_sup, [self.completed_req])

        self.assertEqual(
            selectors.get_visible_maintenance_request_or_404(user=self.supervisor, pk=self.pending_req.pk),
            self.pending_req,
        )
        self.assertEqual(
            selectors.get_visible_spare_part_request_or_404(user=self.supervisor, pk=self.spare_req.pk),
            self.spare_req,
        )
        self.assertEqual(
            selectors.get_visible_complete_report_or_404(user=self.supervisor, pk=self.report.pk),
            self.report,
        )

    def test_filtering_sorting_and_filter_options(self):
        base_qs = selectors.get_active_maintenance_requests(
            user=self.supervisor,
            queryset=selectors.maintenance_queryset(),
        )
        filtered = selectors.apply_maintenance_filters(
            queryset=base_qs,
            user=self.supervisor,
            q='leakage',
            status='pending',
            department=self.department.pk,
            priority='critical',
            only_my_actions='1',
        )
        self.assertEqual(list(filtered), [self.pending_req])

        sorted_qs = list(selectors.apply_maintenance_sorting(queryset=base_qs, sort='priority'))
        self.assertEqual(sorted_qs[0], self.pending_req)

        options = selectors.get_maintenance_filter_options(base_queryset=base_qs, user=self.supervisor)
        self.assertTrue(options['statuses'])
        self.assertEqual(len(options['departments']), 2)

        hist_qs = selectors.get_final_maintenance_requests(
            user=self.supervisor,
            queryset=selectors.maintenance_queryset(),
        )
        hist_filtered = selectors.apply_maintenance_history_filters(
            queryset=hist_qs,
            q=str(self.completed_req.pk),
            status='completed',
        )
        self.assertEqual(list(hist_filtered), [self.completed_req])
        self.assertEqual(
            list(selectors.apply_maintenance_history_sorting(queryset=hist_qs, sort='id_asc')),
            [self.completed_req],
        )

        spare_qs = selectors.get_active_spare_part_requests(
            user=self.supervisor,
            queryset=selectors.spare_part_request_queryset(),
        )
        spare_filtered = selectors.apply_spare_part_filters(
            queryset=spare_qs,
            user=self.supervisor,
            q='V-Belt',
            order_kind='purchase_requisition',
            only_my_actions=True,
        )
        self.assertEqual(list(spare_filtered), [self.spare_req])
        spare_hist_qs = selectors.get_final_spare_part_requests(
            user=self.supervisor,
            queryset=selectors.spare_part_request_queryset(),
        )
        self.assertEqual(
            list(selectors.apply_spare_part_history_filters(queryset=spare_hist_qs, q='Filter')),
            [self.issued_spare_req],
        )

    def test_context_builders_notifications_and_dashboard_selectors(self):
        items, show_modals = selectors.build_maintenance_list_items(
            objects=[self.pending_req, self.active_req],
            user=self.supervisor,
        )
        self.assertEqual(len(items), 2)
        self.assertTrue(show_modals)
        self.assertTrue(items[1].can_approve_spare_part_from_card)

        detail_ctx = selectors.build_maintenance_detail_context(
            maintenance_request=self.active_req,
            user=self.supervisor,
        )
        self.assertIn('approval_tracking_sections', detail_ctx)
        self.assertTrue(detail_ctx['spare_part_requests'][0].can_approve)

        spare_items = selectors.build_spare_part_list_items(
            objects=[self.spare_req],
            user=self.supervisor,
        )
        self.assertTrue(spare_items[0].can_take_approval_action)
        self.assertTrue(spare_items[0].approval_actions)

        spare_detail_ctx = selectors.build_spare_part_detail_context(
            part_request=self.spare_req,
            user=self.supervisor,
        )
        self.assertEqual(spare_detail_ctx['next_approval_level'], self.purchase_level_1)

        with self.assertRaises(PermissionDenied):
            selectors.normalize_requested_approval_mode(value='invalid_mode')
        self.assertEqual(selectors.normalize_requested_approval_mode(value='delegated'), 'delegated')

        unread_notif = Notification.objects.create(
            recipient=self.dept_manager,
            title='N1',
            message='Visible',
            related_maintenance_request=self.pending_req,
            url=reverse('request_maintenance_details', kwargs={'pk': self.pending_req.pk}),
        )
        hidden_notif = Notification.objects.create(
            recipient=self.dept_manager,
            title='N2',
            message='Hidden',
            related_maintenance_request=self.active_req,
            url=reverse('request_maintenance_details', kwargs={'pk': self.active_req.pk}),
            is_read=True,
        )
        unread_qs, status_filter = selectors.user_notifications_queryset(user=self.dept_manager, status='unread')
        self.assertEqual(status_filter, 'unread')
        self.assertEqual(list(unread_qs), [unread_notif])
        self.assertEqual(selectors.unread_notifications_count(user=self.dept_manager), 1)
        self.assertEqual(
            selectors.resolve_notification_redirect_url(
                user=self.dept_manager,
                notification=unread_notif,
                allowed_hosts={'testserver'},
            ),
            reverse('request_maintenance_details', kwargs={'pk': self.pending_req.pk}),
        )
        with self.assertRaises(PermissionDenied):
            selectors.resolve_notification_redirect_url(
                user=self.dept_manager,
                notification=hidden_notif,
                allowed_hosts={'testserver'},
            )

        sidebar = selectors.get_sidebar_counts(user=self.supervisor)
        self.assertEqual(sidebar['maintenance_action_required_count'], 2)
        self.assertEqual(sidebar['spare_part_action_required_count'], 1)

        custom_range = selectors.get_dashboard_date_range(
            period='custom',
            from_date='2026-02-10',
            to_date='2026-02-01',
        )
        self.assertLessEqual(custom_range['start_date'], custom_range['end_date'])
        dash_ctx = selectors.build_maintenance_dashboard_context(
            user=self.supervisor,
            period='today',
        )
        self.assertTrue(dash_ctx['dashboard_has_data'])
        self.assertIn('kpis', dash_ctx)


class MaintenanceServicesTests(MaintenanceTestMixin, TestCase):
    def setUp(self):
        self.init_maintenance_fixtures()
        self.setup_approval_levels()

    def test_maintenance_create_update_delete_and_validation(self):
        unassigned_mgr_user = self.create_user_with_profile('mgr_no_dept', self.dept_manager_job)
        with self.assertRaises(ValidationError) as ctx:
            services.maintenance_request_create(
                actor=unassigned_mgr_user,
                description='Broken AC',
                required_specialty=self.specialty,
            )
        self.assertIn('department', ctx.exception.message_dict)
        self.assertIn('__all__', ctx.exception.message_dict)

        with self.assertRaises(PermissionDenied):
            services.maintenance_request_create(
                actor=self.plain_user,
                description='Broken AC',
                required_specialty=self.specialty,
                department=self.department,
            )

        with self.assertRaises(ValidationError):
            services.maintenance_request_create(
                actor=self.supervisor,
                description='Missing dept',
                required_specialty=self.specialty,
                department=None,
            )

        created = services.maintenance_request_create(
            actor=self.dept_manager,
            description='Chiller fault',
            required_specialty=self.specialty,
            department=self.other_department,  # overridden to managing_department
            priority='high',
        )
        self.assertEqual(created.department, self.department)
        self.assertEqual(created.status, 'pending')
        self.assertTrue(AuditLog.objects.filter(model_name='MaintenanceRequest', object_id=str(created.pk)).exists())
        self.assertTrue(Notification.objects.filter(recipient=self.supervisor, related_maintenance_request=created).exists())

        updated = services.maintenance_request_update(
            maintenance_request=created,
            actor=self.dept_manager,
            description='Chiller fault updated',
            department=self.department,
            required_specialty=self.specialty,
            priority='critical',
        )
        self.assertEqual(updated.description, 'Chiller fault updated')
        self.assertEqual(updated.priority, 'critical')

        services.maintenance_request_delete(maintenance_request=updated, actor=self.dept_manager)
        self.assertFalse(MaintenanceRequest.objects.filter(pk=created.pk).exists())

    def test_reject_and_assignment_workflow_services(self):
        req = services.maintenance_request_create(
            actor=self.dept_manager,
            description='Pump leak',
            required_specialty=self.specialty,
        )
        with self.assertRaises(ValidationError):
            services.maintenance_request_reject(maintenance_request=req, actor=self.supervisor, cause='   ')

        rejected = services.maintenance_request_reject(
            maintenance_request=req,
            actor=self.supervisor,
            cause='Duplicate request',
        )
        self.assertEqual(rejected.status, 'rejected')
        self.assertTrue(rejected.is_rejected)

        req2 = services.maintenance_request_create(
            actor=self.dept_manager,
            description='Generator check',
            required_specialty=self.specialty,
        )
        with self.assertRaises(ValidationError):
            services.maintenance_request_approve(maintenance_request=req2, actor=self.supervisor, engineer_id='')
        with self.assertRaises(ValidationError):
            services.maintenance_request_approve(
                maintenance_request=req2,
                actor=self.supervisor,
                engineer=self.plain_user.profile,
            )

        assigned = services.maintenance_request_approve(
            maintenance_request=req2,
            actor=self.supervisor,
            engineer_id=self.engineer.profile.pk,
        )
        self.assertEqual(assigned.status, 'assigned')
        self.assertEqual(assigned.assigned_technician, self.engineer.profile)

        rejected_assign = services.maintenance_request_execute_assignment(
            maintenance_request=assigned,
            actor=self.engineer,
            action='reject_assignment',
        )
        self.assertEqual(rejected_assign.status, 'reject_assignment')
        self.assertIsNone(rejected_assign.assigned_technician)

        reassigned = services.maintenance_request_approve(
            maintenance_request=rejected_assign,
            actor=self.supervisor,
            engineer=self.engineer.profile,
        )
        started = services.maintenance_request_execute_assignment(
            maintenance_request=reassigned,
            actor=self.engineer,
            action='accept_assignment',
        )
        self.assertEqual(started.status, 'accept_assignment_start_progress')

    def test_full_spare_part_purchase_and_complete_report_services(self):
        req = services.maintenance_request_create(
            actor=self.dept_manager,
            description='AC compressor failure',
            required_specialty=self.specialty,
        )
        services.maintenance_request_approve(
            maintenance_request=req,
            actor=self.supervisor,
            engineer=self.engineer.profile,
        )
        services.maintenance_request_execute_assignment(
            maintenance_request=req,
            actor=self.engineer,
            action='accept_assignment',
        )

        with self.assertRaises(ValidationError):
            services.spare_part_request_create(
                maintenance_request=req,
                actor=self.engineer,
                order_kind='purchase_requisition',
                description='No parts',
                parts=[],
            )
        with self.assertRaises(ValidationError):
            services.spare_part_request_create(
                maintenance_request=req,
                actor=self.engineer,
                order_kind='purchase_requisition',
                description='Zero qty',
                parts=[{'part_name': 'Valve', 'quantity': 0}],
            )

        spare_req = services.spare_part_request_create(
            maintenance_request=req,
            actor=self.engineer,
            order_kind='purchase_requisition',
            description='Need compressor and valve',
            parts=[
                {'part_name': 'Compressor', 'quantity': 1},
                {'part_name': 'Valve', 'quantity': 2},
            ],
        )
        req.refresh_from_db()
        self.assertEqual(req.status, 'awaiting_parts')
        self.assertEqual(spare_req.spare_parts.count(), 2)

        # Partial rejection at level 1 -> only Valve rejected, Compressor advances
        valve = spare_req.spare_parts.get(part_name='Valve')
        with self.assertRaises(ValidationError):
            services.reject_spare_part_request(
                spare_part_request=spare_req,
                actor=self.supervisor,
                cause='   ',
            )
        services.reject_spare_part_request(
            spare_part_request=spare_req,
            actor=self.supervisor,
            cause='Valve already in stock',
            rejected_part_ids=[valve.pk],
        )
        self.assertEqual(spare_req.acceptance, 1)
        self.assertEqual(spare_req.status, 'awaiting_for_accepenace')
        with self.assertRaises(PermissionDenied):
            services.approve_spare_part_request(spare_part_request=spare_req, actor=self.supervisor)

        # Level 2 approval -> waiting_purchase_accepted_parts -> mark_available -> issue -> confirm
        services.approve_spare_part_request(spare_part_request=spare_req, actor=self.procurement)
        self.assertEqual(spare_req.status, 'waiting_purchase_accepted_parts')

        services.approve_spare_part_request(
            spare_part_request=spare_req,
            actor=self.procurement,
            action='mark_available',
        )
        self.assertEqual(spare_req.status, 'bought_available_parts')

        services.approve_spare_part_request(
            spare_part_request=spare_req,
            actor=self.store_keeper,
            action='issue',
        )
        self.assertEqual(spare_req.status, 'avaliable_parts_issued_waiting_confirmation')

        services.approve_spare_part_request(
            spare_part_request=spare_req,
            actor=self.engineer,
            action='confirm_issuance',
        )
        self.assertEqual(spare_req.status, 'avaliable_parts_issued')
        req.refresh_from_db()
        self.assertEqual(req.status, 'obtained_parts')

        # Complete report submit -> reject -> resubmit -> approve
        with self.assertRaises(ValidationError):
            services.complete_report_submit(
                maintenance_request=req,
                actor=self.engineer,
                complete_report_text='   ',
            )
        report = services.complete_report_submit(
            maintenance_request=req,
            actor=self.engineer,
            complete_report_text='Installed new compressor',
        )
        req.refresh_from_db()
        self.assertEqual(req.status, 'awaiting_completed_report_acceptenace')

        with self.assertRaises(ValidationError):
            services.complete_report_reject(
                actor=self.supervisor,
                cause='',
                report=report,
            )
        services.complete_report_reject(
            actor=self.supervisor,
            cause='Add serial number',
            report=report,
        )
        req.refresh_from_db()
        self.assertEqual(req.status, 'completed_report_rejected')

        resubmitted = services.complete_report_submit(
            maintenance_request=req,
            actor=self.engineer,
            complete_report_text='Installed new compressor SN-991',
        )
        self.assertEqual(resubmitted.pk, report.pk)
        self.assertEqual(resubmitted.acceptance, 0)
        self.assertFalse(resubmitted.approvals.exists())

        approved_report = services.complete_report_approve(
            actor=self.supervisor,
            report=resubmitted,
        )
        self.assertEqual(approved_report.status, 'accepted')
        req.refresh_from_db()
        self.assertEqual(req.status, 'completed')
        self.assertIsNotNone(req.completed_at)

    def test_spare_part_reject_resubmit_and_notification_services(self):
        req = services.maintenance_request_create(
            actor=self.dept_manager,
            description='Panel repair',
            required_specialty=self.specialty,
        )
        services.maintenance_request_approve(
            maintenance_request=req,
            actor=self.supervisor,
            engineer=self.engineer.profile,
        )
        services.maintenance_request_execute_assignment(
            maintenance_request=req,
            actor=self.engineer,
            action='accept_assignment',
        )
        spare_req = services.spare_part_request_create(
            maintenance_request=req,
            actor=self.engineer,
            order_kind='store_requisition',
            description='Breaker needed',
            parts=[{'part_name': 'Breaker 20A', 'quantity': 1}],
        )
        services.reject_spare_part_request(
            spare_part_request=spare_req,
            actor=self.store_keeper,
            cause='Wrong rating',
        )
        self.assertEqual(spare_req.status, 'rejected')
        req.refresh_from_db()
        self.assertEqual(req.status, 'spare_parts_rejected')

        resubmitted = services.spare_part_request_resubmit(
            spare_part_request=spare_req,
            actor=self.engineer,
            order_kind='store_requisition',
            description='Breaker 32A needed',
            parts=[{'part_name': 'Breaker 32A', 'quantity': 2}],
        )
        self.assertEqual(resubmitted.status, 'awaiting_for_accepenace')
        self.assertFalse(resubmitted.approvals.exists())

        notif = Notification.objects.filter(recipient=self.engineer).first()
        with self.assertRaises(PermissionDenied):
            services.mark_notification_as_read(notification=notif, actor=self.supervisor)
        services.mark_notification_as_read(notification=notif, actor=self.engineer)
        notif.refresh_from_db()
        self.assertTrue(notif.is_read)

        Notification.objects.create(recipient=self.engineer, title='Extra', message='Unread')
        updated_count = services.mark_all_notifications_as_read(user=self.engineer)
        self.assertGreaterEqual(updated_count, 1)

    def test_duplicate_complete_report_submit_raises_validation_error_and_prevents_duplicates(self):
        req = services.maintenance_request_create(
            actor=self.dept_manager,
            description='Chiller compressor check',
            required_specialty=self.specialty,
        )
        services.maintenance_request_approve(
            maintenance_request=req,
            actor=self.supervisor,
            engineer=self.engineer.profile,
        )
        services.maintenance_request_execute_assignment(
            maintenance_request=req,
            actor=self.engineer,
            action='accept_assignment',
        )
        stale_req = MaintenanceRequest.objects.get(pk=req.pk)

        report = services.complete_report_submit(
            maintenance_request=req,
            actor=self.engineer,
            complete_report_text='Completed initial repair',
        )
        self.assertEqual(CompleteReport.objects.filter(maintenance_request=req).count(), 1)

        with self.assertRaises(ValidationError):
            services.complete_report_submit(
                maintenance_request=stale_req,
                actor=self.engineer,
                complete_report_text='Duplicate submission',
            )
        self.assertEqual(CompleteReport.objects.filter(maintenance_request=req).count(), 1)

        self.assertIn(
            'unique_complete_report_per_maintenance_request',
            [c.name for c in CompleteReport._meta.constraints],
        )
        self.assertEqual(CompleteReport.objects.filter(maintenance_request=req).count(), 1)

        req2 = services.maintenance_request_create(
            actor=self.dept_manager,
            description='Pump seal replacement',
            required_specialty=self.specialty,
        )
        services.maintenance_request_approve(
            maintenance_request=req2,
            actor=self.supervisor,
            engineer=self.engineer.profile,
        )
        services.maintenance_request_execute_assignment(
            maintenance_request=req2,
            actor=self.engineer,
            action='accept_assignment',
        )
        with transaction.atomic():
            with patch.object(CompleteReport, 'save', side_effect=IntegrityError('duplicate')):
                with self.assertRaises(ValidationError):
                    services.complete_report_submit(
                        maintenance_request=req2,
                        actor=self.engineer,
                        complete_report_text='Simulated race',
                    )
            # Outer transaction remains usable after savepoint rollback
            self.assertEqual(MaintenanceRequest.objects.get(pk=req2.pk).status, 'accept_assignment_start_progress')
        self.assertEqual(report.maintenance_request_id, req.pk)

    def test_duplicate_spare_part_and_complete_report_approvals_raise_validation_error(self):
        req = services.maintenance_request_create(
            actor=self.dept_manager,
            description='Valve replacement',
            required_specialty=self.specialty,
        )
        services.maintenance_request_approve(
            maintenance_request=req,
            actor=self.supervisor,
            engineer=self.engineer.profile,
        )
        services.maintenance_request_execute_assignment(
            maintenance_request=req,
            actor=self.engineer,
            action='accept_assignment',
        )
        spare_req = services.spare_part_request_create(
            maintenance_request=req,
            actor=self.engineer,
            order_kind='purchase_requisition',
            description='Need control valve',
            parts=[{'part_name': 'Control Valve', 'quantity': 1}],
        )

        # Pre-existing approval at level 1 while acceptance is still 0 triggers ValidationError cleanly
        SparePartApproval.objects.create(
            request=spare_req,
            approver=self.supervisor,
            approval_level=self.purchase_level_1,
            decision='accepted',
        )
        with self.assertRaises(ValidationError):
            services.approve_spare_part_request(
                spare_part_request=spare_req,
                actor=self.supervisor,
            )
        with self.assertRaises(ValidationError):
            services.reject_spare_part_request(
                spare_part_request=spare_req,
                actor=self.supervisor,
                cause='Duplicate reject',
            )
        self.assertEqual(SparePartApproval.objects.filter(request=spare_req).count(), 1)

        # IntegrityError during approval save is converted via nested savepoint without aborting outer tx
        SparePartApproval.objects.filter(request=spare_req).delete()
        with transaction.atomic():
            with patch.object(SparePartApproval, 'save', side_effect=IntegrityError('duplicate level')):
                with self.assertRaises(ValidationError):
                    services.approve_spare_part_request(
                        spare_part_request=spare_req,
                        actor=self.supervisor,
                    )
            self.assertEqual(SparePartRequest.objects.get(pk=spare_req.pk).acceptance, 0)

        # Complete spare part flow so engineer can submit complete report
        services.approve_spare_part_request(spare_part_request=spare_req, actor=self.supervisor)
        services.approve_spare_part_request(spare_part_request=spare_req, actor=self.procurement)
        services.approve_spare_part_request(
            spare_part_request=spare_req,
            actor=self.procurement,
            action='mark_available',
        )
        services.approve_spare_part_request(
            spare_part_request=spare_req,
            actor=self.store_keeper,
            action='issue',
        )
        services.approve_spare_part_request(
            spare_part_request=spare_req,
            actor=self.engineer,
            action='confirm_issuance',
        )

        report = services.complete_report_submit(
            maintenance_request=req,
            actor=self.engineer,
            complete_report_text='Replaced control valve',
        )
        CompleteReportApproval.objects.create(
            report=report,
            approver=self.supervisor,
            approval_level=self.report_level_1,
            decision='accepted',
        )
        with self.assertRaises(ValidationError):
            services.complete_report_approve(actor=self.supervisor, report=report)
        with self.assertRaises(ValidationError):
            services.complete_report_reject(
                actor=self.supervisor,
                cause='Duplicate reject',
                report=report,
            )
        self.assertEqual(CompleteReportApproval.objects.filter(report=report).count(), 1)

        CompleteReportApproval.objects.filter(report=report).delete()
        with transaction.atomic():
            with patch.object(CompleteReportApproval, 'save', side_effect=IntegrityError('duplicate level')):
                with self.assertRaises(ValidationError):
                    services.complete_report_approve(actor=self.supervisor, report=report)
            self.assertEqual(CompleteReport.objects.get(pk=report.pk).acceptance, 0)

    def test_stale_maintenance_instance_respects_locked_db_state(self):
        req = services.maintenance_request_create(
            actor=self.dept_manager,
            description='Exhaust fan noise',
            required_specialty=self.specialty,
        )
        stale_req = MaintenanceRequest.objects.get(pk=req.pk)

        services.maintenance_request_approve(
            maintenance_request=req,
            actor=self.supervisor,
            engineer=self.engineer.profile,
        )
        with self.assertRaises(PermissionDenied):
            services.maintenance_request_reject(
                maintenance_request=stale_req,
                actor=self.supervisor,
                cause='Late rejection on stale object',
            )
        req.refresh_from_db()
        self.assertEqual(req.status, 'assigned')


class Phase2PartialRenderingTests(MaintenanceTestMixin, TestCase):
    def setUp(self):
        cache.set('licensing:system_status:valid', True, timeout=7200)
        self.init_maintenance_fixtures()
        self.setup_approval_levels()
        for permissions in (
            getattr(self.dept_manager.profile.job_title, 'permissions', None),
            getattr(self.other_dept_manager.profile.job_title, 'permissions', None),
        ):
            if permissions is not None:
                permissions.can_view_dashboard = True
                permissions.save(update_fields=['can_view_dashboard'])
        self.client.force_login(self.dept_manager)

    def tearDown(self):
        cache.delete('licensing:system_status:valid')

    def test_dashboard_hx_request_returns_partial_and_private_headers(self):
        response = self.client.get(
            reverse('maintenance_dashboard'),
            {'section': 'kpis', 'period': 'last_30_days'},
            HTTP_HX_REQUEST='true',
        )
        self.assertEqual(response.status_code, 200)
        content = response.content.decode('utf-8')
        self.assertNotIn('<html', content.lower())
        self.assertIn('إجمالي الطلبات', content)
        self.assertEqual(response['Cache-Control'], 'private, no-cache')
        self.assertIn('Cookie', response['Vary'])
        self.assertIn('Accept-Encoding', response['Vary'])
        self.assertTrue(response['ETag'].startswith('"'))

    def test_dashboard_etag_round_trip_and_query_invalidation(self):
        url = reverse('maintenance_dashboard')
        first = self.client.get(
            url,
            {'section': 'kpis', 'period': 'last_7_days'},
            HTTP_HX_REQUEST='true',
        )
        second = self.client.get(
            url,
            {'section': 'kpis', 'period': 'last_7_days'},
            HTTP_HX_REQUEST='true',
            HTTP_IF_NONE_MATCH=first['ETag'],
        )
        self.assertEqual(second.status_code, 304)

        changed_query = self.client.get(
            url,
            {'section': 'kpis', 'period': 'last_90_days'},
            HTTP_HX_REQUEST='true',
        )
        self.assertEqual(changed_query.status_code, 200)
        self.assertNotEqual(changed_query['ETag'], first['ETag'])

    def test_cross_user_dashboard_etag_is_isolated(self):
        first = self.client.get(
            reverse('maintenance_dashboard'),
            {'section': 'kpis', 'period': 'last_30_days'},
            HTTP_HX_REQUEST='true',
        )
        self.client.force_login(self.other_dept_manager)
        second = self.client.get(
            reverse('maintenance_dashboard'),
            {'section': 'kpis', 'period': 'last_30_days'},
            HTTP_HX_REQUEST='true',
        )
        self.assertNotEqual(first['ETag'], second['ETag'])

    def test_maintenance_and_spare_part_hx_lists_return_fragments(self):
        maintenance_response = self.client.get(
            reverse('request_list'),
            {'status': 'pending'},
            HTTP_HX_REQUEST='true',
        )
        self.assertEqual(maintenance_response.status_code, 200)
        maintenance_content = maintenance_response.content.decode('utf-8')
        self.assertNotIn('<html', maintenance_content.lower())
        self.assertIn('maintenance-results', maintenance_content)
        self.assertEqual(maintenance_response['Cache-Control'], 'private, no-cache')
        self.assertIn('Accept-Encoding', maintenance_response['Vary'])

        spare_response = self.client.get(
            reverse('spare_part_list'),
            {'status': 'awaiting_for_accepenace'},
            HTTP_HX_REQUEST='true',
        )
        self.assertEqual(spare_response.status_code, 200)
        spare_content = spare_response.content.decode('utf-8')
        self.assertNotIn('<html', spare_content.lower())
        self.assertIn('spare-part-results', spare_content)
        self.assertEqual(spare_response['Cache-Control'], 'private, no-cache')

    def test_list_etag_round_trip_and_permission_filter_change(self):
        first = self.client.get(
            reverse('request_list'),
            {'status': 'pending', 'sort': 'newest'},
            HTTP_HX_REQUEST='true',
        )
        second = self.client.get(
            reverse('request_list'),
            {'status': 'pending', 'sort': 'newest'},
            HTTP_HX_REQUEST='true',
            HTTP_IF_NONE_MATCH=first['ETag'],
        )
        self.assertEqual(second.status_code, 304)

        filtered = self.client.get(
            reverse('request_list'),
            {'status': 'assigned', 'sort': 'updated'},
            HTTP_HX_REQUEST='true',
        )
        self.assertEqual(filtered.status_code, 200)
        self.assertNotEqual(filtered['ETag'], first['ETag'])

    def test_list_etag_changes_when_global_cache_version_changes(self):
        first = self.client.get(
            reverse('request_list'),
            {'status': 'pending'},
            HTTP_HX_REQUEST='true',
        )
        cache.incr(selectors.SIDEBAR_COUNTS_GLOBAL_VERSION_KEY)
        changed = self.client.get(
            reverse('request_list'),
            {'status': 'pending'},
            HTTP_HX_REQUEST='true',
        )
        self.assertNotEqual(first['ETag'], changed['ETag'])

    def test_list_etag_changes_when_permission_scope_changes(self):
        from Servicing.http_cache import permission_scope_hash

        normal_scope = permission_scope_hash('can_add_maintenance=true|can_view_dashboard=true')
        restricted_scope = permission_scope_hash('can_add_maintenance=false|can_view_dashboard=true')
        self.assertNotEqual(normal_scope, restricted_scope)


class Phase1IdempotencyTests(MaintenanceTestMixin, TestCase):
    def setUp(self):
        cache.set('licensing:system_status:valid', True, timeout=7200)
        self.init_maintenance_fixtures()

    def tearDown(self):
        cache.delete('licensing:system_status:valid')

    def test_duplicate_create_key_creates_one_record_audit_and_notifications(self):
        from maintenance import idempotency

        self.client.force_login(self.dept_manager)
        payload = {
            'description': 'Idempotent MRI fan fault',
            'required_specialty': self.specialty.pk,
            'priority': 'high',
            '_idempotency_key': '550e8400-e29b-41d4-a716-446655440000',
        }
        first = self.client.post(reverse('request_create'), payload)
        self.assertEqual(first.status_code, 302)
        created = MaintenanceRequest.objects.get(description='Idempotent MRI fan fault')

        audit_count = AuditLog.objects.filter(
            model_name='MaintenanceRequest',
            object_id=str(created.pk),
            action_type=AuditLog.ACTION_CREATE,
        ).count()
        notification_count = Notification.objects.count()

        second = self.client.post(reverse('request_create'), payload)
        self.assertEqual(second.status_code, 302)

        self.assertEqual(
            MaintenanceRequest.objects.filter(description='Idempotent MRI fan fault').count(),
            1,
        )
        self.assertEqual(
            AuditLog.objects.filter(
                model_name='MaintenanceRequest',
                object_id=str(created.pk),
                action_type=AuditLog.ACTION_CREATE,
            ).count(),
            audit_count,
        )
        self.assertEqual(Notification.objects.count(), notification_count)

    def test_concurrent_http_duplicate_returns_conflict_without_create(self):
        from maintenance import idempotency

        self.client.force_login(self.dept_manager)
        raw_key = '550e8400-e29b-41d4-a716-446655440099'
        cache_key = idempotency.build_idempotency_cache_key(
            route='maintenance_request_create',
            user_id=self.dept_manager.pk,
            object_id='create',
            idempotency_key=raw_key,
            action_mode='create',
        )
        cache.delete(cache_key)
        state = idempotency.begin_idempotency(cache_key=cache_key)
        self.assertEqual(state['outcome'], 'acquired')

        response = self.client.post(
            reverse('request_create'),
            {
                'description': 'Concurrent conflict test',
                'required_specialty': self.specialty.pk,
                'priority': 'high',
                '_idempotency_key': raw_key,
            },
        )
        self.assertEqual(response.status_code, 409)
        self.assertFalse(
            MaintenanceRequest.objects.filter(description='Concurrent conflict test').exists()
        )
        cache.delete(cache_key)

    def test_processing_lock_and_completed_replay_are_clean(self):
        from maintenance import idempotency

        key = idempotency.build_idempotency_cache_key(
            route='maintenance_request_create',
            user_id=10,
            object_id='create',
            idempotency_key='550e8400-e29b-41d4-a716-446655440001',
            action_mode='create',
        )
        cache.delete(key)
        first = idempotency.begin_idempotency(cache_key=key)
        second = idempotency.begin_idempotency(cache_key=key)
        self.assertEqual(first['outcome'], 'acquired')
        self.assertEqual(second['outcome'], 'processing')

        idempotency.complete_idempotency(
            cache_key=key,
            status=302,
            redirect_url='/maintenance/requests/',
            object_id=123,
            safe_message='تمت العملية بنجاح.',
        )
        replay = idempotency.begin_idempotency(cache_key=key)
        self.assertEqual(replay['outcome'], 'completed')
        self.assertEqual(replay['payload']['object_id'], 123)
        cache.delete(key)

    def test_idempotency_keys_are_isolated_by_user_object_and_action_mode(self):
        from maintenance import idempotency

        raw_key = '550e8400-e29b-41d4-a716-446655440002'
        user_a_create = idempotency.build_idempotency_cache_key(
            route='maintenance_request_create',
            user_id=21,
            object_id='create',
            idempotency_key=raw_key,
            action_mode='create',
        )
        user_b_create = idempotency.build_idempotency_cache_key(
            route='maintenance_request_create',
            user_id=22,
            object_id='create',
            idempotency_key=raw_key,
            action_mode='create',
        )
        object_b = idempotency.build_idempotency_cache_key(
            route='maintenance_request_update',
            user_id=21,
            object_id=99,
            idempotency_key=raw_key,
            action_mode='update',
        )
        delegated = idempotency.build_idempotency_cache_key(
            route='spare_part_request_action',
            user_id=21,
            object_id=99,
            idempotency_key=raw_key,
            action_mode='delegated',
        )
        normal = idempotency.build_idempotency_cache_key(
            route='spare_part_request_action',
            user_id=21,
            object_id=99,
            idempotency_key=raw_key,
            action_mode='normal',
        )
        self.assertEqual(len({user_a_create, user_b_create, object_b, delegated, normal}), 5)

    def test_invalid_and_oversized_idempotency_keys_are_rejected(self):
        from maintenance import idempotency

        with self.assertRaises(idempotency.InvalidIdempotencyKey):
            idempotency.validate_idempotency_key('short')
        with self.assertRaises(idempotency.InvalidIdempotencyKey):
            idempotency.validate_idempotency_key('a' * 129)
        with self.assertRaises(idempotency.InvalidIdempotencyKey):
            idempotency.validate_idempotency_key('key with spaces and !')

        self.client.force_login(self.dept_manager)
        response = self.client.post(
            reverse('request_create'),
            {
                'description': 'Invalid key test',
                'required_specialty': self.specialty.pk,
                'priority': 'high',
                '_idempotency_key': 'short',
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(
            MaintenanceRequest.objects.filter(description='Invalid key test').exists()
        )


class MaintenanceViewsTests(MaintenanceTestMixin, TestCase):
    def setUp(self):
        cache.set('licensing:system_status:valid', True, timeout=7200)
        self.init_maintenance_fixtures()
        self.setup_approval_levels()

    def tearDown(self):
        cache.delete('licensing:system_status:valid')

    def test_maintenance_crud_validation_and_list_history_views(self):
        # Department manager without managing_department triggers ValidationError cleanly on create
        from maintenance.forms import MaintenanceRequestForm
        from maintenance.views import maintenanceRequestCreateView

        unassigned_mgr = self.create_user_with_profile('view_mgr_no_dept', self.dept_manager_job)
        factory = RequestFactory()
        rf_request = factory.post(
            reverse('request_create'),
            {
                'description': 'Water leak',
                'department': self.department.pk,
                'required_specialty': self.specialty.pk,
                'priority': 'high',
            },
        )
        rf_request.user = unassigned_mgr
        SessionMiddleware(lambda req: None).process_request(rf_request)
        rf_request.session.save()
        MessageMiddleware(lambda req: None).process_request(rf_request)

        create_view = maintenanceRequestCreateView()
        create_view.setup(rf_request)
        create_view.template_name = 'edit.html'
        create_view.object = None
        form = MaintenanceRequestForm(rf_request.POST, user=unassigned_mgr)
        self.assertTrue(form.is_valid())
        invalid_create = create_view.form_valid(form)
        self.assertEqual(invalid_create.status_code, 200)
        self.assertIn('department', form.errors)
        self.assertTrue(list(get_messages(rf_request)))

        # Valid creation by department manager
        self.client.force_login(self.dept_manager)
        create_resp = self.client.post(
            reverse('request_create'),
            {
                'description': 'Labelling machine fault',
                'required_specialty': self.specialty.pk,
                'priority': 'high',
            },
        )
        self.assertRedirects(create_resp, reverse('request_list'), fetch_redirect_response=False)
        req = MaintenanceRequest.objects.get(description='Labelling machine fault')
        self.assertEqual(req.department, self.department)

        # List, history, detail views
        list_resp = self.client.get(reverse('request_list'), {'q': 'Labelling', 'sort': 'priority'})
        self.assertEqual(list_resp.status_code, 200)
        self.assertEqual(len(list_resp.context['objects']), 1)

        detail_resp = self.client.get(reverse('request_maintenance_details', kwargs={'pk': req.pk}))
        self.assertEqual(detail_resp.status_code, 200)

        edit_resp = self.client.post(
            reverse('request_edit', kwargs={'pk': req.pk}),
            {
                'description': 'Labelling machine fault edited',
                'required_specialty': self.specialty.pk,
                'priority': 'critical',
            },
        )
        self.assertRedirects(edit_resp, reverse('request_list'), fetch_redirect_response=False)
        req.refresh_from_db()
        self.assertEqual(req.description, 'Labelling machine fault edited')

        # Other department manager cannot edit or view
        self.client.force_login(self.other_dept_manager)
        self.assertEqual(self.client.get(reverse('request_edit', kwargs={'pk': req.pk})).status_code, 404)

        # Delete
        self.client.force_login(self.dept_manager)
        del_resp = self.client.post(reverse('request_delete', kwargs={'pk': req.pk}))
        self.assertRedirects(del_resp, reverse('request_list'), fetch_redirect_response=False)
        self.assertFalse(MaintenanceRequest.objects.filter(pk=req.pk).exists())

    def test_full_request_spare_part_complete_report_views_flow(self):
        self.client.force_login(self.dept_manager)
        self.client.post(
            reverse('request_create'),
            {
                'description': 'MRI chiller failure',
                'required_specialty': self.specialty.pk,
                'priority': 'critical',
            },
        )
        req = MaintenanceRequest.objects.get(description='MRI chiller failure')

        # Supervisor: reject validation error (empty cause), approve validation error (missing engineer), then assign
        self.client.force_login(self.supervisor)
        empty_reject_resp = self.client.post(
            reverse('request_reject', kwargs={'pk': req.pk}),
            {'cause': '   '},
            follow=True,
        )
        self.assertEqual(empty_reject_resp.status_code, 200)
        req.refresh_from_db()
        self.assertEqual(req.status, 'pending')

        bad_approve_resp = self.client.post(
            reverse('request_approve', kwargs={'pk': req.pk}),
            {'assigned_to': ''},
            follow=True,
        )
        self.assertEqual(bad_approve_resp.status_code, 200)
        req.refresh_from_db()
        self.assertEqual(req.status, 'pending')

        approve_resp = self.client.post(
            reverse('request_approve', kwargs={'pk': req.pk}),
            {'assigned_to': self.engineer.profile.pk, 'next': 'detail'},
        )
        self.assertRedirects(
            approve_resp,
            reverse('request_maintenance_details', kwargs={'pk': req.pk}),
            fetch_redirect_response=False,
        )

        # Engineer: accept assignment
        self.client.force_login(self.engineer)
        exec_resp = self.client.post(
            reverse('request_maintenance_excute', kwargs={'pk': req.pk}),
            {'action': 'accept_assignment'},
        )
        self.assertRedirects(exec_resp, reverse('request_list'), fetch_redirect_response=False)
        req.refresh_from_db()
        self.assertEqual(req.status, 'accept_assignment_start_progress')

        # Engineer: invalid spare part formset renders modal (200)
        invalid_sp_resp = self.client.post(
            reverse('spare_part_create', kwargs={'pk': req.pk}),
            {
                'order_kind': 'purchase_requisition',
                'description': 'Need relay',
                'spare_parts-TOTAL_FORMS': '1',
                'spare_parts-INITIAL_FORMS': '0',
                'spare_parts-MIN_NUM_FORMS': '1',
                'spare_parts-MAX_NUM_FORMS': '1000',
                'spare_parts-0-part_name': 'Relay',
                'spare_parts-0-quantity': '0',
            },
        )
        self.assertEqual(invalid_sp_resp.status_code, 200)
        self.assertTrue(invalid_sp_resp.context['spare_part_modal_open'])

        # Engineer: valid spare part creation
        create_sp_resp = self.client.post(
            reverse('spare_part_create', kwargs={'pk': req.pk}),
            {
                'order_kind': 'purchase_requisition',
                'description': 'Need relay',
                'spare_parts-TOTAL_FORMS': '1',
                'spare_parts-INITIAL_FORMS': '0',
                'spare_parts-MIN_NUM_FORMS': '1',
                'spare_parts-MAX_NUM_FORMS': '1000',
                'spare_parts-0-part_name': 'Relay 24V',
                'spare_parts-0-quantity': '2',
            },
        )
        self.assertRedirects(create_sp_resp, reverse('request_list'), fetch_redirect_response=False)
        spare_req = SparePartRequest.objects.get(maintenance_request=req)
        part_item = spare_req.spare_parts.get()

        # Engineer updates pending spare part request & verify old_data audit log preserved
        update_sp_resp = self.client.post(
            reverse('spare_part_update', kwargs={'pk': spare_req.pk}),
            {
                'order_kind': 'purchase_requisition',
                'description': 'Need relay updated',
                'spare_parts-TOTAL_FORMS': '1',
                'spare_parts-INITIAL_FORMS': '1',
                'spare_parts-MIN_NUM_FORMS': '1',
                'spare_parts-MAX_NUM_FORMS': '1000',
                'spare_parts-0-id': str(part_item.pk),
                'spare_parts-0-order': str(spare_req.pk),
                'spare_parts-0-part_name': 'Relay 24V',
                'spare_parts-0-quantity': '3',
            },
        )
        self.assertRedirects(update_sp_resp, reverse('request_list'), fetch_redirect_response=False)
        spare_req.refresh_from_db()
        self.assertEqual(spare_req.description, 'Need relay updated')
        update_audit = AuditLog.objects.filter(
            model_name='SparePartRequest',
            object_id=str(spare_req.pk),
            action_type=AuditLog.ACTION_UPDATE,
        ).first()
        self.assertIsNotNone(update_audit)
        self.assertEqual(update_audit.old_data['description'], 'Need relay')
        self.assertEqual(update_audit.new_data['description'], 'Need relay updated')

        # Supervisor views spare part list & detail, approves level 1 from card
        self.client.force_login(self.supervisor)
        self.assertEqual(self.client.get(reverse('spare_part_list')).status_code, 200)
        self.assertEqual(self.client.get(reverse('spare_part_details', kwargs={'pk': spare_req.pk})).status_code, 200)
        self.client.post(reverse('spare_part_approve_from_card', kwargs={'pk': spare_req.pk}))

        # Procurement approves level 2 from detail -> mark available -> store keeper issue -> engineer confirm
        self.client.force_login(self.procurement)
        self.client.post(reverse('spare_part_approve_from_detail', kwargs={'pk': spare_req.pk}))
        self.client.post(reverse('spare_part_mark_purchase_available_from_detail', kwargs={'pk': spare_req.pk}))

        self.client.force_login(self.store_keeper)
        self.client.post(reverse('spare_part_issue_from_store_from_detail', kwargs={'pk': spare_req.pk}))

        self.client.force_login(self.engineer)
        self.client.post(reverse('spare_part_confirm_issuance_from_detail', kwargs={'pk': spare_req.pk}))
        req.refresh_from_db()
        self.assertEqual(req.status, 'obtained_parts')
        self.assertEqual(self.client.get(reverse('spare_part_history')).status_code, 200)

        # Engineer submits whitespace complete_report -> handled as ValidationError without changing status
        empty_report_resp = self.client.post(
            reverse('request_maintenance_completed', kwargs={'pk': req.pk}),
            {'complete_report': '   ', 'next': 'detail'},
            follow=True,
        )
        self.assertEqual(empty_report_resp.status_code, 200)
        self.assertContains(empty_report_resp, 'نص تقرير الإنجاز مطلوب.')
        req.refresh_from_db()
        self.assertEqual(req.status, 'obtained_parts')

        # Engineer submits valid complete_report
        self.client.post(
            reverse('request_maintenance_completed', kwargs={'pk': req.pk}),
            {'complete_report': 'Replaced relay and tested chiller', 'next': 'detail'},
        )
        report = req.completed_report.get()

        # Supervisor rejects complete report with empty cause (ValidationError handled) then valid cause
        self.client.force_login(self.supervisor)
        self.client.post(
            reverse('complete_report_reject_from_detail', kwargs={'pk': report.pk}),
            {'cause': ''},
        )
        report.refresh_from_db()
        self.assertEqual(report.status, 'awaiting_acceptenace')

        self.client.post(
            reverse('complete_report_reject_from_detail', kwargs={'pk': report.pk}),
            {'cause': 'Attach test log'},
        )
        req.refresh_from_db()
        self.assertEqual(req.status, 'completed_report_rejected')

        # Engineer resubmits & supervisor approves from detail
        self.client.force_login(self.engineer)
        self.client.post(
            reverse('request_maintenance_completed', kwargs={'pk': req.pk}),
            {'complete_report': 'Replaced relay; test log attached'},
        )
        self.client.force_login(self.supervisor)
        self.client.post(reverse('complete_report_approve_from_detail', kwargs={'pk': report.pk}))
        req.refresh_from_db()
        self.assertEqual(req.status, 'completed')

        # History view shows completed request
        hist_resp = self.client.get(reverse('request_history'), {'status': 'completed'})
        self.assertEqual(hist_resp.status_code, 200)
        self.assertEqual([obj.pk for obj in hist_resp.context['objects']], [req.pk])

    def test_notification_and_dashboard_views_and_permissions(self):
        req = services.maintenance_request_create(
            actor=self.dept_manager,
            description='Chiller alarm',
            required_specialty=self.specialty,
        )
        other_req = services.maintenance_request_create(
            actor=self.other_dept_manager,
            description='Other dept alarm',
            required_specialty=self.specialty,
        )
        unread = Notification.objects.create(
            recipient=self.dept_manager,
            title='Visible alert',
            message='Check request',
            related_maintenance_request=req,
            url=reverse('request_maintenance_details', kwargs={'pk': req.pk}),
        )
        forbidden_notif = Notification.objects.create(
            recipient=self.dept_manager,
            title='Restricted alert',
            message='No access',
            related_maintenance_request=other_req,
            url=reverse('request_maintenance_details', kwargs={'pk': other_req.pk}),
        )

        self.client.force_login(self.dept_manager)
        notif_list = self.client.get(reverse('notifications_list'), {'status': 'unread'})
        self.assertEqual(notif_list.status_code, 200)
        self.assertEqual(notif_list.context['unread_notifications_count'], 2)

        go_resp = self.client.get(reverse('notification_redirect', kwargs={'pk': unread.pk}))
        self.assertRedirects(
            go_resp,
            reverse('request_maintenance_details', kwargs={'pk': req.pk}),
            fetch_redirect_response=False,
        )
        unread.refresh_from_db()
        self.assertTrue(unread.is_read)

        forbidden_go = self.client.get(reverse('notification_redirect', kwargs={'pk': forbidden_notif.pk}))
        self.assertEqual(forbidden_go.status_code, 403)

        Notification.objects.create(recipient=self.dept_manager, title='Extra', message='Unread 2')
        read_all_resp = self.client.post(reverse('mark_all_notifications_as_read'))
        self.assertRedirects(read_all_resp, reverse('notifications_list'), fetch_redirect_response=False)
        self.assertEqual(Notification.objects.filter(recipient=self.dept_manager, is_read=False).count(), 0)

        # Dashboard access check
        self.assertEqual(self.client.get(reverse('maintenance_dashboard')).status_code, 403)
        self.client.force_login(self.supervisor)
        dash_resp = self.client.get(reverse('maintenance_dashboard'), {'period': 'last_7_days'})
        self.assertEqual(dash_resp.status_code, 200)
        self.assertIn('kpis', dash_resp.context)


class MaintenancePerformanceAndQueryTests(MaintenanceTestMixin, TestCase):
    def setUp(self):
        self.init_maintenance_fixtures()
        self.setup_approval_levels()
        self.factory = RequestFactory()

    def tearDown(self):
        selectors.invalidate_sidebar_counts()
        selectors.invalidate_dashboard_cache()

    def test_spare_part_acceptance_state_uses_prefetched_cache_and_single_aggregate_fallback(self):
        maint = MaintenanceRequest.objects.create(
            description='Pump overhaul',
            requester=self.dept_manager,
            department=self.department,
            required_specialty=self.specialty,
            assigned_technician=self.engineer.profile,
            status='awaiting_parts',
        )
        all_accepted_req = SparePartRequest.objects.create(
            maintenance_request=maint,
            engineer=self.engineer.profile,
            order_kind='purchase_requisition',
            description='All accepted',
            status='awaiting_for_accepenace',
        )
        SpareParts.objects.create(order=all_accepted_req, part_name='Seal', quantity=1, acceptance=1, is_rejected=False)

        all_rejected_req = SparePartRequest.objects.create(
            maintenance_request=maint,
            engineer=self.engineer.profile,
            order_kind='purchase_requisition',
            description='All rejected',
            status='rejected',
        )
        SpareParts.objects.create(order=all_rejected_req, part_name='Pipe', quantity=1, acceptance=0, is_rejected=True)

        mixed_req = SparePartRequest.objects.create(
            maintenance_request=maint,
            engineer=self.engineer.profile,
            order_kind='purchase_requisition',
            description='Mixed',
            status='awaiting_for_accepenace',
        )
        SpareParts.objects.create(order=mixed_req, part_name='Valve', quantity=1, acceptance=1, is_rejected=False)
        SpareParts.objects.create(order=mixed_req, part_name='Gasket', quantity=2, acceptance=0, is_rejected=True)

        empty_req = SparePartRequest.objects.create(
            maintenance_request=maint,
            engineer=self.engineer.profile,
            order_kind='purchase_requisition',
            description='Empty',
            status='awaiting_for_accepenace',
        )

        prefetched = list(
            SparePartRequest.objects.filter(
                pk__in=[all_accepted_req.pk, all_rejected_req.pk, mixed_req.pk, empty_req.pk],
            )
            .prefetch_related('spare_parts')
            .order_by('pk')
        )
        for item in prefetched:
            self.assertIn('spare_parts', item._prefetched_objects_cache)

        with self.assertNumQueries(0):
            results = [item.is_accepted_all_part_or_some_none() for item in prefetched]
        self.assertEqual(results, [True, -1, 0, None])

        # Un-prefetched fallback runs a single aggregate query per call (not 4 queries).
        fresh_mixed = SparePartRequest.objects.get(pk=mixed_req.pk)
        with self.assertNumQueries(1):
            self.assertEqual(fresh_mixed.is_accepted_all_part_or_some_none(), 0)

        fresh_accepted = SparePartRequest.objects.get(pk=all_accepted_req.pk)
        with self.assertNumQueries(1):
            self.assertIs(fresh_accepted.is_accepted_all_part_or_some_none(), True)

        fresh_rejected = SparePartRequest.objects.get(pk=all_rejected_req.pk)
        with self.assertNumQueries(1):
            self.assertEqual(fresh_rejected.is_accepted_all_part_or_some_none(), -1)

        fresh_empty = SparePartRequest.objects.get(pk=empty_req.pk)
        with self.assertNumQueries(1):
            self.assertIsNone(fresh_empty.is_accepted_all_part_or_some_none())

    def test_sidebar_counts_caching_trimmed_notifications_and_on_commit_invalidation(self):
        maint = MaintenanceRequest.objects.create(
            description='Chiller motor issue',
            requester=self.dept_manager,
            department=self.department,
            required_specialty=self.specialty,
            assigned_technician=self.engineer.profile,
            status='awaiting_parts',
        )
        # Historical rejected and issued spare-part requests must be excluded from pending counts
        # even for the engineer who owns them.
        SparePartRequest.objects.create(
            maintenance_request=maint,
            engineer=self.engineer.profile,
            order_kind='purchase_requisition',
            description='Old rejected part',
            status='rejected',
        )
        SparePartRequest.objects.create(
            maintenance_request=maint,
            engineer=self.engineer.profile,
            order_kind='store_requisition',
            description='Already issued part',
            status='avaliable_parts_issued',
            acceptance=1,
        )
        active_sp = SparePartRequest.objects.create(
            maintenance_request=maint,
            engineer=self.engineer.profile,
            order_kind='purchase_requisition',
            description='Pending belt',
            status='awaiting_for_accepenace',
        )
        SpareParts.objects.create(order=active_sp, part_name='Belt', quantity=1)

        notif = Notification.objects.create(
            recipient=self.supervisor,
            title='Pending spare part',
            message='Needs approval',
            related_spare_part_request=active_sp,
        )

        # Engineer has 0 pending spare part actions because rejected and issued are excluded.
        eng_request = self.factory.get('/')
        eng_request.user = self.engineer
        eng_counts = context_processors.maintenance_sidebar_counts(eng_request)
        self.assertEqual(eng_counts['spare_part_action_required_count'], 0)

        # First supervisor call populates cache and trims notification fields without select_related JOINs.
        sup_request = self.factory.get('/')
        sup_request.user = self.supervisor
        sup_counts = context_processors.maintenance_sidebar_counts(sup_request)
        self.assertEqual(sup_counts['maintenance_action_required_count'], 1)
        self.assertEqual(sup_counts['spare_part_action_required_count'], 1)
        self.assertEqual(sup_counts['unread_notifications_count'], 1)
        self.assertEqual(len(sup_counts['latest_unread_notifications']), 1)
        cached_notif = sup_counts['latest_unread_notifications'][0]
        self.assertEqual(cached_notif.title, 'Pending spare part')
        self.assertIn('message', cached_notif.get_deferred_fields())
        self.assertIn('related_maintenance_request_id', cached_notif.get_deferred_fields())

        # Repeated load hits cache with 0 database queries.
        with self.assertNumQueries(0):
            cached_again = context_processors.maintenance_sidebar_counts(sup_request)
        self.assertEqual(cached_again['maintenance_action_required_count'], 1)
        self.assertEqual(cached_again['unread_notifications_count'], 1)

        # Mutation inside captureOnCommitCallbacks invalidates after commit cleanly.
        with self.captureOnCommitCallbacks(execute=True):
            services.maintenance_request_create(
                actor=self.dept_manager,
                description='New pending fault',
                required_specialty=self.specialty,
            )
            # Before commit callbacks fire, cache is still served without invalidation.
            with self.assertNumQueries(0):
                pre_commit_counts = context_processors.maintenance_sidebar_counts(sup_request)
            self.assertEqual(pre_commit_counts['maintenance_action_required_count'], 1)

        post_commit_counts = context_processors.maintenance_sidebar_counts(sup_request)
        self.assertEqual(post_commit_counts['maintenance_action_required_count'], 2)
        self.assertEqual(post_commit_counts['unread_notifications_count'], 2)

        # Notification read mutation invalidates per-user sidebar cache on commit.
        with self.captureOnCommitCallbacks(execute=True):
            services.mark_notification_as_read(notification=notif, actor=self.supervisor)

        after_read_counts = context_processors.maintenance_sidebar_counts(sup_request)
        self.assertEqual(after_read_counts['unread_notifications_count'], 1)
        with self.assertNumQueries(0):
            self.assertEqual(context_processors.maintenance_sidebar_counts(sup_request)['unread_notifications_count'], 1)

    def test_datetime_range_boundaries_in_maintenance_and_spare_part_filters(self):
        tz = timezone.get_current_timezone()
        before_start = timezone.make_aware(datetime(2026, 5, 9, 23, 59, 59), tz)
        # 00:30+03:00 is 21:30 UTC on the previous calendar day in UTC, verifying local timezone bounds.
        at_start = timezone.make_aware(datetime(2026, 5, 10, 0, 0, 0), tz)
        early_local = timezone.make_aware(datetime(2026, 5, 10, 0, 30, 0), tz)
        before_end = timezone.make_aware(datetime(2026, 5, 10, 23, 59, 59), tz)
        at_next_day = timezone.make_aware(datetime(2026, 5, 11, 0, 0, 0), tz)

        m_before = MaintenanceRequest.objects.create(
            description='Before range',
            requester=self.dept_manager,
            department=self.department,
            required_specialty=self.specialty,
            status='pending',
        )
        m_start = MaintenanceRequest.objects.create(
            description='At start',
            requester=self.dept_manager,
            department=self.department,
            required_specialty=self.specialty,
            status='pending',
        )
        m_early = MaintenanceRequest.objects.create(
            description='Early local',
            requester=self.dept_manager,
            department=self.department,
            required_specialty=self.specialty,
            status='pending',
        )
        m_end = MaintenanceRequest.objects.create(
            description='Before end',
            requester=self.dept_manager,
            department=self.department,
            required_specialty=self.specialty,
            status='pending',
        )
        m_next = MaintenanceRequest.objects.create(
            description='At next day',
            requester=self.dept_manager,
            department=self.department,
            required_specialty=self.specialty,
            status='pending',
        )
        MaintenanceRequest.objects.filter(pk=m_before.pk).update(created_at=before_start)
        MaintenanceRequest.objects.filter(pk=m_start.pk).update(created_at=at_start)
        MaintenanceRequest.objects.filter(pk=m_early.pk).update(created_at=early_local)
        MaintenanceRequest.objects.filter(pk=m_end.pk).update(created_at=before_end)
        MaintenanceRequest.objects.filter(pk=m_next.pk).update(created_at=at_next_day)

        base_m_qs = selectors.get_active_maintenance_requests(user=self.supervisor)
        filtered_m = list(
            selectors.apply_maintenance_filters(
                queryset=base_m_qs,
                user=self.supervisor,
                created_from='2026-05-10',
                created_to='2026-05-10',
            )
        )
        self.assertEqual({item.pk for item in filtered_m}, {m_start.pk, m_early.pk, m_end.pk})

        sp_before = SparePartRequest.objects.create(
            maintenance_request=m_start,
            engineer=self.engineer.profile,
            order_kind='purchase_requisition',
            description='SP before',
            status='awaiting_for_accepenace',
        )
        sp_in = SparePartRequest.objects.create(
            maintenance_request=m_early,
            engineer=self.engineer.profile,
            order_kind='purchase_requisition',
            description='SP in',
            status='awaiting_for_accepenace',
        )
        sp_next = SparePartRequest.objects.create(
            maintenance_request=m_end,
            engineer=self.engineer.profile,
            order_kind='purchase_requisition',
            description='SP next',
            status='awaiting_for_accepenace',
        )
        SparePartRequest.objects.filter(pk=sp_before.pk).update(created_at=before_start)
        SparePartRequest.objects.filter(pk=sp_in.pk).update(created_at=early_local)
        SparePartRequest.objects.filter(pk=sp_next.pk).update(created_at=at_next_day)

        base_sp_qs = selectors.get_active_spare_part_requests(user=self.supervisor)
        filtered_sp = list(
            selectors.apply_spare_part_filters(
                queryset=base_sp_qs,
                user=self.supervisor,
                created_from='2026-05-10',
                created_to='2026-05-10',
            )
        )
        self.assertEqual([item.pk for item in filtered_sp], [sp_in.pk])

    def test_assignable_engineers_compact_employee_names_and_shared_list_lookups(self):
        # get_assignable_engineers preloads user and specialty.
        engineers = list(selectors.get_assignable_engineers())
        self.assertTrue(engineers)
        with self.assertNumQueries(0):
            _ = [(eng.user.username, eng.specialty.name) for eng in engineers]

        # compact_employee_names uses .count() + [:limit] for JobTitle.
        for idx in range(5):
            self.create_user_with_profile(
                f'sup_extra_{idx}',
                self.supervisor_job,
                first_name=f'Sup{idx}',
                last_name='Staff',
            )
        inactive = self.create_user_with_profile(
            'sup_inactive',
            self.supervisor_job,
            first_name='Inactive',
            last_name='User',
        )
        inactive.is_active = False
        inactive.save(update_fields=['is_active'])

        with self.assertNumQueries(2):
            compacted = selectors.compact_employee_names(job_title=self.supervisor_job, limit=3)
        self.assertEqual(len(compacted), 4)
        self.assertEqual(compacted[-1], 'و 3 آخرون')

        # build_maintenance_list_items & build_spare_part_list_items share ApprovalLevel/Delegation lookups.
        ApprovalDelegation.objects.create(
            source_job_title=self.dept_manager_job,
            approval_level=self.purchase_level_1,
        )
        for idx in range(3):
            req = MaintenanceRequest.objects.create(
                description=f'Batch {idx}',
                requester=self.dept_manager,
                department=self.department,
                required_specialty=self.specialty,
                assigned_technician=self.engineer.profile,
                status='awaiting_parts',
            )
            sp = SparePartRequest.objects.create(
                maintenance_request=req,
                engineer=self.engineer.profile,
                order_kind='purchase_requisition',
                description=f'Part {idx}',
                status='awaiting_for_accepenace',
            )
            SpareParts.objects.create(order=sp, part_name=f'Item {idx}', quantity=1)

        maint_items = list(
            selectors.get_active_maintenance_requests(
                user=self.supervisor,
                queryset=selectors.maintenance_queryset(),
            )
        )
        with self.assertNumQueries(5):
            built_items, show_modals = selectors.build_maintenance_list_items(
                objects=maint_items,
                user=self.supervisor,
            )
        self.assertEqual(len(built_items), 3)
        self.assertTrue(show_modals)

        spare_items = list(
            selectors.get_active_spare_part_requests(
                user=self.supervisor,
                queryset=selectors.spare_part_request_queryset(),
            )
        )
        with self.assertNumQueries(5):
            built_spares = selectors.build_spare_part_list_items(
                objects=spare_items,
                user=self.supervisor,
            )
        self.assertEqual(len(built_spares), 3)

    def test_dashboard_query_consolidation_caching_and_on_commit_invalidation(self):
        second_engineer = self.create_user_with_profile(
            'eng_two',
            self.engineer_job,
            first_name='Eng',
            last_name='Two',
            specialty=self.specialty,
        )
        now = timezone.now()
        today_start = timezone.localtime(now).replace(hour=0, minute=0, second=0, microsecond=0)
        m_completed = MaintenanceRequest.objects.create(
            description='Completed chiller fix',
            requester=self.dept_manager,
            department=self.department,
            required_specialty=self.specialty,
            assigned_technician=self.engineer.profile,
            status='completed',
            completed_at=today_start + timedelta(minutes=30),
        )
        m_rejected = MaintenanceRequest.objects.create(
            description='Rejected duplicate request',
            requester=self.dept_manager,
            department=self.department,
            required_specialty=self.specialty,
            assigned_technician=second_engineer.profile,
            status='rejected',
        )
        m_delayed_15 = MaintenanceRequest.objects.create(
            description='Old delayed request',
            requester=self.other_dept_manager,
            department=self.other_department,
            required_specialty=self.specialty,
            assigned_technician=self.engineer.profile,
            status='awaiting_parts',
        )
        MaintenanceRequest.objects.filter(pk=m_delayed_15.pk).update(
            created_at=now - timedelta(days=15),
        )
        MaintenanceRequest.objects.filter(pk=m_completed.pk).update(
            created_at=today_start,
        )

        sp_approved = SparePartRequest.objects.create(
            maintenance_request=m_completed,
            engineer=self.engineer.profile,
            order_kind='purchase_requisition',
            description='Approved pump',
            status='avaliable_parts_issued',
            acceptance=8,
        )
        SpareParts.objects.create(order=sp_approved, part_name='Impeller', quantity=2, acceptance=1)
        sp_rejected = SparePartRequest.objects.create(
            maintenance_request=m_delayed_15,
            engineer=self.engineer.profile,
            order_kind='store_requisition',
            description='Rejected valve',
            status='rejected',
            acceptance=0,
        )
        SpareParts.objects.create(order=sp_rejected, part_name='Valve', quantity=1, is_rejected=True)
        SparePartApproval.objects.create(
            request=sp_approved,
            approver=self.supervisor,
            approval_level=self.purchase_level_1,
            decision='accepted',
        )

        rep_accepted = CompleteReport.objects.create(
            maintenance_request=m_completed,
            complete_report='Fixed and tested',
            status='accepted',
            acceptance=1,
        )
        CompleteReport.objects.create(
            maintenance_request=m_delayed_15,
            complete_report='Awaiting review',
            status='awaiting_acceptenace',
        )
        CompleteReportApproval.objects.create(
            report=rep_accepted,
            approver=self.supervisor,
            approval_level=self.report_level_1,
            decision='accepted',
        )

        date_range = selectors.get_dashboard_date_range(period='last_30_days')
        start_dt, end_dt = date_range['start_dt'], date_range['end_dt']
        querysets = selectors.get_dashboard_querysets(user=self.supervisor)

        with self.assertNumQueries(3):
            kpis = selectors.get_maintenance_kpis(start_dt=start_dt, end_dt=end_dt, querysets=querysets)
        self.assertEqual(kpis['total_maintenance'], 3)
        self.assertEqual(kpis['active_maintenance'], 1)
        self.assertEqual(kpis['completed_maintenance'], 1)
        self.assertEqual(kpis['rejected_maintenance'], 1)
        self.assertEqual(kpis['delayed_requests'], 1)
        self.assertEqual(kpis['total_spare_parts'], 2)
        self.assertEqual(kpis['completed_spare_parts'], 1)
        self.assertEqual(kpis['rejected_spare_parts'], 1)
        self.assertEqual(kpis['total_reports'], 2)
        self.assertEqual(kpis['success_rate'], 50.0)

        with self.assertNumQueries(1):
            executive = selectors.get_executive_analytics(start_dt=start_dt, end_dt=end_dt, querysets=querysets)
        self.assertEqual(executive['success_rate'], 50.0)
        self.assertEqual([row['count'] for row in executive['delayed_table']], [1, 1, 1])

        with self.assertNumQueries(4):
            approvals = selectors.get_approval_analytics(start_dt=start_dt, end_dt=end_dt, querysets=querysets)
        self.assertEqual(approvals['spare_requests_approved'], 1)
        self.assertEqual(approvals['spare_requests_rejected'], 1)
        self.assertEqual(approvals['reports_approved'], 1)
        self.assertEqual(approvals['reports_rejected'], 0)
        self.assertEqual(approvals['approvers'][0]['total'], 2)

        with CaptureQueriesContext(connection) as eng_queries:
            eng_perf = selectors.get_engineer_performance_data(
                start_dt=start_dt,
                end_dt=end_dt,
                querysets=querysets,
            )
        self.assertEqual(len(eng_queries), 2)
        for query_info in eng_queries:
            self.assertNotIn('IN (SELECT DISTINCT', query_info['sql'])
        self.assertEqual(len(eng_perf['rows']), 2)
        self.assertEqual(eng_perf['rows'][0]['engineer'], self.engineer.profile)
        self.assertEqual(eng_perf['rows'][0]['completed_count'], 1)
        self.assertEqual(eng_perf['rows'][0]['assigned_count'], 2)

        with self.assertNumQueries(5):
            activities = selectors.get_latest_activity_data(
                start_dt=start_dt,
                end_dt=end_dt,
                querysets=querysets,
            )
        self.assertTrue(activities)

        # Complete dashboard context load + 0-query cache hit (even with fresh User instance).
        selectors.invalidate_dashboard_cache()
        with self.assertNumQueries(27):
            ctx = selectors.build_maintenance_dashboard_context(
                user=self.supervisor,
                period='last_30_days',
            )
        self.assertTrue(ctx['dashboard_has_data'])
        self.assertEqual(ctx['kpis']['total_maintenance'], 3)

        fresh_supervisor = User.objects.get(pk=self.supervisor.pk)
        with self.assertNumQueries(0):
            cached_ctx = selectors.build_maintenance_dashboard_context(
                user=fresh_supervisor,
                period='last_30_days',
            )
        self.assertEqual(cached_ctx['kpis']['total_maintenance'], 3)

        # Different period misses cache cleanly.
        today_ctx = selectors.build_maintenance_dashboard_context(
            user=fresh_supervisor,
            period='today',
        )
        self.assertEqual(today_ctx['kpis']['total_maintenance'], 2)

        # Per-user notification read invalidates sidebar only, leaving dashboard cache intact.
        notif = Notification.objects.create(
            recipient=self.supervisor,
            title='Alert',
            message='Check',
        )
        with self.captureOnCommitCallbacks(execute=True):
            services.mark_notification_as_read(notification=notif, actor=self.supervisor)
        with self.assertNumQueries(0):
            still_cached = selectors.build_maintenance_dashboard_context(
                user=fresh_supervisor,
                period='last_30_days',
            )
        self.assertEqual(still_cached['kpis']['total_maintenance'], 3)

        # Workflow mutation invalidates dashboard cache on transaction commit.
        with self.captureOnCommitCallbacks(execute=True):
            services.maintenance_request_create(
                actor=self.dept_manager,
                description='New compressor alarm',
                required_specialty=self.specialty,
            )
            with self.assertNumQueries(0):
                pre_commit_ctx = selectors.build_maintenance_dashboard_context(
                    user=fresh_supervisor,
                    period='last_30_days',
                )
            self.assertEqual(pre_commit_ctx['kpis']['total_maintenance'], 3)

        post_commit_ctx = selectors.build_maintenance_dashboard_context(
            user=fresh_supervisor,
            period='last_30_days',
        )
        self.assertEqual(post_commit_ctx['kpis']['total_maintenance'], 4)

    def test_notify_users_single_query_deduplication_bulk_create_and_on_commit(self):
        maint = MaintenanceRequest.objects.create(
            description='Chiller pressure drop',
            requester=self.dept_manager,
            department=self.department,
            required_specialty=self.specialty,
            status='pending',
        )
        r1 = self.supervisor
        r2 = self.procurement
        r3 = self.store_keeper

        # r1 already has an unread duplicate; r2 has only a read one (should still be notified).
        Notification.objects.create(
            recipient=r1,
            title='Existing unread',
            message='Existing',
            notification_type='maintenance_needs_acceptance',
            related_maintenance_request=maint,
            is_read=False,
        )
        Notification.objects.create(
            recipient=r2,
            title='Existing read',
            message='Already read',
            notification_type='maintenance_needs_acceptance',
            related_maintenance_request=maint,
            is_read=True,
        )

        # Duplicate r2 in recipients list and None entry are deduplicated in memory;
        # DB check + bulk insert take exactly 2 queries total.
        with self.assertNumQueries(2):
            created = notifications.notify_users(
                [r1, r2, r3, r2, None],
                'طلب صيانة جديد',
                'يحتاج معالجة',
                'maintenance_needs_acceptance',
                maintenance_request=maint,
            )
        self.assertEqual([n.recipient_id for n in created], [r2.pk, r3.pk])
        self.assertEqual(
            Notification.objects.filter(
                notification_type='maintenance_needs_acceptance',
                related_maintenance_request=maint,
                is_read=False,
            ).count(),
            3,
        )

        # deduplicate=False skips the SELECT query and performs only bulk_create (1 query).
        with self.assertNumQueries(1):
            forced = notifications.notify_users(
                [r1, r2],
                'إشعار مكرر',
                'تفاصيل',
                'general',
                maintenance_request=maint,
                deduplicate=False,
            )
        self.assertEqual(len(forced), 2)

        # When RUNNING_TESTS=False inside an atomic block, bulk_create is deferred to on_commit.
        with override_settings(RUNNING_TESTS=False):
            with self.captureOnCommitCallbacks(execute=True):
                deferred = notifications.notify_users(
                    [r1, r2, r3],
                    'تعيين مهندس',
                    'تم التعيين',
                    'maintenance_assigned',
                    maintenance_request=maint,
                )
                self.assertEqual(deferred, [])
                self.assertEqual(
                    Notification.objects.filter(
                        notification_type='maintenance_assigned',
                        related_maintenance_request=maint,
                    ).count(),
                    0,
                )
            self.assertEqual(
                Notification.objects.filter(
                    notification_type='maintenance_assigned',
                    related_maintenance_request=maint,
                ).count(),
                3,
            )
