from django.apps import AppConfig


class RoutinesConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'apps.routines'
    verbose_name = 'Daily Routines & Activities'

    def ready(self):
        try:
            from apps.common.services import search_registry
            from .models import RecurringSchedule, ActivityOccurrence, RoutineTemplate

            search_registry.register(
                model_class=RecurringSchedule,
                search_fields=['title', 'description'],
                title_field='title',
                url_name='routines:schedule_edit',
                module_name='routines',
                badge_text='Routine Schedule'
            )
            search_registry.register(
                model_class=ActivityOccurrence,
                search_fields=['title', 'description', 'completion_notes'],
                title_field='title',
                url_name='routines:occurrence_edit',
                module_name='routines',
                date_field='date',
                badge_text='Activity'
            )
            search_registry.register(
                model_class=RoutineTemplate,
                search_fields=['title', 'description'],
                title_field='title',
                url_name='routines:template_edit',
                module_name='routines',
                badge_text='Routine Template'
            )
        except Exception:
            pass
