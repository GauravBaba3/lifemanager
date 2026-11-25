from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth.decorators import login_required
from django.views.decorators.http import require_POST
from django.contrib import messages
from django.db.models import Q, Count
from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _

from apps.habits.models import Habit
from apps.habits.services import get_user_today
from apps.tasks.models import Task
from .models import Goal, GoalCategory, GoalTaskLink, GoalHabitLink
from .forms import (
    GoalForm,
    GoalCategoryForm,
    GoalProgressForm,
    GoalLinkTaskForm,
    GoalLinkHabitForm,
)
from .services import GoalService


# =============================================================================
# 1. GOAL LIST & DETAIL VIEWS
# =============================================================================

@login_required
def goal_list_view(request):
    """
    Displays user goals with KPI summary cards, search, status/priority/category/state
    filters, and flexible sorting.
    """
    user = request.user
    user_today = get_user_today(user)

    query = request.GET.get('q', '').strip()
    status_filter = request.GET.get('status', '')
    priority_filter = request.GET.get('priority', '')
    category_id = request.GET.get('category', '')
    state_filter = request.GET.get('state', 'active')  # active, archived, all
    sort_by = request.GET.get('sort', 'deadline')

    goals_qs = Goal.objects.filter(user=user, is_deleted=False).select_related('category')

    if state_filter == 'archived':
        goals_qs = goals_qs.filter(is_archived=True)
    elif state_filter != 'all':
        goals_qs = goals_qs.filter(is_archived=False)

    if status_filter in ('NOT_STARTED', 'IN_PROGRESS', 'COMPLETED', 'ON_HOLD'):
        goals_qs = goals_qs.filter(status=status_filter)

    if priority_filter in ('HIGH', 'MEDIUM', 'LOW'):
        goals_qs = goals_qs.filter(priority=priority_filter)

    if category_id:
        goals_qs = goals_qs.filter(category_id=category_id)

    if query:
        goals_qs = goals_qs.filter(
            Q(title__icontains=query) | Q(description__icontains=query)
        )

    valid_sorts = {
        'deadline': 'deadline',
        '-deadline': '-deadline',
        'priority': 'priority',
        '-progress': '-progress',
        'progress': 'progress',
        'title': 'title',
        '-created_at': '-created_at',
    }
    goals = list(goals_qs.order_by(valid_sorts.get(sort_by, 'deadline'), 'title'))

    widget_data = GoalService.get_dashboard_widget_data(user)
    categories = GoalCategory.objects.filter(user=user)

    return render(request, 'modules/goals/goal_list.html', {
        'goals': goals,
        'user_today': user_today,
        'widget_data': widget_data,
        'categories': categories,
        'query': query,
        'status_filter': status_filter,
        'priority_filter': priority_filter,
        'category_id': category_id,
        'state_filter': state_filter,
        'sort_by': sort_by,
    })


@login_required
def goal_detail_view(request, pk):
    """
    Displays Goal overview, progress bar, Manual vs Linked progress controls,
    linked tasks & habits (with link/unlink actions), and immutable progress history.
    """
    goal = get_object_or_404(Goal, pk=pk, user=request.user, is_deleted=False)
    user_today = get_user_today(request.user)

    linked_breakdown = GoalService.calculate_linked_progress(goal)
    task_links = list(GoalTaskLink.objects.filter(
        goal=goal,
        user=request.user,
        task__is_deleted=False
    ).select_related('task', 'task__category', 'task__parent'))

    habit_links = list(GoalHabitLink.objects.filter(
        goal=goal,
        user=request.user,
        habit__is_deleted=False
    ).select_related('habit', 'habit__category'))

    progress_history = list(goal.progress_history.all().order_by('-recorded_at', '-id')[:40])

    progress_form = GoalProgressForm(initial={'progress': goal.manual_progress})
    link_task_form = GoalLinkTaskForm(user=request.user, goal=goal)
    link_habit_form = GoalLinkHabitForm(user=request.user, goal=goal)

    return render(request, 'modules/goals/goal_detail.html', {
        'goal': goal,
        'user_today': user_today,
        'linked_breakdown': linked_breakdown,
        'task_links': task_links,
        'habit_links': habit_links,
        'progress_history': progress_history,
        'progress_form': progress_form,
        'link_task_form': link_task_form,
        'link_habit_form': link_habit_form,
    })


