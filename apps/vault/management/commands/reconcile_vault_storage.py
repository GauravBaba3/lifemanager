from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand

from apps.vault.models import VaultStorageCache
from apps.vault.services import VaultService

User = get_user_model()


class Command(BaseCommand):
    help = "Reconcile VaultStorageCache totals against authoritative NeonDB metadata without scanning Cloudinary."

    def add_arguments(self, parser):
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='Report storage cache discrepancies without updating database rows.',
        )

    def handle(self, *args, **options):
        dry_run = bool(options.get('dry_run', False))
        checked = 0
        discrepancies = 0
        updated = 0

        for user in User.objects.order_by('id').iterator():
            checked += 1
            actual = VaultService.compute_authoritative_usage(user)
            cache = VaultStorageCache.objects.filter(user=user).first()

            has_existing = cache is not None
            is_mismatch = (
                (not has_existing and (actual['total_active_files'] > 0 or actual['total_active_folders'] > 0 or actual['trashed_files_count'] > 0))
                or (
                    has_existing
                    and (
                        cache.total_bytes_used != actual['total_bytes_used']
                        or cache.total_active_files != actual['total_active_files']
                        or cache.total_active_folders != actual['total_active_folders']
                        or cache.trashed_bytes_used != actual['trashed_bytes_used']
                        or cache.trashed_files_count != actual['trashed_files_count']
                    )
                )
            )

            if is_mismatch:
                discrepancies += 1
                if not dry_run:
                    VaultService.recalculate_storage_usage(user)
                    updated += 1

        if dry_run:
            self.stdout.write(
                self.style.WARNING(
                    f"[DRY RUN] Vault storage check complete: users_checked={checked}, discrepancies={discrepancies}."
                )
            )
            return

        self.stdout.write(
            self.style.SUCCESS(
                f"Vault storage reconciliation complete: users_checked={checked}, "
                f"discrepancies={discrepancies}, caches_updated={updated}."
            )
        )
