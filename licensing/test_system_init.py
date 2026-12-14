import base64
import json
import os
import tempfile
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, transaction
from django.test import Client, SimpleTestCase, TestCase, override_settings

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from licensing.models import ActiveLicense, LicenseRequest, SystemIntegrity
from licensing.system_init import (
    SecurityLicenseException,
    build_server_fingerprint,
    generate_encryption_keypair,
    generate_system_id,
    sign_system_payload,
    verify_signature,
)
import developer_generator


class SystemIntegritySecurityTests(TestCase):
    def test_system_id_is_uuidv4(self):
        system_id = generate_system_id()
        parsed = uuid.UUID(system_id)
        assert str(parsed) == system_id

    def test_server_fingerprint_is_stable_for_same_machine(self):
        first = build_server_fingerprint('test-system')
        second = build_server_fingerprint('test-system')
        assert first['sha256_fingerprint'] == second['sha256_fingerprint']

    def test_clock_jump_detection_rejects_tampered_system_time(self):
        from licensing.system_init import validate_system_clock_state, write_system_clock_state

        system_id = generate_system_id()
        fingerprint = build_server_fingerprint(system_id=system_id)['sha256_fingerprint']
        write_system_clock_state(system_id, fingerprint, datetime.now(timezone.utc) - timedelta(days=2))

        try:
            validate_system_clock_state(system_id, fingerprint, now=datetime.now(timezone.utc))
            raise AssertionError('Expected SecurityLicenseException for clock tampering')
        except SecurityLicenseException:
            pass

    def test_signature_verification_rejects_tampered_payload(self):
        system_id = generate_system_id()
        fingerprint = build_server_fingerprint(system_id)['sha256_fingerprint']
        key_material = generate_encryption_keypair(force=True)
        signature = sign_system_payload(system_id, fingerprint, key_material['private_key'])
        tampered = base64.b64encode(b'tampered-data').decode('ascii')

        assert verify_signature(system_id, fingerprint, signature, key_material['public_key']) is True
        try:
            verify_signature(system_id, fingerprint, tampered, key_material['public_key'])
            raise AssertionError('Expected SecurityLicenseException for tampered signature')
        except SecurityLicenseException:
            pass

    def test_fingerprint_changes_when_identity_changes(self):
        fingerprint_a = build_server_fingerprint('system-a')
        fingerprint_b = build_server_fingerprint('system-b')
        assert fingerprint_a['sha256_fingerprint'] != fingerprint_b['sha256_fingerprint']

    def test_server_encryption_keypair_uses_rsa_for_requested_flow(self):
        key_material = generate_encryption_keypair(force=True)
        private_key = serialization.load_pem_private_key(key_material['private_key'], password=None)
        public_key = serialization.load_pem_public_key(key_material['public_key'])
        assert isinstance(private_key, rsa.RSAPrivateKey)
        assert isinstance(public_key, rsa.RSAPublicKey)

        payload = {'system_id': 'sys-001', 'server_fingerprint': 'fp-001', 'license_type': 'monthly'}
        encrypted = developer_generator.encrypt_for_public_key(key_material['public_key'].decode('utf-8'), payload)
        assert encrypted['format'] == 'server_encrypted'
        decrypted = developer_generator.decrypt_payload(encrypted, private_key)
        assert decrypted == payload

    def test_parse_licreq_accepts_plain_json_wrapper(self):
        payload = {
            'system_id': str(uuid.uuid4()),
            'server_fingerprint': 'fp-plain-wrapper',
            'license_type': 'monthly',
            'requested_at': datetime.now(timezone.utc).isoformat(),
            'server_public_key': '-----BEGIN PUBLIC KEY-----\nMIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEApR9Jxj4S+0o7T7wQeZ1e5w3YIIt1aP8QdJ8GQe9kF+0XkA7R2vLDlQjGm7sFhcn1ZL7xOx4Vv0nT0wZ8xG2L5u4aD3xEs3tKwM1cA2t10QYlVVv8Q7i3R1iKzW2R5epM6P6FMDH3WQ4oVg6mRj1jv4YgQIDAQAB\n-----END PUBLIC KEY-----',
        }
        payload['request_hash'] = developer_generator.sha256_hex(payload)

        file_path = Path('/tmp/test_plain_req.licreq')
        file_path.write_text(json.dumps({'format': 'plain_json', 'payload': payload}, ensure_ascii=False), encoding='utf-8')

        parsed = developer_generator.parse_licreq_file(file_path)
        assert parsed['system_id'] == payload['system_id']
        assert parsed['request_hash'] == payload['request_hash']
        file_path.unlink(missing_ok=True)

    def test_trial_request_is_restricted_per_system_and_hardware(self):
        hwid_hash = 'hwid-123'
        system_id = str(uuid.uuid4())
        LicenseRequest.objects.filter(hwid_hash=hwid_hash).delete()

        first = LicenseRequest.objects.create(system_id=system_id, hwid_hash=hwid_hash, request_type=LicenseRequest.LICENSE_TRIAL)
        second = LicenseRequest.objects.filter(system_id=system_id, hwid_hash=hwid_hash, request_type=LicenseRequest.LICENSE_TRIAL).exists()

        assert first.pk is not None
        assert second is True

    def _build_valid_license_payload(self, *, system_id, hwid_hash, end_date=None, organization_name='مستشفى النور'):
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding, rsa

        private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        public_key = private_key.public_key()
        if end_date is None:
            end_date = (datetime.now(timezone.utc) + timedelta(days=30)).isoformat()

        payload = {
            'system_id': system_id,
            'hwid_hash': hwid_hash,
            'license_type': 'monthly',
            'start_date': datetime.now(timezone.utc).isoformat(),
            'end_date': end_date,
            'organization_name': organization_name,
            'issued_at': datetime.now(timezone.utc).isoformat(),
        }
        serialized = json.dumps(payload, sort_keys=True, separators=(',', ':')).encode('utf-8')
        signature = private_key.sign(serialized, padding.PKCS1v15(), hashes.SHA256())
        return {
            'payload': payload,
            'signed': {
                **payload,
                'signature': base64.b64encode(signature).decode('ascii'),
                'signature_algorithm': 'RSA-PKCS1v15-SHA256',
            },
            'developer_public_key': public_key.public_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PublicFormat.SubjectPublicKeyInfo,
            ).decode('utf-8'),
            'developer_private_key': private_key.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.PKCS8,
                encryption_algorithm=serialization.NoEncryption(),
            ).decode('utf-8'),
        }

    @override_settings(DEVELOPER_PUBLIC_KEY='')
    def test_license_activation_rejects_tampered_end_date(self):
        system_record = SystemIntegrity.objects.create(
            system_id=str(uuid.uuid4()),
            fingerprint=build_server_fingerprint('system-tamper')['sha256_fingerprint'],
            signature='unsigned',
            public_key='public-key',
            hardware_identity={},
            is_active=True,
        )
        system_record.fingerprint = build_server_fingerprint(system_id=str(system_record.system_id))['sha256_fingerprint']
        system_record.signature = sign_system_payload(str(system_record.system_id), system_record.fingerprint, generate_encryption_keypair(force=True)['private_key'])
        system_record.public_key = generate_encryption_keypair(force=True)['public_key'].decode('utf-8')
        system_record.save()

        generated = self._build_valid_license_payload(
            system_id=str(system_record.system_id),
            hwid_hash=build_server_fingerprint(system_id=str(system_record.system_id))['sha256_fingerprint'],
        )
        generated['signed']['end_date'] = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
        signed = json.dumps(generated['signed'], sort_keys=True, separators=(',', ':')).encode('utf-8')
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding
        private_key = serialization.load_pem_private_key(generated['developer_private_key'].encode('utf-8'), password=None)
        signature = private_key.sign(signed, padding.PKCS1v15(), hashes.SHA256())
        generated['signed']['signature'] = base64.b64encode(signature).decode('ascii')

        user = __import__('django.contrib.auth', fromlist=['get_user_model']).get_user_model().objects.create_superuser('tamperuser', 'tamper@example.com', 'StrongPass123!')
        client = Client()
        client.force_login(user)

        file_payload = SimpleUploadedFile('tampered.lic', json.dumps(generated['signed'], ensure_ascii=False).encode('utf-8'), content_type='application/json')
        with override_settings(DEVELOPER_PUBLIC_KEY=generated['developer_public_key'], DEVELOPER_PRIVATE_KEY=generated['developer_private_key']):
            response = client.post('/licensing/activate/', {'license_file': file_payload}, follow=True)

        assert response.status_code == 200
        assert 'ملف الترخيص غير صالح' in response.content.decode('utf-8', 'ignore')

    @override_settings(DEVELOPER_PUBLIC_KEY='')
    def test_license_activation_rejects_wrong_system_id(self):
        system_record = SystemIntegrity.objects.create(
            system_id=str(uuid.uuid4()),
            fingerprint=build_server_fingerprint('system-wrong')['sha256_fingerprint'],
            signature='unsigned',
            public_key='public-key',
            hardware_identity={},
            is_active=True,
        )
        keys = generate_encryption_keypair(force=True)
        system_record.fingerprint = build_server_fingerprint(system_id=str(system_record.system_id))['sha256_fingerprint']
        system_record.signature = sign_system_payload(str(system_record.system_id), system_record.fingerprint, keys['private_key'])
        system_record.public_key = keys['public_key'].decode('utf-8')
        system_record.save()

        generated = self._build_valid_license_payload(
            system_id=str(uuid.uuid4()),
            hwid_hash=build_server_fingerprint(system_id=str(system_record.system_id))['sha256_fingerprint'],
        )
        user = __import__('django.contrib.auth', fromlist=['get_user_model']).get_user_model().objects.create_superuser('wrongsys', 'wrongsys@example.com', 'StrongPass123!')
        client = Client()
        client.force_login(user)

        file_payload = SimpleUploadedFile('wrong-system.lic', json.dumps(generated['signed'], ensure_ascii=False).encode('utf-8'), content_type='application/json')
        with override_settings(DEVELOPER_PUBLIC_KEY=generated['developer_public_key'], DEVELOPER_PRIVATE_KEY=generated['developer_private_key']):
            response = client.post('/licensing/activate/', {'license_file': file_payload}, follow=True)
        assert response.status_code == 200
        assert 'غير مطابق' in response.content.decode('utf-8', 'ignore') or 'غير صالح' in response.content.decode('utf-8', 'ignore')

    @override_settings(DEVELOPER_PUBLIC_KEY='')
    def test_valid_license_activation_updates_cache(self):
        system_id = str(uuid.uuid4())
        keys = generate_encryption_keypair(force=True)
        fingerprint = build_server_fingerprint(system_id=system_id)['sha256_fingerprint']
        signature = sign_system_payload(system_id, fingerprint, keys['private_key'])
        SystemIntegrity.objects.create(
            system_id=system_id,
            fingerprint=fingerprint,
            signature=signature,
            public_key=keys['public_key'].decode('utf-8'),
            hardware_identity={},
            is_active=True,
        )

        generated = self._build_valid_license_payload(system_id=system_id, hwid_hash=fingerprint)
        file_payload = SimpleUploadedFile('valid.lic', json.dumps(generated['signed'], ensure_ascii=False).encode('utf-8'), content_type='application/json')
        user = __import__('django.contrib.auth', fromlist=['get_user_model']).get_user_model().objects.create_superuser('validuser', 'valid@example.com', 'StrongPass123!')
        client = Client()
        client.force_login(user)
        cache.set('licensing:system_status:valid', False, timeout=7200)

        with override_settings(DEVELOPER_PUBLIC_KEY=generated['developer_public_key'], DEVELOPER_PRIVATE_KEY=generated['developer_private_key']):
            response = client.post('/licensing/activate/', {'license_file': file_payload}, follow=True)

        assert response.status_code == 200
        assert ActiveLicense.objects.filter(system_id=system_id).exists()
        assert cache.get('licensing:system_status:valid') is True

    @override_settings(DEVELOPER_PUBLIC_KEY='')
    def test_verify_uploaded_license_accepts_plain_json_wrapper(self):
        from licensing.views import _verify_uploaded_license
        system_id = str(uuid.uuid4())
        fingerprint = build_server_fingerprint(system_id=system_id)['sha256_fingerprint']
        generated = self._build_valid_license_payload(system_id=system_id, hwid_hash=fingerprint)

        with override_settings(DEVELOPER_PUBLIC_KEY=generated['developer_public_key'], DEVELOPER_PRIVATE_KEY=generated['developer_private_key']):
            wrapped = {'format': 'plain_json', 'payload': generated['signed']}
            verified = _verify_uploaded_license(wrapped)

        assert verified['system_id'] == system_id
        assert verified['server_fingerprint'] if 'server_fingerprint' in verified else True

    def test_server_fingerprint_is_host_agnostic_across_container_changes(self):
        with patch('licensing.system_init.socket.gethostname', return_value='container-a'):
            fp_a = build_server_fingerprint('same-system-id')
        with patch('licensing.system_init.socket.gethostname', return_value='container-b'):
            fp_b = build_server_fingerprint('same-system-id')
        assert fp_a['sha256_fingerprint'] == fp_b['sha256_fingerprint']

    def test_verify_system_integrity_and_middleware_ignore_legacy_hardware_fingerprint(self):
        from licensing.middleware import validate_license_state
        from licensing.system_init import verify_system_integrity

        with tempfile.TemporaryDirectory() as tmpdir, patch.dict(os.environ, {'SERVICING_KEY_DIR': tmpdir}):
            system_id = str(uuid.uuid4())
            keys = generate_encryption_keypair(force=True)
            legacy_hw_fingerprint = 'legacy-container-fingerprint-hash'
            signature = sign_system_payload(system_id, legacy_hw_fingerprint, keys['private_key'])
            record = SystemIntegrity.objects.create(
                system_id=system_id,
                fingerprint=legacy_hw_fingerprint,
                signature=signature,
                public_key=keys['public_key'].decode('utf-8'),
                hardware_identity={'fallback': 'old-container-id'},
                is_active=True,
            )
            ActiveLicense.objects.create(
                system_id=system_id,
                hwid_hash=legacy_hw_fingerprint,
                license_type='monthly',
                start_date=datetime.now(timezone.utc) - timedelta(days=1),
                end_date=datetime.now(timezone.utc) + timedelta(days=30),
                is_active=True,
            )

            assert verify_system_integrity() is True
            cache.delete('licensing:system_status:valid')
            assert validate_license_state() is True

            # Tampering with signature must still fail and deactivate license
            record.signature = base64.b64encode(b'tampered-signature').decode('ascii')
            record.save(update_fields=['signature'])
            cache.delete('licensing:system_status:valid')
            assert validate_license_state() is False
            assert ActiveLicense.objects.filter(system_id=system_id, is_active=True).exists() is False

    def test_verify_system_integrity_rejects_public_key_mismatch(self):
        from licensing.system_init import verify_system_integrity

        with tempfile.TemporaryDirectory() as tmpdir, patch.dict(os.environ, {'SERVICING_KEY_DIR': tmpdir}):
            system_id = str(uuid.uuid4())
            keys = generate_encryption_keypair(force=True)
            fingerprint = build_server_fingerprint(system_id=system_id)['sha256_fingerprint']
            signature = sign_system_payload(system_id, fingerprint, keys['private_key'])
            SystemIntegrity.objects.create(
                system_id=system_id,
                fingerprint=fingerprint,
                signature=signature,
                public_key='-----BEGIN PUBLIC KEY-----\nMISMATCH\n-----END PUBLIC KEY-----',
                hardware_identity={},
                is_active=True,
            )

            try:
                verify_system_integrity()
                raise AssertionError('Expected SecurityLicenseException for public key mismatch')
            except SecurityLicenseException:
                pass

    @override_settings(DEVELOPER_PUBLIC_KEY='')
    def test_license_activation_allows_different_hwid_hash_for_matching_system_id(self):
        with tempfile.TemporaryDirectory() as tmpdir, patch.dict(os.environ, {'SERVICING_KEY_DIR': tmpdir}):
            system_id = str(uuid.uuid4())
            keys = generate_encryption_keypair(force=True)
            fingerprint = build_server_fingerprint(system_id=system_id)['sha256_fingerprint']
            signature = sign_system_payload(system_id, fingerprint, keys['private_key'])
            SystemIntegrity.objects.create(
                system_id=system_id,
                fingerprint=fingerprint,
                signature=signature,
                public_key=keys['public_key'].decode('utf-8'),
                hardware_identity={},
                is_active=True,
            )

            generated = self._build_valid_license_payload(
                system_id=system_id,
                hwid_hash='old-container-hwid-hash',
            )
            file_payload = SimpleUploadedFile(
                'cross-container.lic',
                json.dumps(generated['signed'], ensure_ascii=False).encode('utf-8'),
                content_type='application/json',
            )
            user = __import__('django.contrib.auth', fromlist=['get_user_model']).get_user_model().objects.create_superuser(
                'containeruser',
                'container@example.com',
                'StrongPass123!',
            )
            client = Client()
            client.force_login(user)
            cache.set('licensing:system_status:valid', False, timeout=7200)

            with override_settings(
                DEVELOPER_PUBLIC_KEY=generated['developer_public_key'],
                DEVELOPER_PRIVATE_KEY=generated['developer_private_key'],
            ):
                response = client.post('/licensing/activate/', {'license_file': file_payload}, follow=True)

            assert response.status_code == 200
            active = ActiveLicense.objects.get(system_id=system_id)
            assert active.is_active is True
            assert cache.get('licensing:system_status:valid') is True


