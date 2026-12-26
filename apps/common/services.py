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
    Enforces privacy by:
    1. Masking passwords, secrets, tokens, and encryption keys.
    2. Omitting large private content (Notes, Journal text, document payloads).
    3. Truncating long change values to prevent audit log bloat.
    4. Supporting an explicit field-level logging policy.
    """
    SENSITIVE_KEYS = {
        'password', 'secret', 'token', 'auth', 'key', 'p256dh',
        'private', 'credential', 'pin', 'cvv', 'api_key', 'access_token'
    }

    PRIVATE_CONTENT_FIELDS = {
        'content', 'body', 'note', 'notes', 'journal_text', 'entry_text',
        'raw_content', 'rich_content', 'transcript', 'vault_data', 'memo',
        'completion_notes', 'progress_notes', 'skip_reason', 'reschedule_reason',
        'thoughts', 'experiences', 'achievements', 'mistakes', 'reflections',
        'content_snapshot',
        'financial_amount', 'financial_description', 'transaction_amount',
        'allocated_amount', 'original_amount', 'cached_current_amount',
        'cached_outstanding_balance', 'person_name', 'person_name_snapshot',
        'debt_person', 'savings_goal_name', 'contribution_amount', 'repayment_amount',
        'study_name', 'study_description', 'study_notes', 'subject_name',
        'topic_name', 'subtopic_name', 'study_title', 'schedule_notes',
        'idea_title', 'idea_description', 'idea_rationale', 'rationale',
        'event_title', 'event_description', 'event_location', 'location',
        'reminder_title', 'reminder_notes', 'reschedule_reason',
        'cloudinary_public_id', 'cloudinary_asset_id', 'signed_url',
        'folder_path', 'full_path', 'file_content',
    }

    MAX_FIELD_LENGTH = 200

    @classmethod
    def sanitize_value(cls, key, val, allowed_fields=None, excluded_fields=None):
        key_lower = str(key).lower()

        # Check explicit exclusions
        if excluded_fields and key in excluded_fields:
            return '[OMITTED]'

        # Check explicit inclusions
        if allowed_fields and key not in allowed_fields:
            return '[OMITTED]'

        # Security redaction
        if any(s in key_lower for s in cls.SENSITIVE_KEYS):
            return '[REDACTED]'

        # Privacy redaction for personal notes, journals, and private text bodies
        if key_lower in cls.PRIVATE_CONTENT_FIELDS:
            length = len(str(val)) if val is not None else 0
            return f'[PRIVATE_CONTENT_OMITTED - {length} chars]'

        # Nested dicts
        if isinstance(val, dict):
            return {
                k: cls.sanitize_value(k, v, allowed_fields=allowed_fields, excluded_fields=excluded_fields)
                for k, v in val.items()
            }

        # Truncate overly long values
        if isinstance(val, str) and len(val) > cls.MAX_FIELD_LENGTH:
            return val[:cls.MAX_FIELD_LENGTH] + '... [TRUNCATED]'

        return val

    @classmethod
    def sanitize_changes(cls, changes, allowed_fields=None, excluded_fields=None):
        if not isinstance(changes, dict):
            return {}
        return {
            key: cls.sanitize_value(key, val, allowed_fields=allowed_fields, excluded_fields=excluded_fields)
            for key, val in changes.items()
        }

    @classmethod
    def log(cls, user, action, module_name, record_id, record_title, changes=None, allowed_fields=None, excluded_fields=None):
        if not user or not user.is_authenticated:
            return None
        safe_changes = cls.sanitize_changes(
            changes or {},
            allowed_fields=allowed_fields,
            excluded_fields=excluded_fields
        )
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
    Guarantees that all deletions receive RecycleBinItem records, expiration dates,
    and corresponding ActivityLog audit entries.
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
        if not hasattr(instance, '_raw_soft_delete') and not hasattr(instance, 'soft_delete'):
            raise TypeError(f"Model {instance.__class__.__name__} does not implement SoftDeletableModel.")

        # Execute low-level soft delete flag update
        if hasattr(instance, '_raw_soft_delete'):
            instance._raw_soft_delete()
        else:
            instance.is_deleted = True
            instance.deleted_at = timezone.now()
            instance.save(update_fields=['is_deleted', 'deleted_at'])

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
    def bulk_soft_delete(cls, queryset, user, module_name, record_title_attr=None):
        """
        Safely soft-deletes all items in a queryset, creating individual RecycleBinItem
        entries with accurate retention dates and emitting ActivityLog records.
        """
        if hasattr(queryset, 'for_user'):
            items = list(queryset.for_user(user))
        else:
            items = list(queryset.filter(user=user))

        count = 0
        for item in items:
            title = getattr(item, record_title_attr, None) if record_title_attr else str(item)
            cls.soft_delete(
                instance=item,
                user=user,
                module_name=module_name,
                record_title=title
            )
            count += 1
        return count

    @classmethod
    @transaction.atomic
    def restore(cls, bin_item, user):
        if bin_item.user_id != user.pk:
            raise PermissionError("Cannot restore records belonging to another account.")

        app_label, model_name = bin_item.model_name.split('.')
        try:
            model_class = apps.get_model(app_label, model_name)
        except LookupError:
            model_class = None
        if not model_class:
            raise ValueError(f"Model {bin_item.model_name} could not be resolved.")

        # Find instance using all_objects to access soft-deleted records
        manager = getattr(model_class, 'all_objects', model_class.objects)
        instance = manager.filter(pk=bin_item.record_id, user=user).first()
        if instance:
            if hasattr(instance, 'restore_from_recycle_bin'):
                return instance.restore_from_recycle_bin(bin_item, user)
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
        try:
            model_class = apps.get_model(app_label, model_name)
        except LookupError:
            model_class = None
        if model_class:
            manager = getattr(model_class, 'all_objects', model_class.objects)
            instance = manager.filter(pk=bin_item.record_id, user=user).first()
            if instance:
                if hasattr(instance, 'purge_from_recycle_bin'):
                    return instance.purge_from_recycle_bin(bin_item, user)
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
    Enforces user ownership, soft-delete exclusion, and supports both direct user
    ForeignKey and nested ownership inherited from parent records.
    """
    def __init__(self):
        self._registry = []

    def register(
        self,
        model_class,
        search_fields,
        title_field,
        url_name,
        module_name,
        user_field_path='user',
        ownership_resolver=None,
        date_field=None,
        badge_text=None,
        description_field=None
    ):
        """
        Register a model for global search.
        
        Args:
            model_class: Django Model class.
            search_fields: List of model field names to search via icontains.
            title_field: Field to display as record title.
            url_name: Named URL route to reverse with item.pk.
            module_name: Module identifier.
            user_field_path: Lookup path to the user (e.g., 'user', 'task__user', 'subject__user').
            ownership_resolver: Optional callable (queryset, user) -> user-filtered queryset.
            date_field: Optional field name for timestamp.
            badge_text: Display text for badge (e.g., 'Task', 'Habit', 'Note').
            description_field: Optional field name or callable (item) -> description string.
        """
        # Avoid duplicate registration across test reloads
        self._registry = [s for s in self._registry if s['model'] is not model_class]
        self._registry.append({
            'model': model_class,
            'search_fields': search_fields,
            'title_field': title_field,
            'url_name': url_name,
            'module_name': module_name,
            'user_field_path': user_field_path,
            'ownership_resolver': ownership_resolver,
            'date_field': date_field,
            'badge_text': badge_text or module_name.capitalize(),
            'description_field': description_field,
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

            # 1. Base QuerySet
            qs = model.objects.all()

            # 2. Exclude soft-deleted records from normal search results
            if hasattr(model, 'is_deleted') or any(f.name == 'is_deleted' for f in model._meta.fields):
                qs = qs.filter(is_deleted=False)

            # 3. Enforce User Ownership (direct or inherited parent relation)
            if spec.get('ownership_resolver') and callable(spec['ownership_resolver']):
                qs = spec['ownership_resolver'](qs, user)
            elif spec.get('user_field_path'):
                qs = qs.filter(**{spec['user_field_path']: user})
            elif any(f.name == 'user' for f in model._meta.fields):
                qs = qs.filter(user=user)
            elif hasattr(model, 'user_id'):
                qs = qs.filter(user_id=user.pk)
            else:
                # Fail-safe: if model ownership cannot be validated, return none
                qs = qs.none()

            # 4. Search Filter
            q_filter = Q()
            for field in spec['search_fields']:
                q_filter |= Q(**{f"{field}__icontains": query})

            matches = qs.filter(q_filter).distinct()[:limit_per_model]

            for item in matches:
                title = getattr(item, spec['title_field'], str(item))
                date_val = getattr(item, spec['date_field'], None) if spec['date_field'] else getattr(item, 'created_at', None)
                desc_spec = spec.get('description_field')
                if callable(desc_spec):
                    desc_val = desc_spec(item) or ""
                elif desc_spec:
                    desc_val = getattr(item, desc_spec, "") or ""
                else:
                    desc_val = ""
                try:
                    url = reverse(spec['url_name'], args=[item.pk])
                except Exception:
                    url = '#'

                results.append({
                    'title': str(title),
                    'description': str(desc_val),
                    'module': spec['module_name'],
                    'badge': spec['badge_text'],
                    'date': date_val,
                    'url': url,
                })

        return results

# Global search registry instance
search_registry = SearchRegistry()


class RelationshipService:
    """
    Centralized service for managing and validating entity relationships across modules.
    Enforces strict tenant isolation for Many-to-Many associations.
    """
    @classmethod
    def set_m2m(cls, instance, field_name, items, user=None):
        """
        Safely sets Many-to-Many associations, verifying that every item belongs to the same user.
        """
        from django.core.exceptions import ValidationError
        target_user = user or getattr(instance, 'user', None)
        target_user_id = target_user.pk if hasattr(target_user, 'pk') else getattr(instance, 'user_id', None)

        rel = getattr(instance, field_name)
        target_model = rel.model
        manager = getattr(target_model, 'all_objects', target_model.objects)

        item_pks = [i.pk if hasattr(i, 'pk') else i for i in items]
        if item_pks and target_user_id and any(f.name == 'user' for f in target_model._meta.fields):
            mismatched = manager.filter(pk__in=item_pks).exclude(user_id=target_user_id)
            if mismatched.exists():
                raise ValidationError(
                    f"Cannot attach {target_model._meta.verbose_name} belonging to a different account."
                )

        rel.set(items)

    @classmethod
    def add_m2m(cls, instance, field_name, *items, user=None):
        """
        Safely adds Many-to-Many associations, verifying that every item belongs to the same user.
        """
        from django.core.exceptions import ValidationError
        target_user = user or getattr(instance, 'user', None)
        target_user_id = target_user.pk if hasattr(target_user, 'pk') else getattr(instance, 'user_id', None)

        rel = getattr(instance, field_name)
        target_model = rel.model
        manager = getattr(target_model, 'all_objects', target_model.objects)

        item_pks = [i.pk if hasattr(i, 'pk') else i for i in items]
        if item_pks and target_user_id and any(f.name == 'user' for f in target_model._meta.fields):
            mismatched = manager.filter(pk__in=item_pks).exclude(user_id=target_user_id)
            if mismatched.exists():
                raise ValidationError(
                    f"Cannot attach {target_model._meta.verbose_name} belonging to a different account."
                )

        rel.add(*items)


def resolve_user_tags(user, selected_tags=None, new_tags_str=''):
    """Resolve user-scoped Tag selections plus comma-separated new Area/Tag names."""
    from .models import Tag

    tags = []
    seen_ids = set()
    for tag in (selected_tags or []):
        if tag.user_id != user.pk:
            raise ValueError("Cannot attach tag belonging to another account.")
        if not tag.is_deleted and tag.pk not in seen_ids:
            seen_ids.add(tag.pk)
            tags.append(tag)

    for raw in (new_tags_str or '').split(','):
        name = raw.strip().lstrip('#').strip()[:50]
        if not name:
            continue
        existing = Tag.all_objects.filter(user=user, name__iexact=name).first()
        if existing is not None:
            if existing.is_deleted:
                existing.restore()
            tag_obj = existing
        else:
            tag_obj = Tag.objects.create(user=user, name=name)
        if tag_obj.pk not in seen_ids:
            seen_ids.add(tag_obj.pk)
            tags.append(tag_obj)

    return tags

