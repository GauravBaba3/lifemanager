from collections import OrderedDict
from datetime import date, timedelta

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext_lazy as _
from django.views.decorators.http import require_POST

from apps.habits.services import get_user_today

from .forms import JournalEntryForm
from .models import JournalEntry
from .services import JournalService


VALID_JOURNAL_TABS = ('today', 'by-date')


def _redirect_journal_tab(request, tab):
    params = request.GET.copy()
    params['tab'] = tab
    return redirect(f"{reverse('journal:list')}?{params.urlencode()}")


def _group_entries_by_date(entries):
    grouped = OrderedDict()
    for entry in entries:
        grouped.setdefault(entry.date, []).append(entry)
    return [{'date': d, 'entries': items} for d, items in grouped.items()]


@login_required
def journal_list_view(request):
    """
    Unified Daily Journal workspace with Timeline (?tab=today) and By Date (?tab=by-date) tabs.
    """
    today = get_user_today(request.user)
    raw_tab = request.GET.get('tab', 'today').strip().lower()
    if raw_tab in ('by-date', 'by_date'):
        active_tab = 'by-date'
    else:
        active_tab = 'today'

    stats = JournalService.get_summary_metrics(request.user, target_date=today)
    context = {
        'active_tab': active_tab,
        'today_date': today,
        'stats': stats,
    }

    if active_tab == 'by-date':
        date_str = request.GET.get('date', '').strip()
        try:
            target_date = date.fromisoformat(date_str) if date_str else today
        except ValueError:
            target_date = today

        entries = list(
            JournalEntry.objects.filter(user=request.user, is_deleted=False, date=target_date)
            .order_by('-created_at')
        )
        context.update({
            'target_date': target_date,
            'is_today': target_date == today,
            'prev_date': target_date - timedelta(days=1),
            'next_date': target_date + timedelta(days=1),
            'entries': entries,
        })
    else:
        entries_qs = JournalEntry.objects.filter(user=request.user, is_deleted=False)

        q = request.GET.get('q', '').strip()
        date_filter = request.GET.get('date', '').strip()
        date_from = request.GET.get('date_from', '').strip()
        date_to = request.GET.get('date_to', '').strip()
        section_filter = request.GET.get('section', '').strip()

        if q:
            entries_qs = entries_qs.filter(
                Q(title__icontains=q)
                | Q(thoughts__icontains=q)
                | Q(experiences__icontains=q)
                | Q(achievements__icontains=q)
                | Q(mistakes__icontains=q)
                | Q(reflections__icontains=q)
            )

        if date_filter:
            try:
                entries_qs = entries_qs.filter(date=date.fromisoformat(date_filter))
            except ValueError:
                pass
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

        if section_filter in {'thoughts', 'experiences', 'achievements', 'mistakes', 'reflections'}:
            entries_qs = entries_qs.exclude(**{section_filter: ''})

        entries_qs = entries_qs.order_by('-date', '-created_at')
        paginator = Paginator(entries_qs, 20)
        page_obj = paginator.get_page(request.GET.get('page'))
        date_groups = _group_entries_by_date(page_obj.object_list)

        context.update({
            'page_obj': page_obj,
            'date_groups': date_groups,
            'q': q,
            'date_filter': date_filter,
            'date_from': date_from,
            'date_to': date_to,
            'section_filter': section_filter,
        })

    return render(request, 'modules/journal/workspace.html', context)


@login_required
def journal_by_date_view(request):
    return _redirect_journal_tab(request, 'by-date')


@login_required
def journal_create_view(request):
    initial = {}
    if request.GET.get('date'):
        try:
            initial['date'] = date.fromisoformat(request.GET['date'])
        except ValueError:
            pass

    if request.method == 'POST':
        form = JournalEntryForm(request.POST, user=request.user)
        if form.is_valid():
            cleaned = form.cleaned_data
            try:
                entry = JournalService.create_entry(
                    user=request.user,
                    entry_date=cleaned['date'],
                    title=cleaned.get('title', ''),
                    thoughts=cleaned.get('thoughts', ''),
                    experiences=cleaned.get('experiences', ''),
                    achievements=cleaned.get('achievements', ''),
                    mistakes=cleaned.get('mistakes', ''),
                    reflections=cleaned.get('reflections', ''),
                )
                messages.success(
                    request,
                    _("Journal entry recorded for %(date)s.") % {'date': entry.date.strftime('%b %d, %Y')},
                )
                return redirect('journal:detail', pk=entry.pk)
            except (ValidationError, PermissionError) as exc:
                msg = exc.messages[0] if hasattr(exc, 'messages') and exc.messages else str(exc)
                form.add_error(None, msg)
    else:
        form = JournalEntryForm(user=request.user, initial=initial)

    return render(request, 'modules/journal/entry_form.html', {
        'form': form,
        'is_create': True,
    })


@login_required
def journal_detail_view(request, pk):
    entry = get_object_or_404(JournalEntry, pk=pk, user=request.user, is_deleted=False)
    same_day_entries = list(
        JournalEntry.objects.filter(user=request.user, is_deleted=False, date=entry.date)
        .exclude(pk=entry.pk)
        .order_by('-created_at')
    )
    return render(request, 'modules/journal/entry_detail.html', {
        'entry': entry,
        'same_day_entries': same_day_entries,
    })


@login_required
def journal_edit_view(request, pk):
    entry = get_object_or_404(JournalEntry, pk=pk, user=request.user, is_deleted=False)
    if request.method == 'POST':
        form = JournalEntryForm(request.POST, instance=entry, user=request.user)
        if form.is_valid():
            cleaned = form.cleaned_data
            try:
                JournalService.update_entry(
                    user=request.user,
                    entry=entry,
                    entry_date=cleaned['date'],
                    title=cleaned.get('title', ''),
                    thoughts=cleaned.get('thoughts', ''),
                    experiences=cleaned.get('experiences', ''),
                    achievements=cleaned.get('achievements', ''),
                    mistakes=cleaned.get('mistakes', ''),
                    reflections=cleaned.get('reflections', ''),
                )
                messages.success(request, _("Journal entry updated."))
                return redirect('journal:detail', pk=entry.pk)
            except (ValidationError, PermissionError) as exc:
                msg = exc.messages[0] if hasattr(exc, 'messages') and exc.messages else str(exc)
                form.add_error(None, msg)
    else:
        form = JournalEntryForm(instance=entry, user=request.user)

    return render(request, 'modules/journal/entry_form.html', {
        'form': form,
        'entry': entry,
        'is_create': False,
    })


@login_required
@require_POST
def journal_delete_view(request, pk):
    entry = get_object_or_404(JournalEntry, pk=pk, user=request.user, is_deleted=False)
    entry_date = entry.date
    JournalService.delete_entry(request.user, entry)
    messages.success(request, _("Journal entry moved to Recycle Bin."))
    return redirect(f"/journal/?date={entry_date.isoformat()}")
