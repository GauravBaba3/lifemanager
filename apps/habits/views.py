import datetime
from django.shortcuts import render, redirect, get_object_or_404
from django.urls import reverse
from django.contrib.auth.decorators import login_required
from django.views.decorators.http import require_POST
from django.contrib import messages
from django.db.models import Q, Count
from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _

from apps.common.models import Tag
from apps.common.services import resolve_user_tags
from .models import Habit, HabitLog
from .forms import HabitForm
from .services import HabitService, get_user_today


def _parse_date(date_str, fallback):
    if date_str:
        try:
            return datetime.date.fromisoformat(date_str)
        except ValueError:
            pass
    return fallback


# =============================================================================
# 1. HABIT LIST & DAILY CHECK-IN BOARD
# =============================================================================

@login_required
def habit_list_view(request):
    """
    Displays habits with search, filters, sorting, and today/selected-date manual completion board.
    Never marks active today as missed prematurely.
    """
    user = request.user
    # Synchronize elapsed past scheduled days strictly before user_today idempotently on view load
    HabitService.sync_missed_occurrences(user)
    user_today = get_user_today(user)
    target_date = _parse_date(request.GET.get('date'), user_today)

    query = request.GET.get('q', '').strip()
    freq_filter = request.GET.get('frequency', '')
    tag_id = request.GET.get('tag', '').strip()
    state_filter = request.GET.get('state', 'active')  # active, archived, all, scheduled_today
    sort_by = request.GET.get('sort', 'title')

    habits_qs = Habit.objects.filter(user=user, is_deleted=False).prefetch_related('tags')

    if state_filter == 'archived':
        habits_qs = habits_qs.filter(is_archived=True)
    elif state_filter != 'all':
        habits_qs = habits_qs.filter(is_archived=False)

    if freq_filter in ('DAILY', 'WEEKLY', 'CUSTOM'):
        habits_qs = habits_qs.filter(frequency=freq_filter)

    if tag_id:
        habits_qs = habits_qs.filter(tags__id=tag_id, tags__is_deleted=False).distinct()

    if query:
        habits_qs = habits_qs.filter(
            Q(title__icontains=query) | Q(description__icontains=query)
        )

    valid_sorts = {
        'title': 'title',
        '-title': '-title',
        'start_date': 'start_date',
        '-start_date': '-start_date',
        '-created_at': '-created_at',
        'created_at': 'created_at',
    }
    habits = list(habits_qs.order_by(valid_sorts.get(sort_by, 'title')))

    logs_on_date = {
        l.habit_id: l for l in HabitLog.objects.filter(
            user=user,
            date=target_date,
            habit__isnull=False
        )
    }

    habit_cards = []
    for h in habits:
        rules = list(h.schedule_rules.all())
        log = logs_on_date.get(h.pk)
        is_scheduled = HabitService.is_scheduled_on_date(h, target_date, rules_list=rules, log=log)
        if state_filter == 'scheduled_date' and not is_scheduled:
            continue
        day_status = HabitService.get_occurrence_status_for_date(
            h, target_date, log=log, user_today=user_today, rules_list=rules
        )
        streaks = HabitService.calculate_streaks(h, user)
        monthly = HabitService.get_monthly_summary(h, user)
        habit_cards.append({
            'habit': h,
            'is_scheduled': is_scheduled,
            'day_status': day_status,
            'log': log,
            'current_streak': streaks['current_streak'],
            'longest_streak': streaks['longest_streak'],
            'monthly_pct': monthly['completion_percentage'],
        })

    if sort_by == '-streak':
        habit_cards.sort(key=lambda c: (c['current_streak'], c['longest_streak']), reverse=True)

    widget_data = HabitService.get_dashboard_widget_data(user)
    tags = Tag.objects.filter(user=user, is_deleted=False).order_by('name')

    context = {
        'habit_cards': habit_cards,
        'target_date': target_date,
        'user_today': user_today,
        'prev_date': target_date - datetime.timedelta(days=1),
        'next_date': target_date + datetime.timedelta(days=1),
        'tags': tags,
        'widget_data': widget_data,
        'query': query,
        'freq_filter': freq_filter,
        'tag_id': tag_id,
        'state_filter': state_filter,
        'sort_by': sort_by,
        'clear_filter_url': f"{reverse('habits:list')}?date={target_date.isoformat()}",
    }
    return render(request, 'modules/habits/habit_list.html', context)


