from datetime import date, timedelta

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext_lazy as _
from django.views.decorators.http import require_GET, require_POST

from apps.habits.services import get_user_today
from apps.routines.models import ActivityCategory, ActivityOccurrence
from apps.tasks.models import Task, TaskCategory

from .forms import ManualTimeEntryForm, StartTimerForm
from .models import TimeEntry, TimerSession, format_duration_seconds
from .services import TimeTrackingService, TimerConflictError


def _wants_json(request):
    accept = request.headers.get('Accept', '')
    return 'application/json' in accept or request.headers.get('X-Requested-With') == 'XMLHttpRequest'


def _safe_next_url(request, default_url):
    next_url = (request.POST.get('next') or request.GET.get('next') or '').strip()
    if next_url.startswith('/') and not next_url.startswith('//'):
        return next_url
    return default_url


@login_required
def timer_workspace_view(request):
    """
    Central Time Tracking Workspace:
    - Live persisted timer controls (Start, Pause, Resume, Stop, Reset)
    - Active & paused sessions overview
    - Quick manual entry modal/panel + recent activity logs
    """
    open_timers = TimeTrackingService.get_open_timers(request.user)
    running_timer = next((t for t in open_timers if t.status == 'RUNNING'), None)
    paused_timers = [t for t in open_timers if t.status == 'PAUSED']
    primary_timer = running_timer or (paused_timers[0] if paused_timers else None)

    initial_start = {}
    if request.GET.get('task'):
        initial_start['task'] = request.GET.get('task')
    elif request.GET.get('activity'):
        initial_start['activity'] = request.GET.get('activity')

    start_form = StartTimerForm(user=request.user, initial=initial_start)
    manual_form = ManualTimeEntryForm(user=request.user, initial=initial_start)

    today = get_user_today(request.user)
    today_analytics = TimeTrackingService.get_daily_analytics(request.user, target_date=today)
    recent_entries = list(
        TimeEntry.objects.select_related('task', 'activity', 'task_category', 'activity_category')
        .filter(user=request.user, is_deleted=False)
        .order_by('-date', '-started_at', '-created_at')[:10]
    )

    return render(request, 'modules/time_tracking/workspace.html', {
        'primary_timer': primary_timer,
        'running_timer': running_timer,
        'paused_timers': paused_timers,
        'primary_timer_state': TimeTrackingService.serialize_timer_state(request.user, session=primary_timer),
        'start_form': start_form,
        'manual_form': manual_form,
        'today_date': today,
        'today_analytics': today_analytics,
        'recent_entries': recent_entries,
        'prefill_mode': 'ACTIVITY' if request.GET.get('activity') else 'TASK',
    })


@login_required
@require_GET
def timer_status_api_view(request):
    """Authoritative JSON timer state used for client clock & sleep resync."""
    state = TimeTrackingService.serialize_timer_state(request.user)
    return JsonResponse(state)


