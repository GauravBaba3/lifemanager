from datetime import date, timedelta

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext_lazy as _
from django.views.decorators.http import require_POST

from apps.finance.utils import get_month_bounds, get_user_first_day_of_week, get_week_bounds
from apps.goals.models import Goal
from apps.habits.models import Habit
from apps.habits.services import get_user_today
from apps.notes.models import Note
from apps.tasks.models import Task
from apps.time_tracking.models import TimeEntry, format_duration_seconds
from apps.time_tracking.services import TimeTrackingService

from .forms import (
    StudyManualHoursForm,
    StudyQuickNoteForm,
    StudyQuickTaskForm,
    StudyScheduleForm,
    StudySubjectForm,
    StudySubtopicForm,
    StudyTopicForm,
)
from .models import (
    StudyGoalLink,
    StudyHabitLink,
    StudyNoteLink,
    StudySchedule,
    StudySubject,
    StudySubtopic,
    StudyTaskLink,
    StudyTopic,
)
from .services import StudyService


VALID_STUDY_TABS = ('overview', 'subjects', 'planner', 'hours')


def _study_tab_url(tab='overview'):
    base = reverse('study:dashboard')
    if tab and tab != 'overview':
        return f'{base}?tab={tab}'
    return base


def _redirect_study_tab(request, tab):
    params = request.GET.copy()
    params['tab'] = tab
    return redirect(f"{reverse('study:dashboard')}?{params.urlencode()}")


def _safe_next_url(request, default_url):
    next_url = (request.POST.get('next') or request.GET.get('next') or '').strip()
    if next_url.startswith('/') and not next_url.startswith('//'):
        return next_url
    return default_url


# =============================================================================
# STUDY UNIFIED TABBED WORKSPACE
# =============================================================================


