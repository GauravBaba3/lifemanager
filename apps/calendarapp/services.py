"""Read-only cross-module calendar aggregator and safe reschedule router."""

import calendar as stdlib_calendar
from datetime import date, timedelta

from django.core.exceptions import ValidationError
from django.db.models import Q
from django.urls import reverse

from apps.events.models import Event, EventReminder
from apps.events.services import EventService, add_months_anchored, add_years_anchored
from apps.finance.models import DebtRecord
from apps.finance.utils import get_user_first_day_of_week, get_week_bounds
from apps.habits.models import Habit, HabitLog, HabitRescheduleLog, HabitScheduleRule
from apps.habits.services import HabitService, get_user_timezone, get_user_today
from apps.journal.models import JournalEntry
from apps.study.models import StudySchedule
from apps.study.services import StudyService
from apps.tasks.models import Task
from apps.tasks.services import TaskService


SOURCE_DEFS = {
    'tasks': {'label': 'Tasks', 'color': 'var(--color-accent-slate)'},
    'habits': {'label': 'Habits', 'color': 'var(--color-success)'},
    'events': {'label': 'Events & Reminders', 'color': 'var(--color-warning)'},
    'study': {'label': 'Study', 'color': '#2B6CB0'},
    'journal': {'label': 'Journal', 'color': '#6B5B95'},
    'finance': {'label': 'Finance Due', 'color': 'var(--color-danger)'},
}

DEFAULT_SOURCES = ('tasks', 'habits', 'events', 'study', 'journal', 'finance')


def _shift_month(anchor_date, delta_months):
    total_months = (anchor_date.year * 12 + (anchor_date.month - 1)) + delta_months
    year, month_idx = divmod(total_months, 12)
    month = month_idx + 1
    max_day = stdlib_calendar.monthrange(year, month)[1]
    return date(year, month, min(anchor_date.day, max_day))


