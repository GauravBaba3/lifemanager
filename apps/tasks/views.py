import datetime
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth.decorators import login_required
from django.views.decorators.http import require_POST
from django.contrib import messages
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django.db.models import Q

from .models import Task, TaskCategory, TaskDependency
from .services import TaskService
from .forms import TaskForm, SubtaskForm, TaskCategoryForm, TaskDependencyForm


# =============================================================================
# 1. TASK LIST & FILTERING VIEW
# =============================================================================

@login_required
def task_list_view(request):
    """
    Primary task management board and list view.
    Supports comprehensive search, filtering, sorting, status/priority/category views,
    overdue identification, and upcoming deadlines.
    """
    user = request.user
    today = timezone.localdate()

    # Query params
    query = request.GET.get('q', '').strip()
    status_filter = request.GET.get('status', '').strip()
    priority_filter = request.GET.get('priority', '').strip()
    category_id = request.GET.get('category', '').strip()
    view_filter = request.GET.get('view', 'all').strip()
    sort_by = request.GET.get('sort', 'due_date').strip()
    show_subtasks = request.GET.get('show_subtasks', '1') == '1'

    tasks_qs = Task.objects.filter(user=user, is_deleted=False).select_related('category', 'parent')

    # View filters (Overdue, Due Today, Upcoming 7 Days, Root Only)
    if view_filter == 'overdue':
        tasks_qs = tasks_qs.filter(due_date__lt=today).exclude(status='COMPLETED')
    elif view_filter == 'due_today':
        tasks_qs = tasks_qs.filter(due_date=today)
    elif view_filter == 'upcoming':
        week_ahead = today + datetime.timedelta(days=7)
        tasks_qs = tasks_qs.filter(due_date__gte=today, due_date__lte=week_ahead).exclude(status='COMPLETED')
    elif view_filter == 'root_only':
        tasks_qs = tasks_qs.filter(parent__isnull=True)

    # Status filter
    if status_filter in ('PENDING', 'IN_PROGRESS', 'COMPLETED'):
        tasks_qs = tasks_qs.filter(status=status_filter)

    # Priority filter
    if priority_filter in ('HIGH', 'MEDIUM', 'LOW'):
        tasks_qs = tasks_qs.filter(priority=priority_filter)

    # Category filter
    if category_id:
        tasks_qs = tasks_qs.filter(category_id=category_id)

    # Search filter
    if query:
        tasks_qs = tasks_qs.filter(
            Q(title__icontains=query) | Q(description__icontains=query)
        )

    # Sorting options
    valid_sorts = {
        'due_date': 'due_date',
        '-due_date': '-due_date',
        'priority': 'priority',
        '-priority': '-priority',
        'title': 'title',
        '-title': '-title',
        'created_at': 'created_at',
        '-created_at': '-created_at',
    }
    order_field = valid_sorts.get(sort_by, 'due_date')
    tasks = list(tasks_qs.order_by(order_field, 'order', 'title'))

    # Metrics calculation across all user tasks
    all_user_tasks = Task.objects.filter(user=user, is_deleted=False)
    total_count = all_user_tasks.count()
    pending_count = all_user_tasks.filter(status='PENDING').count()
    in_progress_count = all_user_tasks.filter(status='IN_PROGRESS').count()
    completed_count = all_user_tasks.filter(status='COMPLETED').count()
    overdue_count = all_user_tasks.filter(due_date__lt=today).exclude(status='COMPLETED').count()

    categories = TaskCategory.objects.filter(user=user)

    context = {
        'tasks': tasks,
        'today': today,
        'total_count': total_count,
        'pending_count': pending_count,
        'in_progress_count': in_progress_count,
        'completed_count': completed_count,
        'overdue_count': overdue_count,
        'categories': categories,
        'query': query,
        'status_filter': status_filter,
        'priority_filter': priority_filter,
        'category_id': category_id,
        'view_filter': view_filter,
        'sort_by': sort_by,
        'show_subtasks': show_subtasks,
    }
    return render(request, 'modules/tasks/task_list.html', context)