@login_required
@require_POST
def timer_start_view(request):
    """
    Starts a new TimerSession for a Task or ActivityOccurrence.
    If another timer is already running and switch_action is not specified,
    prompts user explicitly to Pause Existing or Stop Existing.
    """
    fallback_url = _safe_next_url(request, reverse('time_tracking:workspace'))
    task_id = request.POST.get('task') or None
    activity_id = request.POST.get('activity') or None
    study_subject_id = request.POST.get('study_subject') or None
    study_topic_id = request.POST.get('study_topic') or None
    study_subtopic_id = request.POST.get('study_subtopic') or None
    planned_raw = (request.POST.get('planned_minutes') or '').strip()
    planned_minutes = int(planned_raw) if planned_raw.isdigit() else None
    notes = request.POST.get('notes', '')
    switch_action = (request.POST.get('switch_action') or '').strip() or None
    threshold_raw = (request.POST.get('threshold_minutes') or '').strip()
    threshold_minutes = None
    if threshold_raw:
        try:
            threshold_minutes = int(threshold_raw)
        except ValueError:
            messages.error(request, _("Alert threshold must be a whole number of minutes."))
            return redirect(fallback_url)

    from apps.study.models import StudySubject, StudySubtopic, StudyTopic
    task_obj = get_object_or_404(Task, pk=task_id, user=request.user, is_deleted=False) if task_id else None
    activity_obj = (
        get_object_or_404(ActivityOccurrence, pk=activity_id, user=request.user, is_deleted=False)
        if activity_id
        else None
    )
    study_subject_obj = (
        get_object_or_404(StudySubject, pk=study_subject_id, user=request.user, is_deleted=False)
        if study_subject_id
        else None
    )
    study_topic_obj = (
        get_object_or_404(StudyTopic, pk=study_topic_id, user=request.user, is_deleted=False)
        if study_topic_id
        else None
    )
    study_subtopic_obj = (
        get_object_or_404(StudySubtopic, pk=study_subtopic_id, user=request.user, is_deleted=False)
        if study_subtopic_id
        else None
    )

    try:
        session = TimeTrackingService.start_timer(
            user=request.user,
            task=task_obj,
            activity=activity_obj,
            study_subject=study_subject_obj,
            study_topic=study_topic_obj,
            study_subtopic=study_subtopic_obj,
            planned_minutes=planned_minutes,
            notes=notes,
            threshold_minutes=threshold_minutes,
            switch_action=switch_action,
        )
    except TimerConflictError as exc:
        if _wants_json(request):
            return JsonResponse({
                'conflict': True,
                'message': str(exc.message),
                'conflicting_session': TimeTrackingService.serialize_timer_state(
                    request.user, session=exc.conflicting_session
                ),
            }, status=409)
        req_title = (
            task_obj.title if task_obj
            else (
                activity_obj.title if activity_obj
                else (
                    " · ".join(x.name for x in (study_subject_obj, study_topic_obj, study_subtopic_obj) if x)
                )
            )
        )
        return render(request, 'modules/time_tracking/timer_conflict.html', {
            'conflicting_session': exc.conflicting_session,
            'requested_task': task_obj,
            'requested_activity': activity_obj,
            'requested_study_subject': study_subject_obj,
            'requested_study_topic': study_topic_obj,
            'requested_study_subtopic': study_subtopic_obj,
            'requested_planned_minutes': planned_minutes,
            'requested_title': req_title,
            'requested_notes': notes,
            'threshold_minutes': threshold_minutes,
            'next_url': fallback_url,
            'action_type': 'START',
        })
    except (ValidationError, PermissionError) as exc:
        msg = exc.messages[0] if hasattr(exc, 'messages') and exc.messages else str(exc)
        if _wants_json(request):
            return JsonResponse({'error': msg}, status=400)
        messages.error(request, msg)
        return redirect(fallback_url)

    if _wants_json(request):
        return JsonResponse({
            'ok': True,
            'timer': TimeTrackingService.serialize_timer_state(request.user, session=session),
        })
    messages.success(request, _("Timer started for '%(title)s'.") % {'title': session.target_title_snapshot})
    return redirect(fallback_url)


@login_required
@require_POST
def timer_pause_view(request, pk):
    fallback_url = _safe_next_url(request, reverse('time_tracking:workspace'))
    session = get_object_or_404(TimerSession, pk=pk, user=request.user)
    try:
        TimeTrackingService.pause_timer(request.user, session)
    except (ValidationError, PermissionError) as exc:
        msg = exc.messages[0] if hasattr(exc, 'messages') and exc.messages else str(exc)
        if _wants_json(request):
            return JsonResponse({'error': msg}, status=400)
        messages.error(request, msg)
        return redirect(fallback_url)

    session.refresh_from_db()
    if _wants_json(request):
        return JsonResponse({
            'ok': True,
            'timer': TimeTrackingService.serialize_timer_state(request.user, session=session),
        })
    messages.info(request, _("Timer paused at %(elapsed)s.") % {'elapsed': session.formatted_elapsed})
    return redirect(fallback_url)


