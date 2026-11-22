from django.db import models
from django.utils import timezone
from django.core.exceptions import ValidationError

def _validate_update_payload(queryset, kwargs):
    """
    Validates QuerySet.update() arguments to protect lifecycle consistency and tenant isolation.
    Rejects:
    1. Direct updates to lifecycle fields ('is_deleted', 'deleted_at').
    2. Direct updates to ownership fields ('user', 'user_id').
    3. Direct assignment of foreign keys belonging to different user accounts.
    """
    # 1. Protect lifecycle fields
    lifecycle_intersection = set(kwargs.keys()) & {'is_deleted', 'deleted_at'}
    if lifecycle_intersection:
        raise ValidationError(
            f"Direct QuerySet.update() on lifecycle fields {lifecycle_intersection} is prohibited. "
            f"Use RecycleBinService for soft-deletion and restoration lifecycle transitions."
        )

    # 2. Protect ownership fields
    ownership_intersection = set(kwargs.keys()) & {'user', 'user_id'}
    if ownership_intersection:
        raise ValidationError(
            f"Direct QuerySet.update() on ownership fields {ownership_intersection} is prohibited "
            f"to prevent tenant isolation bypass."
        )

    # 3. Protect user-scoped foreign key relations
    for key, val in kwargs.items():
        if val is None:
            continue
        field = None
        try:
            if key.endswith('_id'):
                field = queryset.model._meta.get_field(key[:-3])
            else:
                field = queryset.model._meta.get_field(key)
        except Exception:
            continue

        if field and field.is_relation and field.related_model:
            if any(f.name == 'user' for f in field.related_model._meta.fields):
                if hasattr(val, 'user_id'):
                    target_user_id = val.user_id
                elif hasattr(val, 'user'):
                    target_user_id = val.user.pk if hasattr(val.user, 'pk') else val.user
                else:
                    rel_mgr = getattr(field.related_model, 'all_objects', field.related_model.objects)
                    target_user_id = rel_mgr.filter(pk=val).values_list('user_id', flat=True).first()

                if target_user_id and any(f.name == 'user' for f in queryset.model._meta.fields):
                    if queryset.exclude(user_id=target_user_id).exists():
                        raise ValidationError(
                            f"Cannot assign {field.name} belonging to a different account."
                        )


class SoftDeleteQuerySet(models.QuerySet):
    """
    QuerySet providing safe soft deletion queries, bulk restore, and permanent deletion.
    Guards update(), delete(), restore(), and bulk operations.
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

    def update(self, **kwargs):
        """Protect lifecycle fields and tenant foreign keys from direct update bypass."""
        _validate_update_payload(self, kwargs)
        return super().update(**kwargs)

    def bulk_create(self, objs, batch_size=None, ignore_conflicts=False):
        """Enforce model clean() validation across all instances before bulk insertion."""
        for obj in objs:
            if hasattr(obj, 'clean'):
                obj.clean()
        return super().bulk_create(objs, batch_size=batch_size, ignore_conflicts=ignore_conflicts)

    def bulk_update(self, objs, fields, batch_size=None):
        """Protect lifecycle and ownership fields, and enforce clean() validation."""
        lifecycle_intersection = set(fields) & {'is_deleted', 'deleted_at'}
        if lifecycle_intersection:
            raise ValidationError(
                f"bulk_update() cannot be used on protected lifecycle fields {lifecycle_intersection}. "
                f"Use RecycleBinService instead."
            )
        ownership_intersection = set(fields) & {'user', 'user_id'}
        if ownership_intersection:
            raise ValidationError(
                f"bulk_update() cannot be used on ownership fields {ownership_intersection}."
            )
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

    def update(self, **kwargs):
        """Protect lifecycle fields and tenant foreign keys from direct update bypass."""
        _validate_update_payload(self, kwargs)
        return super().update(**kwargs)

    def bulk_create(self, objs, batch_size=None, ignore_conflicts=False):
        """Enforce model clean() validation across all instances before bulk insertion."""
        for obj in objs:
            if hasattr(obj, 'clean'):
                obj.clean()
        return super().bulk_create(objs, batch_size=batch_size, ignore_conflicts=ignore_conflicts)

    def bulk_update(self, objs, fields, batch_size=None):
        """Protect lifecycle and ownership fields, and enforce clean() validation."""
        lifecycle_intersection = set(fields) & {'is_deleted', 'deleted_at'}
        if lifecycle_intersection:
            raise ValidationError(
                f"bulk_update() cannot be used on protected lifecycle fields {lifecycle_intersection}. "
                f"Use RecycleBinService instead."
            )
        ownership_intersection = set(fields) & {'user', 'user_id'}
        if ownership_intersection:
            raise ValidationError(
                f"bulk_update() cannot be used on ownership fields {ownership_intersection}."
            )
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
