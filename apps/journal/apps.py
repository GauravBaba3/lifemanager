from django.apps import AppConfig
from django.utils.translation import gettext_lazy as _


def _journal_search_description(entry):
    sections = entry.filled_section_names
    return f"{entry.date.isoformat()} • Sections: {', '.join(sections)}" if sections else entry.date.isoformat()


class JournalConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'apps.journal'
    verbose_name = _('Daily Journal')

    def ready(self):
        try:
            from apps.common.services import search_registry
            from .models import JournalEntry

            search_registry.register(
                model_class=JournalEntry,
                search_fields=['title', 'thoughts', 'experiences', 'achievements', 'mistakes', 'reflections'],
                title_field='display_label',
                url_name='journal:detail',
                module_name='journal',
                badge_text='Journal',
                date_field='date',
                description_field=_journal_search_description,
            )
        except Exception:
            pass