# =============================================================================
# 2. GOAL CRUD VIEWS
# =============================================================================

@login_required
def goal_create_view(request):
    if request.method == 'POST':
        form = GoalForm(request.POST, user=request.user)
        if form.is_valid():
            cleaned = form.cleaned_data
            try:
                goal = GoalService.create_goal(
                    user=request.user,
                    title=cleaned['title'],
                    description=cleaned.get('description', ''),
                    start_date=cleaned.get('start_date'),
                    deadline=cleaned.get('deadline'),
                    priority=cleaned.get('priority', 'MEDIUM'),
                    status=cleaned.get('status', 'NOT_STARTED'),
                    category=cleaned.get('category'),
                    progress_mode=cleaned.get('progress_mode', 'MANUAL'),
                )
                messages.success(request, _("Goal '%(title)s' created successfully.") % {'title': goal.title})
                return redirect('goals:detail', pk=goal.pk)
            except ValidationError as exc:
                for msg in exc.messages:
                    messages.error(request, msg)
    else:
        initial = {}
        cat_id = request.GET.get('category')
        if cat_id:
            cat = GoalCategory.objects.filter(pk=cat_id, user=request.user).first()
            if cat:
                initial['category'] = cat
        form = GoalForm(user=request.user, initial=initial)

    return render(request, 'modules/goals/goal_form.html', {
        'form': form,
        'is_create': True,
    })


@login_required
def goal_edit_view(request, pk):
    goal = get_object_or_404(Goal, pk=pk, user=request.user, is_deleted=False)

    if request.method == 'POST':
        form = GoalForm(request.POST, instance=goal, user=request.user)
        if form.is_valid():
            cleaned = form.cleaned_data
            requested_mode = cleaned.get('progress_mode')
            requested_status = cleaned.get('status')
            try:
                goal = GoalService.update_goal(request.user, goal, {
                    'title': cleaned['title'],
                    'description': cleaned.get('description', ''),
                    'category': cleaned.get('category'),
                    'priority': cleaned.get('priority', 'MEDIUM'),
                    'start_date': cleaned.get('start_date'),
                    'deadline': cleaned.get('deadline'),
                })
                if requested_mode and requested_mode != goal.progress_mode:
                    GoalService.switch_progress_mode(request.user, goal, requested_mode)
                if requested_status and requested_status != goal.status:
                    GoalService.change_status(request.user, goal, requested_status)

                messages.success(request, _("Goal '%(title)s' updated successfully.") % {'title': goal.title})
                return redirect('goals:detail', pk=goal.pk)
            except ValidationError as exc:
                for msg in exc.messages:
                    messages.error(request, msg)
    else:
        form = GoalForm(instance=goal, user=request.user)

    return render(request, 'modules/goals/goal_form.html', {
        'form': form,
        'goal': goal,
        'is_create': False,
    })


@login_required
@require_POST
def goal_archive_view(request, pk):
    goal = get_object_or_404(Goal, pk=pk, user=request.user, is_deleted=False)
    if goal.is_archived:
        GoalService.unarchive_goal(request.user, goal)
        messages.success(request, _("Goal '%(title)s' unarchived.") % {'title': goal.title})
    else:
        GoalService.archive_goal(request.user, goal)
        messages.info(request, _("Goal '%(title)s' archived.") % {'title': goal.title})
    return redirect('goals:detail', pk=goal.pk)