@login_required
def study_dashboard_view(request):
    today = get_user_today(request.user)
    raw_tab = request.GET.get('tab', 'overview').strip().lower()
    if raw_tab == 'hub':
        active_tab = 'overview'
    elif raw_tab in VALID_STUDY_TABS:
        active_tab = raw_tab
    else:
        active_tab = 'overview'

    active_subjects_count = StudySubject.objects.filter(
        user=request.user, is_deleted=False, is_archived=False
    ).count()
    today_schedules_count = (
        StudySchedule.objects.filter(user=request.user, is_deleted=False, scheduled_date=today)
        .filter(Q(subject__isnull=True) | Q(subject__is_deleted=False))
        .count()
    )

    context = {
        'today_date': today,
        'active_tab': active_tab,
        'active_subjects_count': active_subjects_count,
        'today_schedules_count': today_schedules_count,
        'clear_filter_url': _study_tab_url(active_tab),
    }

    if active_tab == 'overview':
        first_day = get_user_first_day_of_week(request.user)
        week_start, week_end = get_week_bounds(today, first_day_of_week=first_day)

        subjects = list(
            StudySubject.objects.filter(user=request.user, is_deleted=False, is_archived=False)
            .prefetch_related('topics__subtopics')
            .order_by('name')
        )
        subject_cards = []
        total_topics = 0
        completed_topics = 0
        for subj in subjects:
            prog = StudyService.get_subject_progress(subj)
            tsum = StudyService.get_subject_time_summary(request.user, subj)
            total_topics += prog['total_topics']
            completed_topics += prog['completed_topics']
            subject_cards.append({
                'subject': subj,
                'progress': prog,
                'time': tsum,
            })

        today_schedules = list(
            StudySchedule.objects.select_related('subject', 'topic', 'subtopic')
            .filter(user=request.user, is_deleted=False, scheduled_date=today)
            .filter(Q(subject__isnull=True) | Q(subject__is_deleted=False))
            .order_by('is_completed', 'start_time')
        )
        upcoming_schedules = list(
            StudySchedule.objects.select_related('subject', 'topic', 'subtopic')
            .filter(user=request.user, is_deleted=False, scheduled_date__gt=today, is_completed=False)
            .filter(Q(subject__isnull=True) | Q(subject__is_deleted=False))
            .order_by('scheduled_date', 'start_time')[:6]
        )

        weekly_hours = StudyService.get_study_hours_analytics(request.user, week_start, week_end)
        weekly_planner = StudyService.get_planner_window(request.user, mode='weekly', anchor_date=today)

        linked_task_links = list(
            StudyTaskLink.objects.select_related('subject', 'topic', 'task')
            .filter(
                user=request.user,
                subject__is_deleted=False,
                subject__is_archived=False,
                task__is_deleted=False,
            )
            .exclude(task__status='COMPLETED')
            .order_by('task__due_date', '-task__priority')[:8]
        )
        overdue_study_tasks = sum(1 for lnk in linked_task_links if lnk.task.is_overdue)

        context.update({
            'week_start': week_start,
            'week_end': week_end,
            'subject_cards': subject_cards,
            'subject_count': len(subjects),
            'total_topics': total_topics,
            'completed_topics': completed_topics,
            'today_schedules': today_schedules,
            'upcoming_schedules': upcoming_schedules,
            'weekly_hours': weekly_hours,
            'weekly_planner': weekly_planner,
            'linked_task_links': linked_task_links,
            'overdue_study_tasks': overdue_study_tasks,
            'manual_form': StudyManualHoursForm(user=request.user),
        })

    elif active_tab == 'subjects':
        q = request.GET.get('q', '').strip()
        show_archived = request.GET.get('archived') == '1'

        qs = StudySubject.objects.filter(user=request.user, is_deleted=False).prefetch_related('topics__subtopics')
        if not show_archived:
            qs = qs.filter(is_archived=False)
        if q:
            qs = qs.filter(Q(name__icontains=q) | Q(description__icontains=q))

        subject_cards = []
        for subj in qs.order_by('is_archived', 'name'):
            subject_cards.append({
                'subject': subj,
                'progress': StudyService.get_subject_progress(subj),
                'time': StudyService.get_subject_time_summary(request.user, subj),
            })

        context.update({
            'subject_cards': subject_cards,
            'q': q,
            'show_archived': show_archived,
        })

    elif active_tab == 'planner':
        mode = request.GET.get('mode', 'weekly').strip().lower()
        if mode not in ('daily', 'weekly'):
            mode = 'weekly'

        anchor_raw = request.GET.get('date', '').strip()
        try:
            anchor_date = date.fromisoformat(anchor_raw) if anchor_raw else today
        except ValueError:
            anchor_date = today

        window = StudyService.get_planner_window(request.user, mode=mode, anchor_date=anchor_date)
        step = 1 if mode == 'daily' else 7
        prev_date = anchor_date - timedelta(days=step)
        next_date = anchor_date + timedelta(days=step)

        quick_form = StudyScheduleForm(user=request.user)
        if request.GET.get('date'):
            quick_form.fields['scheduled_date'].initial = anchor_date

        context.update({
            'mode': mode,
            'anchor_date': anchor_date,
            'prev_date': prev_date,
            'next_date': next_date,
            'window': window,
            'quick_form': quick_form,
        })

    else:
        period = request.GET.get('period', 'monthly').strip().lower()
        subject_id = request.GET.get('subject', '').strip()
        date_from = request.GET.get('date_from', '').strip()
        date_to = request.GET.get('date_to', '').strip()

        first_day = get_user_first_day_of_week(request.user)
        if period == 'daily':
            start_date, end_date = today, today
            period_label = today.strftime('%B %d, %Y')
        elif period == 'weekly':
            start_date, end_date = get_week_bounds(today, first_day_of_week=first_day)
            period_label = f"{start_date.strftime('%b %d')} – {end_date.strftime('%b %d, %Y')}"
        elif period == 'custom' and date_from and date_to:
            try:
                start_date = date.fromisoformat(date_from)
                end_date = date.fromisoformat(date_to)
                if end_date < start_date:
                    start_date, end_date = end_date, start_date
                period_label = f"{start_date.strftime('%b %d')} – {end_date.strftime('%b %d, %Y')}"
            except ValueError:
                period = 'monthly'
                start_date, end_date = get_month_bounds(today)
                period_label = today.strftime('%B %Y')
        else:
            period = 'monthly'
            start_date, end_date = get_month_bounds(today)
            period_label = today.strftime('%B %Y')

        selected_subject = None
        if subject_id:
            selected_subject = StudySubject.objects.filter(user=request.user, pk=subject_id, is_deleted=False).first()

        analytics = StudyService.get_study_hours_analytics(
            request.user, start_date, end_date, subject_filter=selected_subject
        )
        subjects = list(StudySubject.objects.filter(user=request.user, is_deleted=False).order_by('is_archived', 'name'))
        manual_form = StudyManualHoursForm(user=request.user, subject=selected_subject)

        context.update({
            'period': period,
            'period_label': period_label,
            'start_date': start_date,
            'end_date': end_date,
            'analytics': analytics,
            'subjects': subjects,
            'selected_subject': selected_subject,
            'manual_form': manual_form,
        })

    return render(request, 'modules/study/workspace.html', context)


