from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from apps.common.models import RecycleBinItem
from apps.common.services import ActivityLogger, RecycleBinService
from apps.habits.services import get_user_today, get_user_timezone

from .models import TimeEntry, TimerInterval, TimerSession, format_duration_seconds


class TimerConflictError(ValidationError):
    """Raised when starting or resuming a timer conflicts with an already running timer."""

    def __init__(self, message, conflicting_session):
        super().__init__(message, code='timer_conflict')
        self.conflicting_session = conflicting_session


def _ensure_utc_aware(dt):
    if dt is None:
        return None
    if timezone.is_naive(dt):
        return timezone.make_aware(dt, ZoneInfo('UTC'))
    return dt


def _local_datetime_to_utc(entry_date, local_time, user_tz):
    naive = datetime.combine(entry_date, local_time)
    aware_local = naive.replace(tzinfo=user_tz)
    return aware_local.astimezone(ZoneInfo('UTC'))


def _merge_utc_intervals(spans):
    """
    Merges overlapping (start_dt, end_dt) UTC datetime pairs and returns:
    (merged_spans, total_merged_seconds).
    """
    valid = sorted((s, e) for s, e in spans if e > s)
    if not valid:
        return [], 0
    merged = [valid[0]]
    for start, end in valid[1:]:
        prev_start, prev_end = merged[-1]
        if start <= prev_end:
            if end > prev_end:
                merged[-1] = (prev_start, end)
        else:
            merged.append((start, end))
    total = sum(int(round((e - s).total_seconds())) for s, e in merged)
    return merged, total


def _find_overlapping_entry_ids(interval_records):
    """
    Given list of (start_dt, end_dt, entry_id), returns set of entry_ids
    that overlap with at least one other entry.
    """
    sorted_recs = sorted((s, e, eid) for s, e, eid in interval_records if e > s)
    overlapping = set()
    for idx, (s1, e1, id1) in enumerate(sorted_recs):
        for s2, e2, id2 in sorted_recs[idx + 1:]:
            if s2 >= e1:
                break
            if id1 != id2:
                overlapping.add(id1)
                overlapping.add(id2)
    return overlapping


