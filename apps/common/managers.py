from django.db import models
from django.utils import timezone

class SoftDeleteQuerySet(models.QuerySet):
    """
    QuerySet providing safe soft deletion, bulk restore, and permanent deletion.
    """
    def delete(self):
        """Soft delete all matching records."""
        return self.update(is_deleted=True, deleted_at=timezone.now())

    def hard_delete(self):
        """Permanently delete records from the database."""
        return super().delete()

    def restore(self):
        """Restore all soft-deleted records."""
        return self.update(is_deleted=False, deleted_at=None)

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


class UserScopedManager(models.Manager):
    """
    Manager providing user-scoped query helpers.
    """
    def get_queryset(self):
        return UserScopedQuerySet(self.model, using=self._db)

    def for_user(self, user):
        return self.get_queryset().for_user(user)