@login_required
@require_POST
def timer_resume_view(request, pk):
    fallback_url = _safe_next_url(request, reverse('time_tracking:workspace'))
    session = get_object_or_404(TimerSession, pk=pk, user=request.user)
    switch_action = (request.POST.get('switch_action') or '').strip() or None
    try:
        TimeTrackingService.resume_timer(request.user, session, switch_action=switch_action)
    except TimerConflictError as exc:
        if _wants_json(request):
            return JsonResponse({
                'conflict': True,
                'message': str(exc.message),
                'conflicting_session': TimeTrackingService.serialize_timer_state(
                    request.user, session=exc.conflicting_session
                ),
            }, status=409)
        return render(request, 'modules/time_tracking/timer_conflict.html', {
            'conflicting_session': exc.conflicting_session,
            'resume_session': session,
            'requested_title': session.target_title_snapshot,
            'next_url': fallback_url,
            'action_type': 'RESUME',
        })
    except (ValidationError, PermissionError) as exc:
        msg = exc.messages[0] if hasattr(exc, 'messages') and exc.messages else str(exc)
        if _wants_json(request):
            return JsonResponse({'error': msg}, status=400)
        messages.error(request, msg)
        return redirect(fallback_url)

    session.refresh_from_db()
    if _wants_json(request):
        return JsonResponse({
            'ok': True,
            'timer': TimeTrackingService.serialize_timer_state(request.user, session=session),
        })
    messages.success(request, _("Resumed timer for '%(title)s'.") % {'title': session.target_title_snapshot})
    return redirect(fallback_url)


@login_required
@require_POST
def timer_stop_view(request, pk):
    fallback_url = _safe_next_url(request, reverse('time_tracking:workspace'))
    session = get_object_or_404(TimerSession, pk=pk, user=request.user)
    notes = request.POST.get('notes', None)
    try:
        session, entry = TimeTrackingService.stop_timer(request.user, session, notes=notes)
    except (ValidationError, PermissionError) as exc:
        msg = exc.messages[0] if hasattr(exc, 'messages') and exc.messages else str(exc)
        if _wants_json(request):
            return JsonResponse({'error': msg}, status=400)
        messages.error(request, msg)
        return redirect(fallback_url)

    if _wants_json(request):
        return JsonResponse({
            'ok': True,
            'entry_id': str(entry.pk),
            'formatted_duration': entry.formatted_duration,
            'redirect_url': fallback_url,
        })
    messages.success(
        request,
        _("Stopped timer and saved time entry (%(dur)s) for '%(title)s'.")
        % {'dur': entry.formatted_duration, 'title': entry.target_title_snapshot},
    )
    return redirect(fallback_url)


@login_required
@require_POST
def timer_reset_view(request, pk):
    fallback_url = _safe_next_url(request, reverse('time_tracking:workspace'))
    session = get_object_or_404(TimerSession, pk=pk, user=request.user)
    try:
        TimeTrackingService.reset_timer(request.user, session)
    except (ValidationError, PermissionError) as exc:
        msg = exc.messages[0] if hasattr(exc, 'messages') and exc.messages else str(exc)
        if _wants_json(request):
            return JsonResponse({'error': msg}, status=400)
        messages.error(request, msg)
        return redirect(fallback_url)

    if _wants_json(request):
        return JsonResponse({'ok': True, 'discarded': True})
    messages.warning(
        request,
        _("Timer for '%(title)s' was reset and uncommitted elapsed time was discarded.")
        % {'title': session.target_title_snapshot},
    )
    return redirect(fallback_url)