# =============================================================================
# 2. TASK DETAILS & NESTED HIERARCHY TREE
# =============================================================================

@login_required
def task_detail_view(request, pk):
    """
    Task Details view displaying:
    - Task attributes, status, and progress indicator.
    - Ancestor chain breadcrumbs.
    - Interactive nested subtask tree with arbitrary depth.
    - Dependency management: prerequisites, dependents, and unfinished prerequisite warnings.
    """
    task = get_object_or_404(Task, pk=pk, user=request.user, is_deleted=False)

    # Hierarchy details
    ancestors = task.get_ancestors()  # [parent, grandparent, ...]
    ancestors.reverse()  # [root, ..., parent]

    # Direct subtasks and all descendants
    direct_subtasks = task.subtasks.filter(is_deleted=False).select_related('category').order_by('order', 'created_at')

    # Dependencies
    prerequisites = list(task.prerequisites.filter(is_deleted=False))
    unfinished_prereqs = [p for p in prerequisites if p.status != 'COMPLETED']
    dependent_tasks = list(task.dependent_tasks.filter(is_deleted=False))

    # Forms
    subtask_form = SubtaskForm(user=request.user)
    dependency_form = TaskDependencyForm(user=request.user, current_task=task)

    # Related Goals (Phase 5 integration without circular dependency)
    related_goals = []
    if hasattr(task, 'goal_links'):
        related_goals = [
            link.goal for link in task.goal_links.filter(
                user=request.user,
                goal__is_deleted=False
            ).select_related('goal', 'goal__category')
        ]

    from apps.time_tracking.services import TimeTrackingService
    time_summary = TimeTrackingService.get_task_time_summary(request.user, task)

    context = {
        'task': task,
        'ancestors': ancestors,
        'direct_subtasks': direct_subtasks,
        'prerequisites': prerequisites,
        'unfinished_prereqs': unfinished_prereqs,
        'dependent_tasks': dependent_tasks,
        'related_goals': related_goals,
        'time_summary': time_summary,
        'subtask_form': subtask_form,
        'dependency_form': dependency_form,
        'today': timezone.localdate(),
    }
    return render(request, 'modules/tasks/task_detail.html', context)


# =============================================================================
# 3. TASK CRUD VIEWS
# =============================================================================

@login_required
def task_create_view(request):
    """
    Create a new task (either root or with optional parent).
    """
    parent_id = request.GET.get('parent')
    initial_parent = None
    if parent_id:
        initial_parent = Task.objects.filter(pk=parent_id, user=request.user, is_deleted=False).first()

    if request.method == 'POST':
        form = TaskForm(request.POST, user=request.user)
        if form.is_valid():
            cleaned = form.cleaned_data
            task = TaskService.create_task(
                user=request.user,
                title=cleaned['title'],
                description=cleaned.get('description', ''),
                priority=cleaned.get('priority', 'MEDIUM'),
                due_date=cleaned.get('due_date'),
                category=cleaned.get('category'),
                parent=cleaned.get('parent'),
                status=cleaned.get('status', 'PENDING'),
                estimated_duration_minutes=cleaned.get('estimated_duration_minutes'),
            )

            messages.success(request, _("Task '%(title)s' created successfully.") % {'title': task.title})
            if task.parent_id:
                return redirect('tasks:detail', pk=task.parent_id)
            return redirect('tasks:detail', pk=task.pk)
    else:
        initial_data = {}
        if initial_parent:
            initial_data['parent'] = initial_parent
            initial_data['category'] = initial_parent.category
        form = TaskForm(user=request.user, initial=initial_data)

    return render(request, 'modules/tasks/task_form.html', {'form': form, 'is_create': True})


