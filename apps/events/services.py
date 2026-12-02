import calendar
import hmac
import json
import logging
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from config.logging_utils import redact_secrets

from django.conf import settings as django_settings
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from apps.common.services import ActivityLogger, RecycleBinService
from apps.habits.services import get_user_today, get_user_timezone

from .models import Event, EventHistory, EventReminder, PushSubscription

logger = logging.getLogger(__name__)


ALL_DAY_REMINDER_ANCHOR_TIME = time(9, 0)
DEFAULT_MISSED_WINDOW_MINUTES = 60


def ensure_utc_aware(dt):
    if dt is None:
        return None
    if timezone.is_naive(dt):
        dt = timezone.make_aware(dt, ZoneInfo('UTC'))
    return dt.astimezone(ZoneInfo('UTC'))


def add_months_anchored(anchor_date, months_to_add):
    total_months = (anchor_date.year * 12 + (anchor_date.month - 1)) + months_to_add
    target_year, month_idx = divmod(total_months, 12)
    target_month = month_idx + 1
    max_day = calendar.monthrange(target_year, target_month)[1]
    return anchor_date.replace(year=target_year, month=target_month, day=min(anchor_date.day, max_day))


def add_years_anchored(anchor_date, years_to_add):
    target_year = anchor_date.year + years_to_add
    max_day = calendar.monthrange(target_year, anchor_date.month)[1]
    return anchor_date.replace(year=target_year, day=min(anchor_date.day, max_day))