# =============================================================================
# STUDY SUBJECTS CRUD & CURRICULUM TREE
# =============================================================================


@login_required
def subject_list_view(request):
    return _redirect_study_tab(request, 'subjects')


@login_required
def subject_create_view(request):
    if request.method == 'POST':
        form = StudySubjectForm(request.POST, user=request.user)
        if form.is_valid():
            c = form.cleaned_data
            try:
                subj = StudyService.create_subject(
                    user=request.user,
                    name=c['name'],
                    color=c.get('color', '#3B82F6'),
                    icon=c.get('icon', 'book-open'),
                    description=c.get('description', ''),
                    target_hours=c.get('target_hours'),
                )
                messages.success(request, _("Study subject created."))
                return redirect('study:subject_detail', pk=subj.pk)
            except ValidationError as exc:
                msg = exc.messages[0] if hasattr(exc, 'messages') and exc.messages else str(exc)
                form.add_error(None, msg)
    else:
        form = StudySubjectForm(user=request.user)
    return render(request, 'modules/study/subject_form.html', {'form': form, 'is_create': True})


@login_required
def subject_detail_view(request, pk):
    subject = get_object_or_404(StudySubject, pk=pk, user=request.user, is_deleted=False)
    topics = list(
        subject.topics.filter(is_deleted=False)
        .prefetch_related('subtopics')
        .order_by('order', 'created_at', 'name')
    )
    topic_rows = []
    for topic in topics:
        subs = [s for s in topic.subtopics.all() if not s.is_deleted]
        topic_rows.append({
            'topic': topic,
            'subtopics': subs,
            'subtopic_form': StudySubtopicForm(user=request.user, topic=topic),
        })

    progress = StudyService.get_subject_progress(subject)
    time_summary = StudyService.get_subject_time_summary(request.user, subject)

    task_links = list(
        StudyTaskLink.objects.select_related('task', 'topic', 'subtopic')
        .filter(user=request.user, subject=subject, task__is_deleted=False)
        .order_by('task__status', 'task__due_date', '-task__priority')
    )
    goal_links = list(
        StudyGoalLink.objects.select_related('goal', 'topic')
        .filter(user=request.user, subject=subject, goal__is_deleted=False)
        .order_by('goal__status', 'goal__deadline')
    )
    habit_links = list(
        StudyHabitLink.objects.select_related('habit')
        .filter(user=request.user, subject=subject, habit__is_deleted=False)
        .order_by('habit__title')
    )
    note_links = list(
        StudyNoteLink.objects.select_related('note', 'topic', 'subtopic')
        .filter(user=request.user, subject=subject, note__is_deleted=False)
        .order_by('-note__is_pinned', '-note__updated_at')
    )

    upcoming_schedules = list(
        StudySchedule.objects.select_related('topic', 'subtopic')
        .filter(user=request.user, subject=subject, is_deleted=False)
        .order_by('is_completed', 'scheduled_date', 'start_time')[:10]
    )

    # Available unlinked items for quick linking dropdowns
    linked_task_ids = [tl.task_id for tl in task_links]
    available_tasks = list(
        Task.objects.filter(user=request.user, is_deleted=False).exclude(pk__in=linked_task_ids).order_by('title')[:40]
    )
    linked_goal_ids = [gl.goal_id for gl in goal_links]
    available_goals = list(
        Goal.objects.filter(user=request.user, is_deleted=False, is_archived=False).exclude(pk__in=linked_goal_ids).order_by('title')[:30]
    )
    linked_habit_ids = [hl.habit_id for hl in habit_links]
    available_habits = list(
        Habit.objects.filter(user=request.user, is_deleted=False, is_archived=False).exclude(pk__in=linked_habit_ids).order_by('title')[:30]
    )
    linked_note_ids = [nl.note_id for nl in note_links]
    available_notes = list(
        Note.objects.filter(user=request.user, is_deleted=False).exclude(pk__in=linked_note_ids).order_by('-updated_at')[:30]
    )

    return render(request, 'modules/study/subject_detail.html', {
        'subject': subject,
        'topics': topics,
        'topic_rows': topic_rows,
        'progress': progress,
        'time_summary': time_summary,
        'topic_form': StudyTopicForm(user=request.user, subject=subject),
        'hours_form': StudyManualHoursForm(user=request.user, subject=subject),
        'quick_task_form': StudyQuickTaskForm(user=request.user, subject=subject),
        'quick_note_form': StudyQuickNoteForm(user=request.user, subject=subject),
        'task_links': task_links,
        'goal_links': goal_links,
        'habit_links': habit_links,
        'note_links': note_links,
        'upcoming_schedules': upcoming_schedules,
        'available_tasks': available_tasks,
        'available_goals': available_goals,
        'available_habits': available_habits,
        'available_notes': available_notes,
        'recent_time_entries': time_summary['entries'][:10],
    })


