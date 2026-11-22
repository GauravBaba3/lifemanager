from django.apps import AppConfig
from django.utils.translation import gettext_lazy as _


class TasksConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'apps.tasks'
    verbose_name = _('Tasks & Hierarchy')

    def ready(self):
        try:
            from apps.common.services import search_registry
            from .models import Task

            search_registry.register(
                model_class=Task,
                search_fields=['title', 'description'],
                title_field='title',
                url_name='tasks:detail',
                module_name='tasks',
                badge_text='Task',
                date_field='due_date'
            )
        except Exception:
            pass
