from django.db import models
from django.utils import timezone

class SoftDeleteQuerySet(models.QuerySet):
    """
    QuerySet providing safe soft deletion queries, bulk restore, and permanent deletion.
    Direct delete() is blocked to enforce RecycleBinItem registration and audit consistency.
    """
    def delete(self):
        """
        Direct QuerySet.delete() is disabled on SoftDeletableModel to ensure complete
        Recycle Bin consistency, expiration calculation, and audit trail logging.
        Use RecycleBinService.bulk_soft_delete(queryset, user, module_name) instead.
        """
        raise NotImplementedError(
            "Direct QuerySet.delete() is disabled on SoftDeletableModel to ensure complete "
            "Recycle Bin consistency and audit logging. Use RecycleBinService.bulk_soft_delete() instead."
        )

    def hard_delete(self):
        """Permanently delete records from the database."""
        return super().delete()

    def restore(self):
        """
        Direct QuerySet.restore() is disabled on SoftDeletableModel to ensure complete
        Recycle Bin item synchronization and audit trail logging.
        Use RecycleBinService.bulk_restore(user, item_ids) instead.
        """
        raise NotImplementedError(
            "Direct QuerySet.restore() is disabled on SoftDeletableModel to ensure complete "
            "Recycle Bin item cleanup and audit logging. Use RecycleBinService.bulk_restore() instead."
        )

    def alive(self):
        """Filter only active (non-deleted) records."""
        return self.filter(is_deleted=False)

    def dead(self):
        """Filter only soft-deleted records."""
        return self.filter(is_deleted=True)

    def for_user(self, user):
        """Filter records belonging to the authenticated user."""
        if not user or not user.is_authenticated:
            return self.none()
        return self.filter(user=user)

    def bulk_create(self, objs, batch_size=None, ignore_conflicts=False):
        """Enforce model clean() validation across all instances before bulk insertion."""
        for obj in objs:
            if hasattr(obj, 'clean'):
                obj.clean()
        return super().bulk_create(objs, batch_size=batch_size, ignore_conflicts=ignore_conflicts)

    def bulk_update(self, objs, fields, batch_size=None):
        """Enforce model clean() validation across all instances before bulk update."""
        for obj in objs:
            if hasattr(obj, 'clean'):
                obj.clean()
        return super().bulk_update(objs, fields, batch_size=batch_size)


class SoftDeleteManager(models.Manager):
    """
    Manager that automatically filters out soft-deleted records by default.
    """
    def get_queryset(self):
        return SoftDeleteQuerySet(self.model, using=self._db).filter(is_deleted=False)

    def all_with_deleted(self):
        return SoftDeleteQuerySet(self.model, using=self._db)

    def deleted_only(self):
        return SoftDeleteQuerySet(self.model, using=self._db).filter(is_deleted=True)

    def for_user(self, user):
        return self.get_queryset().for_user(user)


class UserScopedQuerySet(models.QuerySet):
    """
    QuerySet providing convenient user filtering and ownership assertions.
    """
    def for_user(self, user):
        if not user or not user.is_authenticated:
            return self.none()
        return self.filter(user=user)

    def bulk_create(self, objs, batch_size=None, ignore_conflicts=False):
        """Enforce model clean() validation across all instances before bulk insertion."""
        for obj in objs:
            if hasattr(obj, 'clean'):
                obj.clean()
        return super().bulk_create(objs, batch_size=batch_size, ignore_conflicts=ignore_conflicts)

    def bulk_update(self, objs, fields, batch_size=None):
        """Enforce model clean() validation across all instances before bulk update."""
        for obj in objs:
            if hasattr(obj, 'clean'):
                obj.clean()
        return super().bulk_update(objs, fields, batch_size=batch_size)


class UserScopedManager(models.Manager):
    """
    Manager providing user-scoped query helpers.
    """
    def get_queryset(self):
        return UserScopedQuerySet(self.model, using=self._db)

    def for_user(self, user):
        return self.get_queryset().for_user(user)