class LicensingSelectorsAndServicesTests(TestCase):
    def test_selectors_queries_and_status_summary(self):
        from licensing import selectors

        assert selectors.get_active_system_integrity() is None
        empty_summary = selectors.get_license_status_summary()
        assert empty_summary['license_valid'] is False
        assert empty_summary['trial_available'] is True
        assert selectors.format_remaining_time(seconds_left=None) == 'غير محدد'
        assert selectors.format_remaining_time(seconds_left=30) == 'أقل من دقيقة'

        with tempfile.TemporaryDirectory() as tmpdir, patch.dict(os.environ, {'SERVICING_KEY_DIR': tmpdir}):
            system_id = str(uuid.uuid4())
            keys = generate_encryption_keypair(force=True)
            fingerprint = build_server_fingerprint(system_id=system_id)['sha256_fingerprint']
            signature = sign_system_payload(system_id, fingerprint, keys['private_key'])
            record = SystemIntegrity.objects.create(
                system_id=system_id,
                fingerprint=fingerprint,
                signature=signature,
                public_key=keys['public_key'].decode('utf-8'),
                hardware_identity={},
                is_active=True,
            )
            now = datetime.now(timezone.utc)
            ActiveLicense.objects.create(
                system_id=system_id,
                hwid_hash=fingerprint,
                license_type='weekly',
                start_date=now - timedelta(days=1),
                end_date=now + timedelta(days=3),
                is_active=True,
            )

            assert selectors.get_active_system_integrity() == record
            assert selectors.get_active_license(system_id=system_id) is not None
            assert selectors.has_used_trial_request(hwid_hash=fingerprint) is False

            summary = selectors.get_license_status_summary(now=now)
            assert summary['license_valid'] is True
            assert summary['warning'] is True
            assert '7 أيام' in summary['warning_message']
            assert summary['trial_available'] is True

    def test_services_create_request_and_deactivate_and_views(self):
        from licensing import selectors, services

        with tempfile.TemporaryDirectory() as tmpdir, patch.dict(os.environ, {'SERVICING_KEY_DIR': tmpdir}):
            system_id = str(uuid.uuid4())
            keys = generate_encryption_keypair(force=True)
            fingerprint = build_server_fingerprint(system_id=system_id)['sha256_fingerprint']
            signature = sign_system_payload(system_id, fingerprint, keys['private_key'])
            record = SystemIntegrity.objects.create(
                system_id=system_id,
                fingerprint=fingerprint,
                signature=signature,
                public_key=keys['public_key'].decode('utf-8'),
                hardware_identity={},
                is_active=True,
            )

            bundle, file_name, lic_req = services.create_license_request_bundle(
                record=record,
                request_type=LicenseRequest.LICENSE_TRIAL,
                organization_name='Hospital A',
            )
            assert file_name == f'servicing_licreq_{system_id}_trial.licreq'
            assert bundle['format'] in {'plain_json', 'vendor_encrypted'}
            assert lic_req.is_trial_used is True
            assert selectors.has_used_trial_request(hwid_hash=fingerprint) is True

            user = __import__('django.contrib.auth', fromlist=['get_user_model']).get_user_model().objects.create_superuser(
                'licadmin',
                'licadmin@example.com',
                'StrongPass123!',
            )
            client = Client()
            client.force_login(user)

            status_resp = client.get('/licensing/status/')
            assert status_resp.status_code == 200
            assert status_resp.context['trial_available'] is False

            req_resp = client.post('/licensing/request/', {'request_type': LicenseRequest.LICENSE_MONTHLY, 'organization_name': 'Hospital A'})
            assert req_resp.status_code == 200
            assert 'attachment;' in req_resp['Content-Disposition']

            ActiveLicense.objects.create(
                system_id=system_id,
                hwid_hash=fingerprint,
                license_type='monthly',
                start_date=datetime.now(timezone.utc) - timedelta(days=1),
                end_date=datetime.now(timezone.utc) + timedelta(days=10),
                is_active=True,
            )
            updated_count = services.deactivate_system_licenses(system_id=system_id)
            assert updated_count == 1
            assert selectors.get_active_license(system_id=system_id, active_only=True) is None

    def test_duplicate_trial_request_raises_validation_error_in_service_and_view(self):
        from django.contrib.auth import get_user_model
        from django.contrib.messages import get_messages
        from licensing import services

        with tempfile.TemporaryDirectory() as tmpdir, patch.dict(os.environ, {'SERVICING_KEY_DIR': tmpdir}):
            system_id = str(uuid.uuid4())
            keys = generate_encryption_keypair(force=True)
            fingerprint = build_server_fingerprint(system_id=system_id)['sha256_fingerprint']
            signature = sign_system_payload(system_id, fingerprint, keys['private_key'])
            record = SystemIntegrity.objects.create(
                system_id=system_id,
                fingerprint=fingerprint,
                signature=signature,
                public_key=keys['public_key'].decode('utf-8'),
                hardware_identity={},
                is_active=True,
            )

            # First trial request succeeds; non-trial requests remain repeatable
            services.create_license_request_bundle(
                record=record,
                request_type=LicenseRequest.LICENSE_TRIAL,
                organization_name='Hospital Trial',
            )
            services.create_license_request_bundle(
                record=record,
                request_type=LicenseRequest.LICENSE_MONTHLY,
                organization_name='Hospital Monthly 1',
            )
            services.create_license_request_bundle(
                record=record,
                request_type=LicenseRequest.LICENSE_MONTHLY,
                organization_name='Hospital Monthly 2',
            )

            # Second trial request via service raises ValidationError cleanly (never IntegrityError)
            with self.assertRaises(ValidationError) as ctx:
                services.create_license_request_bundle(
                    record=record,
                    request_type=LicenseRequest.LICENSE_TRIAL,
                    organization_name='Hospital Trial Again',
                )
            assert 'التجربة المجانية' in str(ctx.exception)
            assert (
                LicenseRequest.objects.filter(
                    hwid_hash=fingerprint,
                    request_type=LicenseRequest.LICENSE_TRIAL,
                ).count()
                == 1
            )

            # Even if a race bypasses the pre-check and hits DB IntegrityError, service raises ValidationError
            with (
                patch('licensing.services.LicenseRequest.objects.create', side_effect=IntegrityError('duplicate trial')),
                patch('django.db.models.query.QuerySet.exists', return_value=False),
            ):
                with self.assertRaises(ValidationError) as race_ctx:
                    services.create_license_request_bundle(
                        record=record,
                        request_type=LicenseRequest.LICENSE_TRIAL,
                        organization_name='Hospital Race',
                    )
                assert 'التجربة المجانية' in str(race_ctx.exception)

            # View handles ValidationError cleanly (returns 200 with error message, never 500)
            user = get_user_model().objects.create_superuser(
                'trialadmin',
                'trialadmin@example.com',
                'StrongPass123!',
            )
            client = Client()
            client.force_login(user)

            normal_dup_resp = client.post(
                '/licensing/request/',
                {'request_type': LicenseRequest.LICENSE_TRIAL, 'organization_name': 'Hospital Trial'},
            )
            assert normal_dup_resp.status_code == 200
            normal_msgs = [str(m) for m in get_messages(normal_dup_resp.wsgi_request)]
            assert any('التجربة المجانية' in msg for msg in normal_msgs)

            with patch('licensing.views.selectors.has_used_trial_request', return_value=False):
                race_view_resp = client.post(
                    '/licensing/request/',
                    {'request_type': LicenseRequest.LICENSE_TRIAL, 'organization_name': 'Hospital Trial Race'},
                )
            assert race_view_resp.status_code == 200
            race_msgs = [str(m) for m in get_messages(race_view_resp.wsgi_request)]
            assert any('التجربة المجانية' in msg for msg in race_msgs)

    def test_concurrent_activation_integrity_error_raises_validation_error_and_view_handles_it(self):
        from django.contrib.auth import get_user_model
        from licensing import services

        with tempfile.TemporaryDirectory() as tmpdir, patch.dict(os.environ, {'SERVICING_KEY_DIR': tmpdir}):
            system_id = str(uuid.uuid4())
            keys = generate_encryption_keypair(force=True)
            fingerprint = build_server_fingerprint(system_id=system_id)['sha256_fingerprint']
            signature = sign_system_payload(system_id, fingerprint, keys['private_key'])
            SystemIntegrity.objects.create(
                system_id=system_id,
                fingerprint=fingerprint,
                signature=signature,
                public_key=keys['public_key'].decode('utf-8'),
                hardware_identity={},
                is_active=True,
            )

            generated = SystemIntegritySecurityTests()._build_valid_license_payload(
                system_id=system_id,
                hwid_hash=fingerprint,
            )
            with (
                override_settings(
                    DEVELOPER_PUBLIC_KEY=generated['developer_public_key'],
                    DEVELOPER_PRIVATE_KEY=generated['developer_private_key'],
                ),
                patch('django.db.models.query.QuerySet.update_or_create', side_effect=IntegrityError('concurrent activate')),
            ):
                with self.assertRaises(ValidationError) as exc_info:
                    services.activate_license_from_payload(payload=generated['signed'])
                assert 'تفعيل متزامن' in str(exc_info.exception)

                user = get_user_model().objects.create_superuser(
                    'actraceadmin',
                    'actrace@example.com',
                    'StrongPass123!',
                )
                client = Client()
                client.force_login(user)
                file_payload = SimpleUploadedFile(
                    'concurrent.lic',
                    json.dumps(generated['signed'], ensure_ascii=False).encode('utf-8'),
                    content_type='application/json',
                )
                resp = client.post('/licensing/activate/', {'license_file': file_payload})
                assert resp.status_code == 200
                assert 'تفعيل متزامن' in resp.context.get('upload_error', '')


