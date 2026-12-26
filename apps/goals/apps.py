from django.apps import AppConfig
from django.utils.translation import gettext_lazy as _


def _goal_search_description(goal):
    parts = [f"{goal.progress}%", goal.get_status_display(), f"{goal.get_priority_display()} Priority"]
    if goal.deadline:
        parts.append(f"Due {goal.deadline.isoformat()}")
    prefix = " • ".join(parts)
    if goal.description:
        return f"{prefix} — {goal.description}"
    return prefix


class GoalsConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'apps.goals'
    verbose_name = _('Goal Management')

    def ready(self):
        try:
            from apps.common.services import search_registry
            from .models import Goal
            from .signals import connect_goal_signals

            connect_goal_signals()

            search_registry.register(
                model_class=Goal,
                search_fields=['title', 'description'],
                title_field='title',
                url_name='goals:detail',
                module_name='goals',
                badge_text='Goal',
                date_field='deadline',
                description_field=_goal_search_description,
            )
        except Exception:
            pass
