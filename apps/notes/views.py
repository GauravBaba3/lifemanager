from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext_lazy as _
from django.views.decorators.http import require_POST

from apps.common.models import Tag

from .forms import NoteCategoryForm, NoteForm, TagForm
from .models import Note, NoteCategory, NoteRevision
from .services import NoteService


VALID_NOTE_TABS = ('list', 'categories')


def _note_tab_url(tab='list'):
    base = reverse('notes:list')
    if tab and tab != 'list':
        return f'{base}?tab={tab}'
    return base


def _redirect_note_tab(request, tab):
    params = request.GET.copy()
    params['tab'] = tab
    return redirect(f"{reverse('notes:list')}?{params.urlencode()}")


def _safe_next_url(request, default_url):
    next_url = (request.POST.get('next') or request.GET.get('next') or '').strip()
    if next_url.startswith('/') and not next_url.startswith('//'):
        return next_url
    return default_url


@login_required
def note_list_view(request):
    raw_tab = request.GET.get('tab', 'list').strip().lower()
    active_tab = raw_tab if raw_tab in VALID_NOTE_TABS else 'list'

    all_active = Note.objects.filter(user=request.user, is_deleted=False)
    total_count = all_active.count()
    pinned_count = all_active.filter(is_pinned=True).count()
    categories = list(
        NoteCategory.objects.filter(user=request.user).annotate(
            note_count=Count('notes', filter=Q(notes__is_deleted=False))
        ).order_by('name')
    )

    context = {
        'active_tab': active_tab,
        'total_count': total_count,
        'pinned_count': pinned_count,
        'categories': categories,
        'categories_count': len(categories),
    }

    if active_tab == 'list':
        notes_qs = (
            Note.objects.select_related('category')
            .prefetch_related('tags')
            .filter(user=request.user, is_deleted=False)
        )

        q = request.GET.get('q', '').strip()
        category_filter = request.GET.get('category', '').strip()
        tag_filter = request.GET.get('tag', '').strip()
        pinned_filter = request.GET.get('pinned', '').strip()
        sort_by = request.GET.get('sort', '-pinned_updated').strip()

        if q:
            notes_qs = notes_qs.filter(
                Q(title__icontains=q)
                | Q(content__icontains=q)
                | Q(category_name_snapshot__icontains=q)
                | Q(tags__name__icontains=q)
            ).distinct()

        if category_filter == 'uncategorized':
            notes_qs = notes_qs.filter(category__isnull=True)
        elif category_filter:
            notes_qs = notes_qs.filter(category_id=category_filter)

        if tag_filter:
            notes_qs = notes_qs.filter(tags__id=tag_filter, tags__is_deleted=False).distinct()

        if pinned_filter == 'pinned':
            notes_qs = notes_qs.filter(is_pinned=True)
        elif pinned_filter == 'unpinned':
            notes_qs = notes_qs.filter(is_pinned=False)

        sort_map = {
            '-pinned_updated': ('-is_pinned', '-pinned_at', '-updated_at'),
            '-updated_at': ('-updated_at',),
            '-created_at': ('-created_at',),
            'title': ('-is_pinned', 'title'),
        }
        notes_qs = notes_qs.order_by(*sort_map.get(sort_by, ('-is_pinned', '-pinned_at', '-updated_at')))

        paginator = Paginator(notes_qs, 18)
        page_obj = paginator.get_page(request.GET.get('page'))
        tags = Tag.objects.filter(user=request.user, is_deleted=False).annotate(
            note_count=Count('notes', filter=Q(notes__is_deleted=False))
        ).order_by('name')

        context.update({
            'page_obj': page_obj,
            'tags': tags,
            'q': q,
            'category_filter': category_filter,
            'tag_filter': tag_filter,
            'pinned_filter': pinned_filter,
            'sort_by': sort_by,
        })

    return render(request, 'modules/notes/workspace.html', context)


