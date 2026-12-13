import os
import uuid

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from licensing.models import SystemIntegrity
from licensing.system_init import (
    SecurityLicenseException,
    build_server_fingerprint,
    generate_encryption_keypair,
    generate_system_id,
    sign_system_payload,
)


class Command(BaseCommand):
    help = 'Initialize the secure system identity, keys, admin account, and DB-backed integrity record.'

    def add_arguments(self, parser):
        parser.add_argument('--no-input', action='store_true', help='Do not prompt interactively for admin credentials.')
        parser.add_argument('--force', action='store_true', help='Overwrite any existing system integrity record and regenerate keys.')

    def handle(self, *args, **options):
        call_command('migrate', verbosity=0)

        username = os.environ.get('ADMIN_USERNAME') or self._prompt_or_default('Admin username', 'admin', options)
        password = os.environ.get('ADMIN_PASSWORD') or self._prompt_or_default('Admin password', 'Admin@12345', options)
        email = os.environ.get('ADMIN_EMAIL', 'admin@example.com')

        if not username or not password:
            raise CommandError('Admin username and password are required for system initialization.')

        with transaction.atomic():
            if options.get('force'):
                SystemIntegrity.objects.all().delete()

            existing = SystemIntegrity.objects.filter(is_active=True).order_by('-created_at').first()
            if existing and not options.get('force'):
                from licensing.system_init import get_secure_storage_paths

                paths = get_secure_storage_paths()
                local_public_key = paths['public_key_path'].read_text(encoding='utf-8').strip() if paths['public_key_path'].exists() else ''
                if not local_public_key or existing.public_key.strip() != local_public_key:
                    self.stdout.write(
                        self.style.ERROR(
                            'Existing installation is inconsistent: DB public key does not match the local key file. '
                            'Run: python manage.py init_system --force'
                        )
                    )
                    return

                self.stdout.write(self.style.WARNING('System is already initialized. Use --force to regenerate.'))
                self.stdout.write(f'Existing system ID: {existing.system_id}')
                return

            key_material = generate_encryption_keypair(force=bool(options.get('force')))
            system_id = generate_system_id()
            fingerprint_data = build_server_fingerprint(system_id=system_id)
            signature = sign_system_payload(system_id, fingerprint_data['sha256_fingerprint'], key_material['private_key'])

            SystemIntegrity.objects.create(
                system_id=uuid.UUID(system_id),
                fingerprint=fingerprint_data['sha256_fingerprint'],
                signature=signature,
                public_key=key_material['public_key'].decode('utf-8'),
                hardware_identity=fingerprint_data['hardware_identity'],
                is_active=True,
            )

        self._ensure_superuser(username, password, email)

        self.stdout.write(self.style.SUCCESS('System initialization complete.'))
        self.stdout.write(f'System ID: {system_id}')
        self.stdout.write(f'Fingerprint: {fingerprint_data["sha256_fingerprint"]}')
        self.stdout.write('Run: python manage.py init_system')

    def _prompt_or_default(self, label, default_value, options):
        if options.get('no_input'):
            return default_value
        answer = input(f'{label} [{default_value}]: ').strip()
        return answer or default_value

    def _ensure_superuser(self, username, password, email):
        user_model = get_user_model()
        user = user_model.objects.filter(username=username).first()
        if user is None:
            user = user_model.objects.create_superuser(username=username, email=email, password=password)
        else:
            user.email = email
            user.is_staff = True
            user.is_superuser = True
            user.set_password(password)
            user.save(update_fields=['email', 'is_staff', 'is_superuser', 'password'])

        self.stdout.write(self.style.SUCCESS(f'Superuser ready: {username}'))
