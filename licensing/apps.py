import os
import sys

from django.apps import AppConfig


class LicensingConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'licensing'

    def ready(self):
        """Run verification-only startup checks. No auto-generation or file writes here."""
        if os.environ.get('RUN_MAIN') == 'true':
            from django.db.utils import OperationalError

            try:
                from .system_init import SecurityLicenseException, verify_system_integrity

                verify_system_integrity()
            except OperationalError:
                return
            except SecurityLicenseException as exc:
                print(f'Security License Error: {exc}')
                raise
