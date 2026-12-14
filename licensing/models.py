import uuid

from django.db import models
from django.db.models import Q

LICENSE_TRIAL = 'trial'


class SystemIntegrity(models.Model):
    system_id = models.UUIDField(default=uuid.uuid4, editable=False, unique=True)
    fingerprint = models.CharField(max_length=128, unique=True)
    signature = models.TextField()
    public_key = models.TextField()
    hardware_identity = models.JSONField(default=dict, blank=True)
    is_active = models.BooleanField(default=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'System Integrity'
        verbose_name_plural = 'System Integrity Records'

    def __str__(self):
        return str(self.system_id)


class LicenseRequest(models.Model):
    LICENSE_WEEKLY = 'weekly'
    LICENSE_MONTHLY = 'monthly'
    LICENSE_3_MONTHS = '3_months'
    LICENSE_6_MONTHS = '6_months'
    LICENSE_YEARLY = 'yearly'
    LICENSE_LIFETIME = 'lifetime'
    LICENSE_TRIAL = LICENSE_TRIAL

    LICENSE_TYPE_CHOICES = [
        (LICENSE_WEEKLY, 'Weekly'),
        (LICENSE_MONTHLY, 'Monthly'),
        (LICENSE_3_MONTHS, '3 Months'),
        (LICENSE_6_MONTHS, '6 Months'),
        (LICENSE_YEARLY, '1 Year'),
        (LICENSE_LIFETIME, 'Lifetime'),
        (LICENSE_TRIAL, '1-Month Free Trial'),
    ]

    system_id = models.UUIDField(default=uuid.uuid4, editable=False)
    hwid_hash = models.CharField(max_length=128)
    request_type = models.CharField(max_length=32, choices=LICENSE_TYPE_CHOICES, default=LICENSE_MONTHLY)
    organization_name = models.CharField(max_length=200, blank=True, default='')
    requested_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    is_trial_used = models.BooleanField(default=False)
    notes = models.TextField(blank=True, default='')

    class Meta:
        verbose_name = 'License Request'
        verbose_name_plural = 'License Requests'
        ordering = ['-requested_at']
        indexes = [
            models.Index(fields=['hwid_hash', 'request_type'], name='licreq_hwid_type_idx'),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=['hwid_hash'],
                condition=Q(request_type=LICENSE_TRIAL),
                name='uniq_licreq_trial_hwid',
            ),
        ]

    def __str__(self):
        return f'{self.system_id} - {self.request_type}'


class ActiveLicense(models.Model):
    system_id = models.UUIDField(default=uuid.uuid4, editable=False)
    hwid_hash = models.CharField(max_length=128)
    license_type = models.CharField(max_length=32, choices=LicenseRequest.LICENSE_TYPE_CHOICES, default=LicenseRequest.LICENSE_MONTHLY)
    organization_name = models.CharField(max_length=200, blank=True, default='')
    start_date = models.DateTimeField()
    end_date = models.DateTimeField(null=True, blank=True)
    issued_at = models.DateTimeField(auto_now_add=True)
    signature = models.TextField(blank=True, default='')
    is_active = models.BooleanField(default=True)
    raw_payload = models.JSONField(default=dict, blank=True)

    class Meta:
        verbose_name = 'Active License'
        verbose_name_plural = 'Active Licenses'
        ordering = ['-issued_at']
        indexes = [
            models.Index(fields=['system_id', 'is_active'], name='actlic_sys_active_idx'),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=['system_id'],
                name='uniq_actlic_system_id',
            ),
        ]

    def __str__(self):
        return f'{self.system_id} - {self.license_type}'