# =============================================================================
# 2. HABIT DETAIL & ANALYTICS
# =============================================================================

@login_required
def habit_detail_view(request, pk):
    """
    Detailed Habit analytics, streak stats, effective-date schedule rules,
    historical execution logs, and related goals.
    """
    habit = get_object_or_404(Habit, pk=pk, user=request.user, is_deleted=False)
    # Synchronize elapsed past misses for this habit on view load (never marks active today missed)
    HabitService.sync_missed_occurrences(request.user, habit=habit)
    user_today = get_user_today(request.user)
    target_date = _parse_date(request.GET.get('date'), user_today)

    overall = HabitService.get_habit_analytics(habit, request.user)
    weekly = HabitService.get_weekly_summary(habit, request.user)
    monthly = HabitService.get_monthly_summary(habit, request.user)
    schedule_rules = list(habit.schedule_rules.all().order_by('-effective_from', '-created_at'))
    logs = list(habit.logs.all().order_by('-date')[:60])
    reschedule_logs = list(habit.reschedule_logs.all().order_by('-rescheduled_at')[:30])

    day_log = HabitLog.objects.filter(habit=habit, date=target_date, user=request.user).first()
    is_scheduled_target = HabitService.is_scheduled_on_date(habit, target_date, log=day_log)
    day_status = HabitService.get_occurrence_status_for_date(
        habit, target_date, log=day_log, user_today=user_today
    )

    related_goals = []
    if hasattr(habit, 'goal_links'):
        related_goals = [
            link.goal for link in habit.goal_links.filter(
                user=request.user,
                goal__is_deleted=False
            ).select_related('goal').prefetch_related('goal__tags')
        ]

    context = {
        'habit': habit,
        'user_today': user_today,
        'target_date': target_date,
        'is_scheduled_target': is_scheduled_target,
        'day_status': day_status,
        'day_log': day_log,
        'overall': overall,
        'weekly': weekly,
        'monthly': monthly,
        'schedule_rules': schedule_rules,
        'logs': logs,
        'reschedule_logs': reschedule_logs,
        'related_goals': related_goals,
    }
    return render(request, 'modules/habits/habit_detail.html', context)


@login_required
def habit_analytics_view(request):
    """
    Comprehensive cross-habit analytics (daily/weekly/monthly summaries, consistency trends,
    and preserved historical archive for deleted/purged habits).
    """
    # Sync elapsed past misses before computing global analytics (never marks today missed)
    HabitService.sync_missed_occurrences(request.user)
    global_data = HabitService.get_global_analytics(request.user)
    widget_data = HabitService.get_dashboard_widget_data(request.user)

    return render(request, 'modules/habits/habit_analytics.html', {
        'global_data': global_data,
        'widget_data': widget_data,
    })


# =============================================================================
# 3. HABIT CRUD VIEWS
# =============================================================================

