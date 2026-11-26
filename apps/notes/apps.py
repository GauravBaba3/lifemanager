from django.apps import AppConfig
from django.utils.translation import gettext_lazy as _


def _note_search_description(note):
    parts = [note.effective_category_name]
    if note.is_pinned:
        parts.insert(0, "Pinned")
    tag_names = list(note.tags.filter(is_deleted=False).values_list('name', flat=True)[:3])
    if tag_names:
        parts.append("Tags: " + ", ".join(tag_names))
    return " • ".join(parts)


class NotesConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'apps.notes'
    verbose_name = _('Notes Management')

    def ready(self):
        try:
            from apps.common.services import search_registry
            from .models import Note, NoteCategory

            search_registry.register(
                model_class=Note,
                search_fields=['title', 'content', 'category_name_snapshot', 'tags__name'],
                title_field='title',
                url_name='notes:detail',
                module_name='notes',
                badge_text='Note',
                date_field='updated_at',
                description_field=_note_search_description,
            )
            search_registry.register(
                model_class=NoteCategory,
                search_fields=['name', 'description'],
                title_field='name',
                url_name='notes:category_detail',
                module_name='notes',
                badge_text='Note Category',
                description_field=lambda c: f"Note Category — {c.description}" if c.description else "Note Category",
            )
        except Exception:
            pass
