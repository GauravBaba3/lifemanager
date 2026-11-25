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


def _habit_category_search_description(cat):
    if cat.description:
        return f"Habit Category — {cat.description}"
    return "Habit Category"


class HabitsConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'apps.habits'
    verbose_name = _('Habit Tracking')

    def ready(self):
        try:
            from apps.common.services import search_registry
            from .models import Habit, HabitCategory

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
            search_registry.register(
                model_class=HabitCategory,
                search_fields=['name', 'description'],
                title_field='name',
                url_name='habits:category_detail',
                module_name='habits',
                badge_text='Habit Category',
                description_field=_habit_category_search_description,
            )
        except Exception:
            pass
