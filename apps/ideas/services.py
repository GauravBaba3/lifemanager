from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from apps.common.models import Tag
from apps.common.services import ActivityLogger, RecycleBinService, RelationshipService
from apps.notes.services import NoteService
from apps.tasks.services import TaskService

from .models import (
    Idea,
    IdeaCategory,
    IdeaGoalLink,
    IdeaNoteLink,
    IdeaStatusHistory,
    IdeaTaskLink,
)

_UNSET = object()


class IdeaService:
    """
    Domain service orchestrating Ideas Pipeline workflow state transitions,
    Idea Categories with non-destructive deletion, shared Tags, immutable
    IdeaStatusHistory preservation, non-duplicating links to Tasks/Goals/Notes,
    and strict privacy-safe ActivityLogger / RecycleBin integration.
    """

    # =========================================================================
    # 1. IDEA CATEGORY MANAGEMENT
    # =========================================================================

    @classmethod
    @transaction.atomic
    def create_category(cls, user, name, description='', color='#F97316', icon='lightbulb'):
        clean_name = (name or '').strip()
        if not clean_name:
            raise ValidationError({'name': _("Category name is required.")})
        if IdeaCategory.objects.filter(user=user, name__iexact=clean_name).exists():
            raise ValidationError({'name': _("You already have an idea category named '%(name)s'.") % {'name': clean_name}})

        cat = IdeaCategory(
            user=user,
            name=clean_name,
            description=(description or '').strip(),
            color=(color or '#F97316').strip(),
            icon=(icon or 'lightbulb').strip(),
        )
        cat.full_clean()
        cat.save()

        ActivityLogger.log(
            user=user,
            action='CREATE',
            module_name='ideas',
            record_id=cat.pk,
            record_title="Idea Category Record",
            changes={'entity': 'IdeaCategory', 'color': cat.color, 'icon': cat.icon},
        )
        return cat

    @classmethod
    @transaction.atomic
    def update_category(cls, user, category, name=None, description=None, color=None, icon=None):
        if category.user_id != user.pk:
            raise PermissionError(_("Cannot modify idea category belonging to another account."))

        persisted = IdeaCategory.objects.select_for_update().get(pk=category.pk, user=user)
        old_name = persisted.name
        old_color = persisted.color

        if name is not None:
            clean_name = name.strip()
            if not clean_name:
                raise ValidationError({'name': _("Category name is required.")})
            if IdeaCategory.objects.filter(user=user, name__iexact=clean_name).exclude(pk=category.pk).exists():
                raise ValidationError({'name': _("Another idea category already uses this name.")})
            category.name = clean_name
        if description is not None:
            category.description = description.strip()
        if color is not None:
            category.color = color.strip() or '#F97316'
        if icon is not None:
            category.icon = icon.strip() or 'lightbulb'

        category.full_clean()
        category.save()

        if category.name != old_name or category.color != old_color:
            Idea.all_objects.filter(user=user, category=category).update(
                category_name_snapshot=category.name,
                category_color_snapshot=category.color,
            )

        ActivityLogger.log(
            user=user,
            action='UPDATE',
            module_name='ideas',
            record_id=category.pk,
            record_title="Idea Category Record",
            changes={'entity': 'IdeaCategory', 'color': category.color},
        )
        return category

    @classmethod
    @transaction.atomic
    def delete_category(cls, user, category, reassign_to=None):
        if category.user_id != user.pk:
            raise PermissionError(_("Cannot delete idea category belonging to another account."))

        ideas_qs = Idea.all_objects.filter(user=user, category=category)
        affected_count = ideas_qs.count()

        if reassign_to is not None:
            if reassign_to.user_id != user.pk:
                raise PermissionError(_("Reassignment category belongs to another account."))
            if reassign_to.pk == category.pk:
                raise ValidationError(_("Cannot reassign ideas to the category being deleted."))
            ideas_qs.update(
                category=reassign_to,
                category_name_snapshot=reassign_to.name,
                category_color_snapshot=reassign_to.color,
            )
        else:
            ideas_qs.update(
                category=None,
                category_name_snapshot=category.name,
                category_color_snapshot=category.color,
            )

        cat_id = category.pk
        category.delete()

        ActivityLogger.log(
            user=user,
            action='DELETE',
            module_name='ideas',
            record_id=cat_id,
            record_title="Idea Category Record",
            changes={'entity': 'IdeaCategory', 'affected_ideas': affected_count},
        )

    # =========================================================================
    # 2. SHARED TAGS RESOLUTION
    # =========================================================================

    @classmethod
    @transaction.atomic
    def resolve_and_validate_tags(cls, user, tag_objs=None, new_tag_names=''):
        resolved = []
        seen_ids = set()

        for tag in (tag_objs or []):
            if tag.user_id != user.pk:
                raise PermissionError(_("Cannot attach tags belonging to another account."))
            if tag.is_deleted:
                raise ValidationError(_("Cannot attach a deleted tag."))
            if tag.pk not in seen_ids:
                resolved.append(tag)
                seen_ids.add(tag.pk)

        raw_parts = [p.strip() for p in (new_tag_names or '').split(',') if p.strip()]
        for part in raw_parts:
            part = part[:50]
            existing = Tag.all_objects.filter(user=user, name__iexact=part).first()
            if existing:
                if existing.is_deleted:
                    existing.restore()
                tag_obj = existing
            else:
                tag_obj = Tag.objects.create(user=user, name=part, color='#F97316')
                ActivityLogger.log(
                    user=user,
                    action='CREATE',
                    module_name='ideas',
                    record_id=tag_obj.pk,
                    record_title="Tag Record",
                    changes={'entity': 'Tag'},
                )
            if tag_obj.pk not in seen_ids:
                resolved.append(tag_obj)
                seen_ids.add(tag_obj.pk)

        return resolved

    # =========================================================================
    # 3. IDEA CRUD, PIPELINE WORKFLOW TRANSITIONS & PINNING
    # =========================================================================

    @classmethod
    def _record_status_history(cls, user, idea, previous_status, new_status, rationale=''):
        return IdeaStatusHistory.objects.create(
            user=user,
            idea=idea,
            original_idea_id=idea.pk,
            idea_title_snapshot=idea.title,
            previous_status=previous_status,
            new_status=new_status,
            rationale=(rationale or '').strip(),
        )

    @classmethod
    def _apply_status_timestamps(cls, idea, target_status):
        now = timezone.now()
        if target_status == 'IMPLEMENTED':
            idea.implemented_at = idea.implemented_at or now
            idea.rejected_at = None
        elif target_status == 'REJECTED':
            idea.rejected_at = idea.rejected_at or now
            idea.implemented_at = None
        else:
            idea.implemented_at = None
            idea.rejected_at = None

    @classmethod
    @transaction.atomic
    def create_idea(
        cls,
        user,
        title,
        description,
        category=None,
        tags=None,
        new_tag_names='',
        priority='MEDIUM',
        status='NEW',
        is_pinned=False,
        rationale='',
    ):
        if category is not None and category.user_id != user.pk:
            raise PermissionError(_("Cannot assign an idea category belonging to another account."))
        if status not in dict(Idea.STATUS_CHOICES):
            raise ValidationError({'status': _("Invalid pipeline status.")})
        if status in ('IMPLEMENTED', 'REJECTED'):
            raise ValidationError({'status': _("New ideas cannot start directly in %(st)s stage.") % {'st': status}})

        resolved_tags = cls.resolve_and_validate_tags(user, tag_objs=tags, new_tag_names=new_tag_names)

        idea = Idea(
            user=user,
            title=(title or '').strip(),
            description=(description or '').strip(),
            category=category,
            category_name_snapshot=category.name if category else '',
            category_color_snapshot=category.color if category else '',
            priority=priority,
            status=status,
            is_pinned=bool(is_pinned),
            pinned_at=timezone.now() if is_pinned else None,
        )
        cls._apply_status_timestamps(idea, status)
        idea.full_clean()
        idea.save()

        if resolved_tags:
            RelationshipService.set_m2m(idea, 'tags', resolved_tags, user=user)

        cls._record_status_history(user, idea, previous_status='', new_status=idea.status, rationale=rationale or 'Created idea')

        ActivityLogger.log(
            user=user,
            action='CREATE',
            module_name='ideas',
            record_id=idea.pk,
            record_title="Idea Record",
            changes={
                'entity': 'Idea',
                'status': idea.status,
                'priority': idea.priority,
                'is_pinned': idea.is_pinned,
                'tags_count': len(resolved_tags),
                'idea_title': idea.title,
                'idea_description': idea.description,
            },
        )
        return idea

    @classmethod
    @transaction.atomic
    def update_idea(
        cls,
        user,
        idea,
        title=None,
        description=None,
        category=_UNSET,
        tags=_UNSET,
        new_tag_names='',
        priority=None,
        status=None,
        is_pinned=None,
        rationale='',
    ):
        if idea.user_id != user.pk:
            raise PermissionError(_("Cannot modify idea belonging to another account."))
        if idea.is_deleted:
            raise ValidationError(_("Restore idea from Recycle Bin before editing."))

        persisted = Idea.objects.select_for_update().get(pk=idea.pk, user=user, is_deleted=False)
        old_status = persisted.status
        old_title = persisted.title
        old_priority = persisted.priority

        if title is not None:
            idea.title = title.strip()
        if description is not None:
            idea.description = description.strip()
        if category is not _UNSET:
            if category is not None and category.user_id != user.pk:
                raise PermissionError(_("Cannot assign idea category belonging to another account."))
            idea.category = category
            idea.category_name_snapshot = category.name if category else ''
            idea.category_color_snapshot = category.color if category else ''
        if priority is not None:
            idea.priority = priority
        if status is not None and status != old_status:
            if status not in dict(Idea.STATUS_CHOICES):
                raise ValidationError({'status': _("Invalid pipeline status.")})
            allowed = Idea.ALLOWED_TRANSITIONS.get(old_status, set())
            if status not in allowed:
                raise ValidationError({
                    'status': _("Invalid pipeline transition from %(old)s to %(new)s.") % {
                        'old': old_status,
                        'new': status,
                    }
                })
            idea.status = status
            cls._apply_status_timestamps(idea, status)
        if is_pinned is not None and bool(is_pinned) != idea.is_pinned:
            idea.is_pinned = bool(is_pinned)
            idea.pinned_at = timezone.now() if idea.is_pinned else None

        idea.full_clean()
        idea.save()

        if idea.title != old_title:
            idea.sync_historical_snapshots()

        if tags is not _UNSET or (new_tag_names and new_tag_names.strip()):
            base_tags = list(idea.tags.all()) if tags is _UNSET else tags
            resolved_tags = cls.resolve_and_validate_tags(user, tag_objs=base_tags, new_tag_names=new_tag_names)
            RelationshipService.set_m2m(idea, 'tags', resolved_tags, user=user)

        if idea.status != old_status:
            cls._record_status_history(user, idea, previous_status=old_status, new_status=idea.status, rationale=rationale)

        ActivityLogger.log(
            user=user,
            action='UPDATE',
            module_name='ideas',
            record_id=idea.pk,
            record_title="Idea Record",
            changes={
                'entity': 'Idea',
                'status_changed': idea.status != old_status,
                'status': idea.status,
                'priority': idea.priority if idea.priority != old_priority else old_priority,
                'is_pinned': idea.is_pinned,
                'idea_title': idea.title,
                'idea_description': idea.description,
                'idea_rationale': rationale,
            },
        )
        return idea

    @classmethod
    @transaction.atomic
    def transition_status(cls, user, idea, target_status, rationale=''):
        if idea.user_id != user.pk:
            raise PermissionError(_("Cannot transition idea belonging to another account."))
        if idea.is_deleted:
            raise ValidationError(_("Restore idea from Recycle Bin before transitioning stage."))

        idea = Idea.objects.select_for_update().get(pk=idea.pk, user=user, is_deleted=False)
        if target_status not in dict(Idea.STATUS_CHOICES):
            raise ValidationError({'status': _("Unknown pipeline stage '%(st)s'.") % {'st': target_status}})

        old_status = idea.status
        if target_status == old_status:
            return idea

        if not idea.can_transition_to(target_status):
            raise ValidationError(
                _("Cannot transition directly from %(old)s to %(new)s.") % {
                    'old': idea.get_status_display(),
                    'new': dict(Idea.STATUS_CHOICES)[target_status],
                }
            )

        idea.status = target_status
        cls._apply_status_timestamps(idea, target_status)
        idea.save(update_fields=['status', 'implemented_at', 'rejected_at', 'updated_at'])

        cls._record_status_history(user, idea, previous_status=old_status, new_status=target_status, rationale=rationale)

        ActivityLogger.log(
            user=user,
            action='STATUS_CHANGE',
            module_name='ideas',
            record_id=idea.pk,
            record_title="Idea Record",
            changes={
                'entity': 'Idea',
                'previous_status': old_status,
                'new_status': target_status,
                'idea_rationale': rationale,
            },
        )
        return idea

    @classmethod
    @transaction.atomic
    def toggle_pin(cls, user, idea):
        if idea.user_id != user.pk:
            raise PermissionError(_("Cannot pin idea belonging to another account."))
        if idea.is_deleted:
            raise ValidationError(_("Cannot pin a deleted idea."))
        idea.is_pinned = not idea.is_pinned
        idea.pinned_at = timezone.now() if idea.is_pinned else None
        idea.save(update_fields=['is_pinned', 'pinned_at', 'updated_at'])

        ActivityLogger.log(
            user=user,
            action='UPDATE',
            module_name='ideas',
            record_id=idea.pk,
            record_title="Idea Record",
            changes={'entity': 'Idea', 'is_pinned': idea.is_pinned},
        )
        return idea

    @classmethod
    @transaction.atomic
    def delete_idea(cls, user, idea):
        if idea.user_id != user.pk:
            raise PermissionError(_("Cannot delete idea belonging to another account."))
        idea.sync_historical_snapshots()
        return RecycleBinService.soft_delete(
            instance=idea,
            user=user,
            module_name='ideas',
            record_title="Idea Record",
            original_path='/ideas/',
        )

    # =========================================================================
    # 4. IMPLEMENTATION LINKS (REUSING TASKS, GOALS, NOTES WITHOUT DUPLICATION)
    # =========================================================================

    @classmethod
    def _validate_idea_active(cls, user, idea):
        if idea.user_id != user.pk:
            raise PermissionError(_("Cannot link records to another account's idea."))
        if idea.is_deleted:
            raise ValidationError(_("Restore this idea before modifying linked records."))

    @classmethod
    @transaction.atomic
    def create_and_link_task(cls, user, idea, title, priority='MEDIUM', due_date=None, description=''):
        cls._validate_idea_active(user, idea)
        task = TaskService.create_task(
            user=user,
            title=title,
            description=description,
            priority=priority,
            due_date=due_date,
        )
        link = IdeaTaskLink.objects.create(user=user, idea=idea, task=task)
        ActivityLogger.log(
            user=user,
            action='CREATE',
            module_name='ideas',
            record_id=link.pk,
            record_title="Idea Task Link",
            changes={'entity': 'IdeaTaskLink', 'idea_id': str(idea.pk), 'task_id': str(task.pk)},
        )
        return task, link

    @classmethod
    @transaction.atomic
    def link_task(cls, user, idea, task):
        cls._validate_idea_active(user, idea)
        if task.user_id != user.pk:
            raise PermissionError(_("Cannot link task belonging to another account."))
        if task.is_deleted:
            raise ValidationError(_("Cannot link a soft-deleted task."))
        link, created = IdeaTaskLink.objects.get_or_create(idea=idea, task=task, defaults={'user': user})
        if created:
            ActivityLogger.log(
                user=user,
                action='CREATE',
                module_name='ideas',
                record_id=link.pk,
                record_title="Idea Task Link",
                changes={'entity': 'IdeaTaskLink', 'idea_id': str(idea.pk), 'task_id': str(task.pk)},
            )
        return link

    @classmethod
    @transaction.atomic
    def unlink_task(cls, user, link):
        if link.user_id != user.pk:
            raise PermissionError(_("Cannot remove link belonging to another account."))
        link_id = link.pk
        link.delete()
        ActivityLogger.log(
            user=user,
            action='DELETE',
            module_name='ideas',
            record_id=link_id,
            record_title="Idea Task Link",
            changes={'entity': 'IdeaTaskLink'},
        )

    @classmethod
    @transaction.atomic
    def link_goal(cls, user, idea, goal):
        cls._validate_idea_active(user, idea)
        if goal.user_id != user.pk:
            raise PermissionError(_("Cannot link goal belonging to another account."))
        if goal.is_deleted:
            raise ValidationError(_("Cannot link a soft-deleted goal."))
        link, created = IdeaGoalLink.objects.get_or_create(idea=idea, goal=goal, defaults={'user': user})
        if created:
            ActivityLogger.log(
                user=user,
                action='CREATE',
                module_name='ideas',
                record_id=link.pk,
                record_title="Idea Goal Link",
                changes={'entity': 'IdeaGoalLink', 'idea_id': str(idea.pk), 'goal_id': str(goal.pk)},
            )
        return link

    @classmethod
    @transaction.atomic
    def unlink_goal(cls, user, link):
        if link.user_id != user.pk:
            raise PermissionError(_("Cannot remove link belonging to another account."))
        link_id = link.pk
        link.delete()
        ActivityLogger.log(
            user=user,
            action='DELETE',
            module_name='ideas',
            record_id=link_id,
            record_title="Idea Goal Link",
            changes={'entity': 'IdeaGoalLink'},
        )

    @classmethod
    @transaction.atomic
    def create_and_link_note(cls, user, idea, title, content):
        cls._validate_idea_active(user, idea)
        note = NoteService.create_note(user=user, title=title, content=content)
        link = IdeaNoteLink.objects.create(user=user, idea=idea, note=note)
        ActivityLogger.log(
            user=user,
            action='CREATE',
            module_name='ideas',
            record_id=link.pk,
            record_title="Idea Note Link",
            changes={'entity': 'IdeaNoteLink', 'idea_id': str(idea.pk), 'note_id': str(note.pk)},
        )
        return note, link

    @classmethod
    @transaction.atomic
    def link_note(cls, user, idea, note):
        cls._validate_idea_active(user, idea)
        if note.user_id != user.pk:
            raise PermissionError(_("Cannot link note belonging to another account."))
        if note.is_deleted:
            raise ValidationError(_("Cannot link a soft-deleted note."))
        link, created = IdeaNoteLink.objects.get_or_create(idea=idea, note=note, defaults={'user': user})
        if created:
            ActivityLogger.log(
                user=user,
                action='CREATE',
                module_name='ideas',
                record_id=link.pk,
                record_title="Idea Note Link",
                changes={'entity': 'IdeaNoteLink', 'idea_id': str(idea.pk), 'note_id': str(note.pk)},
            )
        return link

    @classmethod
    @transaction.atomic
    def unlink_note(cls, user, link):
        if link.user_id != user.pk:
            raise PermissionError(_("Cannot remove link belonging to another account."))
        link_id = link.pk
        link.delete()
        ActivityLogger.log(
            user=user,
            action='DELETE',
            module_name='ideas',
            record_id=link_id,
            record_title="Idea Note Link",
            changes={'entity': 'IdeaNoteLink'},
        )
