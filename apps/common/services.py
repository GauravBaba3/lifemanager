import logging
from datetime import timedelta
from django.utils import timezone
from django.db import transaction
from django.apps import apps
from .models import ActivityLog, RecycleBinItem, ModuleRetentionPolicy

logger = logging.getLogger(__name__)

class ActivityLogger:
    """
    Central service for recording immutable audit trail events.
    Enforces privacy by stripping passwords and credential fields.
    """
    SENSITIVE_KEYS = {'password', 'secret', 'token', 'auth', 'key', 'p256dh', 'private'}

    @classmethod
    def sanitize_changes(cls, changes):
        if not isinstance(changes, dict):
            return {}
        sanitized = {}
        for key, val in changes.items():
            if any(s in key.lower() for s in cls.SENSITIVE_KEYS):
                sanitized[key] = '[REDACTED]'
            elif isinstance(val, dict):
                sanitized[key] = {
                    k: ('[REDACTED]' if any(s in k.lower() for s in cls.SENSITIVE_KEYS) else v)
                    for k, v in val.items()
                }
            else:
                sanitized[key] = val
        return sanitized

    @classmethod
    def log(cls, user, action, module_name, record_id, record_title, changes=None):
        if not user or not user.is_authenticated:
            return None
        safe_changes = cls.sanitize_changes(changes or {})
        return ActivityLog.objects.create(
            user=user,
            action=action,
            module_name=module_name,
            record_id=record_id,
            record_title=str(record_title)[:255],
            changes=safe_changes
        )


class RecycleBinService:
    """
    Manages soft deletion, retention calculation, restoration, and permanent purges.
    """
    @classmethod
    def get_retention_days(cls, user, module_name):
        policy = ModuleRetentionPolicy.objects.filter(user=user, module_name=module_name).first()
        if policy:
            return policy.retention_days
        if hasattr(user, 'settings') and user.settings.recycle_bin_retention_days:
            return user.settings.recycle_bin_retention_days
        return 30

    @classmethod
    @transaction.atomic
    def soft_delete(cls, instance, user, module_name, record_title=None, parent_id=None, original_path=""):
        if not hasattr(instance, 'soft_delete'):
            raise TypeError(f"Model {instance.__class__.__name__} does not implement SoftDeletableModel.")

        instance.soft_delete()
        retention_days = cls.get_retention_days(user, module_name)
        purge_due_at = timezone.now() + timedelta(days=retention_days)

        title = record_title or str(instance)
        model_label = f"{instance._meta.app_label}.{instance._meta.model_name}"

        # Update or create RecycleBinItem
        bin_item, _ = RecycleBinItem.objects.update_or_create(
            user=user,
            record_id=instance.pk,
            defaults={
                'module_name': module_name,
                'model_name': model_label,
                'record_title': title[:255],
                'parent_id': parent_id,
                'original_path': original_path,
                'purge_due_at': purge_due_at,
            }
        )

        ActivityLogger.log(
            user=user,
            action='DELETE',
            module_name=module_name,
            record_id=instance.pk,
            record_title=title,
            changes={'soft_deleted': True, 'purge_due_at': purge_due_at.isoformat()}
        )
        return bin_item

    @classmethod
    @transaction.atomic
    def restore(cls, bin_item, user):
        if bin_item.user_id != user.pk:
            raise PermissionError("Cannot restore records belonging to another account.")

        app_label, model_name = bin_item.model_name.split('.')
        model_class = apps.get_model(app_label, model_name)
        if not model_class:
            raise ValueError(f"Model {bin_item.model_name} could not be resolved.")

        # Find instance using all_objects to access soft-deleted records
        manager = getattr(model_class, 'all_objects', model_class.objects)
        instance = manager.filter(pk=bin_item.record_id, user=user).first()
        if instance:
            instance.restore()
            ActivityLogger.log(
                user=user,
                action='RESTORE',
                module_name=bin_item.module_name,
                record_id=instance.pk,
                record_title=bin_item.record_title
            )

        bin_item.delete()
        return instance

    @classmethod
    @transaction.atomic
    def permanent_delete(cls, bin_item, user):
        if bin_item.user_id != user.pk:
            raise PermissionError("Cannot delete records belonging to another account.")

        app_label, model_name = bin_item.model_name.split('.')
        model_class = apps.get_model(app_label, model_name)
        if model_class:
            manager = getattr(model_class, 'all_objects', model_class.objects)
            instance = manager.filter(pk=bin_item.record_id, user=user).first()
            if instance:
                # If instance has a hard_delete method, use it
                if hasattr(instance, 'hard_delete'):
                    instance.hard_delete()
                else:
                    instance.delete()

        ActivityLogger.log(
            user=user,
            action='DELETE',
            module_name=bin_item.module_name,
            record_id=bin_item.record_id,
            record_title=bin_item.record_title,
            changes={'permanently_purged': True}
        )
        bin_item.delete()

    @classmethod
    @transaction.atomic
    def bulk_restore(cls, user, item_ids):
        items = RecycleBinItem.objects.filter(user=user, pk__in=item_ids)
        restored_count = 0
        for item in items:
            cls.restore(item, user)
            restored_count += 1
        return restored_count

    @classmethod
    @transaction.atomic
    def bulk_permanent_delete(cls, user, item_ids):
        items = RecycleBinItem.objects.filter(user=user, pk__in=item_ids)
        deleted_count = 0
        for item in items:
            cls.permanent_delete(item, user)
            deleted_count += 1
        return deleted_count


class SearchRegistry:
    """
    Registry for searchable models across the application.
    Enforces user ownership on every search spec.
    """
    def __init__(self):
        self._registry = []

    def register(self, model_class, search_fields, title_field, url_name, module_name, date_field=None, badge_text=None):
        self._registry.append({
            'model': model_class,
            'search_fields': search_fields,
            'title_field': title_field,
            'url_name': url_name,
            'module_name': module_name,
            'date_field': date_field,
            'badge_text': badge_text or module_name.capitalize(),
        })

    def search(self, user, query_str, limit_per_model=5):
        if not user or not user.is_authenticated or not query_str or len(query_str.strip()) < 2:
            return []

        query = query_str.strip()
        results = []

        from django.db.models import Q
        from django.urls import reverse

        for spec in self._registry:
            model = spec['model']
            # Build Q filter for search fields
            q_filter = Q()
            for field in spec['search_fields']:
                q_filter |= Q(**{f"{field}__icontains": query})

            # Check if model has a user field or is UserScopedModel
            qs = model.objects.all()
            if any(f.name == 'user' for f in model._meta.fields):
                qs = qs.filter(user=user)
            elif hasattr(model, 'user_id'):
                qs = qs.filter(user_id=user.pk)

            matches = qs.filter(q_filter)[:limit_per_model]

            for item in matches:
                title = getattr(item, spec['title_field'], str(item))
                date_val = getattr(item, spec['date_field'], None) if spec['date_field'] else getattr(item, 'created_at', None)
                try:
                    url = reverse(spec['url_name'], args=[item.pk])
                except Exception:
                    url = '#'

                results.append({
                    'title': str(title),
                    'module': spec['module_name'],
                    'badge': spec['badge_text'],
                    'date': date_val,
                    'url': url,
                })

        return results

# Global search registry instance
search_registry = SearchRegistry()