def _expand_event_dates_in_range(event, start_date, end_date):
    """Yield unique active calendar dates inside [start_date, end_date] for an Event."""
    if not event.is_recurring or event.recurrence_type == 'NONE' or event.status != 'UPCOMING':
        span_end = event.end_date or event.date
        eff_start = max(start_date, event.date)
        eff_end = min(end_date, span_end)
        curr = eff_start
        while curr <= eff_end:
            yield curr
            curr += timedelta(days=1)
        return

    rec_limit = min(end_date, event.recurrence_end_date) if event.recurrence_end_date else end_date
    if rec_limit < start_date or event.date > rec_limit:
        return

    seen = set()
    if event.recurrence_type == 'WEEKLY':
        weeks = max(0, (start_date - event.date).days // 7)
        curr = event.date + timedelta(days=weeks * 7)
        while curr < start_date:
            curr += timedelta(days=7)
        while curr <= rec_limit:
            if curr not in seen:
                seen.add(curr)
                yield curr
            curr += timedelta(days=7)
    elif event.recurrence_type == 'MONTHLY':
        step = max(0, (start_date.year - event.date.year) * 12 + (start_date.month - event.date.month) - 1)
        while True:
            curr = add_months_anchored(event.date, step)
            if curr > rec_limit:
                break
            if curr >= start_date and curr not in seen:
                seen.add(curr)
                yield curr
            step += 1
    elif event.recurrence_type == 'YEARLY':
        step = max(0, start_date.year - event.date.year - 1)
        while True:
            curr = add_years_anchored(event.date, step)
            if curr > rec_limit:
                break
            if curr >= start_date and curr not in seen:
                seen.add(curr)
                yield curr
            step += 1


class UnifiedCalendarService:
    """Aggregates existing module records cleanly into unified calendar windows without duplication."""

    @classmethod
    def get_view_window(cls, user, view_mode, anchor_date=None):
        user_today = get_user_today(user)
        anchor = anchor_date or user_today
        first_dow = get_user_first_day_of_week(user)

        if view_mode == 'month':
            month_start = anchor.replace(day=1)
            last_day = stdlib_calendar.monthrange(anchor.year, anchor.month)[1]
            month_end = anchor.replace(day=last_day)
            grid_start = month_start - timedelta(days=(month_start.weekday() - first_dow) % 7)
            grid_end = month_end + timedelta(days=(first_dow + 6 - month_end.weekday()) % 7)
            return {
                'view_mode': 'month',
                'anchor': anchor,
                'today': user_today,
                'first_dow': first_dow,
                'period_start': month_start,
                'period_end': month_end,
                'fetch_start': grid_start,
                'fetch_end': grid_end,
                'prev_date': _shift_month(anchor, -1),
                'next_date': _shift_month(anchor, 1),
                'title': anchor.strftime('%B %Y'),
            }

        if view_mode == 'week':
            w_start, w_end = get_week_bounds(anchor, first_dow)
            return {
                'view_mode': 'week',
                'anchor': anchor,
                'today': user_today,
                'first_dow': first_dow,
                'period_start': w_start,
                'period_end': w_end,
                'fetch_start': w_start,
                'fetch_end': w_end,
                'prev_date': anchor - timedelta(days=7),
                'next_date': anchor + timedelta(days=7),
                'title': f"{w_start.strftime('%b %d')} – {w_end.strftime('%b %d, %Y')}",
            }

        if view_mode == 'day':
            return {
                'view_mode': 'day',
                'anchor': anchor,
                'today': user_today,
                'first_dow': first_dow,
                'period_start': anchor,
                'period_end': anchor,
                'fetch_start': anchor,
                'fetch_end': anchor,
                'prev_date': anchor - timedelta(days=1),
                'next_date': anchor + timedelta(days=1),
                'title': anchor.strftime('%A, %d %B %Y'),
            }

        # Agenda view: 30-day lookahead starting at anchor
        ag_end = anchor + timedelta(days=29)
        return {
            'view_mode': 'agenda',
            'anchor': anchor,
            'today': user_today,
            'first_dow': first_dow,
            'period_start': anchor,
            'period_end': ag_end,
            'fetch_start': anchor,
            'fetch_end': ag_end,
            'prev_date': anchor - timedelta(days=30),
            'next_date': anchor + timedelta(days=30),
            'title': f"Agenda: {anchor.strftime('%d %b')} – {ag_end.strftime('%d %b %Y')}",
        }

    @classmethod
    def get_items_for_range(cls, user, start_date, end_date, sources=None, record_type=None):
        active_sources = set(sources) if sources else set(DEFAULT_SOURCES)
        user_tz = get_user_timezone(user)
        items = []

        # 1. Tasks with due_date
        if 'tasks' in active_sources:
            tasks = (
                Task.objects.filter(user=user, is_deleted=False, due_date__range=(start_date, end_date))
                .prefetch_related('tags')
            )
            for t in tasks:
                first_tag = next((tag for tag in t.tags.all() if not tag.is_deleted), None)
                items.append({
                    'id': str(t.pk),
                    'source_module': 'tasks',
                    'source_label': 'Task',
                    'record_type': 'task',
                    'title': t.title,
                    'date': t.due_date,
                    'start_time': None,
                    'end_time': None,
                    'is_all_day': True,
                    'status': t.status,
                    'status_label': t.get_status_display(),
                    'priority': t.priority,
                    'color': first_tag.color if first_tag else SOURCE_DEFS['tasks']['color'],
                    'detail_url': reverse('tasks:detail', args=[t.pk]),
                    'can_reschedule': True,
                    'reschedule_kind': 'task',
                    'subtitle': f"Due ({t.get_priority_display()})",
                })

        # 3. Habits scheduled in window (prefetched to avoid N+1 across 42-day grids)
        if 'habits' in active_sources:
            habits = list(
                Habit.objects.filter(
                    user=user,
                    is_deleted=False,
                    is_archived=False,
                    start_date__lte=end_date,
                )
                .filter(Q(end_date__isnull=True) | Q(end_date__gte=start_date))
                .prefetch_related('tags')
            )
            if habits:
                habit_ids = [h.pk for h in habits]
                rules_by_habit = {hid: [] for hid in habit_ids}
                for rule in HabitScheduleRule.objects.filter(habit_id__in=habit_ids):
                    rules_by_habit[rule.habit_id].append(rule)

                logs_map = {
                    (l.habit_id, l.date): l
                    for l in HabitLog.objects.filter(habit_id__in=habit_ids, date__range=(start_date, end_date))
                }
                resched_in_map = {hid: set() for hid in habit_ids}
                for hid, dt in HabitRescheduleLog.objects.filter(
                    habit_id__in=habit_ids, rescheduled_to_date__range=(start_date, end_date), is_active=True
                ).values_list('habit_id', 'rescheduled_to_date'):
                    resched_in_map[hid].add(dt)

                curr = start_date
                while curr <= end_date:
                    for h in habits:
                        day_log = logs_map.get((h.pk, curr))
                        if HabitService.is_scheduled_on_date(
                            h,
                            curr,
                            rules_list=rules_by_habit.get(h.pk, []),
                            log=day_log,
                            rescheduled_in_dates=resched_in_map.get(h.pk, set()),
                        ):
                            is_done = day_log is not None and day_log.status == 'COMPLETED'
                            is_skipped = day_log is not None and day_log.status == 'SKIPPED'
                            status_code = 'COMPLETED' if is_done else ('SKIPPED' if is_skipped else 'SCHEDULED')
                            status_txt = 'Completed' if is_done else ('Skipped' if is_skipped else 'Scheduled')
                            first_tag = next((tag for tag in h.tags.all() if not tag.is_deleted), None)
                            items.append({
                                'id': str(h.pk),
                                'source_module': 'habits',
                                'source_label': 'Habit',
                                'record_type': 'habit',
                                'title': h.title,
                                'date': curr,
                                'start_time': None,
                                'end_time': None,
                                'is_all_day': True,
                                'status': status_code,
                                'status_label': status_txt,
                                'priority': '',
                                'color': first_tag.color if first_tag else SOURCE_DEFS['habits']['color'],
                                'detail_url': reverse('habits:detail', args=[h.pk]),
                                'can_reschedule': False,
                                'reschedule_kind': '',
                                'subtitle': h.get_frequency_display(),
                            })
                    curr += timedelta(days=1)

        # 4. Events & Standalone Reminders
        if 'events' in active_sources:
            events_qs = Event.objects.filter(user=user, is_deleted=False, date__lte=end_date)
            for ev in events_qs:
                for occ_date in _expand_event_dates_in_range(ev, start_date, end_date):
                    is_projected = ev.is_recurring and occ_date != ev.date
                    items.append({
                        'id': str(ev.pk),
                        'source_module': 'events',
                        'source_label': ev.get_category_display(),
                        'record_type': 'event',
                        'title': ev.title,
                        'date': occ_date,
                        'start_time': ev.time,
                        'end_time': ev.end_time,
                        'is_all_day': ev.time is None,
                        'status': ev.status,
                        'status_label': ev.get_status_display(),
                        'priority': ev.priority,
                        'color': ev.category_color,
                        'detail_url': reverse('events:detail', args=[ev.pk]),
                        'can_reschedule': not is_projected,
                        'reschedule_kind': 'event' if not is_projected else '',
                        'subtitle': ev.time.strftime('%H:%M') if ev.time else 'All Day',
                    })

            # Standalone EventReminders whose user-timezone local date falls inside [start_date, end_date]
            from apps.events.services import local_date_time_to_utc
            from datetime import time as dt_time
            utc_start = local_date_time_to_utc(start_date - timedelta(days=1), dt_time(0, 0), user_tz)
            utc_end = local_date_time_to_utc(end_date + timedelta(days=1), dt_time(23, 59), user_tz)
            reminders = EventReminder.objects.filter(
                user=user,
                is_deleted=False,
                event__isnull=True,
                scheduled_for__range=(utc_start, utc_end),
            ).exclude(status='CANCELLED')
            for rem in reminders:
                local_dt = rem.scheduled_for.astimezone(user_tz)
                local_d = local_dt.date()
                if start_date <= local_d <= end_date:
                    items.append({
                        'id': str(rem.pk),
                        'source_module': 'events',
                        'source_label': 'Reminder',
                        'record_type': 'reminder',
                        'title': rem.display_title,
                        'date': local_d,
                        'start_time': local_dt.time().replace(second=0, microsecond=0),
                        'end_time': None,
                        'is_all_day': False,
                        'status': rem.status,
                        'status_label': rem.get_status_display(),
                        'priority': '',
                        'color': SOURCE_DEFS['events']['color'],
                        'detail_url': reverse('events:notifications'),
                        'can_reschedule': False,
                        'reschedule_kind': '',
                        'subtitle': local_dt.strftime('%H:%M'),
                    })

        # 5. Study Schedules
        if 'study' in active_sources:
            study_qs = (
                StudySchedule.objects.filter(
                    user=user,
                    is_deleted=False,
                    scheduled_date__range=(start_date, end_date),
                )
                .select_related('subject', 'topic')
            )
            for s in study_qs:
                title = s.effective_subject_name
                if s.effective_topic_name:
                    title = f"{title}: {s.effective_topic_name}"
                items.append({
                    'id': str(s.pk),
                    'source_module': 'study',
                    'source_label': 'Study Session',
                    'record_type': 'study',
                    'title': title,
                    'date': s.scheduled_date,
                    'start_time': s.start_time,
                    'end_time': s.end_time,
                    'is_all_day': s.start_time is None,
                    'status': 'COMPLETED' if s.is_completed else 'SCHEDULED',
                    'status_label': 'Completed' if s.is_completed else 'Planned',
                    'priority': '',
                    'color': s.effective_subject_color or SOURCE_DEFS['study']['color'],
                    'detail_url': f"{reverse('study:planner')}?date={s.scheduled_date.isoformat()}",
                    'can_reschedule': True,
                    'reschedule_kind': 'study',
                    'subtitle': s.formatted_allocated,
                })

        # 6. Journal Entries
        if 'journal' in active_sources:
            entries = JournalEntry.objects.filter(user=user, is_deleted=False, date__range=(start_date, end_date))
            for entry in entries:
                items.append({
                    'id': str(entry.pk),
                    'source_module': 'journal',
                    'source_label': 'Journal',
                    'record_type': 'journal',
                    'title': entry.display_label,
                    'date': entry.date,
                    'start_time': None,
                    'end_time': None,
                    'is_all_day': True,
                    'status': 'COMPLETED',
                    'status_label': 'Recorded',
                    'priority': '',
                    'color': SOURCE_DEFS['journal']['color'],
                    'detail_url': reverse('journal:detail', args=[entry.pk]),
                    'can_reschedule': False,
                    'reschedule_kind': '',
                    'subtitle': ", ".join(entry.filled_section_names[:2]) or 'Reflection',
                })

        # 7. Finance Debt Due Dates
        if 'finance' in active_sources:
            debts = DebtRecord.objects.filter(
                user=user,
                is_deleted=False,
                status__in=['UNPAID', 'PARTIALLY_PAID'],
                due_date__range=(start_date, end_date),
            )
            for debt in debts:
                items.append({
                    'id': str(debt.pk),
                    'source_module': 'finance',
                    'source_label': debt.get_debt_type_display(),
                    'record_type': 'finance_due',
                    'title': f"{debt.person_name} ({debt.formatted_outstanding})",
                    'date': debt.due_date,
                    'start_time': None,
                    'end_time': None,
                    'is_all_day': True,
                    'status': debt.status,
                    'status_label': debt.get_status_display(),
                    'priority': '',
                    'color': SOURCE_DEFS['finance']['color'],
                    'detail_url': reverse('finance:debt_detail', args=[debt.pk]),
                    'can_reschedule': False,
                    'reschedule_kind': '',
                    'subtitle': 'Due Date',
                })

        if record_type and record_type != 'all':
            items = [i for i in items if i['record_type'] == record_type]

        # Deterministic chronological sort: date -> all-day/time -> source -> title
        items.sort(
            key=lambda x: (
                x['date'],
                0 if x['is_all_day'] else 1,
                x['start_time'].strftime('%H:%M') if x['start_time'] else '00:00',
                x['source_module'],
                x['title'].lower(),
            )
        )
        return items

    @classmethod
    def build_month_grid(cls, window, items_by_date):
        first_dow = window['first_dow']
        weekday_names = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun']
        ordered_headers = [weekday_names[(first_dow + i) % 7] for i in range(7)]

        weeks = []
        curr = window['fetch_start']
        target_month = window['anchor'].month
        today = window['today']
        while curr <= window['fetch_end']:
            week_cells = []
            for _ in range(7):
                day_items = items_by_date.get(curr, [])
                week_cells.append({
                    'date': curr,
                    'is_current_month': curr.month == target_month,
                    'is_today': curr == today,
                    'is_selected': curr == window['anchor'],
                    'items': day_items,
                    'overflow_count': max(0, len(day_items) - 3),
                })
                curr += timedelta(days=1)
            weeks.append(week_cells)
        return ordered_headers, weeks

    @classmethod
    def reschedule_item(cls, user, kind, record_id, new_date, reason=''):
        """Safely delegate calendar reschedule mutations strictly to the source module service."""
        if not user or not user.is_authenticated:
            raise PermissionError("Authentication is required.")

        if kind == 'task':
            task = Task.objects.filter(pk=record_id, user=user, is_deleted=False).first()
            if not task:
                return None
            return TaskService.update_task(user, task, {'due_date': new_date})

        if kind == 'event':
            event = Event.objects.filter(pk=record_id, user=user, is_deleted=False).first()
            if not event:
                return None
            return EventService.reschedule_event(user, event, new_date=new_date, reason=reason or 'Rescheduled via Calendar')

        if kind == 'study':
            sched = StudySchedule.objects.filter(pk=record_id, user=user, is_deleted=False).first()
            if not sched:
                return None
            return StudyService.update_schedule(user, sched, scheduled_date=new_date)

        raise ValidationError("Selected calendar item cannot be rescheduled inline.")

    @classmethod
    def get_today_agenda(cls, user):
        """
        Unified daily focus view replacing the retired Daily Planner:
        aggregates overdue/due/repeating tasks, habits due today, events & reminders,
        study sessions, and today's journal check-in for the authenticated user.
        """
        today = get_user_today(user)
        HabitService.sync_missed_occurrences(user)

        overdue_tasks = list(
            Task.objects.filter(user=user, is_deleted=False, due_date__lt=today)
            .exclude(status='COMPLETED')
            .prefetch_related('tags')
            .order_by('due_date', 'priority', 'title')
        )
        today_tasks = list(
            Task.objects.filter(user=user, is_deleted=False, due_date=today)
            .prefetch_related('tags')
            .order_by('status', 'priority', 'order', 'title')
        )
        repeating_backlog = list(
            Task.objects.filter(user=user, is_deleted=False, due_date__isnull=True)
            .exclude(repeat_frequency='NONE')
            .exclude(status='COMPLETED')
            .prefetch_related('tags')
            .order_by('priority', 'title')[:10]
        )

        habits = list(
            Habit.objects.filter(user=user, is_deleted=False, is_archived=False)
            .prefetch_related('tags')
            .order_by('title')
        )
        habit_cards = []
        if habits:
            habit_ids = [h.pk for h in habits]
            rules_by_habit = {hid: [] for hid in habit_ids}
            for rule in HabitScheduleRule.objects.filter(habit_id__in=habit_ids):
                rules_by_habit[rule.habit_id].append(rule)
            logs_by_habit = {
                l.habit_id: l for l in HabitLog.objects.filter(habit_id__in=habit_ids, date=today)
            }
            resched_ids = set(
                HabitRescheduleLog.objects.filter(
                    habit_id__in=habit_ids, rescheduled_to_date=today, is_active=True
                ).values_list('habit_id', flat=True)
            )
            for h in habits:
                log = logs_by_habit.get(h.pk)
                if HabitService.is_scheduled_on_date(
                    h,
                    today,
                    rules_list=rules_by_habit.get(h.pk, []),
                    log=log,
                    rescheduled_in_dates={today} if h.pk in resched_ids else set(),
                ):
                    day_status = HabitService.get_occurrence_status_for_date(
                        h, today, log=log, rules_list=rules_by_habit.get(h.pk, []),
                        rescheduled_in_dates={today} if h.pk in resched_ids else set(),
                    )
                    habit_cards.append({
                        'habit': h,
                        'log': log,
                        'status': day_status,
                    })

        timeline_items = cls.get_items_for_range(
            user, today, today, sources=['events', 'study', 'finance']
        )
        today_events = [i for i in timeline_items if i['source_module'] == 'events']
        today_study = [i for i in timeline_items if i['source_module'] == 'study']
        today_finance = [i for i in timeline_items if i['source_module'] == 'finance']
        today_journal = JournalEntry.objects.filter(user=user, is_deleted=False, date=today).first()

        tasks_done = sum(1 for t in today_tasks if t.status == 'COMPLETED')
        habits_done = sum(1 for c in habit_cards if c['status'] == 'COMPLETED')

        return {
            'today': today,
            'overdue_tasks': overdue_tasks,
            'today_tasks': today_tasks,
            'repeating_backlog': repeating_backlog,
            'habit_cards': habit_cards,
            'today_events': today_events,
            'today_study': today_study,
            'today_finance': today_finance,
            'today_journal': today_journal,
            'schedule_count': len(today_events) + len(today_study) + len(today_finance),
            'tasks_done': tasks_done,
            'tasks_total': len(today_tasks),
            'habits_done': habits_done,
            'habits_total': len(habit_cards),
        }