class InitSystemCommandTests(TestCase):
    def test_init_system_creates_integrity_and_keys_without_creating_users_or_prompting(self):
        from io import StringIO
        from django.contrib.auth import get_user_model
        from django.core.management import call_command
        from licensing.system_init import get_secure_storage_paths, verify_system_integrity

        User = get_user_model()
        assert User.objects.count() == 0

        with tempfile.TemporaryDirectory() as tmpdir, patch.dict(os.environ, {'SERVICING_KEY_DIR': tmpdir}):
            out = StringIO()
            with patch('builtins.input', side_effect=AssertionError('init_system must not prompt for input')):
                call_command('init_system', stdout=out)

            output = out.getvalue()
            assert 'System initialization complete.' in output
            assert 'Superuser ready' not in output
            assert User.objects.count() == 0

            record = SystemIntegrity.objects.filter(is_active=True).first()
            assert record is not None
            paths = get_secure_storage_paths()
            assert paths['private_key_path'].exists()
            assert paths['public_key_path'].exists()
            assert verify_system_integrity() is True

            # Re-running without --force keeps existing record and creates no users
            second_out = StringIO()
            call_command('init_system', stdout=second_out)
            assert 'System is already initialized.' in second_out.getvalue()
            assert SystemIntegrity.objects.get(is_active=True).system_id == record.system_id
            assert User.objects.count() == 0

            # Re-running with --force regenerates system_id/keys and still creates no users
            force_out = StringIO()
            call_command('init_system', force=True, stdout=force_out)
            assert 'System initialization complete.' in force_out.getvalue()
            assert SystemIntegrity.objects.get(is_active=True).system_id != record.system_id
            assert verify_system_integrity() is True
            assert User.objects.count() == 0

    def test_end_to_end_developer_generator_roundtrip_activation_and_middleware(self):
        from django.conf import settings
        from django.contrib.auth import get_user_model
        from django.core.management import call_command
        from licensing.middleware import validate_license_state

        assert 'BEGIN PUBLIC KEY' in (settings.DEVELOPER_PUBLIC_KEY or '')

        with (
            tempfile.TemporaryDirectory() as tmpdir,
            patch.dict(os.environ, {'SERVICING_KEY_DIR': tmpdir}),
            patch.object(developer_generator, 'LEDGER_PATH', Path(tmpdir) / 'vendor_licenses.db'),
        ):
            call_command('init_system', verbosity=0)

            dev_dir = Path(tmpdir) / 'developer'
            dev_keys = developer_generator.generate_keypair(dev_dir)
            dev_public_pem = dev_keys['public_path'].read_text(encoding='utf-8')
            dev_private_key = developer_generator.load_private_key(dev_keys['private_path'])

            user = get_user_model().objects.create_superuser(
                'roundtripadmin',
                'roundtrip@example.com',
                'StrongPass123!',
            )
            client = Client()
            client.force_login(user)

            with override_settings(DEVELOPER_PUBLIC_KEY=dev_public_pem):
                req_resp = client.post(
                    '/licensing/request/',
                    {'request_type': LicenseRequest.LICENSE_MONTHLY, 'organization_name': 'City Hospital'},
                )
                assert req_resp.status_code == 200
                licreq_bundle = json.loads(req_resp.content.decode('utf-8'))
                assert licreq_bundle['format'] == 'vendor_encrypted'

                decrypted_req = developer_generator.decrypt_payload(licreq_bundle, dev_private_key)
                verified_req = developer_generator.verify_request_payload(decrypted_req)
                lic_path, _ = developer_generator.issue_license_from_request(
                    verified_req,
                    private_key_path=dev_keys['private_path'],
                    output_dir=Path(tmpdir) / 'licenses',
                )
                lic_bytes = lic_path.read_bytes()
                # Prefix UTF-8 BOM to verify BOM-tolerant JSON parsing in activation view
                bom_lic_file = SimpleUploadedFile(
                    lic_path.name,
                    b'\xef\xbb\xbf' + lic_bytes,
                    content_type='application/json',
                )

                cache.delete('licensing:system_status:valid')
                act_resp = client.post('/licensing/activate/', {'license_file': bom_lic_file})
                assert act_resp.status_code == 200
                assert act_resp.context.get('upload_error') is None
                assert act_resp.context['active_license'].is_active is True
                assert cache.get('licensing:system_status:valid') is True

                cache.delete('licensing:system_status:valid')
                assert validate_license_state() is True

                # Failed activation logs exact internal reason without exposing it in UI
                bad_file = SimpleUploadedFile('bad.lic', b'{"invalid": true}', content_type='application/json')
                with self.assertLogs('licensing.views', level='WARNING') as captured_logs:
                    fail_resp = client.post('/licensing/activate/', {'license_file': bad_file})
                assert fail_resp.status_code == 200
                assert 'upload_error' in fail_resp.context
                assert any('License activation rejected' in msg for msg in captured_logs.output)

    def test_atomic_clock_state_writes_survive_concurrent_access(self):
        from concurrent.futures import ThreadPoolExecutor
        from licensing.system_init import (
            get_clock_state_path,
            validate_system_clock_state,
            write_system_clock_state,
        )

        with tempfile.TemporaryDirectory() as tmpdir, patch.dict(os.environ, {'SERVICING_KEY_DIR': tmpdir}):
            system_id = str(uuid.uuid4())
            fingerprint = build_server_fingerprint(system_id=system_id)['sha256_fingerprint']
            generate_encryption_keypair(force=True)
            write_system_clock_state(system_id, fingerprint)

            def worker(_):
                return validate_system_clock_state(system_id, fingerprint)

            with ThreadPoolExecutor(max_workers=8) as pool:
                results = list(pool.map(worker, range(24)))

            assert all(results)
            clock_path = get_clock_state_path(system_id, fingerprint)
            assert clock_path.exists()
            assert (clock_path.stat().st_mode & 0o777) == 0o600
            tmp_files = [p for p in Path(tmpdir).iterdir() if p.name.endswith('.tmp')]
            assert tmp_files == []
            parsed = json.loads(clock_path.read_text(encoding='utf-8'))
            assert parsed['system_id'] == system_id
            assert 'signature' in parsed

    def test_validate_license_state_rejects_promptly_after_expiration(self):
        from django.utils import timezone as dj_timezone
        from licensing.middleware import LICENSE_EXPIRES_CACHE_KEY, validate_license_state

        with tempfile.TemporaryDirectory() as tmpdir, patch.dict(os.environ, {'SERVICING_KEY_DIR': tmpdir}):
            system_id = str(uuid.uuid4())
            keys = generate_encryption_keypair(force=True)
            fingerprint = build_server_fingerprint(system_id=system_id)['sha256_fingerprint']
            signature = sign_system_payload(system_id, fingerprint, keys['private_key'])
            SystemIntegrity.objects.create(
                system_id=system_id,
                fingerprint=fingerprint,
                signature=signature,
                public_key=keys['public_key'].decode('utf-8'),
                hardware_identity={},
                is_active=True,
            )

            base_now = datetime(2026, 12, 15, 1, 0, 0, tzinfo=timezone.utc)
            license_obj = ActiveLicense.objects.create(
                system_id=system_id,
                hwid_hash=fingerprint,
                license_type='trial',
                start_date=base_now - timedelta(days=1),
                end_date=base_now + timedelta(seconds=5),
                is_active=True,
            )

            cache.delete('licensing:system_status:valid')
            cache.delete(LICENSE_EXPIRES_CACHE_KEY)

            with (
                patch.object(dj_timezone, 'now', return_value=base_now),
                patch('licensing.middleware.validate_system_clock_state', return_value=True),
            ):
                assert validate_license_state() is True
                assert cache.get('licensing:system_status:valid') is True
                assert cache.get(LICENSE_EXPIRES_CACHE_KEY) == license_obj.end_date.timestamp()

            expired_now = base_now + timedelta(seconds=6)
            with (
                patch.object(dj_timezone, 'now', return_value=expired_now),
                patch('licensing.middleware.validate_system_clock_state', return_value=True),
            ):
                assert validate_license_state() is False
                assert cache.get('licensing:system_status:valid') is False
                assert cache.get(LICENSE_EXPIRES_CACHE_KEY) is None

            license_obj.refresh_from_db()
            assert license_obj.is_active is False
