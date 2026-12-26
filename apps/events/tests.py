from datetime import date, datetime, time, timedelta
from io import StringIO
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.common.models import ActivityLog, RecycleBinItem
from apps.common.services import RecycleBinService, search_registry

from .models import Event, EventHistory, EventReminder, PushSubscription
from .services import (
    EventReminderService,
    EventService,
    PushDeliveryService,
    add_months_anchored,
    add_years_anchored,
    compute_next_occurrence_date,
)

User = get_user_model()
UTC = ZoneInfo('UTC')
IST = ZoneInfo('Asia/Kolkata')
NY = ZoneInfo('America/New_York')


class EventsBaseMixin:
    def _create_user(self, email='owner@example.com', username='owner', tz='Asia/Kolkata', notifications=True):
        user = User.objects.create_user(email=email, username=username, password='StrongPassword123!')
        user.settings.timezone = tz
        user.settings.enable_browser_notifications = notifications
        user.settings.save()
        return user


class EventLifecycleRecurrenceTimezoneTests(TestCase, EventsBaseMixin):
    def setUp(self):
        self.user = self._create_user()
        self.other = self._create_user(email='other@example.com', username='other')

    def test_event_crud_validation_and_rescheduling_history(self):
        # Invalid end_date / end_time / recurring combo rejected cleanly
        with self.assertRaises(ValidationError):
            EventService.create_event(
                user=self.user,
                title='Bad End Date',
                date=date(2026, 12, 10),
                end_date=date(2026, 12, 9),
            )
        with self.assertRaises(ValidationError):
            EventService.create_event(
                user=self.user,
                title='End Time Without Start Time',
                date=date(2026, 12, 10),
                end_time=time(11, 0),
            )
        with self.assertRaises(ValidationError):
            EventService.create_event(
                user=self.user,
                title='Invalid Time Range',
                date=date(2026, 12, 10),
                time=time(14, 0),
                end_time=time(13, 0),
            )

        now = datetime(2026, 11, 28, 6, 0, tzinfo=UTC)
        exam = EventService.create_event(
            user=self.user,
            title='Distributed Systems Final Exam',
            date=date(2026, 12, 15),
            time=time(9, 30),
            end_time=time(12, 30),
            location='Hall B-204',
            category='EXAM',
            priority='HIGH',
            description='Bring university ID & calculator.',
            reminder_offsets=[1440, 60, 0],
            reference_now=now,
        )
        self.assertEqual(exam.reminders.count(), 3)
        self.assertEqual(EventHistory.objects.filter(event=exam, action_type='CREATED').count(), 1)

        # Duplicate offset prevention on same event & occurrence date
        with self.assertRaises(ValidationError):
            EventReminderService.create_event_reminder(
                user=self.user,
                event=exam,
                offset_minutes=60,
                reference_now=now,
            )

        # Reschedule event forward -> records history & recalculates PENDING reminders cleanly
        EventService.reschedule_event(
            user=self.user,
            event=exam,
            new_date=date(2026, 12, 18),
            new_time=time(10, 0),
            reason='University postponed exam by 3 days',
            reference_now=now,
        )
        exam.refresh_from_db()
        self.assertEqual(exam.date, date(2026, 12, 18))
        self.assertEqual(exam.time, time(10, 0))
        resched_log = EventHistory.objects.filter(event=exam, action_type='RESCHEDULED').first()
        self.assertIsNotNone(resched_log)
        self.assertEqual(resched_log.previous_date, date(2026, 12, 15))
        self.assertEqual(resched_log.new_date, date(2026, 12, 18))
        self.assertIn('postponed', resched_log.notes)

        rem_at_time = exam.reminders.get(offset_minutes=0)
        self.assertEqual(rem_at_time.scheduled_for.astimezone(IST).date(), date(2026, 12, 18))
        self.assertEqual(rem_at_time.scheduled_for.astimezone(IST).time(), time(10, 0))

        # Status transitions: COMPLETE -> REOPEN -> CANCEL cancels pending reminders
        EventService.set_status(self.user, exam, 'COMPLETED', reference_now=now)
        self.assertIsNotNone(exam.completed_at)
        EventService.set_status(self.user, exam, 'UPCOMING', reference_now=now)
        self.assertIsNone(exam.completed_at)
        EventService.set_status(self.user, exam, 'CANCELLED', reference_now=now)
        self.assertEqual(exam.reminders.filter(status='PENDING').count(), 0)
        self.assertEqual(exam.reminders.filter(status='CANCELLED').count(), 3)

    def test_timezone_midnight_and_dst_multi_day_offset_preservation(self):
        # 1. Midnight IST vs UTC check:
        # 2026-11-29 00:15 IST == 2026-11-28 18:45 UTC (different calendar date in UTC!)
        ny_user = self._create_user(email='ny@example.com', username='ny', tz='America/New_York')
        ist_now = datetime(2026, 11, 28, 18, 40, tzinfo=UTC)  # Nov 29 00:10 IST

        midnight_ev = EventService.create_event(
            user=self.user,
            title='Midnight Release Window',
            date=date(2026, 11, 29),
            time=time(0, 15),
            category='IMPORTANT_DATE',
            reminder_offsets=[0],
            reference_now=ist_now,
        )
        rem = midnight_ev.reminders.get()
        self.assertEqual(rem.scheduled_for, datetime(2026, 11, 28, 18, 45, tzinfo=UTC))

        # Still upcoming 5 minutes before
        early = EventReminderService.process_due_reminders(user=self.user, reference_now=ist_now)
        self.assertEqual(len(early['dispatched']), 0)
        # Fires cleanly at exact minute
        on_time = EventReminderService.process_due_reminders(
            user=self.user,
            reference_now=datetime(2026, 11, 28, 18, 45, tzinfo=UTC),
        )
        self.assertEqual(len(on_time['dispatched']), 1)

        # 2. DST Fall-back preservation in America/New_York (Nov 1 2026 is 25-hour fall-back day):
        # Event on Nov 2 at 09:00 EST (-05:00) with "1 day before" (1440m) must stay 09:00 EDT (-04:00) on Nov 1!
        dst_ref = datetime(2026, 10, 25, 14, 0, tzinfo=UTC)
        dst_ev = EventService.create_event(
            user=ny_user,
            title='Dentist Appointment After DST',
            date=date(2026, 11, 2),
            time=time(9, 0),
            category='APPOINTMENT',
            reminder_offsets=[1440, 60],
            reference_now=dst_ref,
        )
        day_before_rem = dst_ev.reminders.get(offset_minutes=1440)
        hour_before_rem = dst_ev.reminders.get(offset_minutes=60)
        self.assertEqual(day_before_rem.scheduled_for.astimezone(NY).time(), time(9, 0))
        self.assertEqual(day_before_rem.scheduled_for.astimezone(NY).date(), date(2026, 11, 1))
        self.assertEqual(hour_before_rem.scheduled_for.astimezone(NY).time(), time(8, 0))

    def test_recurring_month_end_leap_birthday_and_cycle_advancement(self):
        # Month-end clamping: Jan 31 -> Feb 28 -> Mar 31 (no day-28 drift!)
        self.assertEqual(add_months_anchored(date(2026, 1, 31), 1), date(2026, 2, 28))
        self.assertEqual(add_months_anchored(date(2026, 1, 31), 2), date(2026, 3, 31))
        # Leap birthday Feb 29 2024 -> Feb 28 2026 -> Feb 29 2028
        self.assertEqual(add_years_anchored(date(2024, 2, 29), 2), date(2026, 2, 28))
        self.assertEqual(add_years_anchored(date(2024, 2, 29), 4), date(2028, 2, 29))

        now = datetime(2026, 11, 28, 3, 25, tzinfo=UTC)  # Nov 28 08:55 IST
        # Yearly birthday anchored in the past (1998-11-28): O(1) schedules NEXT occurrence (2026-11-28)!
        bday = EventService.create_event(
            user=self.user,
            title='Sister Birthday',
            date=date(1998, 11, 28),
            category='BIRTHDAY',
            recurrence_type='YEARLY',
            reminder_offsets=[0],
            reference_now=now,
        )
        rem_2026 = bday.reminders.get(occurrence_date=date(2026, 11, 28))
        self.assertEqual(rem_2026.scheduled_for, datetime(2026, 11, 28, 3, 30, tzinfo=UTC))  # All-day 09:00 IST

        # At 09:05 IST -> 2026 reminder dispatches & automatically schedules 2027-11-28 PENDING cycle!
        fire_now = datetime(2026, 11, 28, 3, 35, tzinfo=UTC)
        res = EventReminderService.process_due_reminders(user=self.user, reference_now=fire_now)
        self.assertEqual(len(res['dispatched']), 1)
        rem_2026.refresh_from_db()
        self.assertEqual(rem_2026.status, 'DISPATCHED')
        rem_2027 = bday.reminders.get(occurrence_date=date(2027, 11, 28))
        self.assertEqual(rem_2027.status, 'PENDING')
        self.assertEqual(
            compute_next_occurrence_date(bday, date(2026, 11, 29)),
            date(2027, 11, 28),
        )