@login_required
def subject_edit_view(request, pk):
    subject = get_object_or_404(StudySubject, pk=pk, user=request.user, is_deleted=False)
    if request.method == 'POST':
        form = StudySubjectForm(request.POST, instance=subject, user=request.user)
        if form.is_valid():
            c = form.cleaned_data
            try:
                StudyService.update_subject(
                    user=request.user,
                    subject=subject,
                    name=c['name'],
                    color=c.get('color', '#3B82F6'),
                    icon=c.get('icon', 'book-open'),
                    description=c.get('description', ''),
                    target_hours=c.get('target_hours'),
                    update_target_hours=True,
                )
                messages.success(request, _("Study subject updated."))
                return redirect('study:subject_detail', pk=subject.pk)
            except ValidationError as exc:
                msg = exc.messages[0] if hasattr(exc, 'messages') and exc.messages else str(exc)
                form.add_error(None, msg)
    else:
        form = StudySubjectForm(instance=subject, user=request.user)
    return render(request, 'modules/study/subject_form.html', {
        'form': form,
        'subject': subject,
        'is_create': False,
    })


@login_required
@require_POST
def subject_archive_view(request, pk):
    subject = get_object_or_404(StudySubject, pk=pk, user=request.user, is_deleted=False)
    StudyService.toggle_archive_subject(request.user, subject)
    messages.success(request, _("Subject archived.") if subject.is_archived else _("Subject restored to active curriculum."))
    return redirect(_safe_next_url(request, reverse('study:subject_detail', args=[subject.pk])))


@login_required
@require_POST
def subject_delete_view(request, pk):
    subject = get_object_or_404(StudySubject, pk=pk, user=request.user, is_deleted=False)
    StudyService.delete_subject(request.user, subject)
    messages.success(request, _("Study subject moved to Recycle Bin (logged study hours preserved via snapshot)."))
    return redirect(_study_tab_url('subjects'))


# =============================================================================
# TOPICS & SUBTOPICS CRUD & TOGGLES
# =============================================================================


@login_required
@require_POST
def topic_create_view(request, subject_pk):
    subject = get_object_or_404(StudySubject, pk=subject_pk, user=request.user, is_deleted=False)
    form = StudyTopicForm(request.POST, user=request.user, subject=subject)
    if form.is_valid():
        c = form.cleaned_data
        try:
            StudyService.create_topic(
                user=request.user,
                subject=subject,
                name=c['name'],
                description=c.get('description', ''),
                order=c.get('order', 0),
            )
            messages.success(request, _("Topic added."))
        except ValidationError as exc:
            msg = exc.messages[0] if hasattr(exc, 'messages') and exc.messages else str(exc)
            messages.error(request, msg)
    else:
        messages.error(request, _("Topic name is required and must be unique within this subject."))
    return redirect('study:subject_detail', pk=subject.pk)


@login_required
def topic_redirect_view(request, pk):
    topic = get_object_or_404(StudyTopic, pk=pk, user=request.user, is_deleted=False, subject__is_deleted=False)
    return redirect(f"{reverse('study:subject_detail', args=[topic.subject_id])}#topic-{topic.pk}")


@login_required
def topic_edit_view(request, pk):
    topic = get_object_or_404(StudyTopic, pk=pk, user=request.user, is_deleted=False, subject__is_deleted=False)
    if request.method == 'POST':
        form = StudyTopicForm(request.POST, instance=topic, user=request.user, subject=topic.subject)
        if form.is_valid():
            c = form.cleaned_data
            try:
                StudyService.update_topic(
                    user=request.user,
                    topic=topic,
                    name=c['name'],
                    description=c.get('description', ''),
                    order=c.get('order', 0),
                )
                messages.success(request, _("Topic updated."))
                return redirect('study:subject_detail', pk=topic.subject_id)
            except ValidationError as exc:
                msg = exc.messages[0] if hasattr(exc, 'messages') and exc.messages else str(exc)
                form.add_error(None, msg)
    else:
        form = StudyTopicForm(instance=topic, user=request.user, subject=topic.subject)
    return render(request, 'modules/study/topic_form.html', {'form': form, 'topic': topic, 'subject': topic.subject})