@login_required
def habit_create_view(request):
    """
    Create a new Habit with Daily, Weekly, or Custom schedule.
    """
    if request.method == 'POST':
        form = HabitForm(request.POST, user=request.user)
        if form.is_valid():
            cleaned = form.cleaned_data
            try:
                habit = HabitService.create_habit(
                    user=request.user,
                    title=cleaned['title'],
                    description=cleaned.get('description', ''),
                    tags=resolve_user_tags(request.user, cleaned.get('tags'), cleaned.get('new_tags')),
                    frequency=cleaned['frequency'],
                    weekdays=cleaned.get('weekdays', []),
                    schedule_config=cleaned.get('schedule_config', {}),
                    start_date=cleaned.get('start_date'),
                    end_date=cleaned.get('end_date'),
                )
                messages.success(request, _("Habit '%(title)s' created successfully.") % {'title': habit.title})
                return redirect('habits:detail', pk=habit.pk)
            except ValidationError as exc:
                for msg in exc.messages:
                    messages.error(request, msg)
    else:
        initial = {}
        tag_id = request.GET.get('tag')
        if tag_id:
            tag = Tag.objects.filter(pk=tag_id, user=request.user, is_deleted=False).first()
            if tag:
                initial['tags'] = [tag]
        form = HabitForm(user=request.user, initial=initial)

    return render(request, 'modules/habits/habit_form.html', {
        'form': form,
        'is_create': True,
    })


@login_required
def habit_edit_view(request, pk):
    """
    Edit habit details or schedule using effective-date rule versioning.
    """
    habit = get_object_or_404(Habit, pk=pk, user=request.user, is_deleted=False)

    if request.method == 'POST':
        form = HabitForm(request.POST, instance=habit, user=request.user)
        if form.is_valid():
            cleaned = form.cleaned_data
            eff_date = cleaned.get('effective_date')
            new_data = {
                'title': cleaned['title'],
                'description': cleaned.get('description', ''),
                'tags': resolve_user_tags(request.user, cleaned.get('tags'), cleaned.get('new_tags')),
                'frequency': cleaned['frequency'],
                'weekdays': cleaned.get('weekdays', []),
                'schedule_config': cleaned.get('schedule_config', {}),
                'start_date': cleaned.get('start_date'),
                'end_date': cleaned.get('end_date'),
            }
            try:
                habit = HabitService.update_habit(request.user, habit, new_data, effective_date=eff_date)
                messages.success(request, _("Habit '%(title)s' updated successfully.") % {'title': habit.title})
                return redirect('habits:detail', pk=habit.pk)
            except ValidationError as exc:
                for msg in exc.messages:
                    messages.error(request, msg)
    else:
        form = HabitForm(instance=habit, user=request.user)

    return render(request, 'modules/habits/habit_form.html', {
        'form': form,
        'habit': habit,
        'is_create': False,
    })


@login_required
@require_POST
def habit_archive_view(request, pk):
    """
    Archive or unarchive an existing habit cleanly.
    """
    habit = get_object_or_404(Habit, pk=pk, user=request.user, is_deleted=False)
    if habit.is_archived:
        HabitService.unarchive_habit(request.user, habit)
        messages.success(request, _("Habit '%(title)s' restored to active habits.") % {'title': habit.title})
    else:
        HabitService.archive_habit(request.user, habit)
        messages.info(request, _("Habit '%(title)s' archived.") % {'title': habit.title})
    next_url = request.POST.get('next')
    if next_url:
        return redirect(next_url)
    return redirect('habits:detail', pk=habit.pk)


@login_required
@require_POST
def habit_delete_view(request, pk):
    """
    Soft-delete a habit into Recycle Bin while preserving all historical completion/skip/missed logs.
    """
    habit = get_object_or_404(Habit, pk=pk, user=request.user, is_deleted=False)
    title = habit.title
    HabitService.delete_habit(request.user, habit)
    messages.success(
        request,
        _("Habit '%(title)s' moved to Recycle Bin. Historical completion records remain preserved.") % {'title': title}
    )
    return redirect('habits:list')


# =============================================================================
# 4. HABIT COMPLETION & SKIP ACTIONS
# =============================================================================

