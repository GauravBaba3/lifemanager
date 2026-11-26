from django.apps import AppConfig
from django.utils.translation import gettext_lazy as _


class TimeTrackingConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'apps.time_tracking'
    verbose_name = _('Time Tracking & Activity Timer')

    def ready(self):
        try:
            from apps.common.services import search_registry
            from .models import TimeEntry

            search_registry.register(
                model_class=TimeEntry,
                search_fields=['target_title_snapshot', 'category_name_snapshot', 'notes'],
                title_field='target_title_snapshot',
                url_name='time_tracking:entry_detail',
                module_name='time_tracking',
                badge_text='Time Entry',
                date_field='date',
                description_field=lambda item: (
                    f"{item.get_source_display()} · {item.formatted_duration}"
                    + (f" ({item.category_name_snapshot})" if item.category_name_snapshot else "")
                ),
            )
        except Exception:
            pass