@login_required
@require_POST
def topic_toggle_view(request, pk):
    topic = get_object_or_404(StudyTopic, pk=pk, user=request.user, is_deleted=False, subject__is_deleted=False)
    StudyService.toggle_topic_completion(request.user, topic)
    return redirect(_safe_next_url(request, f"{reverse('study:subject_detail', args=[topic.subject_id])}#topic-{topic.pk}"))


@login_required
@require_POST
def topic_delete_view(request, pk):
    topic = get_object_or_404(StudyTopic, pk=pk, user=request.user, is_deleted=False, subject__is_deleted=False)
    subject_id = topic.subject_id
    StudyService.delete_topic(request.user, topic)
    messages.success(request, _("Topic moved to Recycle Bin."))
    return redirect('study:subject_detail', pk=subject_id)


@login_required
@require_POST
def subtopic_create_view(request, topic_pk):
    topic = get_object_or_404(StudyTopic, pk=topic_pk, user=request.user, is_deleted=False, subject__is_deleted=False)
    form = StudySubtopicForm(request.POST, user=request.user, topic=topic)
    if form.is_valid():
        c = form.cleaned_data
        try:
            StudyService.create_subtopic(
                user=request.user,
                topic=topic,
                name=c['name'],
                notes=c.get('notes', ''),
                order=c.get('order', 0),
            )
            messages.success(request, _("Subtopic added."))
        except ValidationError as exc:
            msg = exc.messages[0] if hasattr(exc, 'messages') and exc.messages else str(exc)
            messages.error(request, msg)
    else:
        messages.error(request, _("Subtopic name is required and must be unique within this topic."))
    return redirect(f"{reverse('study:subject_detail', args=[topic.subject_id])}#topic-{topic.pk}")


@login_required
def subtopic_redirect_view(request, pk):
    sub = get_object_or_404(
        StudySubtopic, pk=pk, user=request.user, is_deleted=False,
        topic__is_deleted=False, topic__subject__is_deleted=False,
    )
    return redirect(f"{reverse('study:subject_detail', args=[sub.topic.subject_id])}#topic-{sub.topic_id}")


@login_required
def subtopic_edit_view(request, pk):
    sub = get_object_or_404(
        StudySubtopic, pk=pk, user=request.user, is_deleted=False,
        topic__is_deleted=False, topic__subject__is_deleted=False,
    )
    if request.method == 'POST':
        form = StudySubtopicForm(request.POST, instance=sub, user=request.user, topic=sub.topic)
        if form.is_valid():
            c = form.cleaned_data
            try:
                StudyService.update_subtopic(
                    user=request.user,
                    subtopic=sub,
                    name=c['name'],
                    notes=c.get('notes', ''),
                    order=c.get('order', 0),
                )
                messages.success(request, _("Subtopic updated."))
                return redirect(f"{reverse('study:subject_detail', args=[sub.topic.subject_id])}#topic-{sub.topic_id}")
            except ValidationError as exc:
                msg = exc.messages[0] if hasattr(exc, 'messages') and exc.messages else str(exc)
                form.add_error(None, msg)
    else:
        form = StudySubtopicForm(instance=sub, user=request.user, topic=sub.topic)
    return render(request, 'modules/study/subtopic_form.html', {'form': form, 'subtopic': sub, 'topic': sub.topic})


@login_required
@require_POST
def subtopic_toggle_view(request, pk):
    sub = get_object_or_404(
        StudySubtopic, pk=pk, user=request.user, is_deleted=False,
        topic__is_deleted=False, topic__subject__is_deleted=False,
    )
    StudyService.toggle_subtopic_completion(request.user, sub)
    return redirect(_safe_next_url(request, f"{reverse('study:subject_detail', args=[sub.topic.subject_id])}#topic-{sub.topic_id}"))


@login_required
@require_POST
def subtopic_delete_view(request, pk):
    sub = get_object_or_404(
        StudySubtopic, pk=pk, user=request.user, is_deleted=False,
        topic__is_deleted=False, topic__subject__is_deleted=False,
    )
    subject_id = sub.topic.subject_id
    topic_id = sub.topic_id
    StudyService.delete_subtopic(request.user, sub)
    messages.success(request, _("Subtopic moved to Recycle Bin."))
    return redirect(f"{reverse('study:subject_detail', args=[subject_id])}#topic-{topic_id}")