@login_required
@require_POST
def habit_complete_view(request, pk):
    habit = get_object_or_404(Habit, pk=pk, user=request.user, is_deleted=False)
    user_today = get_user_today(request.user)
    target_date = _parse_date(request.POST.get('date'), user_today)
    notes = request.POST.get('notes', '')

    try:
        HabitService.complete_habit(request.user, habit, target_date=target_date, notes=notes)
        messages.success(
            request,
            _("Completed '%(title)s' for %(date)s.") % {'title': habit.title, 'date': target_date.isoformat()}
        )
    except ValidationError as exc:
        for msg in exc.messages:
            messages.error(request, msg)

    next_url = request.POST.get('next')
    if next_url:
        return redirect(next_url)
    return redirect('habits:detail', pk=habit.pk)


@login_required
@require_POST
def habit_undo_complete_view(request, pk):
    habit = get_object_or_404(Habit, pk=pk, user=request.user, is_deleted=False)
    user_today = get_user_today(request.user)
    target_date = _parse_date(request.POST.get('date'), user_today)

    try:
        HabitService.undo_completion(request.user, habit, target_date=target_date)
        messages.info(
            request,
            _("Completion undone for '%(title)s' on %(date)s.") % {'title': habit.title, 'date': target_date.isoformat()}
        )
    except ValidationError as exc:
        for msg in exc.messages:
            messages.error(request, msg)

    next_url = request.POST.get('next')
    if next_url:
        return redirect(next_url)
    return redirect('habits:detail', pk=habit.pk)


@login_required
@require_POST
def habit_skip_view(request, pk):
    habit = get_object_or_404(Habit, pk=pk, user=request.user, is_deleted=False)
    user_today = get_user_today(request.user)
    target_date = _parse_date(request.POST.get('date'), user_today)
    reason = request.POST.get('reason', '')

    try:
        HabitService.skip_habit(request.user, habit, target_date=target_date, reason=reason)
        messages.warning(
            request,
            _("Skipped '%(title)s' for %(date)s.") % {'title': habit.title, 'date': target_date.isoformat()}
        )
    except ValidationError as exc:
        for msg in exc.messages:
            messages.error(request, msg)

    next_url = request.POST.get('next')
    if next_url:
        return redirect(next_url)
    return redirect('habits:detail', pk=habit.pk)


@login_required
@require_POST
def habit_restore_skip_view(request, pk):
    habit = get_object_or_404(Habit, pk=pk, user=request.user, is_deleted=False)
    user_today = get_user_today(request.user)
    target_date = _parse_date(request.POST.get('date'), user_today)

    try:
        HabitService.restore_from_skip(request.user, habit, target_date=target_date)
        messages.info(
            request,
            _("Restored '%(title)s' from skipped state for %(date)s.") % {'title': habit.title, 'date': target_date.isoformat()}
        )
    except ValidationError as exc:
        for msg in exc.messages:
            messages.error(request, msg)

    next_url = request.POST.get('next')
    if next_url:
        return redirect(next_url)
    return redirect('habits:detail', pk=habit.pk)


@login_required
@require_POST
def habit_reschedule_view(request, pk):
    habit = get_object_or_404(Habit, pk=pk, user=request.user, is_deleted=False)
    user_today = get_user_today(request.user)
    original_date = _parse_date(request.POST.get('date'), user_today)
    new_date = _parse_date(request.POST.get('new_date'), None)
    reason = request.POST.get('reason', '')

    if new_date is None:
        messages.error(request, _("Please select a valid target date for rescheduling."))
    else:
        try:
            HabitService.reschedule_occurrence(
                request.user,
                habit,
                original_date=original_date,
                new_date=new_date,
                reason=reason
            )
            messages.success(
                request,
                _("Rescheduled '%(title)s' from %(orig)s to %(dest)s.") % {
                    'title': habit.title,
                    'orig': original_date.isoformat(),
                    'dest': new_date.isoformat(),
                }
            )
        except ValidationError as exc:
            for msg in exc.messages:
                messages.error(request, msg)

    next_url = request.POST.get('next')
    if next_url:
        return redirect(next_url)
    return redirect('habits:detail', pk=habit.pk)