class ReminderDeliveryPushPrivacyRecycleSearchTests(TestCase, EventsBaseMixin):
    def setUp(self):
        self.user = self._create_user()
        self.other = self._create_user(email='intruder@example.com', username='intruder')

    def test_due_missed_expiry_and_idempotent_duplicate_prevention(self):
        t_sched = datetime(2026, 11, 28, 8, 0, tzinfo=UTC)  # 13:30 IST
        ev = EventService.create_event(
            user=self.user,
            title='Doctor Consultation',
            date=date(2026, 11, 28),
            time=time(13, 30),
            category='APPOINTMENT',
            reminder_offsets=[0],
            reference_now=datetime(2026, 11, 28, 6, 0, tzinfo=UTC),
        )
        rem_due = ev.reminders.get()

        # Also create a reminder whose scheduled_for becomes > 60 minutes stale
        rem_stale = EventReminderService.create_standalone_reminder(
            user=self.user,
            title='Stale Medication Check',
            scheduled_date=date(2026, 11, 28),
            scheduled_time=time(11, 0),  # 05:30 UTC
            reference_now=datetime(2026, 11, 28, 5, 0, tzinfo=UTC),
        )

        # Evaluate at 08:15 UTC (13:45 IST): rem_due is 15m past -> DISPATCHED; rem_stale is 165m past -> EXPIRED!
        eval_time = datetime(2026, 11, 28, 8, 15, tzinfo=UTC)
        res1 = EventReminderService.process_due_reminders(user=self.user, reference_now=eval_time)
        self.assertEqual(len(res1['dispatched']), 1)
        self.assertEqual(res1['dispatched'][0].pk, rem_due.pk)
        self.assertEqual(res1['expired_count'], 1)

        rem_due.refresh_from_db()
        rem_stale.refresh_from_db()
        self.assertEqual(rem_due.status, 'DISPATCHED')
        self.assertEqual(rem_stale.status, 'EXPIRED')
        self.assertIsNotNone(rem_stale.missed_at)

        # Calling process_due_reminders repeatedly (simulating browser refresh / concurrent tabs / cron) MUST be a no-op!
        res2 = EventReminderService.process_due_reminders(user=self.user, reference_now=eval_time)
        self.assertEqual(res2['evaluated'], 0)
        self.assertEqual(len(res2['dispatched']), 0)
        self.assertEqual(res2['expired_count'], 0)

        # Acknowledge clears unread in-app queue while keeping history
        EventReminderService.acknowledge_reminder(self.user, rem_due, reference_now=eval_time)
        rem_due.refresh_from_db()
        self.assertEqual(rem_due.status, 'ACKNOWLEDGED')

    def test_management_command_and_cron_webhook_honest_push_limitations(self):
        now = timezone.now()
        due_dt = now - timedelta(minutes=2)
        local_due = due_dt.astimezone(IST)
        rem = EventReminderService.create_standalone_reminder(
            user=self.user,
            title='Webhook Push Trigger Test',
            scheduled_date=local_due.date(),
            scheduled_time=local_due.time().replace(second=0, microsecond=0),
            reference_now=due_dt - timedelta(minutes=5),
        )
        # Force exact due timestamp 2m ago for deterministic poll/dispatch test
        EventReminder.objects.filter(pk=rem.pk).update(scheduled_for=due_dt)

        # Without VAPID/cron env configured, honest environment status says closed_browser_ready=False
        with override_settings(
            VAPID_PUBLIC_KEY='', VAPID_PRIVATE_KEY='', VAPID_SUBJECT='', INTERNAL_CRON_TOKEN=''
        ):
            env_status = PushDeliveryService.get_environment_status()
            self.assertFalse(env_status['closed_browser_ready'])

            # Unconfigured cron endpoint fails closed (503)
            client = Client()
            r_unconf = client.post(reverse('events:api_internal_dispatch'))
            self.assertEqual(r_unconf.status_code, 503)

            # Wrong token returns 403; valid token dispatches idempotently
            with override_settings(INTERNAL_CRON_TOKEN='super-secret-cron-token-123'):
                r_bad = client.post(
                    reverse('events:api_internal_dispatch'),
                    HTTP_AUTHORIZATION='Bearer wrong-token',
                )
                self.assertEqual(r_bad.status_code, 403)

                r_ok = client.post(
                    reverse('events:api_internal_dispatch'),
                    HTTP_AUTHORIZATION='Bearer super-secret-cron-token-123',
                )
                self.assertEqual(r_ok.status_code, 200)
                payload = r_ok.json()
                self.assertEqual(payload['dispatched_count'], 1)
                self.assertFalse(payload['closed_browser_ready'])

        # Test dry-run & live management command cleanly
        out = StringIO()
        call_command('process_due_reminders', '--dry-run', stdout=out)
        self.assertIn('[DRY RUN]', out.getvalue())

        # Test mocked Web Push transport: 410 Gone deactivates subscription, 201 records usage
        rem2 = EventReminderService.create_standalone_reminder(
            user=self.user,
            title='Push 410 Cleanup Test',
            scheduled_date=(now + timedelta(minutes=10)).astimezone(IST).date(),
            scheduled_time=(now + timedelta(minutes=10)).astimezone(IST).time().replace(second=0, microsecond=0),
            reference_now=now,
        )
        sub_gone = PushDeliveryService.register_subscription(
            self.user, 'https://push.example/gone', 'key1', 'auth1'
        )
        sub_ok = PushDeliveryService.register_subscription(
            self.user, 'https://push.example/ok', 'key2', 'auth2'
        )

        def mock_transport(sub, data):
            if 'gone' in sub.endpoint:
                return 410, 'Subscription expired'
            return 201, ''

        res_push = PushDeliveryService.send_push_for_reminder(rem2, transport=mock_transport)
        self.assertEqual(res_push['sent'], 1)
        self.assertEqual(res_push['deactivated'], 1)
        sub_gone.refresh_from_db()
        sub_ok.refresh_from_db()
        self.assertFalse(sub_gone.is_active)
        self.assertTrue(sub_ok.is_active)

    def test_activity_logger_privacy_search_recycle_bin_and_snapshots(self):
        secret_title = 'Private Oncology Second Opinion'
        secret_desc = 'Sensitive biopsy results & confidential doctor phone'
        secret_loc = 'Room 408 Oncology Wing'
        secret_note = 'Carry sealed medical envelope'

        future_dt = timezone.now() + timedelta(days=2)
        ev = EventService.create_event(
            user=self.user,
            title=secret_title,
            date=future_dt.date(),
            time=time(11, 0),
            location=secret_loc,
            description=secret_desc,
            category='APPOINTMENT',
            reminder_offsets=[60],
        )
        rem = ev.reminders.get()
        EventReminderService.update_reminder(self.user, rem, notes=secret_note)

        # ActivityLog must NEVER leak plaintext event title, description, location, or reminder notes
        logs = ActivityLog.objects.filter(user=self.user, module_name='events')
        self.assertTrue(logs.exists())
        for log in logs:
            self.assertNotIn(secret_title, log.record_title)
            serialized = str(log.changes)
            self.assertNotIn(secret_title, serialized)
            self.assertNotIn(secret_desc, serialized)
            self.assertNotIn(secret_loc, serialized)
            self.assertNotIn(secret_note, serialized)

        # SearchRegistry returns event & reminder ONLY for owner, never other user
        owner_hits = search_registry.search(self.user, 'Oncology')
        self.assertEqual(len(owner_hits), 2)  # Event + Reminder
        other_hits = search_registry.search(self.other, 'Oncology')
        self.assertEqual(len(other_hits), 0)

        # Soft delete hides from search & active queries without exposing secret_title in RecycleBinItem
        EventService.delete_event(self.user, ev)
        self.assertEqual(len(search_registry.search(self.user, 'Oncology')), 0)
        bin_item = RecycleBinItem.objects.get(user=self.user, record_id=ev.pk)
        self.assertEqual(bin_item.record_title, 'Event Record')

        # Restore brings back Event, reminders, and adds RESTORED history
        RecycleBinService.restore(bin_item, self.user)
        ev.refresh_from_db()
        self.assertFalse(ev.is_deleted)
        self.assertEqual(ev.reminders.filter(is_deleted=False).count(), 1)
        self.assertTrue(EventHistory.objects.filter(event=ev, action_type='RESTORED').exists())

        # Permanent purge detaches via SET_NULL while keeping snapshots on reminders & history
        EventService.delete_event(self.user, ev)
        bin_item = RecycleBinItem.objects.get(user=self.user, record_id=ev.pk)
        RecycleBinService.permanent_delete(bin_item, self.user)
        rem.refresh_from_db()
        self.assertIsNone(rem.event)
        self.assertEqual(rem.original_event_id, ev.pk)
        self.assertEqual(rem.event_title_snapshot, secret_title)
        hist = EventHistory.objects.filter(user=self.user, original_event_id=ev.pk).first()
        self.assertIsNotNone(hist)
        self.assertEqual(hist.event_title_snapshot, secret_title)

    def test_http_end_to_end_workflows_browser_dedup_and_cross_user_404(self):
        owner_client = Client()
        owner_client.force_login(self.user)
        other_client = Client()
        other_client.force_login(self.other)

        future_date = (timezone.localdate() + timedelta(days=3)).isoformat()
        # Create Event via HTTP POST with 2 reminder offsets
        resp_create = owner_client.post(reverse('events:create'), {
            'title': 'Annual Tax Filing Deadline',
            'category': 'IMPORTANT_DATE',
            'priority': 'HIGH',
            'date': future_date,
            'time': '17:00',
            'location': 'Online Portal',
            'recurrence_type': 'YEARLY',
            'description': 'Prepare Form-16 and investment proofs.',
            'reminder_offsets': ['1440', '60'],
        })
        self.assertEqual(resp_create.status_code, 302)
        ev = Event.objects.get(user=self.user, title='Annual Tax Filing Deadline')
        self.assertEqual(ev.reminders.count(), 2)

        # Dashboard/workspace, legacy redirect, detail, notifications pages render cleanly
        self.assertEqual(owner_client.get(reverse('events:dashboard')).status_code, 200)
        self.assertEqual(owner_client.get(reverse('events:dashboard'), {'tab': 'all'}).status_code, 200)
        self.assertEqual(owner_client.get(reverse('events:list'), follow=True).status_code, 200)
        self.assertEqual(owner_client.get(reverse('events:detail', args=[ev.pk])).status_code, 200)
        r_notif = owner_client.get(reverse('events:notifications'))
        self.assertEqual(r_notif.status_code, 200)
        self.assertContains(r_notif, 'window.TIMER_BROWSER_NOTIFICATIONS = true;')

        # Disable preference -> context reflects false cleanly
        self.user.settings.enable_browser_notifications = False
        self.user.settings.save()
        r_notif_off = owner_client.get(reverse('events:notifications'))
        self.assertContains(r_notif_off, 'window.TIMER_BROWSER_NOTIFICATIONS = false;')
        self.user.settings.enable_browser_notifications = True
        self.user.settings.save()

        # Simulate due standalone reminder -> poll + browser-notified deduplication + acknowledge API
        due_dt = timezone.now() - timedelta(minutes=1)
        due_rem = EventReminder.objects.create(
            user=self.user,
            title='Take Evening Medicine',
            occurrence_date=due_dt.astimezone(IST).date(),
            scheduled_for=due_dt,
            timezone_snapshot='Asia/Kolkata',
            status='PENDING',
        )
        poll1 = owner_client.get(reverse('events:api_poll'))
        self.assertEqual(poll1.status_code, 200)
        p1_json = poll1.json()
        self.assertEqual(p1_json['unread_count'], 1)
        self.assertEqual(p1_json['newly_dispatched_count'], 1)
        self.assertTrue(p1_json['due_items'][0]['should_notify_browser'])

        # Mark browser notified -> subsequent page refresh/poll keeps in-app unread UNTIL acknowledged, but NEVER re-fires browser popup!
        mark_resp = owner_client.post(reverse('events:api_browser_notified', args=[due_rem.pk]))
        self.assertEqual(mark_resp.status_code, 200)
        poll2 = owner_client.get(reverse('events:api_poll')).json()
        self.assertEqual(poll2['unread_count'], 1)
        self.assertEqual(poll2['newly_dispatched_count'], 0)
        self.assertFalse(poll2['due_items'][0]['should_notify_browser'])

        # Cross-user HTTP isolation returns 404 (and PermissionError at service layer)
        with self.assertRaises(PermissionError):
            EventService.delete_event(self.other, ev)
        with self.assertRaises(PermissionError):
            EventReminderService.acknowledge_reminder(self.other, due_rem)
        self.assertEqual(other_client.get(reverse('events:detail', args=[ev.pk])).status_code, 404)
        self.assertEqual(other_client.post(reverse('events:delete', args=[ev.pk])).status_code, 404)
        self.assertEqual(other_client.post(reverse('events:api_acknowledge', args=[due_rem.pk])).status_code, 404)
        self.assertEqual(other_client.post(reverse('events:api_browser_notified', args=[due_rem.pk])).status_code, 404)
        self.assertEqual(other_client.post(reverse('events:reminder_delete', args=[due_rem.pk])).status_code, 404)

        # Acknowledge via API clears unread count
        ack_resp = owner_client.post(reverse('events:api_acknowledge', args=[due_rem.pk]))
        self.assertEqual(ack_resp.status_code, 200)
        self.assertEqual(ack_resp.json()['unread_count'], 0)

    def test_http_reschedule_reminder_edit_cancel_and_push_api_roundtrip(self):
        import json
        client = Client()
        client.force_login(self.user)

        d1 = timezone.localdate() + timedelta(days=5)
        d2 = timezone.localdate() + timedelta(days=10)
        ev = EventService.create_event(
            user=self.user,
            title='Client Design Review',
            date=d1,
            time=time(14, 0),
            category='MEETING',
            reminder_offsets=[60],
        )
        rem = ev.reminders.get()

        # Reschedule via HTTP view
        r_resched = client.post(reverse('events:reschedule', args=[ev.pk]), {
            'new_date': d2.isoformat(),
            'new_time': '16:00',
            'reason': 'Client requested afternoon slot',
        })
        self.assertEqual(r_resched.status_code, 302)
        ev.refresh_from_db()
        self.assertEqual(ev.date, d2)
        self.assertEqual(ev.time, time(16, 0))

        # Edit reminder offset via HTTP view
        r_edit_rem = client.post(reverse('events:reminder_edit', args=[rem.pk]), {
            'offset_minutes': 30,
            'title': 'Prep Slides Reminder',
            'notes': 'Keep demo crisp',
        })
        self.assertEqual(r_edit_rem.status_code, 302)
        rem.refresh_from_db()
        self.assertEqual(rem.offset_minutes, 30)
        self.assertEqual(rem.title, 'Prep Slides Reminder')

        # Create standalone reminder -> reject strictly past date -> create future -> cancel -> push APIs
        yesterday = (timezone.localdate() - timedelta(days=1)).isoformat()
        r_past = client.post(reverse('events:reminder_create'), {
            'title': 'Past Typo Reminder',
            'scheduled_date': yesterday,
            'scheduled_time': '09:00',
        })
        self.assertEqual(r_past.status_code, 200)
        self.assertContains(r_past, 'Cannot schedule')

        r_stand = client.post(reverse('events:reminder_create'), {
            'title': 'Pay Electricity Bill',
            'scheduled_date': d2.isoformat(),
            'scheduled_time': '10:30',
        })
        self.assertEqual(r_stand.status_code, 302)
        stand_rem = EventReminder.objects.get(user=self.user, title='Pay Electricity Bill')
        self.assertEqual(client.post(reverse('events:reminder_cancel', args=[stand_rem.pk])).status_code, 302)
        stand_rem.refresh_from_db()
        self.assertEqual(stand_rem.status, 'CANCELLED')

        # Push subscribe / unsubscribe JSON endpoints
        with override_settings(
            VAPID_PUBLIC_KEY='', VAPID_PRIVATE_KEY='', VAPID_SUBJECT='', INTERNAL_CRON_TOKEN=''
        ):
            r_sub = client.post(
                reverse('events:api_push_subscribe'),
                data=json.dumps({
                    'endpoint': 'https://push.example/device-1',
                    'keys': {'p256dh': 'p256dh-val', 'auth': 'auth-val'},
                }),
                content_type='application/json',
            )
            self.assertEqual(r_sub.status_code, 200)
            self.assertTrue(r_sub.json()['subscription_id'])
            self.assertEqual(r_sub.json()['active_subscription_count'], 1)
            self.assertFalse(r_sub.json()['closed_browser_ready'])

            r_unsub = client.post(
                reverse('events:api_push_unsubscribe'),
                data=json.dumps({'endpoint': 'https://push.example/device-1'}),
                content_type='application/json',
            )
            self.assertEqual(r_unsub.status_code, 200)
            self.assertEqual(r_unsub.json()['deactivated'], 1)
            self.assertEqual(PushSubscription.objects.filter(user=self.user, is_active=True).count(), 0)

    def test_unified_events_workspace_tabs_redirects_and_isolation(self):
        from urllib.parse import parse_qs, urlparse

        other = self._create_user(email='events-tab-other@example.com', username='events_tab_other')
        future_date = timezone.localdate() + timedelta(days=2)
        owner_ev = EventService.create_event(
            user=self.user,
            title='Owner Board Review',
            date=future_date,
            priority='HIGH',
        )
        other_ev = EventService.create_event(
            user=other,
            title='Private Other Review',
            date=future_date,
            priority='HIGH',
        )

        owner_client = Client()
        owner_client.force_login(self.user)
        for tab in ('hub', 'all', 'list', 'invalid_tab'):
            resp = owner_client.get(reverse('events:dashboard'), {'tab': tab})
            self.assertEqual(resp.status_code, 200)
            self.assertContains(resp, 'class="workspace-tabs"')
            self.assertContains(resp, owner_ev.title)
            self.assertNotContains(resp, other_ev.title)

        redir = owner_client.get(reverse('events:list'), {'timeframe': 'upcoming', 'priority': 'HIGH'})
        self.assertEqual(redir.status_code, 302)
        parsed = urlparse(redir['Location'])
        self.assertEqual(parsed.path, reverse('events:dashboard'))
        qs = parse_qs(parsed.query)
        self.assertEqual(qs.get('tab'), ['all'])
        self.assertEqual(qs.get('timeframe'), ['upcoming'])
        self.assertEqual(qs.get('priority'), ['HIGH'])
        self.assertEqual(
            owner_client.get(reverse('events:list'), {'timeframe': 'upcoming', 'priority': 'HIGH'}, follow=True).status_code,
            200,
        )

        other_client = Client()
        other_client.force_login(other)
        for tab in ('hub', 'all'):
            other_resp = other_client.get(reverse('events:dashboard'), {'tab': tab})
            self.assertEqual(other_resp.status_code, 200)
            self.assertContains(other_resp, other_ev.title)
            self.assertNotContains(other_resp, owner_ev.title)

    def test_notifications_center_push_ui_gates_and_never_exposes_private_secrets(self):
        client = Client()
        client.force_login(self.user)

        # Unconfigured environment keeps Push button hidden & shows Unavailable Here
        with override_settings(
            VAPID_PUBLIC_KEY='', VAPID_PRIVATE_KEY='', VAPID_SUBJECT='', INTERNAL_CRON_TOKEN=''
        ):
            resp_unconf = client.get(reverse('events:notifications'))
            self.assertEqual(resp_unconf.status_code, 200)
            html_unconf = resp_unconf.content.decode('utf-8')
            self.assertIn('Unavailable Here', html_unconf)
            self.assertNotIn('nc-push-subscribe-btn', html_unconf)

        # Simulated configured environment renders subscribe/unsubscribe/test controls & public key ONLY
        self.user.settings.enable_browser_notifications = True
        self.user.settings.save(update_fields=['enable_browser_notifications'])
        with override_settings(
            VAPID_PUBLIC_KEY='BElFakePublicVapidKey123456',
            VAPID_PRIVATE_KEY='SUPER_SECRET_VAPID_PRIVATE_KEY_NEVER_LEAK',
            VAPID_SUBJECT='mailto:contact@example.com',
            INTERNAL_CRON_TOKEN='SUPER_SECRET_CRON_TOKEN_NEVER_LEAK',
        ), patch.dict('sys.modules', {'pywebpush': MagicMock()}):
            resp_conf = client.get(reverse('events:notifications'))
            self.assertEqual(resp_conf.status_code, 200)
            html_conf = resp_conf.content.decode('utf-8')
            self.assertIn('nc-push-subscribe-btn', html_conf)
            self.assertIn('nc-push-test-btn', html_conf)
            self.assertIn('nc-push-unsubscribe-btn', html_conf)
            self.assertIn('BElFakePublicVapidKey123456', html_conf)
            self.assertNotIn('SUPER_SECRET_VAPID_PRIVATE_KEY_NEVER_LEAK', html_conf)
            self.assertNotIn('SUPER_SECRET_CRON_TOKEN_NEVER_LEAK', html_conf)

    def test_vapid_pywebpush_delivery_temporary_failure_preserves_in_app_and_user_isolation(self):
        import json
        from config.logging_utils import redact_secrets

        # 1. Endpoint validation rejects insecure non-HTTPS URLs
        with self.assertRaises(ValidationError):
            PushDeliveryService.register_subscription(
                self.user, 'http://insecure.push.example/dev', 'p256dh-secret', 'auth-secret'
            )

        # 2. Local .env VAPID keypair + pywebpush installed status & secret redaction checks
        env = PushDeliveryService.get_environment_status()
        self.assertTrue(env['pywebpush_installed'])
        self.assertIn('vapid_subject_configured', env)
        masked = redact_secrets(
            'vapid_private_key=my_priv_secret internal_cron_token=tok123 p256dh=p256_sec auth=auth_sec Bearer abcdef12345'
        )
        self.assertNotIn('my_priv_secret', masked)
        self.assertNotIn('tok123', masked)
        self.assertNotIn('p256_sec', masked)
        self.assertNotIn('auth_sec', masked)
        self.assertNotIn('abcdef12345', masked)

        # 3. Real pywebpush call path tested via patched pywebpush.webpush + user isolation
        self.user.settings.enable_browser_notifications = True
        self.user.settings.save(update_fields=['enable_browser_notifications'])
        self.other.settings.enable_browser_notifications = True
        self.other.settings.save(update_fields=['enable_browser_notifications'])

        sub_owner = PushDeliveryService.register_subscription(
            self.user, 'https://fcm.googleapis.com/fcm/send/owner-token', 'owner-p256dh', 'owner-auth'
        )
        sub_other = PushDeliveryService.register_subscription(
            self.other, 'https://fcm.googleapis.com/fcm/send/other-token', 'other-p256dh', 'other-auth'
        )

        # Other user cannot deactivate owner subscription
        self.assertEqual(
            PushDeliveryService.deactivate_subscription(self.other, 'https://fcm.googleapis.com/fcm/send/owner-token'),
            0,
        )
        sub_owner.refresh_from_db()
        self.assertTrue(sub_owner.is_active)

        with override_settings(
            VAPID_PUBLIC_KEY='PublicKeyCheckOnly123',
            VAPID_PRIVATE_KEY='PrivateKeyCheckOnly123',
            VAPID_SUBJECT='mailto:contact@example.com',
            INTERNAL_CRON_TOKEN='CronTokenCheckOnly123',
        ), patch('pywebpush.webpush') as mock_webpush:
            mock_webpush.return_value = MagicMock(status_code=201)
            client = Client()
            client.force_login(self.user)
            r_test = client.post(reverse('events:api_push_test'), data='{}', content_type='application/json')
            self.assertEqual(r_test.status_code, 200)
            self.assertEqual(r_test.json()['sent'], 1)
            # Only owner endpoint was invoked (never other user's subscription)
            self.assertEqual(mock_webpush.call_count, 1)
            kwargs = mock_webpush.call_args.kwargs
            self.assertEqual(kwargs['subscription_info']['endpoint'], sub_owner.endpoint)
            self.assertEqual(kwargs['vapid_private_key'], 'PrivateKeyCheckOnly123')
            self.assertEqual(kwargs['vapid_claims']['sub'], 'mailto:contact@example.com')
            sent_payload = json.loads(kwargs['data'])
            self.assertIn('title', sent_payload)
            self.assertIn('body', sent_payload)
            self.assertEqual(sent_payload['url'], '/events/notifications/')
            self.assertNotIn('PrivateKeyCheckOnly123', r_test.content.decode('utf-8'))
            self.assertNotIn('CronTokenCheckOnly123', r_test.content.decode('utf-8'))

        # 4. Temporary push failure preserves in-app DISPATCHED status & increments retry_count safely
        now = timezone.now()
        due_dt = now - timedelta(minutes=2)
        local_due = due_dt.astimezone(IST)
        rem_temp = EventReminderService.create_standalone_reminder(
            user=self.user,
            title='Temp Failure Fallback Test',
            scheduled_date=local_due.date(),
            scheduled_time=local_due.time().replace(second=0, microsecond=0),
            reference_now=due_dt - timedelta(minutes=5),
        )
        EventReminder.objects.filter(pk=rem_temp.pk).update(scheduled_for=due_dt)

        def temp_fail_transport(sub, payload_json):
            return 503, 'Temporary outage with auth=leaked_secret_val'

        res_temp = EventReminderService.process_due_reminders(
            user=self.user, reference_now=now, send_push=True, transport=temp_fail_transport
        )
        self.assertEqual(len(res_temp['dispatched']), 1)
        self.assertEqual(res_temp['push_failed'], 1)
        rem_temp.refresh_from_db()
        sub_owner.refresh_from_db()
        self.assertEqual(rem_temp.status, 'DISPATCHED')  # In-app notification remains visible & unread!
        self.assertEqual(rem_temp.retry_count, 1)
        self.assertNotIn('leaked_secret_val', rem_temp.last_error)
        self.assertNotIn('leaked_secret_val', sub_owner.last_error)
        self.assertTrue(sub_owner.is_active)

        # Duplicate invocation does not re-dispatch or double-send push
        res_dup = EventReminderService.process_due_reminders(
            user=self.user, reference_now=now, send_push=True, transport=temp_fail_transport
        )
        self.assertEqual(res_dup['evaluated'], 0)
        self.assertEqual(res_dup['push_failed'], 0)

        # 404 stale endpoint also deactivates cleanly
        def not_found_transport(sub, payload_json):
            return 404, 'Not found'

        rem_temp2 = EventReminderService.create_standalone_reminder(
            user=self.user,
            title='404 Stale Deactivate Test',
            scheduled_date=(now + timedelta(minutes=10)).astimezone(IST).date(),
            scheduled_time=(now + timedelta(minutes=10)).astimezone(IST).time().replace(second=0, microsecond=0),
            reference_now=now,
        )
        res_404 = PushDeliveryService.send_push_for_reminder(rem_temp2, transport=not_found_transport)
        self.assertEqual(res_404['deactivated'], 1)
        sub_owner.refresh_from_db()
        self.assertFalse(sub_owner.is_active)
        sub_other.refresh_from_db()
        self.assertTrue(sub_other.is_active)

    def test_real_pywebpush_encryption_and_vapid_signing_with_local_keys(self):
        import base64
        import os
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from django.conf import settings as dj_settings
        from py_vapid import Vapid

        # Derive valid subscriber p256dh + auth keys using real EC P-256 math
        sub_key = ec.generate_private_key(ec.SECP256R1())
        pub_bytes = sub_key.public_key().public_bytes(
            serialization.Encoding.X962,
            serialization.PublicFormat.UncompressedPoint,
        )
        p256dh_b64 = base64.urlsafe_b64encode(pub_bytes).rstrip(b'=').decode('ascii')
        auth_b64 = base64.urlsafe_b64encode(os.urandom(16)).rstrip(b'=').decode('ascii')

        # Use configured .env VAPID keypair when available, or generate an EC P-256 test keypair
        vapid_priv = (getattr(dj_settings, 'VAPID_PRIVATE_KEY', '') or '').strip()
        vapid_pub = (getattr(dj_settings, 'VAPID_PUBLIC_KEY', '') or '').strip()
        if not (vapid_priv and vapid_pub):
            v = Vapid()
            v.generate_keys()
            priv_num = v.private_key.private_numbers().private_value.to_bytes(32, 'big')
            vapid_priv = base64.urlsafe_b64encode(priv_num).rstrip(b'=').decode('ascii')
            vapid_pub = base64.urlsafe_b64encode(
                v.public_key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
            ).rstrip(b'=').decode('ascii')

        self.user.settings.enable_browser_notifications = True
        self.user.settings.save(update_fields=['enable_browser_notifications'])
        PushDeliveryService.register_subscription(
            self.user, 'https://fcm.googleapis.com/fcm/send/crypto-verify', p256dh_b64, auth_b64
        )

        captured = {}

        def fake_requests_post(url, **kwargs):
            captured['url'] = url
            captured['headers'] = kwargs.get('headers', {})
            captured['data'] = kwargs.get('data', b'')
            resp = MagicMock()
            resp.status_code = 201
            resp.text = ''
            return resp

        with override_settings(
            DEBUG=True,
            VAPID_PUBLIC_KEY=vapid_pub,
            VAPID_PRIVATE_KEY=vapid_priv,
            VAPID_SUBJECT='',
        ), patch('requests.post', side_effect=fake_requests_post):
            res = PushDeliveryService.send_test_push(self.user)

        self.assertEqual(res['sent'], 1)
        self.assertEqual(res['failed'], 0)
        self.assertEqual(captured['url'], 'https://fcm.googleapis.com/fcm/send/crypto-verify')
        auth_hdr = captured['headers'].get('Authorization', '')
        self.assertTrue(auth_hdr.startswith('vapid t='))
        self.assertEqual(captured['headers'].get('Content-Encoding'), 'aes128gcm')
        self.assertIsInstance(captured['data'], (bytes, bytearray))
        self.assertGreater(len(captured['data']), 32)
