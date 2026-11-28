from django.db.models import Q
from django.utils import timezone

from apps.habits.services import get_user_timezone

from .models import EventReminder
from .services import EventReminderService


def _format_local_time_label(dt_utc, user_tz, user_settings):
    if dt_utc is None:
        return ''
    local_dt = dt_utc.astimezone(user_tz)
    time_fmt = '%H:%M' if (user_settings and user_settings.time_format == '24h') else '%I:%M %p'
    return local_dt.strftime(f'%d %b, {time_fmt}')


def serialize_due_reminder(rem, user_tz, user_settings, browser_enabled=False):
    if rem.event_id and rem.event:
        target_url = f'/events/{rem.event_id}/'
    else:
        target_url = '/events/notifications/'
    return {
        'id': str(rem.pk),
        'title': str(rem.display_title),
        'body': f"{rem.offset_label} · {_format_local_time_label(rem.scheduled_for, user_tz, user_settings)}",
        'offset_label': str(rem.offset_label),
        'scheduled_local': _format_local_time_label(rem.scheduled_for, user_tz, user_settings),
        'url': target_url,
        'ack_url': f'/events/api/reminders/{rem.pk}/acknowledge/',
        'notified_url': f'/events/api/reminders/{rem.pk}/browser-notified/',
        'should_notify_browser': bool(browser_enabled and rem.browser_notified_at is None),
    }


def events_notification_context(request):
    """
    Evaluates due/missed reminders idempotently for authenticated requests and injects
    active in-app notification counts and deduplicated browser notification payloads.
    """
    if not getattr(request, 'user', None) or not request.user.is_authenticated:
        return {
            'global_unread_reminder_count': 0,
            'global_due_reminders': [],
            'events_unread_json': [],
        }

    try:
        EventReminderService.process_due_reminders(user=request.user)
        user_tz = get_user_timezone(request.user)
        settings_obj = getattr(request.user, 'settings', None)
        browser_enabled = bool(settings_obj and settings_obj.enable_browser_notifications)

        unread_qs = (
            EventReminder.objects.select_related('event')
            .filter(
                user=request.user,
                is_deleted=False,
                status='DISPATCHED',
            )
            .filter(Q(event__isnull=True) | Q(event__is_deleted=False))
            .order_by('-dispatched_at', '-scheduled_for')
        )
        unread_count = unread_qs.count()
        items = [
            serialize_due_reminder(r, user_tz, settings_obj, browser_enabled=browser_enabled)
            for r in unread_qs[:6]
        ]
        return {
            'global_unread_reminder_count': unread_count,
            'global_due_reminders': items,
            'events_unread_json': items,
        }
    except Exception:
        return {
            'global_unread_reminder_count': 0,
            'global_due_reminders': [],
            'events_unread_json': [],
        }