@login_required
def task_edit_view(request, pk):
    """
    Edit an existing task or subtask.
    """
    task = get_object_or_404(Task, pk=pk, user=request.user, is_deleted=False)

    if request.method == 'POST':
        form = TaskForm(request.POST, instance=task, user=request.user)
        if form.is_valid():
            cleaned = form.cleaned_data
            task = TaskService.update_task(request.user, task, cleaned)
            messages.success(request, _("Task '%(title)s' updated successfully.") % {'title': task.title})
            return redirect('tasks:detail', pk=task.pk)
    else:
        form = TaskForm(instance=task, user=request.user)

    return render(request, 'modules/tasks/task_form.html', {'form': form, 'task': task, 'is_create': False})


@login_required
@require_POST
def task_delete_view(request, pk):
    """
    Soft-deletes a task and its entire descendant hierarchy into Recycle Bin.
    """
    task = get_object_or_404(Task, pk=pk, user=request.user, is_deleted=False)
    parent_pk = task.parent_id
    title = task.title

    TaskService.delete_task_hierarchy(request.user, task)
    messages.success(request, _("Task '%(title)s' and its subtasks moved to Recycle Bin.") % {'title': title})

    if parent_pk:
        return redirect('tasks:detail', pk=parent_pk)
    return redirect('tasks:list')


@login_required
@require_POST
def task_complete_view(request, pk):
    """
    Completes a task. If unfinished prerequisites exist, checks if user acknowledged warning.
    """
    task = get_object_or_404(Task, pk=pk, user=request.user, is_deleted=False)
    acknowledged = request.POST.get('acknowledged', '0') == '1'

    unfinished = TaskService.get_unfinished_prerequisites(task)
    if unfinished and not acknowledged:
        titles = ", ".join(f"'{p.title}'" for p in unfinished)
        messages.warning(request, _(
            "Task has unfinished prerequisites: %(titles)s. Please confirm completion."
        ) % {'titles': titles})
        return redirect('tasks:detail', pk=task.pk)

    TaskService.complete_task(request.user, task, allow_with_unfinished_prereqs=True)
    messages.success(request, _("Task '%(title)s' marked as completed.") % {'title': task.title})

    next_url = request.POST.get('next')
    if next_url:
        return redirect(next_url)
    return redirect('tasks:detail', pk=task.pk)


@login_required
@require_POST
def task_status_change_view(request, pk):
    """
    Changes task status between PENDING, IN_PROGRESS, and COMPLETED.
    """
    task = get_object_or_404(Task, pk=pk, user=request.user, is_deleted=False)
    new_status = request.POST.get('status', 'PENDING')
    if new_status in ('PENDING', 'IN_PROGRESS', 'COMPLETED'):
        TaskService.change_status(request.user, task, new_status)
        messages.success(request, _("Status updated to %(status)s.") % {'status': task.get_status_display()})

    next_url = request.POST.get('next')
    if next_url:
        return redirect(next_url)
    return redirect('tasks:detail', pk=task.pk)


@login_required
@require_POST
def subtask_create_view(request, pk):
    """
    Quick inline creation of a subtask under a specific parent task.
    """
    parent_task = get_object_or_404(Task, pk=pk, user=request.user, is_deleted=False)
    form = SubtaskForm(request.POST, user=request.user)

    if form.is_valid():
        cleaned = form.cleaned_data
        category = cleaned.get('category') or parent_task.category
        subtask = TaskService.create_task(
            user=request.user,
            title=cleaned['title'],
            description=cleaned.get('description', ''),
            priority=cleaned.get('priority', 'MEDIUM'),
            due_date=cleaned.get('due_date'),
            category=category,
            parent=parent_task,
            status=cleaned.get('status', 'PENDING'),
            estimated_duration_minutes=cleaned.get('estimated_duration_minutes'),
        )
        messages.success(request, _("Subtask '%(title)s' added.") % {'title': subtask.title})
    else:
        messages.error(request, _("Failed to add subtask. Please check required fields."))

    return redirect('tasks:detail', pk=parent_task.pk)


