from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from apps.common.services import ActivityLogger, RecycleBinService
from apps.finance.utils import get_user_first_day_of_week, get_week_bounds
from apps.habits.services import get_user_today, get_user_timezone

from .models import TimeEntry, format_duration_seconds


def _local_datetime_to_utc(entry_date, local_time, user_tz):
    naive = datetime.combine(entry_date, local_time)
    aware_local = naive.replace(tzinfo=user_tz)
    return aware_local.astimezone(ZoneInfo('UTC'))


def _merge_utc_intervals(spans):
    """Merge overlapping UTC (start_dt, end_dt) pairs and return (merged_spans, total_seconds)."""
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


class TimeTrackingService:
    """Manual time-entry storage and midnight-safe range analytics (used by Study Hours Log)."""

    @staticmethod
    def _audit_record_title(target_type, default_title, entry_date=None):
        if target_type == 'STUDY' and entry_date is not None:
            return f"Study Time Entry ({entry_date.isoformat()})"
        return default_title

    @classmethod
    def _resolve_target(
        cls,
        user,
        task=None,
        study_subject=None,
        study_topic=None,
        study_subtopic=None,
        planned_minutes=None,
    ):
        selected_count = sum(bool(x) for x in (task, study_subject))
        if selected_count != 1:
            raise ValidationError(_("Select a single target: task or study subject."))

        if task is not None:
            if task.user_id != user.pk:
                raise PermissionError(_("Cannot track time against a task belonging to another account."))
            if task.is_deleted:
                raise ValidationError(_("Cannot track time against a deleted task."))
            first_tag = task.tags.filter(is_deleted=False).first()
            return {
                'target_type': 'TASK',
                'task': task,
                'study_subject': None,
                'study_topic': None,
                'study_subtopic': None,
                'original_target_id': task.pk,
                'target_title_snapshot': task.title,
                'original_category_id': first_tag.pk if first_tag else None,
                'category_name_snapshot': first_tag.name if first_tag else '',
                'category_color_snapshot': first_tag.color if first_tag else '',
                'category_icon_snapshot': '',
                'planned_duration_minutes_snapshot': planned_minutes if planned_minutes is not None else task.estimated_duration_minutes,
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
            'study_subject': study_subject,
            'study_topic': study_topic,
            'study_subtopic': study_subtopic,
            'original_target_id': (study_subtopic or study_topic or study_subject).pk,
            'target_title_snapshot': " · ".join(parts),
            'original_category_id': study_subject.pk,
            'category_name_snapshot': study_subject.name,
            'category_color_snapshot': study_subject.color,
            'category_icon_snapshot': study_subject.icon,
            'planned_duration_minutes_snapshot': planned_minutes,
        }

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
            study_subject=meta['study_subject'],
            study_topic=meta['study_topic'],
            study_subtopic=meta['study_subtopic'],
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
            raise ValidationError(_("Timer-recorded entries cannot be modified as manual entries."))

        old_date = entry.date
        old_duration = entry.duration_seconds
        old_title = entry.target_title_snapshot

        if task is not None or study_subject is not None:
            meta = cls._resolve_target(
                user,
                task=task,
                study_subject=study_subject,
                study_topic=study_topic,
                study_subtopic=study_subtopic,
                planned_minutes=planned_minutes,
            )
            entry.task = meta['task']
            entry.study_subject = meta['study_subject']
            entry.study_topic = meta['study_topic']
            entry.study_subtopic = meta['study_subtopic']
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
            raise ValidationError(_("Timer-recorded entries cannot be soft-deleted."))

        rec_title = (
            f"Study Time Entry ({entry.date.isoformat()})"
            if entry.target_type == 'STUDY'
            else f"{entry.effective_target_title} ({entry.formatted_duration_compact})"
        )
        return RecycleBinService.soft_delete(
            instance=entry,
            user=user,
            module_name='time_tracking',
            record_title=rec_title,
            original_path='/study/hours/',
        )

    @classmethod
    def split_span_by_local_dates(cls, start_utc, end_utc, user_tz):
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
        user_tz = get_user_timezone(user)
        candidates = list(
            TimeEntry.objects.select_related('task', 'study_subject')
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

        days_list = []
        day_cursor = start_date
        while day_cursor <= end_date:
            days_list.append(day_cursor)
            day_cursor += timedelta(days=1)

        day_buckets = {
            d: {'date': d, 'spans': [], 'timestamped_raw_seconds': 0, 'unanchored_seconds': 0, 'entries': set()}
            for d in days_list
        }
        active_entry_ids = set()
        raw_total_in_range = 0

        for entry in candidates:
            allocated = 0
            if entry.started_at and entry.ended_at and entry.ended_at > entry.started_at:
                for chunk_date, c_start, c_end, secs in cls.split_span_by_local_dates(entry.started_at, entry.ended_at, user_tz):
                    if start_date <= chunk_date <= end_date:
                        bucket = day_buckets[chunk_date]
                        bucket['spans'].append((c_start, c_end, entry.pk))
                        bucket['timestamped_raw_seconds'] += secs
                        bucket['entries'].add(entry.pk)
                        allocated += secs
            elif start_date <= entry.date <= end_date:
                bucket = day_buckets[entry.date]
                bucket['unanchored_seconds'] += entry.duration_seconds
                bucket['entries'].add(entry.pk)
                allocated += entry.duration_seconds
            if allocated > 0:
                active_entry_ids.add(entry.pk)
                raw_total_in_range += allocated

        net_total_seconds = 0
        for d in days_list:
            b = day_buckets[d]
            _, merged_ts_seconds = _merge_utc_intervals([(s, e) for s, e, _ in b['spans']])
            net_total_seconds += merged_ts_seconds + b['unanchored_seconds']

        return {
            'start_date': start_date,
            'end_date': end_date,
            'net_total_seconds': net_total_seconds,
            'formatted_net_total': format_duration_seconds(net_total_seconds, include_seconds=False),
            'raw_total_seconds': raw_total_in_range,
            'formatted_raw_total': format_duration_seconds(raw_total_in_range, include_seconds=False),
            'entry_count': len(active_entry_ids),
        }

    @classmethod
    def get_weekly_analytics(cls, user, reference_date=None):
        ref = reference_date or get_user_today(user)
        week_start, week_end = get_week_bounds(ref, get_user_first_day_of_week(user))
        data = cls.get_range_analytics(user, week_start, week_end)
        data['week_start'] = week_start
        data['week_end'] = week_end
        return data