class TimeTrackingService:
    """
    Authoritative service for server-persisted Timers, automatic & manual TimeEntry records,
    planned-vs-actual summaries, midnight-safe daily/weekly analytics, and audit/Recycle Bin integration.

    Overlap Policy:
        - Per-task and per-activity breakdowns show total hours logged directly to each target.
        - Daily and Weekly net headline totals merge overlapping timestamped active spans across
          entries via interval union (`_merge_utc_intervals`) so concurrent manual logs never
          double-count wall-clock active working time, while reporting detected overlap minutes.
    """

    @classmethod
    def get_activity_planned_minutes(cls, activity):
        if activity and activity.start_time and activity.end_time:
            dt_start = datetime.combine(activity.date, activity.start_time)
            dt_end = datetime.combine(activity.date, activity.end_time)
            if dt_end <= dt_start:
                dt_end += timedelta(days=1)
            mins = int((dt_end - dt_start).total_seconds() // 60)
            return mins if mins > 0 else None
        return None

    @staticmethod
    def _audit_record_title(target_type, default_title, entry_date=None):
        if target_type == 'STUDY':
            if entry_date is not None:
                return f"Study Time Entry ({entry_date.isoformat()})"
            return "Study Timer Session"
        return default_title

    @classmethod
    def _resolve_target(
        cls,
        user,
        task=None,
        activity=None,
        study_subject=None,
        study_topic=None,
        study_subtopic=None,
        planned_minutes=None,
    ):
        """
        Validates target ownership, non-deletion, mutual exclusivity, and extracts
        immutable metadata snapshots for TimerSession / TimeEntry.
        """
        selected_count = sum(bool(x) for x in (task, activity, study_subject))
        if selected_count != 1:
            raise ValidationError(_("Select a single target: task, activity occurrence, or study subject."))

        if task is not None:
            if task.user_id != user.pk:
                raise PermissionError(_("Cannot track time against a task belonging to another account."))
            if task.is_deleted:
                raise ValidationError(_("Cannot track time against a deleted task."))
            cat = task.category if (task.category and not getattr(task.category, 'is_deleted', False)) else None
            return {
                'target_type': 'TASK',
                'task': task,
                'activity': None,
                'study_subject': None,
                'study_topic': None,
                'study_subtopic': None,
                'original_target_id': task.pk,
                'target_title_snapshot': task.title,
                'task_category': cat,
                'activity_category': None,
                'original_category_id': cat.pk if cat else None,
                'category_name_snapshot': cat.name if cat else '',
                'category_color_snapshot': cat.color if cat else '',
                'category_icon_snapshot': cat.icon if cat else '',
                'planned_duration_minutes_snapshot': planned_minutes if planned_minutes is not None else task.estimated_duration_minutes,
            }

        if activity is not None:
            if activity.user_id != user.pk:
                raise PermissionError(_("Cannot track time against an activity belonging to another account."))
            if activity.is_deleted:
                raise ValidationError(_("Cannot track time against a deleted activity."))
            cat = activity.category if (activity.category and not getattr(activity.category, 'is_deleted', False)) else None
            return {
                'target_type': 'ACTIVITY',
                'task': None,
                'activity': activity,
                'study_subject': None,
                'study_topic': None,
                'study_subtopic': None,
                'original_target_id': activity.pk,
                'target_title_snapshot': activity.title,
                'task_category': None,
                'activity_category': cat,
                'original_category_id': cat.pk if cat else None,
                'category_name_snapshot': cat.name if cat else '',
                'category_color_snapshot': cat.color if cat else '',
                'category_icon_snapshot': cat.icon if cat else '',
                'planned_duration_minutes_snapshot': planned_minutes if planned_minutes is not None else cls.get_activity_planned_minutes(activity),
            }

        if study_subject.user_id != user.pk:
            raise PermissionError(_("Cannot track study time against a subject belonging to another account."))
        if study_subject.is_deleted:
            raise ValidationError(_("Cannot track time against a deleted study subject."))
        if study_topic is not None:
            if study_topic.user_id != user.pk:
                raise PermissionError(_("Cannot track time against another account's study topic."))
            if study_topic.is_deleted or study_topic.subject_id != study_subject.pk:
                raise ValidationError(_("Selected topic is invalid or deleted for this subject."))
        if study_subtopic is not None:
            if study_subtopic.user_id != user.pk:
                raise PermissionError(_("Cannot track time against another account's study subtopic."))
            if not study_topic or study_subtopic.is_deleted or study_subtopic.topic_id != study_topic.pk:
                raise ValidationError(_("Selected subtopic is invalid or does not belong to the chosen topic."))

        parts = [study_subject.name]
        if study_topic:
            parts.append(study_topic.name)
        if study_subtopic:
            parts.append(study_subtopic.name)
        return {
            'target_type': 'STUDY',
            'task': None,
            'activity': None,
            'study_subject': study_subject,
            'study_topic': study_topic,
            'study_subtopic': study_subtopic,
            'original_target_id': (study_subtopic or study_topic or study_subject).pk,
            'target_title_snapshot': " · ".join(parts),
            'task_category': None,
            'activity_category': None,
            'original_category_id': study_subject.pk,
            'category_name_snapshot': study_subject.name,
            'category_color_snapshot': study_subject.color,
            'category_icon_snapshot': study_subject.icon,
            'planned_duration_minutes_snapshot': planned_minutes,
        }

    # =========================================================================
    # 1. SERVER-PERSISTED TIMER ENGINE
    # =========================================================================

    @classmethod
    def get_active_timer(cls, user):
        """
        Returns the user's current RUNNING timer if present, otherwise most recent PAUSED timer, or None.
        """
        running = (
            TimerSession.objects.select_related('task', 'activity', 'study_subject', 'study_topic', 'study_subtopic')
            .filter(user=user, status='RUNNING')
            .first()
        )
        if running:
            return running
        return (
            TimerSession.objects.select_related('task', 'activity', 'study_subject', 'study_topic', 'study_subtopic')
            .filter(user=user, status='PAUSED')
            .order_by('-started_at')
            .first()
        )

    @classmethod
    def get_open_timers(cls, user):
        return list(
            TimerSession.objects.select_related('task', 'activity', 'study_subject', 'study_topic', 'study_subtopic')
            .filter(user=user, status__in=('RUNNING', 'PAUSED'))
            .order_by('status', '-started_at')
        )

    @classmethod
    def calculate_elapsed_seconds(cls, session, reference_now=None):
        return session.elapsed_seconds_at(reference_now=reference_now)

    @classmethod
    def serialize_timer_state(cls, user, session=None, reference_now=None):
        """Returns authoritative JSON-serializable state for frontend clock resynchronization."""
        if session is None:
            session = cls.get_active_timer(user)
        now = _ensure_utc_aware(reference_now) or timezone.now()
        if not session:
            return {
                'has_timer': False,
                'server_now_epoch_ms': int(now.timestamp() * 1000),
            }

        target_url = ''
        if session.target_type == 'TASK' and session.task_id and session.task and not session.task.is_deleted:
            from django.urls import reverse
            target_url = reverse('tasks:detail', args=[session.task_id])
        elif session.target_type == 'ACTIVITY' and session.activity_id and session.activity and not session.activity.is_deleted:
            from django.urls import reverse
            target_url = f"{reverse('routines:planner')}?date={session.activity.date.isoformat()}"
        elif session.target_type == 'STUDY' and session.study_subject_id and session.study_subject and not session.study_subject.is_deleted:
            from django.urls import reverse
            target_url = reverse('study:subject_detail', args=[session.study_subject_id])

        elapsed = session.elapsed_seconds_at(reference_now=now)
        threshold_sec = (session.threshold_minutes * 60) if session.threshold_minutes else None
        return {
            'has_timer': True,
            'session_id': str(session.pk),
            'status': session.status,
            'target_type': session.target_type,
            'target_title': session.target_title_snapshot,
            'target_url': target_url,
            'category_name': session.category_name_snapshot,
            'category_color': session.category_color_snapshot,
            'planned_minutes': session.planned_duration_minutes_snapshot,
            'accumulated_seconds': session.accumulated_seconds,
            'total_paused_seconds': session.total_paused_seconds,
            'elapsed_seconds': elapsed,
            'formatted_elapsed': format_duration_seconds(elapsed, include_seconds=True),
            'started_at_iso': session.started_at.isoformat(),
            'last_resumed_at_iso': session.last_resumed_at.isoformat() if session.last_resumed_at else None,
            'last_resumed_epoch_ms': int(session.last_resumed_at.timestamp() * 1000) if session.last_resumed_at else None,
            'server_now_epoch_ms': int(now.timestamp() * 1000),
            'threshold_minutes': session.threshold_minutes,
            'threshold_seconds': threshold_sec,
            'threshold_reached': bool(threshold_sec is not None and elapsed >= threshold_sec),
        }

    @classmethod
    def _handle_running_conflict(cls, user, running_session, switch_action, now):
        if switch_action == 'PAUSE_EXISTING':
            cls.pause_timer(user, running_session, reference_now=now)
            return
        if switch_action == 'STOP_EXISTING':
            cls.stop_timer(user, running_session, reference_now=now)
            return
        raise TimerConflictError(
            _("A timer is already running for '%(title)s'. Pause or stop it before starting another timer.")
            % {'title': running_session.target_title_snapshot},
            conflicting_session=running_session,
        )

    @classmethod
    @transaction.atomic
    def start_timer(
        cls,
        user,
        task=None,
        activity=None,
        study_subject=None,
        study_topic=None,
        study_subtopic=None,
        planned_minutes=None,
        notes='',
        threshold_minutes=None,
        switch_action=None,
        reference_now=None,
    ):
        now = _ensure_utc_aware(reference_now) or timezone.now()
        meta = cls._resolve_target(
            user,
            task=task,
            activity=activity,
            study_subject=study_subject,
            study_topic=study_topic,
            study_subtopic=study_subtopic,
            planned_minutes=planned_minutes,
        )

        if threshold_minutes is not None:
            if threshold_minutes < 1:
                raise ValidationError({'threshold_minutes': _("Notification threshold must be at least 1 minute.")})

        # Lock existing active sessions for this user to serialize concurrent starts
        list(TimerSession.objects.select_for_update().filter(user=user, status__in=('RUNNING', 'PAUSED')))
        running = TimerSession.objects.filter(user=user, status='RUNNING').first()
        if running:
            cls._handle_running_conflict(user, running, switch_action, now)

        try:
            with transaction.atomic():
                session = TimerSession.objects.create(
                    user=user,
                    task=meta['task'],
                    activity=meta['activity'],
                    study_subject=meta['study_subject'],
                    study_topic=meta['study_topic'],
                    study_subtopic=meta['study_subtopic'],
                    target_type=meta['target_type'],
                    original_target_id=meta['original_target_id'],
                    target_title_snapshot=meta['target_title_snapshot'],
                    category_name_snapshot=meta['category_name_snapshot'],
                    category_color_snapshot=meta['category_color_snapshot'],
                    planned_duration_minutes_snapshot=meta['planned_duration_minutes_snapshot'],
                    status='RUNNING',
                    started_at=now,
                    last_resumed_at=now,
                    accumulated_seconds=0,
                    total_paused_seconds=0,
                    threshold_minutes=threshold_minutes,
                    notes=(notes or '').strip(),
                )
        except IntegrityError as exc:
            existing = TimerSession.objects.filter(user=user, status='RUNNING').first()
            raise TimerConflictError(
                _("Another timer is already running."),
                conflicting_session=existing,
            ) from exc

        TimerInterval.objects.create(
            user=user,
            session=session,
            interval_type='ACTIVE',
            started_at=now,
        )

        ActivityLogger.log(
            user=user,
            action='CREATE',
            module_name='time_tracking',
            record_id=session.pk,
            record_title=cls._audit_record_title(session.target_type, session.target_title_snapshot),
            changes={
                'event': 'timer_started',
                'target_type': meta['target_type'],
                'started_at': now.isoformat(),
                'threshold_minutes': threshold_minutes,
                'notes': session.notes,
            },
        )
        return session

    @classmethod
    @transaction.atomic
    def pause_timer(cls, user, session, reference_now=None):
        session = TimerSession.objects.select_for_update().filter(pk=session.pk).first()
        if not session:
            raise ValidationError(_("Timer session not found."))
        if session.user_id != user.pk:
            raise PermissionError(_("Cannot pause a timer belonging to another account."))
        if session.status != 'RUNNING':
            raise ValidationError(_("Only a running timer can be paused."))

        now = _ensure_utc_aware(reference_now) or timezone.now()
        anchor = session.last_resumed_at or session.started_at
        active_delta = max(0, int((now - anchor).total_seconds()))

        open_active = TimerInterval.objects.filter(
            session=session, interval_type='ACTIVE', ended_at__isnull=True
        ).order_by('-started_at').first()
        if open_active:
            open_active.ended_at = now
            open_active.duration_seconds = max(0, int((now - open_active.started_at).total_seconds()))
            open_active.save(update_fields=['ended_at', 'duration_seconds', 'updated_at'])

        session.accumulated_seconds += active_delta
        session.status = 'PAUSED'
        session.paused_at = now
        session.last_resumed_at = None
        session.save(update_fields=['accumulated_seconds', 'status', 'paused_at', 'last_resumed_at', 'updated_at'])

        TimerInterval.objects.create(
            user=user,
            session=session,
            interval_type='PAUSED',
            started_at=now,
        )

        ActivityLogger.log(
            user=user,
            action='STATUS_CHANGE',
            module_name='time_tracking',
            record_id=session.pk,
            record_title=cls._audit_record_title(session.target_type, session.target_title_snapshot),
            changes={
                'event': 'timer_paused',
                'accumulated_seconds': session.accumulated_seconds,
                'paused_at': now.isoformat(),
            },
        )
        return session

    @classmethod
    @transaction.atomic
    def resume_timer(cls, user, session, switch_action=None, reference_now=None):
        list(TimerSession.objects.select_for_update().filter(user=user, status__in=('RUNNING', 'PAUSED')))
        session = TimerSession.objects.select_for_update().filter(pk=session.pk).first()
        if not session:
            raise ValidationError(_("Timer session not found."))
        if session.user_id != user.pk:
            raise PermissionError(_("Cannot resume a timer belonging to another account."))
        if session.status != 'PAUSED':
            raise ValidationError(_("Only a paused timer can be resumed."))

        now = _ensure_utc_aware(reference_now) or timezone.now()
        other_running = TimerSession.objects.filter(user=user, status='RUNNING').exclude(pk=session.pk).first()
        if other_running:
            cls._handle_running_conflict(user, other_running, switch_action, now)

        pause_anchor = session.paused_at or session.started_at
        paused_delta = max(0, int((now - pause_anchor).total_seconds()))

        open_paused = TimerInterval.objects.filter(
            session=session, interval_type='PAUSED', ended_at__isnull=True
        ).order_by('-started_at').first()
        if open_paused:
            open_paused.ended_at = now
            open_paused.duration_seconds = max(0, int((now - open_paused.started_at).total_seconds()))
            open_paused.save(update_fields=['ended_at', 'duration_seconds', 'updated_at'])

        session.total_paused_seconds += paused_delta
        session.status = 'RUNNING'
        session.last_resumed_at = now
        session.paused_at = None
        session.save(update_fields=['total_paused_seconds', 'status', 'last_resumed_at', 'paused_at', 'updated_at'])

        TimerInterval.objects.create(
            user=user,
            session=session,
            interval_type='ACTIVE',
            started_at=now,
        )

        ActivityLogger.log(
            user=user,
            action='STATUS_CHANGE',
            module_name='time_tracking',
            record_id=session.pk,
            record_title=cls._audit_record_title(session.target_type, session.target_title_snapshot),
            changes={
                'event': 'timer_resumed',
                'total_paused_seconds': session.total_paused_seconds,
                'resumed_at': now.isoformat(),
            },
        )
        return session

    @classmethod
    @transaction.atomic
    def stop_timer(cls, user, session, notes=None, reference_now=None):
        """
        Finalizes a RUNNING or PAUSED TimerSession and creates one immutable TIMER TimeEntry.
        Prevents duplicate completion when called concurrently or twice.
        """
        session = TimerSession.objects.select_for_update().filter(pk=session.pk).first()
        if not session:
            raise ValidationError(_("Timer session not found."))
        if session.user_id != user.pk:
            raise PermissionError(_("Cannot stop a timer belonging to another account."))
        if session.status in ('STOPPED', 'RESET'):
            raise ValidationError(_("Timer session has already been finalized."))
        if TimeEntry.all_objects.filter(timer_session=session).exists():
            raise ValidationError(_("A time entry has already been recorded for this timer session."))

        now = _ensure_utc_aware(reference_now) or timezone.now()

        if session.status == 'RUNNING':
            anchor = session.last_resumed_at or session.started_at
            active_delta = max(0, int((now - anchor).total_seconds()))
            open_active = TimerInterval.objects.filter(
                session=session, interval_type='ACTIVE', ended_at__isnull=True
            ).order_by('-started_at').first()
            if open_active:
                open_active.ended_at = now
                open_active.duration_seconds = max(0, int((now - open_active.started_at).total_seconds()))
                open_active.save(update_fields=['ended_at', 'duration_seconds', 'updated_at'])
            session.accumulated_seconds += active_delta
        elif session.status == 'PAUSED':
            pause_anchor = session.paused_at or session.started_at
            paused_delta = max(0, int((now - pause_anchor).total_seconds()))
            open_paused = TimerInterval.objects.filter(
                session=session, interval_type='PAUSED', ended_at__isnull=True
            ).order_by('-started_at').first()
            if open_paused:
                open_paused.ended_at = now
                open_paused.duration_seconds = max(0, int((now - open_paused.started_at).total_seconds()))
                open_paused.save(update_fields=['ended_at', 'duration_seconds', 'updated_at'])
            session.total_paused_seconds += paused_delta

        if notes is not None:
            session.notes = notes.strip()

        session.status = 'STOPPED'
        session.stopped_at = now
        session.last_resumed_at = None
        session.paused_at = None
        session.save()

        # Refresh live FK metadata snapshots when target still exists
        task_cat = None
        act_cat = None
        cat_id = None
        cat_name = session.category_name_snapshot
        cat_color = session.category_color_snapshot
        cat_icon = ''
        title_snap = session.target_title_snapshot
        planned_snap = session.planned_duration_minutes_snapshot

        if session.target_type == 'TASK' and session.task:
            if not session.task.is_deleted:
                title_snap = session.task.title
                planned_snap = session.task.estimated_duration_minutes
            if session.task.category and not getattr(session.task.category, 'is_deleted', False):
                task_cat = session.task.category
                cat_id = task_cat.pk
                cat_name = task_cat.name
                cat_color = task_cat.color
                cat_icon = task_cat.icon
        elif session.target_type == 'ACTIVITY' and session.activity:
            if not session.activity.is_deleted:
                title_snap = session.activity.title
                planned_snap = cls.get_activity_planned_minutes(session.activity)
            if session.activity.category and not getattr(session.activity.category, 'is_deleted', False):
                act_cat = session.activity.category
                cat_id = act_cat.pk
                cat_name = act_cat.name
                cat_color = act_cat.color
                cat_icon = act_cat.icon
        elif session.target_type == 'STUDY' and session.study_subject:
            if not session.study_subject.is_deleted:
                parts = [session.study_subject.name]
                if session.study_topic and not session.study_topic.is_deleted:
                    parts.append(session.study_topic.name)
                    if session.study_subtopic and not session.study_subtopic.is_deleted:
                        parts.append(session.study_subtopic.name)
                title_snap = " · ".join(parts)
                cat_id = session.study_subject.pk
                cat_name = session.study_subject.name
                cat_color = session.study_subject.color
                cat_icon = session.study_subject.icon

        user_tz = get_user_timezone(user)
        local_start = session.started_at.astimezone(user_tz)
        local_end = now.astimezone(user_tz)

        entry = TimeEntry(
            user=user,
            source='TIMER',
            timer_session=session,
            task=session.task,
            activity=session.activity,
            study_subject=session.study_subject,
            study_topic=session.study_topic,
            study_subtopic=session.study_subtopic,
            task_category=task_cat,
            activity_category=act_cat,
            target_type=session.target_type,
            original_target_id=session.original_target_id,
            target_title_snapshot=title_snap,
            original_category_id=cat_id,
            category_name_snapshot=cat_name,
            category_color_snapshot=cat_color,
            category_icon_snapshot=cat_icon,
            planned_duration_minutes_snapshot=planned_snap,
            date=local_start.date(),
            started_at=session.started_at,
            ended_at=now,
            start_time=local_start.time().replace(microsecond=0),
            end_time=local_end.time().replace(microsecond=0),
            crosses_midnight=(local_end.date() > local_start.date()),
            active_duration_seconds=session.accumulated_seconds,
            paused_duration_seconds=session.total_paused_seconds,
            duration_seconds=session.accumulated_seconds,
            notes=session.notes,
        )
        entry.full_clean()
        entry.save()

        ActivityLogger.log(
            user=user,
            action='CREATE',
            module_name='time_tracking',
            record_id=entry.pk,
            record_title=cls._audit_record_title(entry.target_type, entry.target_title_snapshot, entry_date=entry.date),
            changes={
                'event': 'timer_stopped_entry_created',
                'source': 'TIMER',
                'target_type': entry.target_type,
                'active_duration_seconds': entry.active_duration_seconds,
                'paused_duration_seconds': entry.paused_duration_seconds,
                'date': entry.date.isoformat(),
                'notes': entry.notes,
            },
        )
        return session, entry

    @classmethod
    @transaction.atomic
    def reset_timer(cls, user, session, reference_now=None):
        """
        Resets and discards an active RUNNING or PAUSED timer session without creating a TimeEntry.
        """
        session = TimerSession.objects.select_for_update().filter(pk=session.pk).first()
        if not session:
            raise ValidationError(_("Timer session not found."))
        if session.user_id != user.pk:
            raise PermissionError(_("Cannot reset a timer belonging to another account."))
        if session.status not in ('RUNNING', 'PAUSED'):
            raise ValidationError(_("Only a running or paused timer can be reset."))

        now = _ensure_utc_aware(reference_now) or timezone.now()
        discarded_seconds = session.elapsed_seconds_at(reference_now=now)

        open_interval = TimerInterval.objects.filter(
            session=session, ended_at__isnull=True
        ).order_by('-started_at').first()
        if open_interval:
            open_interval.ended_at = now
            open_interval.duration_seconds = max(0, int((now - open_interval.started_at).total_seconds()))
            open_interval.save(update_fields=['ended_at', 'duration_seconds', 'updated_at'])

        session.status = 'RESET'
        session.stopped_at = now
        session.last_resumed_at = None
        session.paused_at = None
        session.save(update_fields=['status', 'stopped_at', 'last_resumed_at', 'paused_at', 'updated_at'])

        ActivityLogger.log(
            user=user,
            action='STATUS_CHANGE',
            module_name='time_tracking',
            record_id=session.pk,
            record_title=cls._audit_record_title(session.target_type, session.target_title_snapshot),
            changes={
                'event': 'timer_reset_discarded',
                'discarded_elapsed_seconds': discarded_seconds,
                'reset_at': now.isoformat(),
            },
        )
        return session

    # =========================================================================
    # 2. MANUAL TIME ENTRY CRUD & RECYCLE BIN INTEGRATION
    # =========================================================================

    @classmethod
    def _compute_manual_span_and_duration(
        cls,
        user,
        entry_date,
        start_time=None,
        end_time=None,
        duration_minutes=None,
        duration_seconds=None,
        crosses_midnight=False,
    ):
        user_tz = get_user_timezone(user)
        if start_time is not None and end_time is not None:
            if not crosses_midnight and end_time <= start_time:
                raise ValidationError({
                    'end_time': _("End time must be after start time (or enable 'Crosses midnight' if ending next day).")
                })
            if crosses_midnight and end_time == start_time:
                raise ValidationError({'end_time': _("Start time and end time cannot be identical.")})

            started_at = _local_datetime_to_utc(entry_date, start_time, user_tz)
            end_date = entry_date + timedelta(days=1) if (crosses_midnight or end_time <= start_time) else entry_date
            ended_at = _local_datetime_to_utc(end_date, end_time, user_tz)
            computed = int((ended_at - started_at).total_seconds())
            if computed <= 0:
                raise ValidationError({'duration_minutes': _("Calculated duration must be positive.")})
            return {
                'started_at': started_at,
                'ended_at': ended_at,
                'start_time': start_time,
                'end_time': end_time,
                'crosses_midnight': end_date > entry_date,
                'duration_seconds': computed,
            }

        if start_time is not None or end_time is not None:
            raise ValidationError(_("Provide both start time and end time, or enter duration directly."))

        if duration_seconds is not None:
            sec = int(duration_seconds)
        elif duration_minutes is not None:
            sec = int(duration_minutes) * 60
        else:
            raise ValidationError(_("Provide either start/end times or a positive duration."))

        if sec <= 0:
            raise ValidationError({'duration_minutes': _("Duration must be greater than zero.")})

        return {
            'started_at': None,
            'ended_at': None,
            'start_time': None,
            'end_time': None,
            'crosses_midnight': False,
            'duration_seconds': sec,
        }

    @classmethod
    @transaction.atomic
    def create_manual_entry(
        cls,
        user,
        task=None,
        activity=None,
        study_subject=None,
        study_topic=None,
        study_subtopic=None,
        planned_minutes=None,
        entry_date=None,
        start_time=None,
        end_time=None,
        duration_minutes=None,
        duration_seconds=None,
        crosses_midnight=False,
        notes='',
    ):
        meta = cls._resolve_target(
            user,
            task=task,
            activity=activity,
            study_subject=study_subject,
            study_topic=study_topic,
            study_subtopic=study_subtopic,
            planned_minutes=planned_minutes,
        )
        target_date = entry_date or get_user_today(user)
        timing = cls._compute_manual_span_and_duration(
            user=user,
            entry_date=target_date,
            start_time=start_time,
            end_time=end_time,
            duration_minutes=duration_minutes,
            duration_seconds=duration_seconds,
            crosses_midnight=crosses_midnight,
        )

        entry = TimeEntry(
            user=user,
            source='MANUAL',
            task=meta['task'],
            activity=meta['activity'],
            study_subject=meta['study_subject'],
            study_topic=meta['study_topic'],
            study_subtopic=meta['study_subtopic'],
            task_category=meta['task_category'],
            activity_category=meta['activity_category'],
            target_type=meta['target_type'],
            original_target_id=meta['original_target_id'],
            target_title_snapshot=meta['target_title_snapshot'],
            original_category_id=meta['original_category_id'],
            category_name_snapshot=meta['category_name_snapshot'],
            category_color_snapshot=meta['category_color_snapshot'],
            category_icon_snapshot=meta['category_icon_snapshot'],
            planned_duration_minutes_snapshot=meta['planned_duration_minutes_snapshot'],
            date=target_date,
            started_at=timing['started_at'],
            ended_at=timing['ended_at'],
            start_time=timing['start_time'],
            end_time=timing['end_time'],
            crosses_midnight=timing['crosses_midnight'],
            active_duration_seconds=timing['duration_seconds'],
            paused_duration_seconds=0,
            duration_seconds=timing['duration_seconds'],
            notes=(notes or '').strip(),
        )
        entry.full_clean()
        entry.save()

        ActivityLogger.log(
            user=user,
            action='CREATE',
            module_name='time_tracking',
            record_id=entry.pk,
            record_title=cls._audit_record_title(entry.target_type, entry.target_title_snapshot, entry_date=entry.date),
            changes={
                'event': 'manual_entry_created',
                'source': 'MANUAL',
                'target_type': entry.target_type,
                'date': entry.date.isoformat(),
                'duration_seconds': entry.duration_seconds,
                'notes': entry.notes,
            },
        )
        return entry

    @classmethod
    @transaction.atomic
    def update_manual_entry(
        cls,
        user,
        entry,
        task=None,
        activity=None,
        study_subject=None,
        study_topic=None,
        study_subtopic=None,
        planned_minutes=None,
        entry_date=None,
        start_time=None,
        end_time=None,
        duration_minutes=None,
        duration_seconds=None,
        crosses_midnight=False,
        notes=None,
    ):
        entry = TimeEntry.objects.select_for_update().filter(pk=entry.pk, is_deleted=False).first()
        if not entry:
            raise ValidationError(_("Time entry not found."))
        if entry.user_id != user.pk:
            raise PermissionError(_("Cannot modify time entries belonging to another account."))
        if entry.source != 'MANUAL':
            raise ValidationError(
                _("Timer-recorded entries cannot be modified as manual entries; timer session audit history is immutable.")
            )

        old_date = entry.date
        old_duration = entry.duration_seconds
        old_title = entry.target_title_snapshot

        if task is not None or activity is not None or study_subject is not None:
            meta = cls._resolve_target(
                user,
                task=task,
                activity=activity,
                study_subject=study_subject,
                study_topic=study_topic,
                study_subtopic=study_subtopic,
                planned_minutes=planned_minutes,
            )
            entry.task = meta['task']
            entry.activity = meta['activity']
            entry.study_subject = meta['study_subject']
            entry.study_topic = meta['study_topic']
            entry.study_subtopic = meta['study_subtopic']
            entry.task_category = meta['task_category']
            entry.activity_category = meta['activity_category']
            entry.target_type = meta['target_type']
            entry.original_target_id = meta['original_target_id']
            entry.target_title_snapshot = meta['target_title_snapshot']
            entry.original_category_id = meta['original_category_id']
            entry.category_name_snapshot = meta['category_name_snapshot']
            entry.category_color_snapshot = meta['category_color_snapshot']
            entry.category_icon_snapshot = meta['category_icon_snapshot']
            entry.planned_duration_minutes_snapshot = meta['planned_duration_minutes_snapshot']

        target_date = entry_date or entry.date
        timing = cls._compute_manual_span_and_duration(
            user=user,
            entry_date=target_date,
            start_time=start_time,
            end_time=end_time,
            duration_minutes=duration_minutes,
            duration_seconds=duration_seconds,
            crosses_midnight=crosses_midnight,
        )

        entry.date = target_date
        entry.started_at = timing['started_at']
        entry.ended_at = timing['ended_at']
        entry.start_time = timing['start_time']
        entry.end_time = timing['end_time']
        entry.crosses_midnight = timing['crosses_midnight']
        entry.active_duration_seconds = timing['duration_seconds']
        entry.duration_seconds = timing['duration_seconds']
        if notes is not None:
            entry.notes = notes.strip()

        entry.full_clean()
        entry.save()

        ActivityLogger.log(
            user=user,
            action='UPDATE',
            module_name='time_tracking',
            record_id=entry.pk,
            record_title=cls._audit_record_title(entry.target_type, entry.target_title_snapshot, entry_date=entry.date),
            changes={
                'target_title': '[PRIVATE_CONTENT_OMITTED]' if entry.target_type == 'STUDY' else {'old': old_title, 'new': entry.target_title_snapshot},
                'date': {'old': old_date.isoformat(), 'new': entry.date.isoformat()},
                'duration_seconds': {'old': old_duration, 'new': entry.duration_seconds},
                'notes': entry.notes,
            },
        )
        return entry

    @classmethod
    @transaction.atomic
    def delete_manual_entry(cls, user, entry):
        entry = TimeEntry.objects.select_for_update().filter(pk=entry.pk, is_deleted=False).first()
        if not entry:
            raise ValidationError(_("Time entry not found."))
        if entry.user_id != user.pk:
            raise PermissionError(_("Cannot delete time entries belonging to another account."))
        if entry.source != 'MANUAL':
            raise ValidationError(
                _("Timer-recorded entries preserve automatic session audit integrity and cannot be soft-deleted.")
            )

        rec_title = (
            f"Study Time Entry ({entry.date.isoformat()})"
            if entry.target_type == 'STUDY'
            else f"{entry.effective_target_title} ({entry.formatted_duration_compact})"
        )
        bin_item = RecycleBinService.soft_delete(
            instance=entry,
            user=user,
            module_name='time_tracking',
            record_title=rec_title,
            original_path='/study/hours/' if entry.target_type == 'STUDY' else '/time/history/',
        )
        return bin_item

    @classmethod
    @transaction.atomic
    def restore_entry(cls, user, bin_item):
        return RecycleBinService.restore(bin_item, user)

    # =========================================================================
    # 3. PLANNED VS ACTUAL & HIERARCHY TOTALS (NO DOUBLE-COUNTING)
    # =========================================================================

    @classmethod
    def get_task_time_summary(cls, user, task):
        """
        Computes Task direct actual duration vs subtree actual duration cleanly.
        Each TimeEntry has one task FK, so summing direct + descendants never double-counts.
        """
        if task.user_id != user.pk:
            raise PermissionError(_("Cannot access task belonging to another account."))

        direct_entries = list(
            TimeEntry.objects.filter(user=user, is_deleted=False, task=task)
            .order_by('-date', '-started_at', '-created_at')
        )
        direct_seconds = sum(e.duration_seconds for e in direct_entries)

        descendant_ids = [d.pk for d in task.get_descendants() if not d.is_deleted]
        if descendant_ids:
            subtask_entries = list(
                TimeEntry.objects.filter(user=user, is_deleted=False, task_id__in=descendant_ids)
                .order_by('-date', '-started_at', '-created_at')
            )
        else:
            subtask_entries = []

        subtasks_seconds = sum(e.duration_seconds for e in subtask_entries)
        subtree_seconds = direct_seconds + subtasks_seconds
        planned_minutes = task.estimated_duration_minutes
        planned_seconds = planned_minutes * 60 if planned_minutes is not None else None
        variance_seconds = (direct_seconds - planned_seconds) if planned_seconds is not None else None
        subtree_variance_seconds = (subtree_seconds - planned_seconds) if planned_seconds is not None else None

        active_timer = TimerSession.objects.filter(
            user=user, task=task, status__in=('RUNNING', 'PAUSED')
        ).first()

        return {
            'direct_seconds': direct_seconds,
            'direct_formatted': format_duration_seconds(direct_seconds, include_seconds=False),
            'subtasks_seconds': subtasks_seconds,
            'subtasks_formatted': format_duration_seconds(subtasks_seconds, include_seconds=False),
            'subtree_seconds': subtree_seconds,
            'subtree_formatted': format_duration_seconds(subtree_seconds, include_seconds=False),
            'direct_entry_count': len(direct_entries),
            'subtasks_entry_count': len(subtask_entries),
            'recent_entries': (direct_entries + subtask_entries)[:8],
            'planned_minutes': planned_minutes,
            'planned_seconds': planned_seconds,
            'planned_formatted': format_duration_seconds(planned_seconds, include_seconds=False) if planned_seconds else None,
            'variance_seconds': variance_seconds,
            'variance_formatted': format_duration_seconds(abs(variance_seconds), include_seconds=False) if variance_seconds is not None else None,
            'variance_over': variance_seconds > 0 if variance_seconds is not None else False,
            'subtree_variance_seconds': subtree_variance_seconds,
            'active_timer': active_timer,
        }

    @classmethod
    def get_activity_time_summary(cls, user, activity):
        if activity.user_id != user.pk:
            raise PermissionError(_("Cannot access activity belonging to another account."))

        entries = list(
            TimeEntry.objects.filter(user=user, is_deleted=False, activity=activity)
            .order_by('-date', '-started_at', '-created_at')
        )
        actual_seconds = sum(e.duration_seconds for e in entries)
        planned_minutes = cls.get_activity_planned_minutes(activity)
        planned_seconds = planned_minutes * 60 if planned_minutes is not None else None
        variance_seconds = (actual_seconds - planned_seconds) if planned_seconds is not None else None
        return {
            'actual_seconds': actual_seconds,
            'actual_formatted': format_duration_seconds(actual_seconds, include_seconds=False),
            'planned_minutes': planned_minutes,
            'planned_seconds': planned_seconds,
            'planned_formatted': format_duration_seconds(planned_seconds, include_seconds=False) if planned_seconds else None,
            'variance_seconds': variance_seconds,
            'variance_formatted': format_duration_seconds(abs(variance_seconds), include_seconds=False) if variance_seconds is not None else None,
            'variance_over': variance_seconds > 0 if variance_seconds is not None else False,
            'entry_count': len(entries),
        }

    # =========================================================================
    # 4. MIDNIGHT-SPLITTING & OVERLAP-SAFE ANALYTICS
    # =========================================================================

    @classmethod
    def _entry_active_spans_utc(cls, entry):
        """
        Returns list of UTC (start_dt, end_dt) spans representing actual active periods for entry.
        Returns empty list for duration-only manual entries (anchored solely by entry.date).
        """
        if entry.source == 'TIMER' and entry.timer_session_id:
            intervals = [
                (i.started_at, i.ended_at)
                for i in entry.timer_session.intervals.all()
                if i.interval_type == 'ACTIVE' and i.ended_at and i.ended_at > i.started_at
            ]
            if intervals:
                return intervals
        if entry.started_at and entry.ended_at and entry.ended_at > entry.started_at:
            return [(entry.started_at, entry.ended_at)]
        return []

    @classmethod
    def split_span_by_local_dates(cls, start_utc, end_utc, user_tz):
        """
        Splits a UTC interval into per-local-date chunks [(local_date, chunk_start_utc, chunk_end_utc, seconds)].
        """
        if end_utc <= start_utc:
            return []
        local_start = start_utc.astimezone(user_tz)
        local_end = end_utc.astimezone(user_tz)

        chunks = []
        cursor_utc = start_utc
        curr_date = local_start.date()
        end_date = local_end.date()

        while curr_date <= end_date:
            if curr_date == end_date:
                chunk_end_utc = end_utc
            else:
                next_midnight_local = datetime.combine(curr_date + timedelta(days=1), time.min).replace(tzinfo=user_tz)
                chunk_end_utc = next_midnight_local.astimezone(ZoneInfo('UTC'))
            secs = max(0, int(round((chunk_end_utc - cursor_utc).total_seconds())))
            if secs > 0:
                chunks.append((curr_date, cursor_utc, chunk_end_utc, secs))
            cursor_utc = chunk_end_utc
            curr_date += timedelta(days=1)

        return chunks

    @classmethod
    def get_range_analytics(cls, user, start_date, end_date):
        """
        Computes daily, weekly, category, target-type, and planned-vs-actual analytics across
        [start_date, end_date] (inclusive) in user's local timezone.
        Correctly splits midnight-crossing entries and merges overlapping intervals for net totals.
        """
        user_tz = get_user_timezone(user)
        # Fetch candidate entries: either in [start_date - 1, end_date] (midnight crossing overlap) or directly within range
        candidates = list(
            TimeEntry.objects.select_related('task', 'activity', 'task_category', 'activity_category', 'timer_session')
            .prefetch_related('timer_session__intervals')
            .filter(user=user, is_deleted=False)
            .filter(
                Q(date__gte=start_date - timedelta(days=1), date__lte=end_date)
                | Q(
                    started_at__isnull=False,
                    ended_at__isnull=False,
                    ended_at__gte=_local_datetime_to_utc(start_date, time.min, user_tz),
                    started_at__lte=_local_datetime_to_utc(end_date + timedelta(days=1), time.min, user_tz),
                )
            )
        )

        # Initialize per-day buckets
        days_list = []
        day_cursor = start_date
        while day_cursor <= end_date:
            days_list.append(day_cursor)
            day_cursor += timedelta(days=1)

        day_buckets = {
            d: {
                'date': d,
                'spans': [],          # (start_utc, end_utc, entry_id)
                'timestamped_raw_seconds': 0,
                'unanchored_seconds': 0,
                'entries': set(),
            }
            for d in days_list
        }

        category_totals = {}     # key -> {'name', 'color', 'target_type', 'seconds', 'entries': set()}
        task_totals = {}
        activity_totals = {}
        study_totals = {}
        source_totals = {'TIMER': 0, 'MANUAL': 0}
        target_type_totals = {'TASK': 0, 'ACTIVITY': 0, 'STUDY': 0}
        active_entry_ids = set()
        raw_total_in_range = 0
        entry_allocated_in_range = {}

        for entry in candidates:
            spans = cls._entry_active_spans_utc(entry)
            allocated_for_entry = 0

            if spans:
                for sp_start, sp_end in spans:
                    for chunk_date, c_start, c_end, secs in cls.split_span_by_local_dates(sp_start, sp_end, user_tz):
                        if start_date <= chunk_date <= end_date:
                            bucket = day_buckets[chunk_date]
                            bucket['spans'].append((c_start, c_end, entry.pk))
                            bucket['timestamped_raw_seconds'] += secs
                            bucket['entries'].add(entry.pk)
                            allocated_for_entry += secs
            else:
                if start_date <= entry.date <= end_date:
                    bucket = day_buckets[entry.date]
                    bucket['unanchored_seconds'] += entry.duration_seconds
                    bucket['entries'].add(entry.pk)
                    allocated_for_entry += entry.duration_seconds

            if allocated_for_entry <= 0:
                continue

            active_entry_ids.add(entry.pk)
            entry_allocated_in_range[entry.pk] = allocated_for_entry
            raw_total_in_range += allocated_for_entry
            source_totals[entry.source] = source_totals.get(entry.source, 0) + allocated_for_entry
            target_type_totals[entry.target_type] = target_type_totals.get(entry.target_type, 0) + allocated_for_entry

            cat_name = entry.effective_category_name
            cat_color = entry.effective_category_color
            cat_key = (cat_name, cat_color)
            if cat_key not in category_totals:
                category_totals[cat_key] = {
                    'name': cat_name,
                    'color': cat_color,
                    'seconds': 0,
                    'entry_count': 0,
                }
            category_totals[cat_key]['seconds'] += allocated_for_entry
            category_totals[cat_key]['entry_count'] += 1

            target_key = str(entry.original_target_id or entry.pk)
            target_title = entry.effective_target_title
            if entry.target_type == 'TASK':
                rec = task_totals.setdefault(target_key, {
                    'title': target_title,
                    'task_id': entry.task_id,
                    'seconds': 0,
                    'planned_minutes': entry.task.estimated_duration_minutes if (entry.task and not entry.task.is_deleted) else entry.planned_duration_minutes_snapshot,
                    'category': cat_name,
                    'color': cat_color,
                })
                rec['seconds'] += allocated_for_entry
            elif entry.target_type == 'ACTIVITY':
                rec = activity_totals.setdefault(target_key, {
                    'title': target_title,
                    'activity_id': entry.activity_id,
                    'seconds': 0,
                    'planned_minutes': cls.get_activity_planned_minutes(entry.activity) if (entry.activity and not entry.activity.is_deleted) else entry.planned_duration_minutes_snapshot,
                    'category': cat_name,
                    'color': cat_color,
                })
                rec['seconds'] += allocated_for_entry
            else:
                rec = study_totals.setdefault(target_key, {
                    'title': target_title,
                    'study_subject_id': entry.study_subject_id,
                    'seconds': 0,
                    'planned_minutes': entry.planned_duration_minutes_snapshot,
                    'category': cat_name,
                    'color': cat_color,
                })
                rec['seconds'] += allocated_for_entry

        # Finalize per-day merged (overlap-deduplicated) metrics
        daily_breakdown = []
        net_total_seconds = 0
        overlap_excluded_seconds = 0
        overlapping_entry_ids = set()

        for d in days_list:
            b = day_buckets[d]
            _, merged_ts_seconds = _merge_utc_intervals([(s, e) for s, e, _ in b['spans']])
            day_overlap = max(0, b['timestamped_raw_seconds'] - merged_ts_seconds)
            if day_overlap > 0:
                overlapping_entry_ids |= _find_overlapping_entry_ids(b['spans'])
            day_net = merged_ts_seconds + b['unanchored_seconds']
            net_total_seconds += day_net
            overlap_excluded_seconds += day_overlap
            daily_breakdown.append({
                'date': d,
                'net_seconds': day_net,
                'raw_seconds': b['timestamped_raw_seconds'] + b['unanchored_seconds'],
                'overlap_seconds': day_overlap,
                'entry_count': len(b['entries']),
                'formatted_net': format_duration_seconds(day_net, include_seconds=False),
                'has_overlap': day_overlap > 0,
            })

        max_day_seconds = max((row['net_seconds'] for row in daily_breakdown), default=0)
        for row in daily_breakdown:
            row['bar_pct'] = round((row['net_seconds'] / max_day_seconds) * 100) if max_day_seconds > 0 else 0

        cat_list = sorted(category_totals.values(), key=lambda c: c['seconds'], reverse=True)
        for cat in cat_list:
            cat['formatted'] = format_duration_seconds(cat['seconds'], include_seconds=False)
            cat['share_pct'] = round((cat['seconds'] / raw_total_in_range) * 100) if raw_total_in_range > 0 else 0

        top_tasks = sorted(task_totals.values(), key=lambda t: t['seconds'], reverse=True)
        for t in top_tasks:
            t['formatted'] = format_duration_seconds(t['seconds'], include_seconds=False)
            t['planned_formatted'] = format_duration_seconds(t['planned_minutes'] * 60, include_seconds=False) if t['planned_minutes'] else None

        top_activities = sorted(activity_totals.values(), key=lambda a: a['seconds'], reverse=True)
        for a in top_activities:
            a['formatted'] = format_duration_seconds(a['seconds'], include_seconds=False)
            a['planned_formatted'] = format_duration_seconds(a['planned_minutes'] * 60, include_seconds=False) if a['planned_minutes'] else None

        top_study = sorted(study_totals.values(), key=lambda s: s['seconds'], reverse=True)
        for s in top_study:
            s['formatted'] = format_duration_seconds(s['seconds'], include_seconds=False)
            s['planned_formatted'] = format_duration_seconds(s['planned_minutes'] * 60, include_seconds=False) if s['planned_minutes'] else None

        return {
            'start_date': start_date,
            'end_date': end_date,
            'net_total_seconds': net_total_seconds,
            'formatted_net_total': format_duration_seconds(net_total_seconds, include_seconds=False),
            'raw_total_seconds': raw_total_in_range,
            'formatted_raw_total': format_duration_seconds(raw_total_in_range, include_seconds=False),
            'overlap_excluded_seconds': overlap_excluded_seconds,
            'formatted_overlap': format_duration_seconds(overlap_excluded_seconds, include_seconds=False),
            'has_overlaps': overlap_excluded_seconds > 0,
            'overlapping_entry_ids': overlapping_entry_ids,
            'entry_count': len(active_entry_ids),
            'daily_breakdown': daily_breakdown,
            'category_breakdown': cat_list,
            'task_breakdown': top_tasks,
            'activity_breakdown': top_activities,
            'study_breakdown': top_study,
            'source_totals': {
                'TIMER': source_totals['TIMER'],
                'MANUAL': source_totals['MANUAL'],
                'TIMER_formatted': format_duration_seconds(source_totals['TIMER'], include_seconds=False),
                'MANUAL_formatted': format_duration_seconds(source_totals['MANUAL'], include_seconds=False),
            },
            'target_type_totals': {
                'TASK': target_type_totals['TASK'],
                'ACTIVITY': target_type_totals['ACTIVITY'],
                'STUDY': target_type_totals['STUDY'],
                'TASK_formatted': format_duration_seconds(target_type_totals['TASK'], include_seconds=False),
                'ACTIVITY_formatted': format_duration_seconds(target_type_totals['ACTIVITY'], include_seconds=False),
                'STUDY_formatted': format_duration_seconds(target_type_totals['STUDY'], include_seconds=False),
            },
        }

    @classmethod
    def get_daily_analytics(cls, user, target_date=None):
        day = target_date or get_user_today(user)
        return cls.get_range_analytics(user, day, day)

    @classmethod
    def get_weekly_analytics(cls, user, reference_date=None):
        ref = reference_date or get_user_today(user)
        first_day_setting = getattr(getattr(user, 'settings', None), 'first_day_of_week', 'MONDAY')
        if first_day_setting == 'SUNDAY':
            offset = (ref.weekday() + 1) % 7
        else:
            offset = ref.weekday()
        week_start = ref - timedelta(days=offset)
        week_end = week_start + timedelta(days=6)
        data = cls.get_range_analytics(user, week_start, week_end)
        data['week_start'] = week_start
        data['week_end'] = week_end
        return data