@login_required
@require_POST
def goal_delete_view(request, pk):
    goal = get_object_or_404(Goal, pk=pk, user=request.user, is_deleted=False)
    title = goal.title
    GoalService.delete_goal(request.user, goal)
    messages.success(request, _("Goal '%(title)s' moved to Recycle Bin.") % {'title': title})
    return redirect('goals:list')


# =============================================================================
# 3. PROGRESS, STATUS & LINKING VIEWS
# =============================================================================

@login_required
@require_POST
def goal_update_progress_view(request, pk):
    goal = get_object_or_404(Goal, pk=pk, user=request.user, is_deleted=False)
    form = GoalProgressForm(request.POST)
    if form.is_valid():
        try:
            GoalService.update_progress(
                request.user,
                goal,
                form.cleaned_data['progress'],
                notes=form.cleaned_data.get('notes', '')
            )
            messages.success(
                request,
                _("Progress updated to %(pct)s%%.") % {'pct': goal.progress}
            )
        except ValidationError as exc:
            for msg in exc.messages:
                messages.error(request, msg)
    else:
        messages.error(request, _("Invalid progress percentage. Must be 0 to 100."))
    return redirect('goals:detail', pk=goal.pk)


@login_required
@require_POST
def goal_status_change_view(request, pk):
    goal = get_object_or_404(Goal, pk=pk, user=request.user, is_deleted=False)
    new_status = request.POST.get('status', '')
    notes = request.POST.get('notes', '')
    try:
        if goal.status == 'COMPLETED' and new_status in ('IN_PROGRESS', 'NOT_STARTED'):
            new_prog = request.POST.get('new_progress')
            parsed_prog = int(new_prog) if new_prog and new_prog.isdigit() else None
            GoalService.reopen_goal(request.user, goal, new_progress=parsed_prog, notes=notes)
            messages.info(request, _("Goal '%(title)s' reopened cleanly; previous completion record preserved.") % {'title': goal.title})
        else:
            GoalService.change_status(request.user, goal, new_status, notes=notes)
            messages.success(request, _("Goal status updated to %(status)s.") % {'status': goal.get_status_display()})
    except ValidationError as exc:
        for msg in exc.messages:
            messages.error(request, msg)
    return redirect('goals:detail', pk=goal.pk)


@login_required
@require_POST
def goal_switch_mode_view(request, pk):
    goal = get_object_or_404(Goal, pk=pk, user=request.user, is_deleted=False)
    new_mode = request.POST.get('progress_mode', '')
    notes = request.POST.get('notes', '')
    try:
        GoalService.switch_progress_mode(request.user, goal, new_mode, notes=notes)
        messages.success(
            request,
            _("Progress mode switched to %(mode)s.") % {'mode': goal.get_progress_mode_display()}
        )
    except ValidationError as exc:
        for msg in exc.messages:
            messages.error(request, msg)
    return redirect('goals:detail', pk=goal.pk)


@login_required
@require_POST
def goal_link_task_view(request, pk):
    goal = get_object_or_404(Goal, pk=pk, user=request.user, is_deleted=False)
    task_id = request.POST.get('task')
    if not task_id:
        messages.error(request, _("Please select a task to link."))
        return redirect('goals:detail', pk=goal.pk)

    task = get_object_or_404(Task, pk=task_id, user=request.user, is_deleted=False)
    try:
        GoalService.link_task(request.user, goal, task)
        messages.success(request, _("Linked task '%(title)s' to goal.") % {'title': task.title})
    except (ValidationError, PermissionError) as exc:
        messages.error(request, str(exc))
    return redirect('goals:detail', pk=goal.pk)


@login_required
@require_POST
def goal_unlink_task_view(request, pk, task_pk):
    goal = get_object_or_404(Goal, pk=pk, user=request.user, is_deleted=False)
    task = get_object_or_404(Task, pk=task_pk, user=request.user)
    GoalService.unlink_task(request.user, goal, task)
    messages.info(request, _("Unlinked task '%(title)s'.") % {'title': task.title})
    return redirect('goals:detail', pk=goal.pk)


