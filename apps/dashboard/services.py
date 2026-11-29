"""Customizable per-user dashboard layout service and cross-module widget aggregator."""

from datetime import time, timedelta

from django.core.exceptions import ValidationError
from django.db import transaction
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from apps.calendarapp.services import UnifiedCalendarService
from apps.common.services import ActivityLogger
from apps.events.models import Event, EventReminder
from apps.events.services import get_effective_occurrence_date
from apps.finance.services import FinanceService
from apps.finance.utils import get_user_first_day_of_week, get_week_bounds
from apps.goals.services import GoalService
from apps.habits.services import HabitService, get_user_timezone, get_user_today
from apps.ideas.models import Idea
from apps.journal.models import JournalEntry
from apps.journal.services import JournalService
from apps.notes.models import Note
from apps.study.models import StudySchedule
from apps.study.services import StudyService
from apps.tasks.models import Task
from apps.time_tracking.models import TimerSession
from apps.time_tracking.services import TimeTrackingService

from .models import DashboardLayout


ALLOWED_WIDTHS = (6, 12)

WIDGET_REGISTRY = (
    {
        'key': 'routines_today',
        'title': "Today's Routine",
        'subtitle': 'Scheduled daily activities',
        'default_width': 6,
        'default_visible': True,
        'url_name': 'routines:planner',
        'cta_label': 'Open Planner',
    },
    {
        'key': 'tasks_pending',
        'title': 'Pending Tasks',
        'subtitle': 'Open and overdue work items',
        'default_width': 6,
        'default_visible': True,
        'url_name': 'tasks:list',
        'cta_label': 'All Tasks',
    },
    {
        'key': 'habits_today',
        'title': "Today's Habits",
        'subtitle': 'Daily habit check-ins & streaks',
        'default_width': 6,
        'default_visible': True,
        'url_name': 'habits:list',
        'cta_label': 'Manage Habits',
    },
    {
        'key': 'events_upcoming',
        'title': 'Upcoming Events & Reminders',
        'subtitle': 'Next 7 days schedule & pending alerts',
        'default_width': 6,
        'default_visible': True,
        'url_name': 'events:dashboard',
        'cta_label': 'Events Hub',
    },
    {
        'key': 'goals_active',
        'title': 'Active Goals',
        'subtitle': 'Target milestones & average progress',
        'default_width': 6,
        'default_visible': True,
        'url_name': 'goals:list',
        'cta_label': 'View Goals',
    },
    {
        'key': 'time_tracking_summary',
        'title': 'Time Tracked',
        'subtitle': 'Today & weekly net focus duration',
        'default_width': 6,
        'default_visible': True,
        'url_name': 'time_tracking:workspace',
        'cta_label': 'Timer Studio',
    },
    {
        'key': 'calendar_preview',
        'title': '7-Day Calendar Preview',
        'subtitle': 'Unified cross-module timeline',
        'default_width': 12,
        'default_visible': True,
        'url_name': 'calendarapp:view',
        'cta_label': 'Unified Calendar',
    },
    {
        'key': 'study_hours',
        'title': 'Study Progress',
        'subtitle': 'Logged hours & today study blocks',
        'default_width': 6,
        'default_visible': True,
        'url_name': 'study:dashboard',
        'cta_label': 'Study Console',
    },
    {
        'key': 'finance_summary',
        'title': 'Finance Pulse',
        'subtitle': 'Month-to-date cash flow, savings & debt',
        'default_width': 6,
        'default_visible': True,
        'url_name': 'finance:dashboard',
        'cta_label': 'Finance Ledger',
    },
    {
        'key': 'notes_recent',
        'title': 'Pinned & Recent Notes',
        'subtitle': 'Quick access to captured notes',
        'default_width': 6,
        'default_visible': True,
        'url_name': 'notes:list',
        'cta_label': 'All Notes',
    },
    {
        'key': 'ideas_progress',
        'title': 'Ideas Pipeline',
        'subtitle': 'Concepts across review stages',
        'default_width': 6,
        'default_visible': True,
        'url_name': 'ideas:pipeline',
        'cta_label': 'Ideas Board',
    },
    {
        'key': 'journal_snapshot',
        'title': 'Journal Reflections',
        'subtitle': 'Monthly consistency & recent logs',
        'default_width': 6,
        'default_visible': True,
        'url_name': 'journal:list',
        'cta_label': 'Open Journal',
    },
    {
        'key': 'steps_progress',
        'title': 'Steps & Walking Status',
        'subtitle': 'Hardware calibration & physical profile defaults',
        'default_width': 12,
        'default_visible': True,
        'url_name': 'steps:prototype',
        'cta_label': 'Open Sensor Prototype',
    },
)

