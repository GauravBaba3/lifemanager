from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from apps.common.models import Tag
from apps.common.services import ActivityLogger, RecycleBinService, RelationshipService

from .models import Note, NoteCategory, NoteRevision

_UNSET = object()


class NoteService:
    """
    Domain service orchestrating Notes, NoteCategories, Shared Tags, Pinning,
    Revision History, Recycle Bin soft-delete/restore, and Privacy-Safe Audit Logging.
    """

    # =========================================================================
    # 1. NOTE CATEGORY MANAGEMENT
    # =========================================================================

    @classmethod
    @transaction.atomic
    def create_category(cls, user, name, description='', color='#F59E0B', icon='file-text'):
        clean_name = (name or '').strip()
        if not clean_name:
            raise ValidationError({'name': _("Category name cannot be empty.")})
        if NoteCategory.objects.filter(user=user, name__iexact=clean_name).exists():
            raise ValidationError({'name': _("You already have a note category named '%(name)s'.") % {'name': clean_name}})

        cat = NoteCategory(
            user=user,
            name=clean_name,
            description=(description or '').strip(),
            color=(color or '#F59E0B').strip(),
            icon=(icon or 'file-text').strip(),
        )
        cat.full_clean()
        cat.save()

        ActivityLogger.log(
            user=user,
            action='CREATE',
            module_name='notes',
            record_id=cat.pk,
            record_title=cat.name,
            changes={'entity': 'NoteCategory', 'color': cat.color, 'icon': cat.icon},
        )
        return cat

    @classmethod
    @transaction.atomic
    def update_category(cls, user, category, name=None, description=None, color=None, icon=None):
        if category.user_id != user.pk:
            raise PermissionError(_("Cannot modify note categories belonging to another account."))

        persisted = NoteCategory.objects.filter(pk=category.pk, user=user).first()
        if not persisted:
            raise ValidationError(_("Note category not found."))

        old_name = persisted.name
        old_color = persisted.color
        if name is not None:
            clean_name = name.strip()
            if not clean_name:
                raise ValidationError({'name': _("Category name cannot be empty.")})
            if NoteCategory.objects.filter(user=user, name__iexact=clean_name).exclude(pk=category.pk).exists():
                raise ValidationError({'name': _("Another note category already uses this name.")})
            category.name = clean_name
        if description is not None:
            category.description = description.strip()
        if color is not None:
            category.color = color.strip() or '#F59E0B'
        if icon is not None:
            category.icon = icon.strip()

        category.full_clean()
        category.save()

        # Keep snapshots on attached notes synchronized with live category rename/recolor
        if category.name != old_name or category.color != old_color:
            Note.all_objects.filter(user=user, category=category).update(
                category_name_snapshot=category.name,
                category_color_snapshot=category.color,
            )

        ActivityLogger.log(
            user=user,
            action='UPDATE',
            module_name='notes',
            record_id=category.pk,
            record_title=category.name,
            changes={
                'entity': 'NoteCategory',
                'name': {'old': old_name, 'new': category.name},
                'color': {'old': old_color, 'new': category.color},
            },
        )
        return category

    @classmethod
    @transaction.atomic
    def delete_category(cls, user, category, reassign_to=None):
        if category.user_id != user.pk:
            raise PermissionError(_("Cannot delete note categories belonging to another account."))

        notes_qs = Note.all_objects.filter(user=user, category=category)
        affected_count = notes_qs.count()

        if reassign_to is not None:
            if reassign_to.user_id != user.pk:
                raise PermissionError(_("Reassignment category belongs to a different account."))
            if reassign_to.pk == category.pk:
                raise ValidationError(_("Cannot reassign notes to the category being deleted."))
            notes_qs.update(
                category=reassign_to,
                category_name_snapshot=reassign_to.name,
                category_color_snapshot=reassign_to.color,
            )
        else:
            # Preserve snapshot names/colors explicitly before SET_NULL
            notes_qs.update(
                category=None,
                category_name_snapshot=category.name,
                category_color_snapshot=category.color,
            )

        cat_id = category.pk
        cat_name = category.name
        category.delete()

        ActivityLogger.log(
            user=user,
            action='DELETE',
            module_name='notes',
            record_id=cat_id,
            record_title=cat_name,
            changes={
                'entity': 'NoteCategory',
                'affected_notes': affected_count,
                'reassigned_to': reassign_to.name if reassign_to else None,
            },
        )

    # =========================================================================
    # 2. SHARED TAGS INTEGRATION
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
            if len(part) > 50:
                part = part[:50]
            existing = Tag.all_objects.filter(user=user, name__iexact=part).first()
            if existing:
                if existing.is_deleted:
                    existing.restore()
                tag_obj = existing
            else:
                tag_obj = Tag.objects.create(user=user, name=part, color='#4F46E5')
                ActivityLogger.log(
                    user=user,
                    action='CREATE',
                    module_name='notes',
                    record_id=tag_obj.pk,
                    record_title=tag_obj.name,
                    changes={'entity': 'Tag'},
                )
            if tag_obj.pk not in seen_ids:
                resolved.append(tag_obj)
                seen_ids.add(tag_obj.pk)

        return resolved

    @classmethod
    @transaction.atomic
    def create_tag(cls, user, name, color='#4F46E5'):
        clean_name = (name or '').strip()
        if not clean_name:
            raise ValidationError({'name': _("Tag name cannot be empty.")})
        if Tag.objects.filter(user=user, name__iexact=clean_name, is_deleted=False).exists():
            raise ValidationError({'name': _("You already have an active tag named '%(name)s'.") % {'name': clean_name}})
        existing_deleted = Tag.all_objects.filter(user=user, name__iexact=clean_name, is_deleted=True).first()
        if existing_deleted:
            existing_deleted.restore()
            existing_deleted.color = (color or '#4F46E5').strip()
            existing_deleted.save()
            return existing_deleted

        tag = Tag(user=user, name=clean_name, color=(color or '#4F46E5').strip())
        tag.full_clean()
        tag.save()
        ActivityLogger.log(
            user=user,
            action='CREATE',
            module_name='notes',
            record_id=tag.pk,
            record_title=tag.name,
            changes={'entity': 'Tag', 'color': tag.color},
        )
        return tag

    @classmethod
    @transaction.atomic
    def delete_tag(cls, user, tag):
        if tag.user_id != user.pk:
            raise PermissionError(_("Cannot delete tags belonging to another account."))
        return RecycleBinService.soft_delete(
            instance=tag,
            user=user,
            module_name='notes',
            record_title=f"Tag: {tag.name}",
            original_path='/notes/tags/',
        )

    # =========================================================================
    # 3. NOTE CRUD, PINNING & REVISION HISTORY
    # =========================================================================

    @classmethod
    def _record_revision(cls, user, note, summary=''):
        last = NoteRevision.objects.filter(note=note).order_by('-revision_number').first()
        next_num = (last.revision_number + 1) if last else 1
        return NoteRevision.objects.create(
            user=user,
            note=note,
            revision_number=next_num,
            title_snapshot=note.title,
            content_snapshot=note.content,
            category_name_snapshot=note.effective_category_name,
            change_summary=summary,
        )

    @classmethod
    @transaction.atomic
    def create_note(
        cls,
        user,
        title,
        content,
        category=None,
        tags=None,
        new_tag_names='',
        is_pinned=False,
    ):
        if category is not None and category.user_id != user.pk:
            raise PermissionError(_("Cannot assign a note category belonging to another account."))

        resolved_tags = cls.resolve_and_validate_tags(user, tag_objs=tags, new_tag_names=new_tag_names)

        note = Note(
            user=user,
            title=(title or '').strip(),
            content=(content or '').strip(),
            category=category,
            category_name_snapshot=category.name if category else '',
            category_color_snapshot=category.color if category else '',
            is_pinned=bool(is_pinned),
            pinned_at=timezone.now() if is_pinned else None,
        )
        note.full_clean()
        note.save()

        if resolved_tags:
            RelationshipService.set_m2m(note, 'tags', resolved_tags, user=user)

        cls._record_revision(user, note, summary='Created note')

        ActivityLogger.log(
            user=user,
            action='CREATE',
            module_name='notes',
            record_id=note.pk,
            record_title=note.title,
            changes={
                'category': note.effective_category_name,
                'is_pinned': note.is_pinned,
                'tags_count': len(resolved_tags),
                'content': note.content,  # Automatically redacted to length-only placeholder
            },
        )
        return note

    @classmethod
    @transaction.atomic
    def update_note(
        cls,
        user,
        note,
        title=None,
        content=None,
        category=_UNSET,
        tags=_UNSET,
        new_tag_names='',
        is_pinned=None,
    ):
        if note.user_id != user.pk:
            raise PermissionError(_("Cannot edit notes belonging to another account."))
        if note.is_deleted:
            raise ValidationError(_("Cannot edit a soft-deleted note. Restore it first."))

        # Fetch persisted DB state before in-memory ModelForm mutations take effect
        persisted = Note.objects.select_related('category').filter(pk=note.pk, user=user, is_deleted=False).first()
        if not persisted:
            raise ValidationError(_("Note not found."))

        old_title = persisted.title
        old_content = persisted.content
        old_cat_name = persisted.effective_category_name
        old_pinned = persisted.is_pinned

        if title is not None:
            note.title = title.strip()
        if content is not None:
            note.content = content.strip()
        if category is not _UNSET:
            if category is not None and category.user_id != user.pk:
                raise PermissionError(_("Cannot assign a note category belonging to another account."))
            note.category = category
            note.category_name_snapshot = category.name if category else ''
            note.category_color_snapshot = category.color if category else ''
        if is_pinned is not None and bool(is_pinned) != note.is_pinned:
            note.is_pinned = bool(is_pinned)
            note.pinned_at = timezone.now() if note.is_pinned else None

        note.full_clean()
        note.save()

        tags_updated = False
        if tags is not _UNSET or (new_tag_names and new_tag_names.strip()):
            base_tags = list(note.tags.all()) if tags is _UNSET else tags
            resolved_tags = cls.resolve_and_validate_tags(
                user, tag_objs=base_tags, new_tag_names=new_tag_names
            )
            RelationshipService.set_m2m(note, 'tags', resolved_tags, user=user)
            tags_updated = True

        content_changed = (note.title != old_title) or (note.content != old_content)
        rev_num = None
        if content_changed:
            rev = cls._record_revision(user, note, summary='Edited note content/title')
            rev_num = rev.revision_number

        changes = {
            'content_modified': content_changed,
            'tags_updated': tags_updated,
        }
        if note.title != old_title:
            changes['title'] = {'old': old_title, 'new': note.title}
        if note.effective_category_name != old_cat_name:
            changes['category'] = {'old': old_cat_name, 'new': note.effective_category_name}
        if note.is_pinned != old_pinned:
            changes['is_pinned'] = {'old': old_pinned, 'new': note.is_pinned}
        if rev_num is not None:
            changes['revision_number'] = rev_num
        if content_changed:
            changes['content'] = note.content  # Sanitized by ActivityLogger

        ActivityLogger.log(
            user=user,
            action='UPDATE',
            module_name='notes',
            record_id=note.pk,
            record_title=note.title,
            changes=changes,
        )
        return note

    @classmethod
    @transaction.atomic
    def toggle_pin(cls, user, note):
        if note.user_id != user.pk:
            raise PermissionError(_("Cannot modify pin state of another account's note."))
        if note.is_deleted:
            raise ValidationError(_("Cannot pin or unpin a deleted note."))

        old_state = note.is_pinned
        note.is_pinned = not note.is_pinned
        note.pinned_at = timezone.now() if note.is_pinned else None
        note.save(update_fields=['is_pinned', 'pinned_at', 'updated_at'])

        ActivityLogger.log(
            user=user,
            action='UPDATE',
            module_name='notes',
            record_id=note.pk,
            record_title=note.title,
            changes={'is_pinned': {'old': old_state, 'new': note.is_pinned}},
        )
        return note

    @classmethod
    @transaction.atomic
    def restore_revision(cls, user, note, revision):
        if note.user_id != user.pk or revision.note_id != note.pk:
            raise PermissionError(_("Cannot restore revision belonging to another note or account."))
        if note.is_deleted:
            raise ValidationError(_("Restore the note from Recycle Bin before restoring revisions."))

        note.title = revision.title_snapshot
        note.content = revision.content_snapshot
        note.full_clean()
        note.save()

        new_rev = cls._record_revision(
            user, note, summary=f"Restored from version v{revision.revision_number}"
        )

        ActivityLogger.log(
            user=user,
            action='UPDATE',
            module_name='notes',
            record_id=note.pk,
            record_title=note.title,
            changes={
                'restored_from_revision': revision.revision_number,
                'revision_number': new_rev.revision_number,
                'content': note.content,  # Automatically redacted
            },
        )
        return note

    @classmethod
    @transaction.atomic
    def delete_note(cls, user, note):
        if note.user_id != user.pk:
            raise PermissionError(_("Cannot delete notes belonging to another account."))
        if note.is_deleted:
            raise ValidationError(_("Note is already in the Recycle Bin."))

        return RecycleBinService.soft_delete(
            instance=note,
            user=user,
            module_name='notes',
            record_title=note.title,
            original_path='/notes/',
        )

    @classmethod
    @transaction.atomic
    def restore_note(cls, user, bin_item):
        return RecycleBinService.restore(bin_item, user)
