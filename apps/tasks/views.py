import datetime
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django.views.decorators.http import require_POST

from apps.common.models import Tag
from apps.common.services import resolve_user_tags
from .forms import SubtaskForm, TaskDependencyForm, TaskForm
from .models import Task, TaskDependency
from .services import TaskService


@login_required
def task_list_view(request):
    """
    Primary task management board and list view with search, status/priority/Area(Tag)/repeat
    filters, sorting, overdue tracking, and repeating indicator support.
    """
    user = request.user
    today = timezone.localdate()

    query = request.GET.get('q', '').strip()
    status_filter = request.GET.get('status', '').strip()
    priority_filter = request.GET.get('priority', '').strip()
    tag_id = request.GET.get('tag', '').strip()
    view_filter = request.GET.get('view', 'all').strip()
    sort_by = request.GET.get('sort', 'due_date').strip()
    show_subtasks = request.GET.get('show_subtasks', '1') == '1'

    tasks_qs = (
        Task.objects.filter(user=user, is_deleted=False)
        .select_related('parent')
        .prefetch_related('tags')
    )

    if view_filter == 'overdue':
        tasks_qs = tasks_qs.filter(due_date__lt=today).exclude(status='COMPLETED')
    elif view_filter == 'due_today':
        tasks_qs = tasks_qs.filter(due_date=today)
    elif view_filter == 'upcoming':
        week_ahead = today + datetime.timedelta(days=7)
        tasks_qs = tasks_qs.filter(due_date__gte=today, due_date__lte=week_ahead).exclude(status='COMPLETED')
    elif view_filter == 'repeating':
        tasks_qs = tasks_qs.exclude(repeat_frequency='NONE')
    elif view_filter == 'root_only':
        tasks_qs = tasks_qs.filter(parent__isnull=True)

    if status_filter in ('PENDING', 'IN_PROGRESS', 'COMPLETED'):
        tasks_qs = tasks_qs.filter(status=status_filter)

    if priority_filter in ('HIGH', 'MEDIUM', 'LOW'):
        tasks_qs = tasks_qs.filter(priority=priority_filter)

    if tag_id:
        tasks_qs = tasks_qs.filter(tags__id=tag_id, tags__is_deleted=False).distinct()

    if query:
        tasks_qs = tasks_qs.filter(
            Q(title__icontains=query) | Q(description__icontains=query)
        )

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

    all_user_tasks = Task.objects.filter(user=user, is_deleted=False)
    total_count = all_user_tasks.count()
    pending_count = all_user_tasks.filter(status='PENDING').count()
    in_progress_count = all_user_tasks.filter(status='IN_PROGRESS').count()
    completed_count = all_user_tasks.filter(status='COMPLETED').count()
    overdue_count = all_user_tasks.filter(due_date__lt=today).exclude(status='COMPLETED').count()

    tags = Tag.objects.filter(user=user, is_deleted=False).order_by('name')

    context = {
        'tasks': tasks,
        'today': today,
        'total_count': total_count,
        'pending_count': pending_count,
        'in_progress_count': in_progress_count,
        'completed_count': completed_count,
        'overdue_count': overdue_count,
        'tags': tags,
        'query': query,
        'status_filter': status_filter,
        'priority_filter': priority_filter,
        'tag_id': tag_id,
        'view_filter': view_filter,
        'sort_by': sort_by,
        'show_subtasks': show_subtasks,
    }
    return render(request, 'modules/tasks/task_list.html', context)


@login_required
def task_detail_view(request, pk):
    task = get_object_or_404(Task.objects.prefetch_related('tags'), pk=pk, user=request.user, is_deleted=False)

    ancestors = task.get_ancestors()
    ancestors.reverse()

    direct_subtasks = task.subtasks.filter(is_deleted=False).prefetch_related('tags').order_by('order', 'created_at')
    prerequisites = list(task.prerequisites.filter(is_deleted=False))
    unfinished_prereqs = [p for p in prerequisites if p.status != 'COMPLETED']
    dependent_tasks = list(task.dependent_tasks.filter(is_deleted=False))

    subtask_form = SubtaskForm(user=request.user)
    dependency_form = TaskDependencyForm(user=request.user, current_task=task)

    related_goals = []
    if hasattr(task, 'goal_links'):
        related_goals = [
            link.goal for link in task.goal_links.filter(
                user=request.user,
                goal__is_deleted=False
            ).select_related('goal')
        ]

    context = {
        'task': task,
        'ancestors': ancestors,
        'direct_subtasks': direct_subtasks,
        'prerequisites': prerequisites,
        'unfinished_prereqs': unfinished_prereqs,
        'dependent_tasks': dependent_tasks,
        'related_goals': related_goals,
        'subtask_form': subtask_form,
        'dependency_form': dependency_form,
        'today': timezone.localdate(),
    }
    return render(request, 'modules/tasks/task_detail.html', context)