@login_required
def entry_history_view(request):
    """
    Searchable, filterable, sortable Time History view with pagination.
    Supports filtering by search query, source, target type, category, task, activity, and date range.
    """
    entries_qs = TimeEntry.objects.select_related(
        'task', 'activity', 'study_subject', 'study_topic', 'study_subtopic', 'task_category', 'activity_category', 'timer_session'
    ).filter(user=request.user, is_deleted=False)

    q = request.GET.get('q', '').strip()
    source_filter = request.GET.get('source', '').strip()
    target_type = request.GET.get('target_type', '').strip()
    category_filter = request.GET.get('category', '').strip()
    task_filter = request.GET.get('task', '').strip()
    activity_filter = request.GET.get('activity', '').strip()
    date_from = request.GET.get('date_from', '').strip()
    date_to = request.GET.get('date_to', '').strip()
    sort_by = request.GET.get('sort', '-date').strip()

    if q:
        entries_qs = entries_qs.filter(
            Q(target_title_snapshot__icontains=q)
            | Q(category_name_snapshot__icontains=q)
            | Q(notes__icontains=q)
        )
    if source_filter in ('TIMER', 'MANUAL'):
        entries_qs = entries_qs.filter(source=source_filter)
    if target_type in ('TASK', 'ACTIVITY', 'STUDY'):
        entries_qs = entries_qs.filter(target_type=target_type)
    if task_filter:
        entries_qs = entries_qs.filter(Q(task_id=task_filter) | Q(original_target_id=task_filter))
    if activity_filter:
        entries_qs = entries_qs.filter(Q(activity_id=activity_filter) | Q(original_target_id=activity_filter))

    if category_filter:
        if category_filter.startswith('task:'):
            cat_id = category_filter.split(':', 1)[1]
            entries_qs = entries_qs.filter(Q(task_category_id=cat_id) | Q(original_category_id=cat_id))
        elif category_filter.startswith('activity:'):
            cat_id = category_filter.split(':', 1)[1]
            entries_qs = entries_qs.filter(Q(activity_category_id=cat_id) | Q(original_category_id=cat_id))
        elif category_filter == 'uncategorized':
            entries_qs = entries_qs.filter(
                task_category__isnull=True, activity_category__isnull=True, category_name_snapshot=''
            )

    if date_from:
        try:
            entries_qs = entries_qs.filter(date__gte=date.fromisoformat(date_from))
        except ValueError:
            pass
    if date_to:
        try:
            entries_qs = entries_qs.filter(date__lte=date.fromisoformat(date_to))
        except ValueError:
            pass

    sort_map = {
        '-date': ('-date', '-started_at', '-created_at'),
        'date': ('date', 'started_at', 'created_at'),
        '-duration': ('-duration_seconds', '-date'),
        'duration': ('duration_seconds', '-date'),
    }
    order_fields = sort_map.get(sort_by, ('-date', '-started_at', '-created_at'))
    entries_qs = entries_qs.order_by(*order_fields)

    matched_list = list(entries_qs)
    total_filtered_seconds = sum(e.duration_seconds for e in matched_list)

    paginator = Paginator(matched_list, 20)
    page_obj = paginator.get_page(request.GET.get('page'))

    task_categories = list(TaskCategory.objects.filter(user=request.user).order_by('name'))
    activity_categories = list(ActivityCategory.objects.filter(user=request.user).order_by('name'))
    category_options = (
        [{'value': f'task:{cat.pk}', 'label': f'Task: {cat.name}'} for cat in task_categories]
        + [{'value': f'activity:{cat.pk}', 'label': f'Activity: {cat.name}'} for cat in activity_categories]
    )
    user_tasks = Task.objects.filter(user=request.user, is_deleted=False).order_by('title')
    user_activities = ActivityOccurrence.objects.filter(
        user=request.user, is_deleted=False, is_superseded=False
    ).order_by('-date', 'title')[:40]

    return render(request, 'modules/time_tracking/history.html', {
        'page_obj': page_obj,
        'total_entries': len(matched_list),
        'total_filtered_formatted': format_duration_seconds(total_filtered_seconds, include_seconds=False),
        'category_options': category_options,
        'task_categories': task_categories,
        'activity_categories': activity_categories,
        'user_tasks': user_tasks,
        'user_activities': user_activities,
        'q': q,
        'source_filter': source_filter,
        'target_type': target_type,
        'category_filter': category_filter,
        'task_filter': task_filter,
        'activity_filter': activity_filter,
        'date_from': date_from,
        'date_to': date_to,
        'sort_by': sort_by,
    })


@login_required
def manual_entry_create_view(request):
    initial = {}
    if request.GET.get('task'):
        initial['task'] = request.GET.get('task')
    elif request.GET.get('activity'):
        initial['activity'] = request.GET.get('activity')
    if request.GET.get('date'):
        initial['date'] = request.GET.get('date')

    if request.method == 'POST':
        form = ManualTimeEntryForm(request.POST, user=request.user)
        if form.is_valid():
            cleaned = form.cleaned_data
            try:
                entry = TimeTrackingService.create_manual_entry(
                    user=request.user,
                    task=cleaned.get('task'),
                    activity=cleaned.get('activity'),
                    entry_date=cleaned['date'],
                    start_time=cleaned.get('start_time'),
                    end_time=cleaned.get('end_time'),
                    duration_minutes=cleaned.get('duration_minutes'),
                    crosses_midnight=bool(cleaned.get('crosses_midnight')),
                    notes=cleaned.get('notes', ''),
                )
                messages.success(
                    request,
                    _("Manual time entry saved (%(dur)s).") % {'dur': entry.formatted_duration_compact},
                )
                next_url = _safe_next_url(request, reverse('time_tracking:history'))
                return redirect(next_url)
            except (ValidationError, PermissionError) as exc:
                msg = exc.messages[0] if hasattr(exc, 'messages') and exc.messages else str(exc)
                form.add_error(None, msg)
    else:
        form = ManualTimeEntryForm(user=request.user, initial=initial)

    return render(request, 'modules/time_tracking/manual_entry_form.html', {
        'form': form,
        'is_create': True,
        'prefill_mode': 'ACTIVITY' if (request.POST.get('activity') or request.GET.get('activity')) else 'TASK',
        'next_url': request.GET.get('next', ''),
    })