@login_required
def note_create_view(request):
    initial = {}
    if request.GET.get('category'):
        initial['category'] = request.GET.get('category')

    if request.method == 'POST':
        form = NoteForm(request.POST, user=request.user)
        if form.is_valid():
            cleaned = form.cleaned_data
            try:
                note = NoteService.create_note(
                    user=request.user,
                    title=cleaned['title'],
                    content=cleaned['content'],
                    category=cleaned.get('category'),
                    tags=list(cleaned.get('tags') or []),
                    new_tag_names=cleaned.get('new_tags', ''),
                    is_pinned=bool(cleaned.get('is_pinned')),
                )
                messages.success(request, _("Note '%(title)s' created.") % {'title': note.title})
                return redirect('notes:detail', pk=note.pk)
            except (ValidationError, PermissionError) as exc:
                msg = exc.messages[0] if hasattr(exc, 'messages') and exc.messages else str(exc)
                form.add_error(None, msg)
    else:
        form = NoteForm(user=request.user, initial=initial)

    return render(request, 'modules/notes/note_form.html', {
        'form': form,
        'is_create': True,
    })


@login_required
def note_detail_view(request, pk):
    note = get_object_or_404(
        Note.objects.select_related('category').prefetch_related('tags'),
        pk=pk,
        user=request.user,
        is_deleted=False,
    )
    revisions = list(note.revisions.order_by('-revision_number')[:25])
    return render(request, 'modules/notes/note_detail.html', {
        'note': note,
        'active_tags': note.active_tags,
        'revisions': revisions,
    })


@login_required
def note_edit_view(request, pk):
    note = get_object_or_404(Note, pk=pk, user=request.user, is_deleted=False)
    if request.method == 'POST':
        form = NoteForm(request.POST, instance=note, user=request.user)
        if form.is_valid():
            cleaned = form.cleaned_data
            try:
                NoteService.update_note(
                    user=request.user,
                    note=note,
                    title=cleaned['title'],
                    content=cleaned['content'],
                    category=cleaned.get('category'),
                    tags=list(cleaned.get('tags') or []),
                    new_tag_names=cleaned.get('new_tags', ''),
                    is_pinned=bool(cleaned.get('is_pinned')),
                )
                messages.success(request, _("Note '%(title)s' updated.") % {'title': note.title})
                return redirect('notes:detail', pk=note.pk)
            except (ValidationError, PermissionError) as exc:
                msg = exc.messages[0] if hasattr(exc, 'messages') and exc.messages else str(exc)
                form.add_error(None, msg)
    else:
        form = NoteForm(instance=note, user=request.user)

    return render(request, 'modules/notes/note_form.html', {
        'form': form,
        'note': note,
        'is_create': False,
    })


@login_required
@require_POST
def note_toggle_pin_view(request, pk):
    note = get_object_or_404(Note, pk=pk, user=request.user, is_deleted=False)
    NoteService.toggle_pin(request.user, note)
    if note.is_pinned:
        messages.success(request, _("Note '%(title)s' pinned to top.") % {'title': note.title})
    else:
        messages.info(request, _("Note '%(title)s' unpinned.") % {'title': note.title})
    return redirect(_safe_next_url(request, f"/notes/{note.pk}/"))


@login_required
@require_POST
def note_delete_view(request, pk):
    note = get_object_or_404(Note, pk=pk, user=request.user, is_deleted=False)
    NoteService.delete_note(request.user, note)
    messages.success(request, _("Note '%(title)s' moved to Recycle Bin.") % {'title': note.title})
    return redirect('notes:list')


@login_required
@require_POST
def note_restore_revision_view(request, pk, rev_id):
    note = get_object_or_404(Note, pk=pk, user=request.user, is_deleted=False)
    revision = get_object_or_404(NoteRevision, pk=rev_id, note=note, user=request.user)
    NoteService.restore_revision(request.user, note, revision)
    messages.success(
        request,
        _("Restored note content from version v%(num)s.") % {'num': revision.revision_number},
    )
    return redirect('notes:detail', pk=note.pk)


# =============================================================================
# NOTE CATEGORY VIEWS
# =============================================================================


@login_required
def category_list_view(request):
    return _redirect_note_tab(request, 'categories')