# =============================================================================
# STUDY PLANNER (SCHEDULED SESSIONS & PLANNED VS ACTUAL)
# =============================================================================


@login_required
def study_planner_view(request):
    return _redirect_study_tab(request, 'planner')


@login_required
def schedule_create_view(request):
    if request.method == 'POST':
        form = StudyScheduleForm(request.POST, user=request.user)
        if form.is_valid():
            c = form.cleaned_data
            try:
                StudyService.create_schedule(
                    user=request.user,
                    subject=c['subject'],
                    scheduled_date=c['scheduled_date'],
                    allocated_minutes=c['allocated_minutes'],
                    topic=c.get('topic'),
                    subtopic=c.get('subtopic'),
                    start_time=c.get('start_time'),
                    end_time=c.get('end_time'),
                    notes=c.get('notes', ''),
                )
                messages.success(request, _("Study session scheduled."))
                return redirect(f"{_study_tab_url('planner')}&date={c['scheduled_date'].isoformat()}")
            except (ValidationError, PermissionError) as exc:
                msg = exc.messages[0] if hasattr(exc, 'messages') and exc.messages else str(exc)
                form.add_error(None, msg)
    else:
        initial = {}
        if request.GET.get('subject'):
            initial['subject'] = request.GET.get('subject')
        if request.GET.get('date'):
            initial['scheduled_date'] = request.GET.get('date')
        form = StudyScheduleForm(user=request.user, initial=initial)
    return render(request, 'modules/study/schedule_form.html', {'form': form, 'is_create': True})


@login_required
def schedule_edit_view(request, pk):
    schedule = get_object_or_404(StudySchedule, pk=pk, user=request.user, is_deleted=False)
    if request.method == 'POST':
        form = StudyScheduleForm(request.POST, instance=schedule, user=request.user)
        if form.is_valid():
            c = form.cleaned_data
            try:
                StudyService.update_schedule(
                    user=request.user,
                    schedule=schedule,
                    subject=c['subject'],
                    scheduled_date=c['scheduled_date'],
                    allocated_minutes=c['allocated_minutes'],
                    topic=c.get('topic'),
                    subtopic=c.get('subtopic'),
                    start_time=c.get('start_time'),
                    end_time=c.get('end_time'),
                    notes=c.get('notes', ''),
                    update_hierarchy=True,
                    update_times=True,
                )
                messages.success(request, _("Study schedule updated."))
                return redirect(f"{_study_tab_url('planner')}&date={c['scheduled_date'].isoformat()}")
            except (ValidationError, PermissionError) as exc:
                msg = exc.messages[0] if hasattr(exc, 'messages') and exc.messages else str(exc)
                form.add_error(None, msg)
    else:
        form = StudyScheduleForm(instance=schedule, user=request.user)
    return render(request, 'modules/study/schedule_form.html', {'form': form, 'schedule': schedule, 'is_create': False})


@login_required
@require_POST
def schedule_toggle_view(request, pk):
    schedule = get_object_or_404(StudySchedule, pk=pk, user=request.user, is_deleted=False)
    StudyService.toggle_schedule_completion(request.user, schedule)
    return redirect(_safe_next_url(request, f"{_study_tab_url('planner')}&date={schedule.scheduled_date.isoformat()}"))


@login_required
@require_POST
def schedule_delete_view(request, pk):
    schedule = get_object_or_404(StudySchedule, pk=pk, user=request.user, is_deleted=False)
    d_iso = schedule.scheduled_date.isoformat()
    StudyService.delete_schedule(request.user, schedule)
    messages.success(request, _("Study schedule moved to Recycle Bin."))
    return redirect(f"{_study_tab_url('planner')}&date={d_iso}")


# =============================================================================
# STUDY HOURS LOG & ANALYTICS (REUSING APPS.TIME_TRACKING)
# =============================================================================


@login_required
def study_hours_view(request):
    return _redirect_study_tab(request, 'hours')