@login_required
def task_create_view(request):
    parent_id = request.GET.get('parent')
    initial_parent = None
    if parent_id:
        initial_parent = Task.objects.filter(pk=parent_id, user=request.user, is_deleted=False).first()

    if request.method == 'POST':
        form = TaskForm(request.POST, user=request.user)
        if form.is_valid():
            cleaned = form.cleaned_data
            resolved_tags = resolve_user_tags(request.user, cleaned.get('tags'), cleaned.get('new_tags'))
            task = TaskService.create_task(
                user=request.user,
                title=cleaned['title'],
                description=cleaned.get('description', ''),
                priority=cleaned.get('priority', 'MEDIUM'),
                due_date=cleaned.get('due_date'),
                tags=resolved_tags,
                parent=cleaned.get('parent'),
                status=cleaned.get('status', 'PENDING'),
                estimated_duration_minutes=cleaned.get('estimated_duration_minutes'),
                repeat_frequency=cleaned.get('repeat_frequency', 'NONE'),
                repeat_until=cleaned.get('repeat_until'),
            )

            messages.success(request, _("Task '%(title)s' created successfully.") % {'title': task.title})
            if task.parent_id:
                return redirect('tasks:detail', pk=task.parent_id)
            return redirect('tasks:detail', pk=task.pk)
    else:
        initial_data = {}
        if initial_parent:
            initial_data['parent'] = initial_parent
            initial_data['tags'] = initial_parent.tags.filter(is_deleted=False)
        if request.GET.get('due_date'):
            initial_data['due_date'] = request.GET.get('due_date')
        form = TaskForm(user=request.user, initial=initial_data)

    return render(request, 'modules/tasks/task_form.html', {'form': form, 'is_create': True})


@login_required
def task_edit_view(request, pk):
    task = get_object_or_404(Task, pk=pk, user=request.user, is_deleted=False)

    if request.method == 'POST':
        form = TaskForm(request.POST, instance=task, user=request.user)
        if form.is_valid():
            cleaned = dict(form.cleaned_data)
            resolved_tags = resolve_user_tags(request.user, cleaned.pop('tags', None), cleaned.pop('new_tags', ''))
            cleaned['tags'] = resolved_tags
            task = TaskService.update_task(request.user, task, cleaned)
            messages.success(request, _("Task '%(title)s' updated successfully.") % {'title': task.title})
            return redirect('tasks:detail', pk=task.pk)
    else:
        form = TaskForm(instance=task, user=request.user)

    return render(request, 'modules/tasks/task_form.html', {'form': form, 'task': task, 'is_create': False})


@login_required
@require_POST
def task_delete_view(request, pk):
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
    if getattr(task, 'next_occurrence', None):
        messages.success(
            request,
            _("Task '%(title)s' completed. Next occurrence scheduled for %(date)s.") % {
                'title': task.title,
                'date': task.next_occurrence.due_date.isoformat(),
            },
        )
    else:
        messages.success(request, _("Task '%(title)s' marked as completed.") % {'title': task.title})

    next_url = request.POST.get('next')
    if next_url:
        return redirect(next_url)
    return redirect('tasks:detail', pk=task.pk)


@login_required
@require_POST
def task_status_change_view(request, pk):
    task = get_object_or_404(Task, pk=pk, user=request.user, is_deleted=False)
    new_status = request.POST.get('status', 'PENDING')
    if new_status in ('PENDING', 'IN_PROGRESS', 'COMPLETED'):
        TaskService.change_status(request.user, task, new_status)
        if new_status == 'COMPLETED' and getattr(task, 'next_occurrence', None):
            messages.success(
                request,
                _("Completed. Next repeating occurrence created for %(date)s.") % {
                    'date': task.next_occurrence.due_date.isoformat(),
                },
            )
        else:
            messages.success(request, _("Status updated to %(status)s.") % {'status': task.get_status_display()})

    next_url = request.POST.get('next')
    if next_url:
        return redirect(next_url)
    return redirect('tasks:detail', pk=task.pk)


@login_required
@require_POST
def subtask_create_view(request, pk):
    parent_task = get_object_or_404(Task, pk=pk, user=request.user, is_deleted=False)
    form = SubtaskForm(request.POST, user=request.user)

    if form.is_valid():
        cleaned = form.cleaned_data
        selected_tags = list(cleaned.get('tags') or []) or list(parent_task.tags.filter(is_deleted=False))
        subtask = TaskService.create_task(
            user=request.user,
            title=cleaned['title'],
            description=cleaned.get('description', ''),
            priority=cleaned.get('priority', 'MEDIUM'),
            due_date=cleaned.get('due_date'),
            tags=selected_tags,
            parent=parent_task,
            status=cleaned.get('status', 'PENDING'),
            estimated_duration_minutes=cleaned.get('estimated_duration_minutes'),
        )
        messages.success(request, _("Subtask '%(title)s' added.") % {'title': subtask.title})
    else:
        messages.error(request, _("Failed to add subtask. Please check required fields."))

    return redirect('tasks:detail', pk=parent_task.pk)


@login_required
@require_POST
def dependency_add_view(request, pk):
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
    task = get_object_or_404(Task, pk=pk, user=request.user, is_deleted=False)
    dep = get_object_or_404(TaskDependency, task=task, prerequisite_id=prereq_pk, user=request.user)
    TaskService.remove_dependency(request.user, dep.id)
    messages.info(request, _("Prerequisite dependency removed."))
    return redirect('tasks:detail', pk=task.pk)