@login_required
def category_create_view(request):
    if request.method == 'POST':
        form = NoteCategoryForm(request.POST, user=request.user)
        if form.is_valid():
            cleaned = form.cleaned_data
            try:
                NoteService.create_category(
                    user=request.user,
                    name=cleaned['name'],
                    description=cleaned.get('description', ''),
                    color=cleaned.get('color', '#F59E0B'),
                    icon=cleaned.get('icon', 'file-text'),
                )
                messages.success(request, _("Note category created."))
                return redirect(_note_tab_url('categories'))
            except (ValidationError, PermissionError) as exc:
                msg = exc.messages[0] if hasattr(exc, 'messages') and exc.messages else str(exc)
                form.add_error(None, msg)
    else:
        form = NoteCategoryForm(user=request.user)

    return render(request, 'modules/notes/category_form.html', {'form': form, 'is_create': True})


@login_required
def category_detail_view(request, pk):
    category = get_object_or_404(NoteCategory, pk=pk, user=request.user)
    notes = Note.objects.filter(user=request.user, category=category, is_deleted=False).order_by('-is_pinned', '-updated_at')
    return render(request, 'modules/notes/category_detail.html', {
        'category': category,
        'notes': notes,
    })


@login_required
def category_edit_view(request, pk):
    category = get_object_or_404(NoteCategory, pk=pk, user=request.user)
    if request.method == 'POST':
        form = NoteCategoryForm(request.POST, instance=category, user=request.user)
        if form.is_valid():
            cleaned = form.cleaned_data
            try:
                NoteService.update_category(
                    user=request.user,
                    category=category,
                    name=cleaned['name'],
                    description=cleaned.get('description', ''),
                    color=cleaned.get('color', '#F59E0B'),
                    icon=cleaned.get('icon', 'file-text'),
                )
                messages.success(request, _("Note category updated."))
                return redirect(_note_tab_url('categories'))
            except (ValidationError, PermissionError) as exc:
                msg = exc.messages[0] if hasattr(exc, 'messages') and exc.messages else str(exc)
                form.add_error(None, msg)
    else:
        form = NoteCategoryForm(instance=category, user=request.user)

    return render(request, 'modules/notes/category_form.html', {
        'form': form,
        'category': category,
        'is_create': False,
    })


@login_required
def category_delete_view(request, pk):
    category = get_object_or_404(NoteCategory, pk=pk, user=request.user)
    other_categories = NoteCategory.objects.filter(user=request.user).exclude(pk=category.pk).order_by('name')
    attached_count = Note.objects.filter(user=request.user, category=category, is_deleted=False).count()

    if request.method == 'POST':
        reassign_id = request.POST.get('reassign_to') or None
        reassign_to = get_object_or_404(NoteCategory, pk=reassign_id, user=request.user) if reassign_id else None
        NoteService.delete_category(request.user, category, reassign_to=reassign_to)
        messages.success(request, _("Note category deleted cleanly while preserving notes."))
        return redirect(_note_tab_url('categories'))

    return render(request, 'modules/notes/category_confirm_delete.html', {
        'category': category,
        'other_categories': other_categories,
        'attached_count': attached_count,
    })


# =============================================================================
# SHARED TAG MANAGEMENT VIEWS
# =============================================================================


@login_required
def tag_list_view(request):
    if request.method == 'POST':
        form = TagForm(request.POST, user=request.user)
        if form.is_valid():
            try:
                NoteService.create_tag(
                    user=request.user,
                    name=form.cleaned_data['name'],
                    color=form.cleaned_data.get('color', '#4F46E5'),
                )
                messages.success(request, _("Tag created."))
                return redirect('notes:tags')
            except ValidationError as exc:
                msg = exc.messages[0] if hasattr(exc, 'messages') and exc.messages else str(exc)
                form.add_error(None, msg)
    else:
        form = TagForm(user=request.user)

    tags = Tag.objects.filter(user=request.user, is_deleted=False).annotate(
        note_count=Count('notes', filter=Q(notes__is_deleted=False))
    ).order_by('name')
    return render(request, 'modules/notes/tag_list.html', {'tags': tags, 'form': form})


@login_required
@require_POST
def tag_delete_view(request, pk):
    tag = get_object_or_404(Tag, pk=pk, user=request.user, is_deleted=False)
    NoteService.delete_tag(request.user, tag)
    messages.success(request, _("Tag '%(name)s' moved to Recycle Bin.") % {'name': tag.name})
    return redirect('notes:tags')