def compute_next_occurrence_date(event, reference_date):
    """
    Computes the next valid occurrence calendar date >= max(event.date, reference_date)
    in O(1) anchored arithmetic, clamping Feb 29 and month-end days cleanly.
    Returns None if recurrence_end_date has already been exceeded.
    """
    if not event.is_recurring or event.recurrence_type == 'NONE':
        return event.date

    if reference_date <= event.date:
        candidate = event.date
    elif event.recurrence_type == 'WEEKLY':
        weeks = max(0, (reference_date - event.date).days // 7)
        candidate = event.date + timedelta(days=weeks * 7)
        if candidate < reference_date:
            candidate += timedelta(days=7)
    elif event.recurrence_type == 'MONTHLY':
        months = (reference_date.year - event.date.year) * 12 + (reference_date.month - event.date.month)
        candidate = add_months_anchored(event.date, max(0, months))
        if candidate < reference_date:
            candidate = add_months_anchored(event.date, max(0, months) + 1)
    elif event.recurrence_type == 'YEARLY':
        years = max(0, reference_date.year - event.date.year)
        candidate = add_years_anchored(event.date, years)
        if candidate < reference_date:
            candidate = add_years_anchored(event.date, years + 1)
    else:
        candidate = event.date

    if event.recurrence_end_date and candidate > event.recurrence_end_date:
        return None
    return candidate


def get_effective_occurrence_date(event, reference_date=None):
    """
    Determines the active display occurrence date for an Event:
    - Completed / Cancelled / non-recurring events stay at event.date.
    - Upcoming recurring events advance to their next valid occurrence >= today,
      or fall back cleanly to event.date if past recurrence_end_date.
    """
    if not event.is_recurring or event.recurrence_type == 'NONE' or event.status != 'UPCOMING':
        return event.date
    ref = reference_date or get_user_today(event.user)
    nxt = compute_next_occurrence_date(event, ref)
    return nxt or event.date


def local_date_time_to_utc(local_date, local_time, user_tz):
    naive = datetime.combine(local_date, local_time)
    aware_local = naive.replace(tzinfo=user_tz, fold=0)
    return aware_local.astimezone(ZoneInfo('UTC'))


def compute_reminder_utc(user, event_date, event_time, offset_minutes):
    """
    Computes exact UTC reminder timestamp from an event's local date/time in the user's
    configured timezone and lead offset:
    - All-day events (event_time is None) anchor at 09:00 AM local user time.
    - Exact day offsets (multiples of 1440m) preserve local wall-clock hour across DST shifts.
    - Sub-day offsets subtract physical minutes from UTC event timestamp.
    """
    user_tz = get_user_timezone(user)
    anchor_time = event_time or ALL_DAY_REMINDER_ANCHOR_TIME
    if offset_minutes >= 1440 and offset_minutes % 1440 == 0:
        days_before = offset_minutes // 1440
        target_local_date = event_date - timedelta(days=days_before)
        return local_date_time_to_utc(target_local_date, anchor_time, user_tz), user_tz.key

    anchor_utc = local_date_time_to_utc(event_date, anchor_time, user_tz)
    return anchor_utc - timedelta(minutes=offset_minutes), user_tz.key


class PushDeliveryService:
    """
    Evaluates real runtime capability for Tier 3 background/closed-browser Web Push
    and dispatches through a configurable transport without silently faking success.
    """

    @staticmethod
    def _is_valid_vapid_subject(subject):
        val = (subject or '').strip()
        return val.startswith(('mailto:', 'https://')) and len(val) > 8

    @classmethod
    def _resolve_vapid_subject(cls):
        configured = (getattr(django_settings, 'VAPID_SUBJECT', '') or '').strip()
        if cls._is_valid_vapid_subject(configured):
            return configured
        if getattr(django_settings, 'DEBUG', False):
            # Localhost-only RFC 8292 URI fallback so local browser testing avoids inventing an email.
            return 'https://localhost'
        return ''

    @staticmethod
    def get_environment_status():
        vapid_public = (getattr(django_settings, 'VAPID_PUBLIC_KEY', '') or '').strip()
        vapid_private = (getattr(django_settings, 'VAPID_PRIVATE_KEY', '') or '').strip()
        vapid_subject = (getattr(django_settings, 'VAPID_SUBJECT', '') or '').strip()
        cron_token = (getattr(django_settings, 'INTERNAL_CRON_TOKEN', '') or '').strip()
        vapid_configured = bool(vapid_public and vapid_private)
        vapid_subject_configured = PushDeliveryService._is_valid_vapid_subject(vapid_subject)
        cron_configured = bool(cron_token)

        pywebpush_installed = False
        try:
            import pywebpush  # noqa: F401
            pywebpush_installed = True
        except ImportError:
            pywebpush_installed = False

        closed_browser_ready = bool(vapid_configured and cron_configured and pywebpush_installed)
        limitations = []
        if not vapid_configured:
            limitations.append("VAPID_PUBLIC_KEY / VAPID_PRIVATE_KEY are not configured.")
        if not vapid_subject_configured:
            limitations.append("VAPID_SUBJECT is not configured (set mailto:<contact-email> or https://<domain> before production push).")
        if not cron_configured:
            limitations.append("INTERNAL_CRON_TOKEN for external cron scheduling is not configured.")
        if not pywebpush_installed:
            limitations.append("Web Push encryption transport package (pywebpush) is not installed.")
        limitations.append(
            "Render Free web services spin down after 15 minutes of inactivity (~50s cold start) "
            "and have no persistent background worker; closed-browser delivery requires HTTPS, "
            "VAPID keys, and an external HTTP scheduler (or upgraded cron/worker plan)."
        )

        return {
            'vapid_configured': vapid_configured,
            'vapid_public_key': vapid_public,
            'vapid_subject_configured': vapid_subject_configured,
            'cron_configured': cron_configured,
            'pywebpush_installed': pywebpush_installed,
            'closed_browser_ready': closed_browser_ready,
            'limitations': limitations,
        }

    @classmethod
    def verify_cron_token(cls, request):
        expected = (getattr(django_settings, 'INTERNAL_CRON_TOKEN', '') or '').strip()
        if not expected:
            return False, 'cron_token_unconfigured'
        auth_header = request.headers.get('Authorization', '')
        provided = ''
        if auth_header.startswith('Bearer '):
            provided = auth_header[7:].strip()
        elif request.headers.get('X-Cron-Token'):
            provided = request.headers.get('X-Cron-Token', '').strip()
        if not provided or not hmac.compare_digest(provided, expected):
            return False, 'invalid_token'
        return True, 'ok'

    @classmethod
    @transaction.atomic
    def register_subscription(cls, user, endpoint, p256dh_key, auth_key, user_agent=''):
        sub = PushSubscription(
            user=user,
            endpoint=endpoint,
            p256dh_key=p256dh_key,
            auth_key=auth_key,
            user_agent=(user_agent or '')[:255],
            is_active=True,
        )
        sub.clean()
        existing, created = PushSubscription.objects.update_or_create(
            user=user,
            endpoint_hash=sub.endpoint_hash,
            defaults={
                'endpoint': sub.endpoint,
                'p256dh_key': sub.p256dh_key,
                'auth_key': sub.auth_key,
                'user_agent': sub.user_agent,
                'is_active': True,
                'last_error': '',
            },
        )
        ActivityLogger.log(
            user=user,
            action='CREATE' if created else 'UPDATE',
            module_name='events',
            record_id=existing.pk,
            record_title="Push Subscription",
            changes={'entity': 'PushSubscription', 'is_active': True},
        )
        return existing

    @classmethod
    @transaction.atomic
    def deactivate_subscription(cls, user, endpoint):
        import hashlib
        endpoint_hash = hashlib.sha256((endpoint or '').strip().encode('utf-8')).hexdigest()
        subs = PushSubscription.objects.filter(user=user, endpoint_hash=endpoint_hash, is_active=True)
        count = subs.update(is_active=False, updated_at=timezone.now())
        return count

    @classmethod
    def _build_pywebpush_transport(cls):
        vapid_public = (getattr(django_settings, 'VAPID_PUBLIC_KEY', '') or '').strip()
        vapid_private = (getattr(django_settings, 'VAPID_PRIVATE_KEY', '') or '').strip()
        if not (vapid_public and vapid_private):
            return None, 'push_transport_not_configured'

        vapid_subject = cls._resolve_vapid_subject()
        if not vapid_subject:
            return None, 'vapid_subject_unconfigured'

        try:
            from pywebpush import webpush, WebPushException
        except ImportError:
            return None, 'pywebpush_missing'

        def _pywebpush_transport(subscription, payload_json):
            try:
                webpush(
                    subscription_info={
                        'endpoint': subscription.endpoint,
                        'keys': {'p256dh': subscription.p256dh_key, 'auth': subscription.auth_key},
                    },
                    data=payload_json,
                    vapid_private_key=vapid_private,
                    # Fresh claims dict per request because pywebpush mutates `aud` in place.
                    vapid_claims={'sub': vapid_subject},
                    timeout=10,
                )
                return 201, ''
            except WebPushException as exc:
                status_code = getattr(getattr(exc, 'response', None), 'status_code', 502)
                return status_code, redact_secrets(str(exc))

        return _pywebpush_transport, 'ok'

    @classmethod
    def _deliver_payload_to_user(cls, user, payload_dict, transport=None):
        user_settings = getattr(user, 'settings', None)
        if not user_settings or not user_settings.enable_browser_notifications:
            return {'sent': 0, 'failed': 0, 'deactivated': 0, 'reason': 'user_notifications_disabled', 'last_error': ''}

        subs = list(PushSubscription.objects.filter(user=user, is_active=True))
        if not subs:
            return {'sent': 0, 'failed': 0, 'deactivated': 0, 'reason': 'no_active_subscriptions', 'last_error': ''}

        if transport is None:
            transport, reason = cls._build_pywebpush_transport()
            if transport is None:
                return {'sent': 0, 'failed': 0, 'deactivated': 0, 'reason': reason, 'last_error': ''}

        payload_json = json.dumps(payload_dict)
        sent = 0
        failed = 0
        deactivated = 0
        last_error = ''
        now = timezone.now()

        for sub in subs:
            try:
                status_code, err = transport(sub, payload_json)
                safe_err = redact_secrets(str(err or ''))
                if 200 <= int(status_code) < 300:
                    sub.last_used_at = now
                    sub.last_error = ''
                    sub.save(update_fields=['last_used_at', 'last_error', 'updated_at'])
                    sent += 1
                elif int(status_code) in (404, 410):
                    sub.is_active = False
                    sub.last_error = f"HTTP {status_code}: {safe_err}"[:500]
                    sub.save(update_fields=['is_active', 'last_error', 'updated_at'])
                    deactivated += 1
                else:
                    msg = f"HTTP {status_code}: {safe_err}"[:500]
                    sub.last_error = msg
                    sub.save(update_fields=['last_error', 'updated_at'])
                    last_error = msg
                    failed += 1
            except Exception as exc:
                msg = redact_secrets(str(exc))[:500]
                sub.last_error = msg
                sub.save(update_fields=['last_error', 'updated_at'])
                last_error = msg
                failed += 1

        return {'sent': sent, 'failed': failed, 'deactivated': deactivated, 'reason': 'attempted', 'last_error': last_error}

    @classmethod
    def send_push_for_reminder(cls, reminder, transport=None):
        """
        Sends Web Push delivery for a due reminder when enabled and active subscriptions exist.
        Handles 404/410 deactivation and temporary failures safely while preserving in-app
        notification visibility (`status='DISPATCHED'`).
        """
        payload = {
            'title': str(reminder.display_title),
            'body': str(reminder.offset_label),
            'reminder_id': str(reminder.pk),
            'event_id': str(reminder.event_id) if reminder.event_id else None,
            'tag': f"lifemanager-rem-{reminder.pk}",
            'url': f"/events/{reminder.event_id}/" if reminder.event_id else "/events/notifications/",
        }
        res = cls._deliver_payload_to_user(reminder.user, payload, transport=transport)
        if res['failed'] and not res['sent']:
            EventReminder.objects.filter(pk=reminder.pk).update(
                retry_count=reminder.retry_count + 1,
                last_error=(res['last_error'] or 'Temporary Web Push delivery failure')[:500],
                updated_at=timezone.now(),
            )
        return {k: res[k] for k in ('sent', 'failed', 'deactivated', 'reason')}

    @classmethod
    def send_test_push(cls, user, transport=None):
        """Sends an on-demand test Web Push payload to the authenticated user's active device subscriptions."""
        payload = {
            'title': 'LifeManager Test Push Notification',
            'body': 'Web Push transport and Service Worker click navigation are configured cleanly.',
            'tag': f"lifemanager-test-push-{user.pk}",
            'url': '/events/notifications/',
        }
        res = cls._deliver_payload_to_user(user, payload, transport=transport)
        return {k: res[k] for k in ('sent', 'failed', 'deactivated', 'reason', 'last_error')}


class EventService:
    """Domain service managing Events, recurrence validation, rescheduling, and history."""

    @classmethod
    def _record_history(
        cls,
        user,
        event,
        action_type,
        previous_date=None,
        new_date=None,
        previous_time=None,
        new_time=None,
        notes='',
    ):
        return EventHistory.objects.create(
            user=user,
            event=event,
            original_event_id=event.pk if event else None,
            event_title_snapshot=event.title[:255] if event else '',
            action_type=action_type,
            previous_date=previous_date,
            new_date=new_date,
            previous_time=previous_time,
            new_time=new_time,
            notes=(notes or '').strip(),
        )

    @classmethod
    @transaction.atomic
    def create_event(
        cls,
        user,
        title,
        date,
        time=None,
        end_date=None,
        end_time=None,
        description='',
        location='',
        category='CUSTOM',
        priority='MEDIUM',
        recurrence_type='NONE',
        recurrence_end_date=None,
        reminder_offsets=None,
        reference_now=None,
    ):
        is_recurring = recurrence_type != 'NONE'
        event = Event(
            user=user,
            title=title,
            description=description,
            date=date,
            time=time,
            end_date=end_date,
            end_time=end_time,
            location=location,
            category=category,
            priority=priority,
            is_recurring=is_recurring,
            recurrence_type=recurrence_type,
            recurrence_end_date=recurrence_end_date if is_recurring else None,
            status='UPCOMING',
        )
        event.save()

        cls._record_history(
            user=user,
            event=event,
            action_type='CREATED',
            new_date=event.date,
            new_time=event.time,
        )

        ActivityLogger.log(
            user=user,
            action='CREATE',
            module_name='events',
            record_id=event.pk,
            record_title="Event Record",
            changes={
                'entity': 'Event',
                'event_title': event.title,
                'event_description': event.description,
                'event_location': event.location,
                'category': event.category,
                'priority': event.priority,
                'date': event.date.isoformat(),
                'recurrence_type': event.recurrence_type,
            },
        )

        if reminder_offsets:
            today = get_user_today(user, reference_now=reference_now)
            occ_date = get_effective_occurrence_date(event, reference_date=today)
            seen = set()
            for offset in reminder_offsets:
                try:
                    off_int = int(offset)
                except (TypeError, ValueError):
                    continue
                if off_int in seen:
                    continue
                seen.add(off_int)
                EventReminderService.create_event_reminder(
                    user=user,
                    event=event,
                    offset_minutes=off_int,
                    occurrence_date=occ_date,
                    reference_now=reference_now,
                )

        return event

    @classmethod
    @transaction.atomic
    def update_event(
        cls,
        user,
        event,
        title=None,
        date=None,
        time=...,
        end_date=...,
        end_time=...,
        description=None,
        location=None,
        category=None,
        priority=None,
        recurrence_type=None,
        recurrence_end_date=...,
        reference_now=None,
    ):
        if event.user_id != user.pk:
            raise PermissionError(_("Cannot edit an event belonging to another account."))
        if event.is_deleted:
            raise ValidationError(_("Restore this event from Recycle Bin before editing."))

        old_date = event.date
        old_time = event.time

        if title is not None:
            event.title = title
        if date is not None:
            event.date = date
        if time is not ...:
            event.time = time
        if end_date is not ...:
            event.end_date = end_date
        if end_time is not ...:
            event.end_time = end_time
        if description is not None:
            event.description = description
        if location is not None:
            event.location = location
        if category is not None:
            event.category = category
        if priority is not None:
            event.priority = priority
        if recurrence_type is not None:
            event.recurrence_type = recurrence_type
            event.is_recurring = recurrence_type != 'NONE'
        if recurrence_end_date is not ...:
            event.recurrence_end_date = recurrence_end_date if event.is_recurring else None

        event.save()
        event.sync_historical_snapshots()

        date_or_time_changed = (old_date != event.date) or (old_time != event.time)
        cls._record_history(
            user=user,
            event=event,
            action_type='RESCHEDULED' if date_or_time_changed else 'UPDATED',
            previous_date=old_date,
            new_date=event.date,
            previous_time=old_time,
            new_time=event.time,
        )

        if date_or_time_changed or recurrence_type is not None:
            EventReminderService.recalculate_pending_reminders_for_event(
                user=user,
                event=event,
                reference_now=reference_now,
            )

        ActivityLogger.log(
            user=user,
            action='UPDATE',
            module_name='events',
            record_id=event.pk,
            record_title="Event Record",
            changes={
                'entity': 'Event',
                'event_title': event.title,
                'event_description': event.description,
                'event_location': event.location,
                'category': event.category,
                'priority': event.priority,
                'date': event.date.isoformat(),
                'recurrence_type': event.recurrence_type,
            },
        )
        return event

    @classmethod
    @transaction.atomic
    def reschedule_event(
        cls,
        user,
        event,
        new_date,
        new_time=...,
        reason='',
        rearm_expired=False,
        reference_now=None,
    ):
        if event.user_id != user.pk:
            raise PermissionError(_("Cannot reschedule an event belonging to another account."))
        if event.is_deleted:
            raise ValidationError(_("Restore this event from Recycle Bin before rescheduling."))

        old_date = event.date
        old_time = event.time
        event.date = new_date
        if new_time is not ...:
            event.time = new_time
            if event.end_time and event.time and event.end_time <= event.time and (not event.end_date or event.end_date == event.date):
                event.end_time = None
        if event.end_date and event.end_date < event.date:
            event.end_date = None
        if event.status == 'CANCELLED':
            event.status = 'UPCOMING'
            event.cancelled_at = None

        event.save()
        event.sync_historical_snapshots()

        cls._record_history(
            user=user,
            event=event,
            action_type='RESCHEDULED',
            previous_date=old_date,
            new_date=event.date,
            previous_time=old_time,
            new_time=event.time,
            notes=reason,
        )

        EventReminderService.recalculate_pending_reminders_for_event(
            user=user,
            event=event,
            rearm_expired=rearm_expired,
            reference_now=reference_now,
        )

        ActivityLogger.log(
            user=user,
            action='UPDATE',
            module_name='events',
            record_id=event.pk,
            record_title="Event Record",
            changes={
                'entity': 'Event',
                'rescheduled': True,
                'previous_date': old_date.isoformat(),
                'new_date': event.date.isoformat(),
                'reschedule_reason': reason,
            },
        )
        return event

    @classmethod
    @transaction.atomic
    def set_status(cls, user, event, target_status, reference_now=None):
        if event.user_id != user.pk:
            raise PermissionError(_("Cannot update status of an event belonging to another account."))
        if event.is_deleted:
            raise ValidationError(_("Restore this event before changing status."))
        if target_status not in dict(Event.STATUS_CHOICES):
            raise ValidationError({'status': _("Unknown event status.")})

        old_status = event.status
        if old_status == target_status:
            return event

        now = ensure_utc_aware(reference_now) or timezone.now()
        event.status = target_status
        if target_status == 'COMPLETED':
            event.completed_at = now
            event.cancelled_at = None
            action_type = 'COMPLETED'
        elif target_status == 'CANCELLED':
            event.cancelled_at = now
            event.completed_at = None
            action_type = 'CANCELLED'
            EventReminder.objects.filter(event=event, user=user, status='PENDING', is_deleted=False).update(
                status='CANCELLED',
                updated_at=now,
            )
        else:
            event.completed_at = None
            event.cancelled_at = None
            action_type = 'REOPENED'

        event.save(update_fields=['status', 'completed_at', 'cancelled_at', 'updated_at'])
        cls._record_history(
            user=user,
            event=event,
            action_type=action_type,
            previous_date=event.date,
            new_date=event.date,
            previous_time=event.time,
            new_time=event.time,
        )
        ActivityLogger.log(
            user=user,
            action='STATUS_CHANGE',
            module_name='events',
            record_id=event.pk,
            record_title="Event Record",
            changes={'entity': 'Event', 'previous_status': old_status, 'new_status': target_status},
        )
        return event

    @classmethod
    @transaction.atomic
    def delete_event(cls, user, event):
        if event.user_id != user.pk:
            raise PermissionError(_("Cannot delete an event belonging to another account."))
        event.sync_historical_snapshots()
        cls._record_history(
            user=user,
            event=event,
            action_type='DELETED',
            previous_date=event.date,
            new_date=event.date,
        )
        return RecycleBinService.soft_delete(
            instance=event,
            user=user,
            module_name='events',
            record_title="Event Record",
            original_path='/events/',
        )


class EventReminderService:
    """
    Authoritative server-side reminder scheduler & idempotent due/missed processor.
    """

    @classmethod
    @transaction.atomic
    def create_event_reminder(
        cls,
        user,
        event,
        offset_minutes=0,
        occurrence_date=None,
        title='',
        notes='',
        reference_now=None,
    ):
        if event.user_id != user.pk:
            raise PermissionError(_("Cannot create a reminder for another account's event."))
        if event.is_deleted:
            raise ValidationError(_("Cannot schedule reminders on a deleted event."))

        now = ensure_utc_aware(reference_now) or timezone.now()
        today = get_user_today(user, reference_now=now)
        occ_date = occurrence_date or get_effective_occurrence_date(event, reference_date=today)
        offset_val = int(offset_minutes)

        if offset_val < 0 or offset_val > 525600:
            raise ValidationError({'offset_minutes': _("Reminder lead time must be between 0 minutes and 1 year.")})

        dup_qs = EventReminder.objects.filter(
            user=user,
            event=event,
            occurrence_date=occ_date,
            offset_minutes=offset_val,
            is_deleted=False,
        )
        if dup_qs.exists():
            raise ValidationError(_("A reminder for that exact lead time already exists on this event."))

        scheduled_for, tz_name = compute_reminder_utc(user, occ_date, event.time, offset_val)

        # If scheduled window already expired (> 60m in past), preserve cleanly as EXPIRED history without firing popups
        cutoff = now - timedelta(minutes=DEFAULT_MISSED_WINDOW_MINUTES)
        initial_status = 'EXPIRED' if scheduled_for < cutoff else 'PENDING'
        missed_at = now if initial_status == 'EXPIRED' else None

        reminder = EventReminder(
            user=user,
            event=event,
            original_event_id=event.pk,
            event_title_snapshot=event.title[:255],
            event_date_snapshot=event.date,
            event_time_snapshot=event.time,
            event_category_snapshot=event.category,
            title=(title or '').strip(),
            notes=(notes or '').strip(),
            occurrence_date=occ_date,
            offset_minutes=offset_val,
            scheduled_for=scheduled_for,
            timezone_snapshot=tz_name,
            status=initial_status,
            missed_at=missed_at,
        )
        reminder.save()

        ActivityLogger.log(
            user=user,
            action='CREATE',
            module_name='events',
            record_id=reminder.pk,
            record_title="Reminder Record",
            changes={
                'entity': 'EventReminder',
                'event_id': str(event.pk),
                'offset_minutes': offset_val,
                'scheduled_for': scheduled_for.isoformat(),
                'status': initial_status,
                'reminder_title': reminder.title,
                'reminder_notes': reminder.notes,
            },
        )
        return reminder

    @classmethod
    @transaction.atomic
    def create_standalone_reminder(
        cls,
        user,
        title,
        scheduled_date,
        scheduled_time,
        notes='',
        reference_now=None,
    ):
        now = ensure_utc_aware(reference_now) or timezone.now()
        user_tz = get_user_timezone(user)
        scheduled_for = local_date_time_to_utc(scheduled_date, scheduled_time, user_tz)

        if scheduled_for < now - timedelta(minutes=1):
            raise ValidationError(_("Cannot schedule a new standalone reminder in the past."))

        clean_title = (title or '').strip()
        if not clean_title:
            raise ValidationError({'title': _("Reminder title is required.")})

        if EventReminder.objects.filter(
            user=user,
            event__isnull=True,
            title=clean_title,
            scheduled_for=scheduled_for,
            is_deleted=False,
        ).exists():
            raise ValidationError(_("An identical standalone reminder for this date and time already exists."))

        reminder = EventReminder(
            user=user,
            event=None,
            title=clean_title,
            notes=(notes or '').strip(),
            occurrence_date=scheduled_date,
            offset_minutes=None,
            scheduled_for=scheduled_for,
            timezone_snapshot=user_tz.key,
            status='PENDING',
        )
        reminder.save()

        ActivityLogger.log(
            user=user,
            action='CREATE',
            module_name='events',
            record_id=reminder.pk,
            record_title="Reminder Record",
            changes={
                'entity': 'EventReminder',
                'standalone': True,
                'scheduled_for': scheduled_for.isoformat(),
                'reminder_title': reminder.title,
                'reminder_notes': reminder.notes,
            },
        )
        return reminder

    @classmethod
    @transaction.atomic
    def update_reminder(
        cls,
        user,
        reminder,
        title=None,
        notes=None,
        offset_minutes=None,
        scheduled_date=None,
        scheduled_time=None,
        reference_now=None,
    ):
        if reminder.user_id != user.pk:
            raise PermissionError(_("Cannot edit a reminder belonging to another account."))
        if reminder.is_deleted:
            raise ValidationError(_("Restore this reminder before editing."))

        now = ensure_utc_aware(reference_now) or timezone.now()
        if title is not None:
            reminder.title = title.strip()
        if notes is not None:
            reminder.notes = notes.strip()

        rescheduled = False
        if reminder.event_id and reminder.event:
            if offset_minutes is not None:
                off_val = int(offset_minutes)
                if off_val != reminder.offset_minutes:
                    dup = EventReminder.objects.filter(
                        user=user,
                        event=reminder.event,
                        occurrence_date=reminder.occurrence_date,
                        offset_minutes=off_val,
                        is_deleted=False,
                    ).exclude(pk=reminder.pk)
                    if dup.exists():
                        raise ValidationError(_("Another reminder with that lead time already exists on this event."))
                    reminder.offset_minutes = off_val
                    occ = reminder.occurrence_date or reminder.event.date
                    reminder.scheduled_for, reminder.timezone_snapshot = compute_reminder_utc(
                        user, occ, reminder.event.time, off_val
                    )
                    rescheduled = True
        else:
            if scheduled_date is not None and scheduled_time is not None:
                user_tz = get_user_timezone(user)
                new_utc = local_date_time_to_utc(scheduled_date, scheduled_time, user_tz)
                if new_utc < now - timedelta(minutes=1):
                    raise ValidationError(_("Cannot reschedule a standalone reminder into the past."))
                reminder.occurrence_date = scheduled_date
                reminder.scheduled_for = new_utc
                reminder.timezone_snapshot = user_tz.key
                rescheduled = True

        if rescheduled:
            cutoff = now - timedelta(minutes=DEFAULT_MISSED_WINDOW_MINUTES)
            if reminder.scheduled_for < cutoff:
                reminder.status = 'EXPIRED'
                reminder.missed_at = now
            else:
                reminder.status = 'PENDING'
                reminder.dispatched_at = None
                reminder.in_app_delivered_at = None
                reminder.browser_notified_at = None
                reminder.acknowledged_at = None
                reminder.missed_at = None

        reminder.save()
        ActivityLogger.log(
            user=user,
            action='UPDATE',
            module_name='events',
            record_id=reminder.pk,
            record_title="Reminder Record",
            changes={
                'entity': 'EventReminder',
                'offset_minutes': reminder.offset_minutes,
                'scheduled_for': reminder.scheduled_for.isoformat(),
                'status': reminder.status,
                'reminder_title': reminder.title,
                'reminder_notes': reminder.notes,
            },
        )
        return reminder

    @classmethod
    @transaction.atomic
    def recalculate_pending_reminders_for_event(cls, user, event, rearm_expired=False, reference_now=None):
        now = ensure_utc_aware(reference_now) or timezone.now()
        today = get_user_today(user, reference_now=now)
        occ_date = get_effective_occurrence_date(event, reference_date=today)

        statuses = ['PENDING', 'EXPIRED'] if rearm_expired else ['PENDING']
        reminders = list(
            EventReminder.objects.filter(
                user=user,
                event=event,
                is_deleted=False,
                status__in=statuses,
            ).order_by('offset_minutes', 'created_at')
        )
        cutoff = now - timedelta(minutes=DEFAULT_MISSED_WINDOW_MINUTES)
        updated_count = 0
        for rem in reminders:
            if rem.offset_minutes is None:
                continue
            # Avoid colliding with an already existing active reminder at (occ_date, offset)
            collision = EventReminder.objects.filter(
                user=user,
                event=event,
                occurrence_date=occ_date,
                offset_minutes=rem.offset_minutes,
                is_deleted=False,
            ).exclude(pk=rem.pk).exists()
            if collision:
                continue

            new_utc, tz_name = compute_reminder_utc(user, occ_date, event.time, rem.offset_minutes)
            rem.occurrence_date = occ_date
            rem.scheduled_for = new_utc
            rem.timezone_snapshot = tz_name
            rem.event_title_snapshot = event.title[:255]
            rem.event_date_snapshot = event.date
            rem.event_time_snapshot = event.time
            rem.event_category_snapshot = event.category
            if new_utc < cutoff:
                rem.status = 'EXPIRED'
                rem.missed_at = rem.missed_at or now
            else:
                rem.status = 'PENDING'
                rem.dispatched_at = None
                rem.in_app_delivered_at = None
                rem.browser_notified_at = None
                rem.acknowledged_at = None
                rem.missed_at = None
            rem.save()
            updated_count += 1
        return updated_count

    @classmethod
    @transaction.atomic
    def _ensure_next_recurring_reminder_cycle(cls, reminder, now):
        """
        When a recurring event's reminder for `occurrence_date` has been evaluated/dispatched,
        idempotently creates the next cycle's PENDING reminder (e.g. next week/month/year).
        Never modifies historical dispatched/expired rows.
        """
        event = reminder.event
        if (
            not event
            or event.is_deleted
            or event.status != 'UPCOMING'
            or not event.is_recurring
            or event.recurrence_type == 'NONE'
            or reminder.offset_minutes is None
        ):
            return None

        base_date = reminder.occurrence_date or event.date
        next_occ = compute_next_occurrence_date(event, base_date + timedelta(days=1))
        if not next_occ:
            return None

        exists = EventReminder.objects.filter(
            user=reminder.user,
            event=event,
            occurrence_date=next_occ,
            offset_minutes=reminder.offset_minutes,
            is_deleted=False,
        ).exists()
        if exists:
            return None

        scheduled_for, tz_name = compute_reminder_utc(reminder.user, next_occ, event.time, reminder.offset_minutes)
        cutoff = now - timedelta(minutes=DEFAULT_MISSED_WINDOW_MINUTES)
        if scheduled_for < cutoff:
            # Jump up to today if schedule was very old
            today = get_user_today(reminder.user, reference_now=now)
            next_occ = compute_next_occurrence_date(event, today)
            if not next_occ:
                return None
            if EventReminder.objects.filter(
                user=reminder.user,
                event=event,
                occurrence_date=next_occ,
                offset_minutes=reminder.offset_minutes,
                is_deleted=False,
            ).exists():
                return None
            scheduled_for, tz_name = compute_reminder_utc(reminder.user, next_occ, event.time, reminder.offset_minutes)

        try:
            nxt = EventReminder.objects.create(
                user=reminder.user,
                event=event,
                original_event_id=event.pk,
                event_title_snapshot=event.title[:255],
                event_date_snapshot=event.date,
                event_time_snapshot=event.time,
                event_category_snapshot=event.category,
                title=reminder.title,
                notes=reminder.notes,
                occurrence_date=next_occ,
                offset_minutes=reminder.offset_minutes,
                scheduled_for=scheduled_for,
                timezone_snapshot=tz_name,
                status='EXPIRED' if scheduled_for < cutoff else 'PENDING',
                missed_at=now if scheduled_for < cutoff else None,
            )
            EventHistory.objects.create(
                user=reminder.user,
                event=event,
                original_event_id=event.pk,
                event_title_snapshot=event.title[:255],
                action_type='RECURRENCE_ADVANCED',
                previous_date=base_date,
                new_date=next_occ,
                previous_time=event.time,
                new_time=event.time,
            )
            return nxt
        except IntegrityError:
            return None

    @classmethod
    def process_due_reminders(cls, user=None, reference_now=None, send_push=False, transport=None, dry_run=False):
        """
        Idempotent server-side evaluation of PENDING reminders whose `scheduled_for <= now`:
        - Soft-deleted or cancelled event reminders transition to CANCELLED.
        - Completed non-recurring event reminders transition cleanly to EXPIRED.
        - Reminders > 60m past scheduled_for transition atomically to EXPIRED (Missed History, no alert spam).
        - Reminders within [0, 60m] past scheduled_for transition atomically via CAS update
          ('PENDING' -> 'DISPATCHED') so concurrent tabs, refreshes, or cron calls never double-fire.
        """
        now = ensure_utc_aware(reference_now) or timezone.now()
        cutoff = now - timedelta(minutes=DEFAULT_MISSED_WINDOW_MINUTES)

        qs = EventReminder.objects.select_related('event', 'user', 'user__settings').filter(
            is_deleted=False,
            status='PENDING',
            scheduled_for__lte=now,
        ).filter(
            Q(event__isnull=True) | Q(event__is_deleted=False)
        )
        if user is not None:
            qs = qs.filter(user=user)

        candidates = list(qs.order_by('scheduled_for', 'created_at')[:200])

        result = {
            'evaluated': len(candidates),
            'dispatched': [],
            'expired_count': 0,
            'cancelled_count': 0,
            'push_sent': 0,
            'push_failed': 0,
            'push_deactivated': 0,
        }

        if dry_run:
            for rem in candidates:
                if rem.event and rem.event.status == 'CANCELLED':
                    result['cancelled_count'] += 1
                elif rem.scheduled_for < cutoff or (rem.event and rem.event.status == 'COMPLETED' and not rem.event.is_recurring):
                    result['expired_count'] += 1
                else:
                    result['dispatched'].append(rem)
            return result

        for rem in candidates:
            with transaction.atomic():
                if rem.event and rem.event.status == 'CANCELLED':
                    changed = EventReminder.objects.filter(
                        pk=rem.pk,
                        status='PENDING',
                        is_deleted=False,
                    ).update(status='CANCELLED', updated_at=now)
                    if changed:
                        result['cancelled_count'] += 1
                    continue

                if rem.scheduled_for < cutoff or (rem.event and rem.event.status == 'COMPLETED' and not rem.event.is_recurring):
                    changed = EventReminder.objects.filter(
                        pk=rem.pk,
                        status='PENDING',
                        is_deleted=False,
                    ).update(status='EXPIRED', missed_at=now, updated_at=now)
                    if changed:
                        result['expired_count'] += 1
                        cls._ensure_next_recurring_reminder_cycle(rem, now)
                    continue

                # Active due window [0, 60m] -> Atomic compare-and-swap
                changed = EventReminder.objects.filter(
                    pk=rem.pk,
                    status='PENDING',
                    is_deleted=False,
                ).update(
                    status='DISPATCHED',
                    dispatched_at=now,
                    in_app_delivered_at=now,
                    updated_at=now,
                )
                if not changed:
                    continue

                rem.refresh_from_db()
                result['dispatched'].append(rem)
                ActivityLogger.log(
                    user=rem.user,
                    action='STATUS_CHANGE',
                    module_name='events',
                    record_id=rem.pk,
                    record_title="Reminder Record",
                    changes={
                        'entity': 'EventReminder',
                        'previous_status': 'PENDING',
                        'new_status': 'DISPATCHED',
                    },
                )
                cls._ensure_next_recurring_reminder_cycle(rem, now)

            if send_push:
                push_res = PushDeliveryService.send_push_for_reminder(rem, transport=transport)
                result['push_sent'] += push_res['sent']
                result['push_failed'] += push_res['failed']
                result['push_deactivated'] += push_res['deactivated']

        return result

    @classmethod
    @transaction.atomic
    def acknowledge_reminder(cls, user, reminder, reference_now=None):
        if reminder.user_id != user.pk:
            raise PermissionError(_("Cannot acknowledge a reminder belonging to another account."))
        now = ensure_utc_aware(reference_now) or timezone.now()
        if reminder.status == 'ACKNOWLEDGED':
            return reminder
        old_status = reminder.status
        reminder.status = 'ACKNOWLEDGED'
        reminder.acknowledged_at = now
        if not reminder.browser_notified_at:
            reminder.browser_notified_at = now
        reminder.save(update_fields=['status', 'acknowledged_at', 'browser_notified_at', 'updated_at'])

        ActivityLogger.log(
            user=user,
            action='STATUS_CHANGE',
            module_name='events',
            record_id=reminder.pk,
            record_title="Reminder Record",
            changes={'entity': 'EventReminder', 'previous_status': old_status, 'new_status': 'ACKNOWLEDGED'},
        )
        return reminder

    @classmethod
    @transaction.atomic
    def acknowledge_all_unread(cls, user, reference_now=None):
        now = ensure_utc_aware(reference_now) or timezone.now()
        unread = list(EventReminder.objects.filter(user=user, is_deleted=False, status='DISPATCHED'))
        for rem in unread:
            cls.acknowledge_reminder(user, rem, reference_now=now)
        return len(unread)

    @classmethod
    @transaction.atomic
    def mark_browser_notified(cls, user, reminder, reference_now=None):
        if reminder.user_id != user.pk:
            raise PermissionError(_("Cannot update notification marker for another account."))
        now = ensure_utc_aware(reference_now) or timezone.now()
        EventReminder.objects.filter(
            pk=reminder.pk,
            user=user,
            browser_notified_at__isnull=True,
        ).update(browser_notified_at=now, updated_at=now)
        reminder.refresh_from_db()
        return reminder

    @classmethod
    @transaction.atomic
    def cancel_reminder(cls, user, reminder):
        if reminder.user_id != user.pk:
            raise PermissionError(_("Cannot cancel a reminder belonging to another account."))
        if reminder.status == 'CANCELLED':
            return reminder
        old_status = reminder.status
        reminder.status = 'CANCELLED'
        reminder.save(update_fields=['status', 'updated_at'])
        ActivityLogger.log(
            user=user,
            action='STATUS_CHANGE',
            module_name='events',
            record_id=reminder.pk,
            record_title="Reminder Record",
            changes={'entity': 'EventReminder', 'previous_status': old_status, 'new_status': 'CANCELLED'},
        )
        return reminder

    @classmethod
    @transaction.atomic
    def delete_reminder(cls, user, reminder):
        if reminder.user_id != user.pk:
            raise PermissionError(_("Cannot delete a reminder belonging to another account."))
        return RecycleBinService.soft_delete(
            instance=reminder,
            user=user,
            module_name='events',
            record_title="Reminder Record",
            original_path='/events/notifications/',
        )
