import uuid

from django.core.management import call_command
from django.core.management.base import BaseCommand
from django.db import transaction

from licensing.models import SystemIntegrity
from licensing.system_init import (
    build_server_fingerprint,
    generate_encryption_keypair,
    generate_system_id,
    get_secure_storage_paths,
    sign_system_payload,
)


class Command(BaseCommand):
    help = 'Initialize the secure system identity, keys, and DB-backed integrity record.'

    def add_arguments(self, parser):
        parser.add_argument('--force', action='store_true', help='Overwrite any existing system integrity record and regenerate keys.')

    def handle(self, *args, **options):
        call_command('migrate', verbosity=0)

        with transaction.atomic():
            if options.get('force'):
                SystemIntegrity.objects.all().delete()

            existing = SystemIntegrity.objects.filter(is_active=True).order_by('-created_at').first()
            if existing and not options.get('force'):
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

        self.stdout.write(self.style.SUCCESS('System initialization complete.'))
        self.stdout.write(f'System ID: {system_id}')
        self.stdout.write(f'Fingerprint: {fingerprint_data["sha256_fingerprint"]}')
        self.stdout.write('Run: python manage.py init_system')
