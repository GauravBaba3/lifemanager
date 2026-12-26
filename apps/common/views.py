from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth.decorators import login_required
from django.views.decorators.http import require_POST
from django.contrib import messages
from django.core.paginator import Paginator
from django.utils.dateparse import parse_date
from django.db.models import Count, Q
from .forms import AreaTagForm
from .models import ActivityLog, RecycleBinItem, ModuleRetentionPolicy, Tag
from .services import ActivityLogger, RecycleBinService, search_registry

@login_required
def activity_log_view(request):
    """
    Searchable, filterable, paginated Activity Log view.
    Append-only for regular users (read-only interface).
    """
    qs = ActivityLog.objects.filter(user=request.user)

    # Filter by action
    action = request.GET.get('action')
    if action and action in dict(ActivityLog.ACTION_CHOICES):
        qs = qs.filter(action=action)

    # Filter by module
    module = request.GET.get('module')
    if module:
        qs = qs.filter(module_name__icontains=module.strip())

    # Filter by date range
    date_from = request.GET.get('date_from')
    if date_from:
        d_from = parse_date(date_from)
        if d_from:
            qs = qs.filter(timestamp__date__gte=d_from)

    date_to = request.GET.get('date_to')
    if date_to:
        d_to = parse_date(date_to)
        if d_to:
            qs = qs.filter(timestamp__date__lte=d_to)

    # Search by keyword in title
    search_q = request.GET.get('q')
    if search_q:
        qs = qs.filter(record_title__icontains=search_q.strip())

    paginator = Paginator(qs, 25)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)

    return render(request, 'modules/common/activity_log.html', {
        'page_obj': page_obj,
        'action_choices': ActivityLog.ACTION_CHOICES,
        'current_action': action,
        'current_module': module,
        'current_date_from': date_from,
        'current_date_to': date_to,
        'current_q': search_q,
    })


@login_required
def recycle_bin_view(request):
    """
    Recycle Bin item list with retention status and bulk action controls.
    """
    qs = RecycleBinItem.objects.filter(user=request.user)

    module = request.GET.get('module')
    if module:
        qs = qs.filter(module_name=module)

    return render(request, 'modules/common/recycle_bin.html', {
        'items': qs,
        'selected_module': module,
        'global_retention_days': getattr(request.user.settings, 'recycle_bin_retention_days', 30),
    })


@login_required
@require_POST
def recycle_bin_restore_view(request, item_id):
    """
    Restore a single item from the Recycle Bin.
    Handles Case A (parent in Recycle Bin) with prompt/options and Case B (parent purged) cleanly.
    """
    item = get_object_or_404(RecycleBinItem, id=item_id, user=request.user)
    title = item.record_title
    if item.model_name.lower() in ('tasks.task', 'task'):
        from apps.tasks.services import TaskService
        from apps.tasks.models import Task
        restore_mode = request.POST.get('restore_mode')

        # Check if this task has a parent
        if item.parent_id:
            parent_is_active = Task.objects.filter(pk=item.parent_id, is_deleted=False).exists()
            parent_bin = RecycleBinItem.objects.filter(user=request.user, record_id=item.parent_id).first()

            if not parent_is_active and parent_bin:
                # Case A: Parent is still in Recycle Bin
                if restore_mode == 'restore_parent':
                    TaskService.restore_task_hierarchy(request.user, item, restore_parent=True)
                    messages.success(request, f"Successfully restored parent '{parent_bin.record_title}' and its complete nested hierarchy.")
                    return redirect('common:recycle_bin')
                elif restore_mode == 'promote_root':
                    task = TaskService.restore_task_hierarchy(request.user, item, promote_to_root=True)
                    notice = getattr(task, 'restoration_notice', None) or f"Restored '{title}' at root level as confirmed. (Original hierarchy: {item.original_path})"
                    messages.warning(request, notice)
                    return redirect('common:recycle_bin')
                else:
                    # Require explicit choice / confirmation: render prompt
                    return render(request, 'modules/common/recycle_bin_parent_prompt.html', {
                        'item': item,
                        'parent_bin': parent_bin,
                        'original_path': item.original_path or parent_bin.record_title,
                    })

        # Case B (parent permanently purged), or parent active, or root task
        task = TaskService.restore_task_hierarchy(request.user, item)
        if task and getattr(task, 'restoration_notice', None):
            messages.warning(request, task.restoration_notice)
        else:
            messages.success(request, f"Successfully restored '{title}'.")
        return redirect('common:recycle_bin')
    else:
        RecycleBinService.restore(item, request.user)
        messages.success(request, f"Successfully restored '{title}'.")
        return redirect('common:recycle_bin')


@login_required
@require_POST
def recycle_bin_delete_view(request, item_id):
    """
    Permanently delete a single item from the Recycle Bin.
    """
    item = get_object_or_404(RecycleBinItem, id=item_id, user=request.user)
    title = item.record_title
    result = RecycleBinService.permanent_delete(item, request.user)
    if isinstance(result, dict) and result.get('queued'):
        messages.warning(request, f"Marked '{title}' for purge. Cloud cleanup queued for automatic retry.")
    else:
        messages.success(request, f"Permanently deleted '{title}'.")
    return redirect('common:recycle_bin')


