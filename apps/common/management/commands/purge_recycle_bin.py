from django.core.management.base import BaseCommand
from django.utils import timezone
from apps.common.models import RecycleBinItem
from apps.common.services import RecycleBinService

class Command(BaseCommand):
    help = "Purge expired items from the Recycle Bin past their retention due date."

    def add_arguments(self, parser):
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='Simulate the purge without deleting items from the database.',
        )

    def handle(self, *args, **options):
        dry_run = options.get('dry_run', False)
        now = timezone.now()
        due_items = RecycleBinItem.objects.filter(purge_due_at__lte=now)
        count = due_items.count()

        if dry_run:
            self.stdout.write(self.style.WARNING(f"[DRY RUN] Found {count} items eligible for permanent purging."))
            for item in due_items:
                self.stdout.write(f" - [{item.module_name}] {item.record_title} (Due: {item.purge_due_at})")
            return

        due_items_list = list(due_items)
        purged_count = 0
        for item in due_items_list:
            RecycleBinService.permanent_delete(item, item.user)
            purged_count += 1

        self.stdout.write(self.style.SUCCESS(f"Successfully purged {purged_count} expired Recycle Bin records."))