@login_required
@require_POST
def goal_link_habit_view(request, pk):
    goal = get_object_or_404(Goal, pk=pk, user=request.user, is_deleted=False)
    habit_id = request.POST.get('habit')
    if not habit_id:
        messages.error(request, _("Please select a habit to link."))
        return redirect('goals:detail', pk=goal.pk)

    habit = get_object_or_404(Habit, pk=habit_id, user=request.user, is_deleted=False)
    try:
        GoalService.link_habit(request.user, goal, habit)
        messages.success(request, _("Linked habit '%(title)s' to goal.") % {'title': habit.title})
    except (ValidationError, PermissionError) as exc:
        messages.error(request, str(exc))
    return redirect('goals:detail', pk=goal.pk)


@login_required
@require_POST
def goal_unlink_habit_view(request, pk, habit_pk):
    goal = get_object_or_404(Goal, pk=pk, user=request.user, is_deleted=False)
    habit = get_object_or_404(Habit, pk=habit_pk, user=request.user)
    GoalService.unlink_habit(request.user, goal, habit)
    messages.info(request, _("Unlinked habit '%(title)s'.") % {'title': habit.title})
    return redirect('goals:detail', pk=goal.pk)


# =============================================================================
# 4. GOAL CATEGORY VIEWS
# =============================================================================

@login_required
def category_list_view(request):
    query = request.GET.get('q', '').strip()
    categories = GoalCategory.objects.filter(user=request.user).annotate(
        goal_count=Count('goals', filter=Q(goals__is_deleted=False))
    )
    if query:
        categories = categories.filter(Q(name__icontains=query) | Q(description__icontains=query))

    form = GoalCategoryForm(user=request.user)
    return render(request, 'modules/goals/category_list.html', {
        'categories': categories,
        'form': form,
        'query': query,
    })


@login_required
def category_detail_view(request, pk):
    category = get_object_or_404(GoalCategory, pk=pk, user=request.user)
    goals = list(Goal.objects.filter(user=request.user, category=category, is_deleted=False))
    return render(request, 'modules/goals/category_detail.html', {
        'category': category,
        'goals': goals,
    })


@login_required
@require_POST
def category_create_view(request):
    form = GoalCategoryForm(request.POST, user=request.user)
    if form.is_valid():
        cleaned = form.cleaned_data
        cat = GoalService.create_category(
            user=request.user,
            name=cleaned['name'],
            description=cleaned.get('description', ''),
            color=cleaned.get('color', '#8B5CF6'),
            icon=cleaned.get('icon', 'target')
        )
        messages.success(request, _("Category '%(name)s' created.") % {'name': cat.name})
    else:
        messages.error(request, _("Error creating category. Please ensure name is unique and valid."))
    return redirect('goals:categories')


@login_required
def category_edit_view(request, pk):
    cat = get_object_or_404(GoalCategory, pk=pk, user=request.user)
    if request.method == 'POST':
        form = GoalCategoryForm(request.POST, instance=cat, user=request.user)
        if form.is_valid():
            cleaned = form.cleaned_data
            GoalService.update_category(
                user=request.user,
                category=cat,
                name=cleaned['name'],
                description=cleaned.get('description', ''),
                color=cleaned.get('color', '#8B5CF6'),
                icon=cleaned.get('icon', 'target')
            )
            messages.success(request, _("Category '%(name)s' updated.") % {'name': cat.name})
            return redirect('goals:categories')
    else:
        form = GoalCategoryForm(instance=cat, user=request.user)

    return render(request, 'modules/goals/category_form.html', {
        'form': form,
        'category': cat,
    })


@login_required
@require_POST
def category_delete_view(request, pk):
    cat = get_object_or_404(GoalCategory, pk=pk, user=request.user)
    name = cat.name
    GoalService.delete_category(request.user, cat)
    messages.success(request, _("Category '%(name)s' deleted. Associated goals remain intact.") % {'name': name})
    return redirect('goals:categories')