@login_required
@require_POST
def recycle_bin_bulk_action_view(request):
    """
    Bulk restore or permanent deletion of selected Recycle Bin items.
    """
    action = request.POST.get('bulk_action')
    item_ids = request.POST.getlist('selected_items')

    if not item_ids:
        messages.warning(request, "No items selected.")
        return redirect('common:recycle_bin')

    if action == 'restore':
        task_items = list(RecycleBinItem.objects.filter(user=request.user, pk__in=item_ids, model_name__iexact='tasks.task'))
        handled_ids = {str(t.pk) for t in task_items}
        other_item_ids = [i for i in item_ids if str(i) not in handled_ids]
        restored_count = 0
        notices = []
        if task_items:
            from apps.tasks.services import TaskService
            from apps.tasks.models import Task
            for t_item in task_items:
                if not RecycleBinItem.objects.filter(pk=t_item.pk).exists():
                    continue
                promote_root = False
                if t_item.parent_id and not Task.objects.filter(pk=t_item.parent_id, is_deleted=False).exists():
                    promote_root = True
                task = TaskService.restore_task_hierarchy(request.user, t_item, promote_to_root=promote_root)
                if task:
                    restored_count += 1
                    if getattr(task, 'restoration_notice', None):
                        notices.append(task.restoration_notice)
        if other_item_ids:
            restored_count += RecycleBinService.bulk_restore(request.user, other_item_ids)
        messages.success(request, f"Successfully restored {restored_count} items.")
        for notice in notices:
            messages.warning(request, notice)
    elif action == 'delete':
        count = RecycleBinService.bulk_permanent_delete(request.user, item_ids)
        messages.success(request, f"Permanently deleted {count} items.")
    else:
        messages.error(request, "Invalid bulk action.")

    return redirect('common:recycle_bin')


@login_required
def retention_settings_view(request):
    """
    Configure module-wise retention overrides.
    """
    user_policies = {p.module_name: p.retention_days for p in ModuleRetentionPolicy.objects.filter(user=request.user)}
    global_days = getattr(request.user.settings, 'recycle_bin_retention_days', 30)

    if request.method == 'POST':
        for code, label in ModuleRetentionPolicy.MODULE_CHOICES:
            val_str = request.POST.get(f"retention_{code}")
            if val_str and val_str.isdigit():
                val = int(val_str)
                ModuleRetentionPolicy.objects.update_or_create(
                    user=request.user,
                    module_name=code,
                    defaults={'retention_days': val}
                )
            else:
                # Remove override if emptied
                ModuleRetentionPolicy.objects.filter(user=request.user, module_name=code).delete()

        messages.success(request, "Module retention policies saved successfully.")
        return redirect('common:retention_settings')

    policies_data = []
    for code, label in ModuleRetentionPolicy.MODULE_CHOICES:
        policies_data.append({
            'code': code,
            'label': label,
            'custom_days': user_policies.get(code, ''),
            'effective_days': user_policies.get(code, global_days),
        })

    return render(request, 'modules/common/retention_settings.html', {
        'policies': policies_data,
        'global_days': global_days,
    })


@login_required
def global_search_view(request):
    """
    User-scoped global search view.
    """
    query = request.GET.get('q', '').strip()
    results = []
    if len(query) >= 2:
        results = search_registry.search(request.user, query)

    return render(request, 'modules/common/search_results.html', {
        'query': query,
        'results': results,
    })


@login_required
def areas_tags_view(request):
    """Unified Areas & Tags manager shared across Tasks, Habits, Goals, and Notes."""
    if request.method == 'POST':
        form = AreaTagForm(request.POST, user=request.user)
        if form.is_valid():
            cleaned = form.cleaned_data
            name = cleaned['name']
            color = (cleaned.get('color') or '#4F46E5').strip()
            existing = Tag.all_objects.filter(user=request.user, name__iexact=name).first()
            if existing is not None:
                if existing.is_deleted:
                    existing.restore()
                existing.name = name
                existing.color = color
                existing.save(update_fields=['name', 'color', 'updated_at'])
                tag = existing
            else:
                tag = form.save()
            ActivityLogger.log(
                user=request.user,
                action='CREATE',
                module_name='common',
                record_id=tag.pk,
                record_title=tag.name,
                changes={'entity': 'Tag', 'color': tag.color},
            )
            messages.success(request, f"Area / Tag '#{tag.name}' saved.")
            return redirect('common:areas')
    else:
        form = AreaTagForm(user=request.user)

    tags = list(
        Tag.objects.filter(user=request.user, is_deleted=False)
        .annotate(
            task_count=Count('tasks', filter=Q(tasks__is_deleted=False), distinct=True),
            habit_count=Count('habits', filter=Q(habits__is_deleted=False), distinct=True),
            goal_count=Count('goals', filter=Q(goals__is_deleted=False), distinct=True),
            note_count=Count('notes', filter=Q(notes__is_deleted=False), distinct=True),
        )
        .order_by('name')
    )
    return render(request, 'modules/common/areas.html', {
        'form': form,
        'tags': tags,
    })


@login_required
@require_POST
def area_tag_delete_view(request, pk):
    tag = get_object_or_404(Tag, pk=pk, user=request.user, is_deleted=False)
    tag_name = tag.name
    RecycleBinService.soft_delete(
        instance=tag,
        user=request.user,
        module_name='common',
        record_title=f"Area/Tag: #{tag_name}",
    )
    messages.success(request, f"Area / Tag '#{tag_name}' moved to Recycle Bin.")
    return redirect('common:areas')