@login_required
def entry_detail_view(request, pk):
    entry = get_object_or_404(
        TimeEntry.objects.select_related('task', 'activity', 'task_category', 'activity_category', 'timer_session'),
        pk=pk,
        user=request.user,
        is_deleted=False,
    )
    intervals = list(entry.timer_session.intervals.all()) if entry.timer_session_id else []
    return render(request, 'modules/time_tracking/entry_detail.html', {
        'entry': entry,
        'intervals': intervals,
    })


@login_required
def manual_entry_edit_view(request, pk):
    entry = get_object_or_404(TimeEntry, pk=pk, user=request.user, is_deleted=False)
    if entry.source != 'MANUAL':
        messages.error(
            request,
            _("Timer-recorded entries preserve automatic session audit history and cannot be manually edited."),
        )
        return redirect('time_tracking:entry_detail', pk=entry.pk)

    if request.method == 'POST':
        form = ManualTimeEntryForm(request.POST, user=request.user, instance=entry)
        if form.is_valid():
            cleaned = form.cleaned_data
            try:
                TimeTrackingService.update_manual_entry(
                    user=request.user,
                    entry=entry,
                    task=cleaned.get('task'),
                    activity=cleaned.get('activity'),
                    entry_date=cleaned['date'],
                    start_time=cleaned.get('start_time'),
                    end_time=cleaned.get('end_time'),
                    duration_minutes=cleaned.get('duration_minutes'),
                    crosses_midnight=bool(cleaned.get('crosses_midnight')),
                    notes=cleaned.get('notes', ''),
                )
                messages.success(request, _("Manual time entry updated."))
                return redirect('time_tracking:entry_detail', pk=entry.pk)
            except (ValidationError, PermissionError) as exc:
                msg = exc.messages[0] if hasattr(exc, 'messages') and exc.messages else str(exc)
                form.add_error(None, msg)
    else:
        form = ManualTimeEntryForm(user=request.user, instance=entry)

    return render(request, 'modules/time_tracking/manual_entry_form.html', {
        'form': form,
        'entry': entry,
        'is_create': False,
        'prefill_mode': 'ACTIVITY' if entry.target_type == 'ACTIVITY' else 'TASK',
        'next_url': '',
    })


@login_required
@require_POST
def manual_entry_delete_view(request, pk):
    entry = get_object_or_404(TimeEntry, pk=pk, user=request.user, is_deleted=False)
    try:
        TimeTrackingService.delete_manual_entry(request.user, entry)
        messages.success(
            request,
            _("Manual entry '%(title)s' moved to Recycle Bin.") % {'title': entry.effective_target_title},
        )
    except (ValidationError, PermissionError) as exc:
        msg = exc.messages[0] if hasattr(exc, 'messages') and exc.messages else str(exc)
        messages.error(request, msg)
        return redirect('time_tracking:entry_detail', pk=entry.pk)

    return redirect('time_tracking:history')


@login_required
def analytics_view(request):
    """
    Daily & Weekly Time Analytics Dashboard with midnight-crossing awareness,
    overlap deduplication policy, category breakdown, and planned vs actual comparisons.
    """
    today = get_user_today(request.user)
    date_str = request.GET.get('date', '').strip()
    try:
        target_date = date.fromisoformat(date_str) if date_str else today
    except ValueError:
        target_date = today

    daily_analytics = TimeTrackingService.get_daily_analytics(request.user, target_date=target_date)
    weekly_analytics = TimeTrackingService.get_weekly_analytics(request.user, reference_date=target_date)

    return render(request, 'modules/time_tracking/analytics.html', {
        'today_date': today,
        'target_date': target_date,
        'prev_week_date': target_date - timedelta(days=7),
        'next_week_date': target_date + timedelta(days=7),
        'daily_analytics': daily_analytics,
        'weekly_analytics': weekly_analytics,
    })
