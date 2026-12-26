from collections import OrderedDict

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext_lazy as _
from django.views.decorators.http import require_POST

from apps.common.models import Tag
from apps.goals.models import Goal
from apps.notes.models import Note
from apps.tasks.models import Task

from .forms import IdeaCategoryForm, IdeaForm, IdeaQuickNoteForm, IdeaQuickTaskForm
from .models import Idea, IdeaCategory, IdeaGoalLink, IdeaNoteLink, IdeaTaskLink
from .services import IdeaService


VALID_IDEA_TABS = ('pipeline', 'list', 'categories')


def _ideas_tab_url(tab='pipeline'):
    base = reverse('ideas:pipeline')
    if tab and tab != 'pipeline':
        return f'{base}?tab={tab}'
    return base


def _safe_next_url(request, default_url):
    next_url = (request.POST.get('next') or request.GET.get('next') or '').strip()
    if next_url.startswith('/') and not next_url.startswith('//'):
        return next_url
    return default_url


def _filter_ideas_queryset(request):
    qs = (
        Idea.objects.select_related('category')
        .prefetch_related('tags', 'task_links', 'goal_links', 'note_links')
        .filter(user=request.user, is_deleted=False)
    )

    q = request.GET.get('q', '').strip()
    cat_filter = request.GET.get('category', '').strip()
    tag_filter = request.GET.get('tag', '').strip()
    priority_filter = request.GET.get('priority', '').strip()
    status_filter = request.GET.get('status', '').strip()
    pinned_only = request.GET.get('pinned') == '1'
    sort_by = request.GET.get('sort', '-pinned_updated').strip()

    if q:
        qs = qs.filter(
            Q(title__icontains=q)
            | Q(description__icontains=q)
            | Q(category_name_snapshot__icontains=q)
            | Q(tags__name__icontains=q)
        ).distinct()

    if cat_filter == 'uncategorized':
        qs = qs.filter(category__isnull=True)
    elif cat_filter:
        qs = qs.filter(category_id=cat_filter)

    if tag_filter:
        qs = qs.filter(tags__id=tag_filter, tags__is_deleted=False)

    if priority_filter in dict(Idea.PRIORITY_CHOICES):
        qs = qs.filter(priority=priority_filter)

    if status_filter in dict(Idea.STATUS_CHOICES):
        qs = qs.filter(status=status_filter)

    if pinned_only:
        qs = qs.filter(is_pinned=True)

    sort_map = {
        '-pinned_updated': ('-is_pinned', '-updated_at'),
        '-updated': ('-updated_at',),
        '-created': ('-created_at',),
        'title': ('-is_pinned', 'title'),
        'priority': ('-is_pinned', 'priority', '-updated_at'),
    }
    qs = qs.order_by(*sort_map.get(sort_by, ('-is_pinned', '-updated_at')))

    return qs, {
        'q': q,
        'cat_filter': cat_filter,
        'tag_filter': tag_filter,
        'priority_filter': priority_filter,
        'status_filter': status_filter,
        'pinned_only': pinned_only,
        'sort_by': sort_by,
    }


# =============================================================================
# PIPELINE BOARD & LIST VIEWS
# =============================================================================


@login_required
def idea_pipeline_view(request):
    active_tab = request.GET.get('tab', 'pipeline').strip().lower()
    if active_tab not in VALID_IDEA_TABS:
        active_tab = 'pipeline'

    all_user_ideas = list(Idea.objects.filter(user=request.user, is_deleted=False))
    total_count = len(all_user_ideas)
    in_progress_count = sum(1 for i in all_user_ideas if i.status == 'IN_PROGRESS')
    implemented_count = sum(1 for i in all_user_ideas if i.status == 'IMPLEMENTED')
    rejected_count = sum(1 for i in all_user_ideas if i.status == 'REJECTED')
    pinned_count = sum(1 for i in all_user_ideas if i.is_pinned)

    categories = list(
        IdeaCategory.objects.filter(user=request.user)
        .annotate(idea_count=Count('ideas', filter=Q(ideas__is_deleted=False)))
        .order_by('name')
    )
    cat_rows = [{'category': c, 'idea_count': c.idea_count} for c in categories]

    qs, filters = _filter_ideas_queryset(request)
    ideas = list(qs) if active_tab in ('pipeline', 'list') else []
    tags = (
        list(Tag.objects.filter(user=request.user, is_deleted=False).order_by('name'))
        if active_tab in ('pipeline', 'list')
        else []
    )

    show_rejected = request.GET.get('show_rejected') == '1' or filters['status_filter'] == 'REJECTED'

    stage_meta = [
        ('NEW', 'New', '#6366F1'),
        ('EXPLORING', 'Exploring', '#F59E0B'),
        ('IN_PROGRESS', 'In Progress', '#3B82F6'),
        ('IMPLEMENTED', 'Implemented', '#10B981'),
    ]
    if show_rejected:
        stage_meta.append(('REJECTED', 'Rejected', '#EF4444'))

    columns = OrderedDict()
    for code, label, color in stage_meta:
        columns[code] = {'code': code, 'label': label, 'color': color, 'items': []}

    if active_tab == 'pipeline':
        for idea in ideas:
            if idea.status in columns:
                columns[idea.status]['items'].append(idea)

    return render(request, 'modules/ideas/pipeline.html', {
        'active_tab': active_tab,
        'columns': list(columns.values()),
        'ideas': ideas,
        'ideas_count': len(ideas),
        'total_count': total_count,
        'in_progress_count': in_progress_count,
        'implemented_count': implemented_count,
        'rejected_count': rejected_count,
        'pinned_count': pinned_count,
        'show_rejected': show_rejected,
        'categories': categories,
        'cat_rows': cat_rows,
        'categories_count': len(cat_rows),
        'tags': tags,
        'priority_choices': Idea.PRIORITY_CHOICES,
        'status_choices': Idea.STATUS_CHOICES,
        'clear_filter_url': _ideas_tab_url(active_tab),
        **filters,
    })