WIDGET_MAP = {item['key']: item for item in WIDGET_REGISTRY}


class DashboardService:
    """Manages per-user dashboard layout persistence and read-only widget summaries."""

    @classmethod
    def build_default_layout_config(cls):
        return {
            'version': 1,
            'widgets': [
                {
                    'key': item['key'],
                    'visible': item['default_visible'],
                    'width': item['default_width'],
                    'order': idx,
                }
                for idx, item in enumerate(WIDGET_REGISTRY)
            ],
        }

    @classmethod
    def validate_and_normalize_layout(cls, raw_payload):
        if not isinstance(raw_payload, dict):
            raise ValidationError(_("Dashboard layout payload must be a JSON object."))

        raw_widgets = raw_payload.get('widgets')
        if not isinstance(raw_widgets, list) or not raw_widgets:
            raise ValidationError(_("Dashboard layout must include a non-empty 'widgets' list."))

        seen_keys = set()
        parsed_entries = []
        for idx, entry in enumerate(raw_widgets):
            if not isinstance(entry, dict):
                raise ValidationError(_("Each widget configuration entry must be an object."))

            key = entry.get('key')
            if not isinstance(key, str) or key not in WIDGET_MAP:
                raise ValidationError(_("Unknown widget key: %(key)s") % {'key': key})
            if key in seen_keys:
                raise ValidationError(_("Duplicate widget key in layout: %(key)s") % {'key': key})
            seen_keys.add(key)

            visible = entry.get('visible', True)
            if not isinstance(visible, bool):
                raise ValidationError(_("Widget 'visible' flag must be a boolean."))

            width = entry.get('width', WIDGET_MAP[key]['default_width'])
            if type(width) is not int or width not in ALLOWED_WIDTHS:
                raise ValidationError(_("Widget width must be 6 or 12 grid columns."))

            order = entry.get('order', idx)
            if type(order) is not int or order < 0:
                raise ValidationError(_("Widget order must be a non-negative integer."))

            parsed_entries.append((order, idx, {
                'key': key,
                'visible': visible,
                'width': width,
            }))

        parsed_entries.sort(key=lambda pair: (pair[0], pair[1]))
        normalized_widgets = []
        for idx, (_ord, _pos, item) in enumerate(parsed_entries):
            normalized_widgets.append({
                'key': item['key'],
                'visible': item['visible'],
                'width': item['width'],
                'order': idx,
            })

        # Append any registry widgets added in newer versions without losing user order.
        for defn in WIDGET_REGISTRY:
            if defn['key'] not in seen_keys:
                normalized_widgets.append({
                    'key': defn['key'],
                    'visible': defn['default_visible'],
                    'width': defn['default_width'],
                    'order': len(normalized_widgets),
                })

        return {'version': 1, 'widgets': normalized_widgets}

    @classmethod
    def get_layout_for_user(cls, user):
        obj = DashboardLayout.objects.filter(user=user).first()
        if not obj or not obj.layout_config:
            return cls.build_default_layout_config(), False
        try:
            normalized = cls.validate_and_normalize_layout(obj.layout_config)
            return normalized, True
        except ValidationError:
            return cls.build_default_layout_config(), False

    @classmethod
    @transaction.atomic
    def save_layout(cls, user, raw_payload):
        normalized = cls.validate_and_normalize_layout(raw_payload)
        obj, created = DashboardLayout.objects.get_or_create(
            user=user,
            defaults={'layout_config': normalized},
        )
        if not created:
            obj.layout_config = normalized
            obj.save()

        visible_count = sum(1 for w in normalized['widgets'] if w['visible'])
        ActivityLogger.log(
            user=user,
            action='CREATE' if created else 'UPDATE',
            module_name='Dashboard',
            record_id=obj.pk,
            record_title='Dashboard Layout',
            changes={
                'visible_widgets': visible_count,
                'total_widgets': len(normalized['widgets']),
            },
        )
        return normalized

    @classmethod
    @transaction.atomic
    def reset_layout(cls, user):
        default_cfg = cls.build_default_layout_config()
        obj, created = DashboardLayout.objects.get_or_create(
            user=user,
            defaults={'layout_config': default_cfg},
        )
        if not created:
            obj.layout_config = default_cfg
            obj.save()

        ActivityLogger.log(
            user=user,
            action='UPDATE',
            module_name='Dashboard',
            record_id=obj.pk,
            record_title='Dashboard Layout Reset',
            changes={'reset_to_defaults': True},
        )
        return default_cfg

    @classmethod
    def build_widget_data(cls, user):
        today = get_user_today(user)
        user_tz = get_user_timezone(user)
        horizon_end = today + timedelta(days=6)
        first_dow = get_user_first_day_of_week(user)
        week_start, week_end = get_week_bounds(today, first_dow)
        month_start = today.replace(day=1)

        # Single read-only cross-module calendar query feeds both Today's Routine & 7-Day Preview
        all_window_items = UnifiedCalendarService.get_items_for_range(user, today, horizon_end)
        routine_today_items = [
            item for item in all_window_items
            if item['date'] == today and item['source_module'] == 'routines'
        ]
        routines_completed = sum(1 for i in routine_today_items if i['status'] == 'COMPLETED')

        # Pending & overdue tasks
        open_tasks_qs = Task.objects.filter(
            user=user,
            is_deleted=False,
            status__in=('PENDING', 'IN_PROGRESS'),
        ).select_related('category')
        pending_tasks_count = open_tasks_qs.count()
        overdue_tasks_count = open_tasks_qs.filter(due_date__lt=today).count()
        high_priority_tasks_count = open_tasks_qs.filter(priority='HIGH').count()
        top_tasks = list(open_tasks_qs.order_by('due_date', 'priority', 'title')[:5])

        # Habits & Goals widget payloads from authoritative services
        habits_data = HabitService.get_dashboard_widget_data(user)
        goals_data = GoalService.get_dashboard_widget_data(user)

        # Events (next 7 days including recurring projection) & active/unread reminders
        upcoming_events = []
        for ev in Event.objects.filter(user=user, is_deleted=False, status='UPCOMING'):
            eff_date = get_effective_occurrence_date(ev, today)
            if today <= eff_date <= horizon_end:
                upcoming_events.append({
                    'id': str(ev.pk),
                    'title': ev.title,
                    'date': eff_date,
                    'time': ev.time,
                    'category_label': ev.get_category_display(),
                    'url': reverse('events:detail', args=[ev.pk]),
                })
        upcoming_events.sort(key=lambda e: (e['date'], e['time'] or time.min, e['title']))

        unread_or_pending_reminders = list(
            EventReminder.objects.filter(
                user=user,
                is_deleted=False,
                status__in=('DISPATCHED', 'PENDING'),
            )
            .select_related('event')
            .order_by('scheduled_for')[:5]
        )
        for rem in unread_or_pending_reminders:
            rem.local_dt = rem.scheduled_for.astimezone(user_tz)

        # Time Tracking
        time_daily = TimeTrackingService.get_daily_analytics(user, today)
        time_weekly = TimeTrackingService.get_weekly_analytics(user, today)
        active_timer = TimerSession.objects.filter(
            user=user, status__in=('RUNNING', 'PAUSED')
        ).select_related('task', 'activity', 'study_subject').first()

        # Study Progress
        study_week = StudyService.get_study_hours_analytics(user, week_start, week_end)
        study_month = StudyService.get_study_hours_analytics(user, month_start, today)
        today_study_blocks = list(
            StudySchedule.objects.filter(
                user=user, is_deleted=False, scheduled_date=today
            ).select_related('subject').order_by('is_completed', 'start_time')[:4]
        )

        # Finance Pulse (month-to-date)
        finance_mtd = FinanceService.get_financial_analytics(user, month_start, today)

        # Notes & Journal
        notes_qs = Note.objects.filter(user=user, is_deleted=False).select_related('category')
        notes_total = notes_qs.count()
        notes_pinned_count = notes_qs.filter(is_pinned=True).count()
        recent_notes = list(notes_qs.order_by('-is_pinned', '-updated_at')[:5])

        journal_metrics = JournalService.get_summary_metrics(user, today)
        recent_journals = list(JournalEntry.objects.filter(user=user, is_deleted=False)[:2])

        # Ideas Pipeline stage breakdown
        ideas_qs = Idea.objects.filter(user=user, is_deleted=False)
        stage_counts = {code: 0 for code, _label in Idea.STATUS_CHOICES}
        for code in ideas_qs.values_list('status', flat=True):
            if code in stage_counts:
                stage_counts[code] += 1
        idea_stages = [
            {'code': code, 'label': str(label), 'count': stage_counts[code]}
            for code, label in Idea.STATUS_CHOICES
        ]
        featured_ideas = list(ideas_qs.order_by('-is_pinned', '-updated_at')[:4])

        # Steps hardware gate & physical defaults (honest M1 status; zero fabricated steps)
        profile = getattr(user, 'profile', None)
        settings_obj = getattr(user, 'settings', None)
        steps_info = {
            'gate_status': 'Hardware Validation Pending (Milestone 1 Prototype)',
            'stride_length_cm': float(profile.stride_length_cm) if (profile and profile.stride_length_cm) else 76.2,
            'body_weight_kg': float(profile.body_weight_kg) if (profile and profile.body_weight_kg is not None) else None,
            'wake_lock_default': bool(settings_obj and settings_obj.enable_wake_lock_default),
        }

        return {
            'today': today,
            'month_start': month_start,
            'week_start': week_start,
            'week_end': week_end,
            'routines_today': {
                'total': len(routine_today_items),
                'completed': routines_completed,
                'items': routine_today_items[:5],
            },
            'tasks_pending': {
                'pending_count': pending_tasks_count,
                'overdue_count': overdue_tasks_count,
                'high_priority_count': high_priority_tasks_count,
                'items': top_tasks,
            },
            'habits_today': habits_data,
            'events_upcoming': {
                'events': upcoming_events[:4],
                'events_count': len(upcoming_events),
                'reminders': unread_or_pending_reminders,
                'unread_count': EventReminder.objects.filter(
                    user=user, is_deleted=False, status='DISPATCHED'
                ).count(),
            },
            'goals_active': goals_data,
            'time_tracking_summary': {
                'daily': time_daily,
                'weekly': time_weekly,
                'active_timer': active_timer,
            },
            'calendar_preview': {
                'today_count': sum(1 for i in all_window_items if i['date'] == today),
                'week_count': len(all_window_items),
                'items': all_window_items[:6],
            },
            'study_hours': {
                'week': study_week,
                'month': study_month,
                'today_blocks': today_study_blocks,
            },
            'finance_summary': finance_mtd,
            'notes_recent': {
                'total': notes_total,
                'pinned_count': notes_pinned_count,
                'items': recent_notes,
            },
            'ideas_progress': {
                'total': sum(stage_counts.values()),
                'stages': idea_stages,
                'items': featured_ideas,
            },
            'journal_snapshot': {
                'metrics': journal_metrics,
                'recent': recent_journals,
            },
            'steps_progress': steps_info,
        }

    @classmethod
    def build_dashboard_context(cls, user):
        layout_cfg, is_customized = cls.get_layout_for_user(user)
        widget_data = cls.build_widget_data(user)

        ordered_widgets = []
        for entry in layout_cfg['widgets']:
            meta = WIDGET_MAP[entry['key']]
            ordered_widgets.append({
                'key': entry['key'],
                'title': meta['title'],
                'subtitle': meta['subtitle'],
                'visible': entry['visible'],
                'width': entry['width'],
                'order': entry['order'],
                'cta_url': reverse(meta['url_name']),
                'cta_label': meta['cta_label'],
                'data': widget_data.get(entry['key']),
            })

        return {
            'today': widget_data['today'],
            'layout_config': layout_cfg,
            'is_customized': is_customized,
            'widgets': ordered_widgets,
            'visible_count': sum(1 for w in ordered_widgets if w['visible']),
            'hidden_count': sum(1 for w in ordered_widgets if not w['visible']),
        }
