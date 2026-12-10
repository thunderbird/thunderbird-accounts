"""Reconcile Stalwart's wildcard senders lookup with the catch-all addresses on custom domains.

The ``reconcile_wildcard_senders`` periodic task does the same on a schedule; this runs it on demand, or
with ``--dry-run`` to report drift without changing Stalwart.

Usage:

.. code-block:: shell

    python manage.py sync_wildcard_senders --dry-run
    python manage.py sync_wildcard_senders
"""

from django.core.management.base import BaseCommand, CommandError

from thunderbird_accounts.mail import wildcard_senders


class Command(BaseCommand):
    help = "Reconcile Stalwart's wildcard senders lookup with the catch-all addresses on custom domains."

    def add_arguments(self, parser):
        parser.add_argument('--dry-run', action='store_true', help='Report without modifying Stalwart.')

    def handle(self, *args, **options):
        dry_run = options['dry_run']
        if not wildcard_senders.is_enabled():
            raise CommandError('Lookup keys need the Stalwart v0.16 API (STALWART_ADMIN_API_USE_JMAP).')

        result = wildcard_senders.reconcile(dry_run=dry_run)
        for key in result['created']:
            self.stdout.write(f'{"would create" if dry_run else "created"}: {key}')
        for key in result['removed']:
            self.stdout.write(f'{"would remove" if dry_run else "removed"}: {key}')
        self.stdout.write(
            f'{"dry run: " if dry_run else ""}{len(result["created"])} created, {len(result["removed"])} removed.'
        )
        if result['failed']:
            raise CommandError(f'Stalwart rejected {len(result["failed"])} key(s): {", ".join(result["failed"])}')