@login_required
def idea_list_view(request):
    params = request.GET.copy()
    params['tab'] = 'list'
    return redirect(f"{reverse('ideas:pipeline')}?{params.urlencode()}")


# =============================================================================
# IDEA CRUD, TRANSITIONS & PINNING
# =============================================================================


@login_required
def idea_create_view(request):
    if request.method == 'POST':
        form = IdeaForm(request.POST, user=request.user)
        if form.is_valid():
            c = form.cleaned_data
            try:
                idea = IdeaService.create_idea(
                    user=request.user,
                    title=c['title'],
                    description=c['description'],
                    category=c.get('category'),
                    tags=c.get('tags'),
                    new_tag_names=c.get('new_tags', ''),
                    priority=c['priority'],
                    status=c['status'],
                    is_pinned=bool(c.get('is_pinned')),
                    rationale=c.get('rationale', ''),
                )
                messages.success(request, _("Idea added to pipeline."))
                return redirect('ideas:detail', pk=idea.pk)
            except (ValidationError, PermissionError) as exc:
                msg = exc.messages[0] if hasattr(exc, 'messages') and exc.messages else str(exc)
                form.add_error(None, msg)
    else:
        form = IdeaForm(user=request.user)
    return render(request, 'modules/ideas/idea_form.html', {'form': form, 'is_create': True})


@login_required
def idea_detail_view(request, pk):
    idea = get_object_or_404(Idea, pk=pk, user=request.user, is_deleted=False)
    history = list(idea.status_history.order_by('-changed_at', '-id'))

    task_links = list(
        IdeaTaskLink.objects.select_related('task')
        .filter(user=request.user, idea=idea, task__is_deleted=False)
        .order_by('task__status', 'task__due_date', '-created_at')
    )
    goal_links = list(
        IdeaGoalLink.objects.select_related('goal')
        .filter(user=request.user, idea=idea, goal__is_deleted=False)
        .order_by('goal__status', 'goal__deadline')
    )
    note_links = list(
        IdeaNoteLink.objects.select_related('note')
        .filter(user=request.user, idea=idea, note__is_deleted=False)
        .order_by('-note__is_pinned', '-note__updated_at')
    )

    linked_task_ids = [lnk.task_id for lnk in task_links]
    available_tasks = list(
        Task.objects.filter(user=request.user, is_deleted=False).exclude(pk__in=linked_task_ids).order_by('title')[:40]
    )
    linked_goal_ids = [lnk.goal_id for lnk in goal_links]
    available_goals = list(
        Goal.objects.filter(user=request.user, is_deleted=False, is_archived=False).exclude(pk__in=linked_goal_ids).order_by('title')[:30]
    )
    linked_note_ids = [lnk.note_id for lnk in note_links]
    available_notes = list(
        Note.objects.filter(user=request.user, is_deleted=False).exclude(pk__in=linked_note_ids).order_by('-updated_at')[:30]
    )

    return render(request, 'modules/ideas/idea_detail.html', {
        'idea': idea,
        'history': history,
        'task_links': task_links,
        'goal_links': goal_links,
        'note_links': note_links,
        'available_tasks': available_tasks,
        'available_goals': available_goals,
        'available_notes': available_notes,
        'quick_task_form': IdeaQuickTaskForm(),
        'quick_note_form': IdeaQuickNoteForm(),
    })