# =============================================================================
# 4. DEPENDENCY VIEWS
# =============================================================================

@login_required
@require_POST
def dependency_add_view(request, pk):
    """
    Adds a prerequisite task dependency with cycle detection.
    """
    task = get_object_or_404(Task, pk=pk, user=request.user, is_deleted=False)
    prereq_id = request.POST.get('prerequisite')

    if not prereq_id:
        messages.error(request, _("Please select a prerequisite task."))
        return redirect('tasks:detail', pk=task.pk)

    prerequisite = get_object_or_404(Task, pk=prereq_id, user=request.user, is_deleted=False)

    try:
        TaskService.add_dependency(request.user, task, prerequisite)
        messages.success(request, _("Added prerequisite '%(title)s'.") % {'title': prerequisite.title})
    except Exception as e:
        messages.error(request, str(e))

    return redirect('tasks:detail', pk=task.pk)


@login_required
@require_POST
def dependency_remove_view(request, pk, prereq_pk):
    """
    Removes a prerequisite dependency.
    """
    task = get_object_or_404(Task, pk=pk, user=request.user, is_deleted=False)
    dep = get_object_or_404(TaskDependency, task=task, prerequisite_id=prereq_pk, user=request.user)
    TaskService.remove_dependency(request.user, dep.id)
    messages.info(request, _("Prerequisite dependency removed."))
    return redirect('tasks:detail', pk=task.pk)


# =============================================================================
# 5. TASK CATEGORY CRUD VIEWS
# =============================================================================

@login_required
def category_list_view(request):
    """
    List and manage task categories.
    """
    categories = TaskCategory.objects.filter(user=request.user)
    form = TaskCategoryForm(user=request.user)
    return render(request, 'modules/tasks/category_list.html', {
        'categories': categories,
        'form': form
    })


@login_required
@require_POST
def category_create_view(request):
    """
    Create a new task category.
    """
    form = TaskCategoryForm(request.POST, user=request.user)
    if form.is_valid():
        cleaned = form.cleaned_data
        cat = TaskService.create_category(
            user=request.user,
            name=cleaned['name'],
            description=cleaned.get('description', ''),
            color=cleaned.get('color', '#6366F1'),
            icon=cleaned.get('icon', 'tag')
        )
        messages.success(request, _("Category '%(name)s' created.") % {'name': cat.name})
    else:
        messages.error(request, _("Error creating category. Please check form."))
    return redirect('tasks:categories')


@login_required
def category_edit_view(request, pk):
    """
    Edit task category details.
    """
    cat = get_object_or_404(TaskCategory, pk=pk, user=request.user)
    if request.method == 'POST':
        form = TaskCategoryForm(request.POST, instance=cat, user=request.user)
        if form.is_valid():
            cleaned = form.cleaned_data
            TaskService.update_category(
                user=request.user,
                category=cat,
                name=cleaned['name'],
                description=cleaned.get('description', ''),
                color=cleaned.get('color', '#6366F1'),
                icon=cleaned.get('icon', 'tag')
            )
            messages.success(request, _("Category '%(name)s' updated.") % {'name': cat.name})
            return redirect('tasks:categories')
    else:
        form = TaskCategoryForm(instance=cat, user=request.user)
    return render(request, 'modules/tasks/category_form.html', {'form': form, 'category': cat})


@login_required
@require_POST
def category_delete_view(request, pk):
    """
    Delete a category. Associated tasks have their category set to None.
    """
    cat = get_object_or_404(TaskCategory, pk=pk, user=request.user)
    name = cat.name
    TaskService.delete_category(request.user, cat)
    messages.success(request, _("Category '%(name)s' deleted. Assigned tasks remain safe.") % {'name': name})
    return redirect('tasks:categories')