@login_required
@require_POST
def study_hours_log_view(request):
    fallback = _safe_next_url(request, _study_tab_url('hours'))
    form = StudyManualHoursForm(request.POST, user=request.user)
    if form.is_valid():
        c = form.cleaned_data
        try:
            entry = TimeTrackingService.create_manual_entry(
                user=request.user,
                study_subject=c['subject'],
                study_topic=c.get('topic'),
                study_subtopic=c.get('subtopic'),
                entry_date=c['date'],
                start_time=c.get('start_time'),
                end_time=c.get('end_time'),
                duration_minutes=c.get('duration_minutes'),
                crosses_midnight=bool(c.get('crosses_midnight')),
                notes=c.get('notes', ''),
            )
            messages.success(
                request,
                _("Study time logged cleanly via Time Tracking (%(dur)s).") % {'dur': entry.formatted_duration_compact},
            )
        except (ValidationError, PermissionError) as exc:
            msg = exc.messages[0] if hasattr(exc, 'messages') and exc.messages else str(exc)
            messages.error(request, msg)
    else:
        messages.error(request, _("Please select a study subject, valid date, and duration or start/end time."))
    return redirect(fallback)


@login_required
def study_hours_edit_view(request, pk):
    entry = get_object_or_404(TimeEntry, pk=pk, user=request.user, is_deleted=False, target_type='STUDY')
    if entry.source != 'MANUAL':
        messages.error(request, _("Timer-recorded entries are read-only snapshots."))
        return redirect(_study_tab_url('hours'))

    if request.method == 'POST':
        form = StudyManualHoursForm(request.POST, user=request.user, instance=entry)
        if form.is_valid():
            c = form.cleaned_data
            try:
                TimeTrackingService.update_manual_entry(
                    user=request.user,
                    entry=entry,
                    study_subject=c['subject'],
                    study_topic=c.get('topic'),
                    study_subtopic=c.get('subtopic'),
                    entry_date=c['date'],
                    start_time=c.get('start_time'),
                    end_time=c.get('end_time'),
                    duration_minutes=c.get('duration_minutes'),
                    crosses_midnight=bool(c.get('crosses_midnight')),
                    notes=c.get('notes', ''),
                )
                messages.success(request, _("Study hour entry updated."))
                return redirect(_study_tab_url('hours'))
            except (ValidationError, PermissionError) as exc:
                msg = exc.messages[0] if hasattr(exc, 'messages') and exc.messages else str(exc)
                form.add_error(None, msg)
    else:
        form = StudyManualHoursForm(user=request.user, instance=entry)
    return render(request, 'modules/study/hours_edit.html', {'form': form, 'entry': entry})


@login_required
@require_POST
def study_hours_delete_view(request, pk):
    entry = get_object_or_404(TimeEntry, pk=pk, user=request.user, is_deleted=False, target_type='STUDY')
    try:
        TimeTrackingService.delete_manual_entry(request.user, entry)
        messages.success(request, _("Study entry moved to Recycle Bin."))
    except ValidationError as exc:
        msg = exc.messages[0] if hasattr(exc, 'messages') and exc.messages else str(exc)
        messages.error(request, msg)
    return redirect(_safe_next_url(request, _study_tab_url('hours')))


# =============================================================================
# INTEGRATIONS WITH TASKS, GOALS, HABITS & NOTES
# =============================================================================


@login_required
@require_POST
def study_task_create_view(request, subject_pk):
    subject = get_object_or_404(StudySubject, pk=subject_pk, user=request.user, is_deleted=False)
    form = StudyQuickTaskForm(request.POST, user=request.user, subject=subject)
    if form.is_valid():
        c = form.cleaned_data
        try:
            StudyService.create_and_link_study_task(
                user=request.user,
                subject=subject,
                title=c['title'],
                priority=c['priority'],
                due_date=c.get('due_date'),
                estimated_duration_minutes=c.get('estimated_duration_minutes'),
                description=c.get('description', ''),
                topic=c.get('topic'),
            )
            messages.success(request, _("Study task created in Tasks & linked to subject."))
        except (ValidationError, PermissionError) as exc:
            msg = exc.messages[0] if hasattr(exc, 'messages') and exc.messages else str(exc)
            messages.error(request, msg)
    else:
        messages.error(request, _("Please enter a valid task title."))
    return redirect('study:subject_detail', pk=subject.pk)


@login_required
@require_POST
def study_task_link_view(request, subject_pk):
    subject = get_object_or_404(StudySubject, pk=subject_pk, user=request.user, is_deleted=False)
    task_id = request.POST.get('task')
    topic_id = request.POST.get('topic') or None
    task = get_object_or_404(Task, pk=task_id, user=request.user, is_deleted=False)
    topic = get_object_or_404(StudyTopic, pk=topic_id, user=request.user, is_deleted=False) if topic_id else None
    try:
        StudyService.link_existing_task(request.user, subject, task, topic=topic)
        messages.success(request, _("Task linked to subject."))
    except (ValidationError, PermissionError) as exc:
        messages.error(request, str(exc))
    return redirect('study:subject_detail', pk=subject.pk)