@login_required
def idea_edit_view(request, pk):
    idea = get_object_or_404(Idea, pk=pk, user=request.user, is_deleted=False)
    if request.method == 'POST':
        form = IdeaForm(request.POST, instance=idea, user=request.user)
        if form.is_valid():
            c = form.cleaned_data
            try:
                IdeaService.update_idea(
                    user=request.user,
                    idea=idea,
                    title=c['title'],
                    description=c['description'],
                    category=c.get('category'),
                    tags=c.get('tags'),
                    new_tag_names=c.get('new_tags', ''),
                    priority=c['priority'],
                    status=c['status'],
                    is_pinned=bool(c.get('is_pinned')),
                    rationale=c.get('rationale', ''),
                )
                messages.success(request, _("Idea updated."))
                return redirect('ideas:detail', pk=idea.pk)
            except (ValidationError, PermissionError) as exc:
                msg = exc.messages[0] if hasattr(exc, 'messages') and exc.messages else str(exc)
                form.add_error(None, msg)
    else:
        form = IdeaForm(instance=idea, user=request.user)
    return render(request, 'modules/ideas/idea_form.html', {'form': form, 'idea': idea, 'is_create': False})


@login_required
@require_POST
def idea_transition_view(request, pk):
    idea = get_object_or_404(Idea, pk=pk, user=request.user, is_deleted=False)
    target_status = request.POST.get('status', '').strip()
    rationale = request.POST.get('rationale', '').strip()
    fallback = _safe_next_url(request, reverse('ideas:detail', args=[idea.pk]))
    try:
        IdeaService.transition_status(request.user, idea, target_status, rationale=rationale)
        messages.success(request, _("Idea moved to %(stage)s.") % {'stage': idea.get_status_display()})
    except (ValidationError, PermissionError) as exc:
        msg = exc.messages[0] if hasattr(exc, 'messages') and exc.messages else str(exc)
        messages.error(request, msg)
    return redirect(fallback)


@login_required
@require_POST
def idea_toggle_pin_view(request, pk):
    idea = get_object_or_404(Idea, pk=pk, user=request.user, is_deleted=False)
    IdeaService.toggle_pin(request.user, idea)
    messages.success(request, _("Idea pinned.") if idea.is_pinned else _("Idea unpinned."))
    return redirect(_safe_next_url(request, reverse('ideas:detail', args=[idea.pk])))


@login_required
@require_POST
def idea_delete_view(request, pk):
    idea = get_object_or_404(Idea, pk=pk, user=request.user, is_deleted=False)
    IdeaService.delete_idea(request.user, idea)
    messages.success(request, _("Idea moved to Recycle Bin (linked Tasks, Goals, and Notes preserved)."))
    return redirect('ideas:pipeline')


# =============================================================================
# IDEA CATEGORIES CRUD & SAFE DELETION
# =============================================================================


@login_required
def category_list_view(request):
    return redirect(_ideas_tab_url('categories'))


@login_required
def category_create_view(request):
    if request.method == 'POST':
        form = IdeaCategoryForm(request.POST, user=request.user)
        if form.is_valid():
            c = form.cleaned_data
            try:
                IdeaService.create_category(
                    user=request.user,
                    name=c['name'],
                    description=c.get('description', ''),
                    color=c.get('color', '#F97316'),
                    icon=c.get('icon', 'lightbulb'),
                )
                messages.success(request, _("Idea category created."))
                return redirect(_ideas_tab_url('categories'))
            except ValidationError as exc:
                msg = exc.messages[0] if hasattr(exc, 'messages') and exc.messages else str(exc)
                form.add_error(None, msg)
    else:
        form = IdeaCategoryForm(user=request.user)
    return render(request, 'modules/ideas/category_form.html', {'form': form, 'is_create': True})


@login_required
def category_edit_view(request, pk):
    category = get_object_or_404(IdeaCategory, pk=pk, user=request.user)
    if request.method == 'POST':
        form = IdeaCategoryForm(request.POST, instance=category, user=request.user)
        if form.is_valid():
            c = form.cleaned_data
            try:
                IdeaService.update_category(
                    user=request.user,
                    category=category,
                    name=c['name'],
                    description=c.get('description', ''),
                    color=c.get('color', '#F97316'),
                    icon=c.get('icon', 'lightbulb'),
                )
                messages.success(request, _("Idea category updated."))
                return redirect(_ideas_tab_url('categories'))
            except ValidationError as exc:
                msg = exc.messages[0] if hasattr(exc, 'messages') and exc.messages else str(exc)
                form.add_error(None, msg)
    else:
        form = IdeaCategoryForm(instance=category, user=request.user)
    return render(request, 'modules/ideas/category_form.html', {'form': form, 'category': category, 'is_create': False})


