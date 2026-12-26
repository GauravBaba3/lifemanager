from django.apps import AppConfig
from django.utils.translation import gettext_lazy as _


def _habit_search_description(habit):
    parts = [habit.get_frequency_display()]
    if habit.is_archived:
        parts.append("Archived")
    if habit.effective_category_name:
        parts.append(habit.effective_category_name)
    prefix = " • ".join(parts)
    if habit.description:
        return f"{prefix} — {habit.description}"
    return prefix


class HabitsConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'apps.habits'
    verbose_name = _('Habit Tracking')

    def ready(self):
        try:
            from apps.common.services import search_registry
            from .models import Habit

            search_registry.register(
                model_class=Habit,
                search_fields=['title', 'description'],
                title_field='title',
                url_name='habits:detail',
                module_name='habits',
                badge_text='Habit',
                date_field='start_date',
                description_field=_habit_search_description,
            )
        except Exception:
            pass
