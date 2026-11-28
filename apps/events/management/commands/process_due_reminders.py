from django.core.management.base import BaseCommand

from apps.events.services import EventReminderService, PushDeliveryService


class Command(BaseCommand):
    help = "Evaluate and process due/expired reminders idempotently (in-app and optional configured Web Push)."

    def add_arguments(self, parser):
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='Evaluate due/expired reminders without mutating database state.',
        )
        parser.add_argument(
            '--push',
            action='store_true',
            help='Attempt Web Push dispatch if VAPID keys, pywebpush, and active PushSubscriptions exist.',
        )

    def handle(self, *args, **options):
        dry_run = options.get('dry_run', False)
        send_push = options.get('push', False) and not dry_run
        res = EventReminderService.process_due_reminders(send_push=send_push, dry_run=dry_run)
        env = PushDeliveryService.get_environment_status()
        prefix = "[DRY RUN] " if dry_run else ""
        self.stdout.write(
            self.style.SUCCESS(
                f"{prefix}Evaluated={res['evaluated']} Dispatched={len(res['dispatched'])} "
                f"Expired={res['expired_count']} Cancelled={res['cancelled_count']} "
                f"PushSent={res['push_sent']} PushReady={env['closed_browser_ready']}"
            )
        )