@login_required
def category_delete_view(request, pk):
    category = get_object_or_404(IdeaCategory, pk=pk, user=request.user)
    other_categories = list(IdeaCategory.objects.filter(user=request.user).exclude(pk=category.pk).order_by('name'))
    affected_ideas = category.ideas.filter(is_deleted=False).count()

    if request.method == 'POST':
        reassign_id = request.POST.get('reassign_to') or None
        reassign_obj = get_object_or_404(IdeaCategory, pk=reassign_id, user=request.user) if reassign_id else None
        IdeaService.delete_category(request.user, category, reassign_to=reassign_obj)
        messages.success(request, _("Idea category deleted safely; existing ideas preserved."))
        return redirect(_ideas_tab_url('categories'))

    return render(request, 'modules/ideas/category_confirm_delete.html', {
        'category': category,
        'other_categories': other_categories,
        'affected_ideas': affected_ideas,
    })


# =============================================================================
# NON-DUPLICATING LINKS TO TASKS, GOALS & NOTES
# =============================================================================


@login_required
@require_POST
def idea_task_create_view(request, pk):
    idea = get_object_or_404(Idea, pk=pk, user=request.user, is_deleted=False)
    form = IdeaQuickTaskForm(request.POST)
    if form.is_valid():
        c = form.cleaned_data
        IdeaService.create_and_link_task(
            user=request.user,
            idea=idea,
            title=c['title'],
            priority=c['priority'],
            due_date=c.get('due_date'),
            description=c.get('description', ''),
        )
        messages.success(request, _("Task created in Tasks module and linked to idea."))
    else:
        messages.error(request, _("Enter a valid task title."))
    return redirect('ideas:detail', pk=idea.pk)


@login_required
@require_POST
def idea_task_link_view(request, pk):
    idea = get_object_or_404(Idea, pk=pk, user=request.user, is_deleted=False)
    task = get_object_or_404(Task, pk=request.POST.get('task'), user=request.user, is_deleted=False)
    IdeaService.link_task(request.user, idea, task)
    messages.success(request, _("Task linked to idea."))
    return redirect('ideas:detail', pk=idea.pk)


@login_required
@require_POST
def idea_task_unlink_view(request, link_pk):
    link = get_object_or_404(IdeaTaskLink, pk=link_pk, user=request.user)
    idea_id = link.idea_id
    IdeaService.unlink_task(request.user, link)
    messages.success(request, _("Task unlinked (task remains intact in Tasks module)."))
    return redirect('ideas:detail', pk=idea_id)


@login_required
@require_POST
def idea_goal_link_view(request, pk):
    idea = get_object_or_404(Idea, pk=pk, user=request.user, is_deleted=False)
    goal = get_object_or_404(Goal, pk=request.POST.get('goal'), user=request.user, is_deleted=False)
    IdeaService.link_goal(request.user, idea, goal)
    messages.success(request, _("Goal linked to idea."))
    return redirect('ideas:detail', pk=idea.pk)


@login_required
@require_POST
def idea_goal_unlink_view(request, link_pk):
    link = get_object_or_404(IdeaGoalLink, pk=link_pk, user=request.user)
    idea_id = link.idea_id
    IdeaService.unlink_goal(request.user, link)
    messages.success(request, _("Goal unlinked (goal remains intact in Goals module)."))
    return redirect('ideas:detail', pk=idea_id)


@login_required
@require_POST
def idea_note_create_view(request, pk):
    idea = get_object_or_404(Idea, pk=pk, user=request.user, is_deleted=False)
    form = IdeaQuickNoteForm(request.POST)
    if form.is_valid():
        c = form.cleaned_data
        IdeaService.create_and_link_note(request.user, idea, title=c['title'], content=c['content'])
        messages.success(request, _("Note created in Notes module and linked to idea."))
    else:
        messages.error(request, _("Enter both note title and content."))
    return redirect('ideas:detail', pk=idea.pk)


@login_required
@require_POST
def idea_note_link_view(request, pk):
    idea = get_object_or_404(Idea, pk=pk, user=request.user, is_deleted=False)
    note = get_object_or_404(Note, pk=request.POST.get('note'), user=request.user, is_deleted=False)
    IdeaService.link_note(request.user, idea, note)
    messages.success(request, _("Note linked to idea."))
    return redirect('ideas:detail', pk=idea.pk)


@login_required
@require_POST
def idea_note_unlink_view(request, link_pk):
    link = get_object_or_404(IdeaNoteLink, pk=link_pk, user=request.user)
    idea_id = link.idea_id
    IdeaService.unlink_note(request.user, link)
    messages.success(request, _("Note unlinked (note remains intact in Notes module)."))
    return redirect('ideas:detail', pk=idea_id)
