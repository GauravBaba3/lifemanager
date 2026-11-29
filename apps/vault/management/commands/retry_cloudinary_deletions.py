from django.core.management.base import BaseCommand

from apps.vault.services import VaultService


class Command(BaseCommand):
    help = "Process due CloudinaryDeletionQueue entries in bounded batches with exponential backoff."

    def add_arguments(self, parser):
        parser.add_argument(
            '--batch-size',
            type=int,
            default=25,
            help='Maximum number of due queue entries to process in this run (1-200).',
        )
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='Report count of due pending deletions without calling Cloudinary.',
        )

    def handle(self, *args, **options):
        batch_size = max(1, min(200, int(options.get('batch_size') or 25)))
        dry_run = bool(options.get('dry_run', False))
        res = VaultService.process_cloudinary_deletion_queue(batch_size=batch_size, dry_run=dry_run)

        if dry_run:
            self.stdout.write(
                self.style.WARNING(
                    f"[DRY RUN] Due pending deletions: {res['due_count']} (batch limit {batch_size})."
                )
            )
            return

        self.stdout.write(
            self.style.SUCCESS(
                "Cloudinary deletion retry summary: "
                f"processed={res['processed']}, completed={res['completed']}, "
                f"rescheduled={res['rescheduled']}, failed={res['failed']}."
            )
        )
