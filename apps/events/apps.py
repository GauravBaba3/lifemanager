from django.apps import AppConfig
from django.db.models import Q
from django.utils.translation import gettext_lazy as _


class EventsConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'apps.events'
    verbose_name = _('Events & Reminders')

    def ready(self):
        try:
            from apps.common.services import search_registry
            from .models import Event, EventReminder

            search_registry.register(
                model_class=Event,
                search_fields=['title', 'description', 'location'],
                title_field='title',
                url_name='events:detail',
                module_name='events',
                badge_text='Event',
                date_field='date',
                description_field=lambda e: f"[{e.get_category_display()}] {e.date.isoformat()}",
            )
            search_registry.register(
                model_class=EventReminder,
                search_fields=['title', 'notes', 'event_title_snapshot', 'event__title'],
                title_field='display_title',
                url_name='events:reminder_edit',
                module_name='events',
                badge_text='Reminder',
                date_field='scheduled_for',
                ownership_resolver=lambda qs, u: qs.filter(user=u).filter(
                    Q(event__isnull=False, event__is_deleted=False)
                    | Q(event__isnull=True, original_event_id__isnull=True)
                ),
                description_field=lambda r: f"[{r.get_status_display()}] {r.offset_label}",
            )
        except Exception:
            pass