@login_required
@require_POST
def study_task_unlink_view(request, pk):
    link = get_object_or_404(StudyTaskLink, pk=pk, user=request.user)
    subject_id = link.subject_id
    StudyService.unlink_study_task(request.user, link)
    messages.success(request, _("Task unlinked from subject."))
    return redirect('study:subject_detail', pk=subject_id)


@login_required
@require_POST
def study_goal_link_view(request, subject_pk):
    subject = get_object_or_404(StudySubject, pk=subject_pk, user=request.user, is_deleted=False)
    goal_id = request.POST.get('goal')
    goal = get_object_or_404(Goal, pk=goal_id, user=request.user, is_deleted=False)
    try:
        StudyService.link_goal(request.user, subject, goal)
        messages.success(request, _("Goal linked to subject."))
    except (ValidationError, PermissionError) as exc:
        messages.error(request, str(exc))
    return redirect('study:subject_detail', pk=subject.pk)


@login_required
@require_POST
def study_goal_unlink_view(request, pk):
    link = get_object_or_404(StudyGoalLink, pk=pk, user=request.user)
    subject_id = link.subject_id
    StudyService.unlink_study_goal(request.user, link)
    messages.success(request, _("Goal unlinked from subject."))
    return redirect('study:subject_detail', pk=subject_id)


@login_required
@require_POST
def study_habit_link_view(request, subject_pk):
    subject = get_object_or_404(StudySubject, pk=subject_pk, user=request.user, is_deleted=False)
    habit_id = request.POST.get('habit')
    habit = get_object_or_404(Habit, pk=habit_id, user=request.user, is_deleted=False)
    try:
        StudyService.link_habit(request.user, subject, habit)
        messages.success(request, _("Habit linked to subject."))
    except (ValidationError, PermissionError) as exc:
        messages.error(request, str(exc))
    return redirect('study:subject_detail', pk=subject.pk)


@login_required
@require_POST
def study_habit_unlink_view(request, pk):
    link = get_object_or_404(StudyHabitLink, pk=pk, user=request.user)
    subject_id = link.subject_id
    StudyService.unlink_study_habit(request.user, link)
    messages.success(request, _("Habit unlinked from subject."))
    return redirect('study:subject_detail', pk=subject_id)


@login_required
@require_POST
def study_note_create_view(request, subject_pk):
    subject = get_object_or_404(StudySubject, pk=subject_pk, user=request.user, is_deleted=False)
    form = StudyQuickNoteForm(request.POST, user=request.user, subject=subject)
    if form.is_valid():
        c = form.cleaned_data
        try:
            StudyService.create_and_link_study_note(
                user=request.user,
                subject=subject,
                title=c['title'],
                content=c['content'],
                topic=c.get('topic'),
            )
            messages.success(request, _("Revision note created in Notes & linked to subject."))
        except (ValidationError, PermissionError) as exc:
            msg = exc.messages[0] if hasattr(exc, 'messages') and exc.messages else str(exc)
            messages.error(request, msg)
    else:
        messages.error(request, _("Please enter both note title and content."))
    return redirect('study:subject_detail', pk=subject.pk)


@login_required
@require_POST
def study_note_link_view(request, subject_pk):
    subject = get_object_or_404(StudySubject, pk=subject_pk, user=request.user, is_deleted=False)
    note_id = request.POST.get('note')
    topic_id = request.POST.get('topic') or None
    note = get_object_or_404(Note, pk=note_id, user=request.user, is_deleted=False)
    topic = get_object_or_404(StudyTopic, pk=topic_id, user=request.user, is_deleted=False) if topic_id else None
    try:
        StudyService.link_note(request.user, subject, note, topic=topic)
        messages.success(request, _("Note linked to subject."))
    except (ValidationError, PermissionError) as exc:
        messages.error(request, str(exc))
    return redirect('study:subject_detail', pk=subject.pk)


@login_required
@require_POST
def study_note_unlink_view(request, pk):
    link = get_object_or_404(StudyNoteLink, pk=pk, user=request.user)
    subject_id = link.subject_id
    StudyService.unlink_study_note(request.user, link)
    messages.success(request, _("Note unlinked from subject."))
    return redirect('study:subject_detail', pk=subject_id)
