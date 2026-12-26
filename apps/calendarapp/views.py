from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.http import Http404
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.dateparse import parse_date
from django.views.decorators.http import require_POST

from .services import DEFAULT_SOURCES, SOURCE_DEFS, UnifiedCalendarService

RECORD_TYPE_CHOICES = [
    ('all', 'All Entry Types'),
    ('activity', 'Routine Activity'),
    ('projected_routine', 'Projected Routine'),
    ('task', 'Task Deadline'),
    ('habit', 'Habit'),
    ('event', 'Event'),
    ('reminder', 'Standalone Reminder'),
    ('study', 'Study Session'),
    ('journal', 'Journal Entry'),
    ('finance_due', 'Debt Due Date'),
]


@login_required
def calendar_view(request):
    """Unified multi-module calendar across Month, Week, Day, and Agenda views."""
    view_mode = (request.GET.get('view') or 'month').strip().lower()
    if view_mode not in ('month', 'week', 'day', 'agenda'):
        view_mode = 'month'

    anchor_date = parse_date(request.GET.get('date') or '')

    raw_sources = request.GET.getlist('sources')
    if not raw_sources:
        csv_sources = (request.GET.get('sources') or '').strip()
        if csv_sources:
            raw_sources = [s.strip() for s in csv_sources.split(',') if s.strip()]
    selected_sources = [s for s in raw_sources if s in SOURCE_DEFS] or list(DEFAULT_SOURCES)

    record_type = (request.GET.get('type') or 'all').strip().lower()
    if record_type not in dict(RECORD_TYPE_CHOICES):
        record_type = 'all'

    window = UnifiedCalendarService.get_view_window(request.user, view_mode, anchor_date=anchor_date)
    items = UnifiedCalendarService.get_items_for_range(
        request.user,
        window['fetch_start'],
        window['fetch_end'],
        sources=selected_sources,
        record_type=record_type,
    )

    items_by_date = {}
    for item in items:
        items_by_date.setdefault(item['date'], []).append(item)

    month_headers = []
    month_weeks = []
    days_list = []

    if view_mode == 'month':
        month_headers, month_weeks = UnifiedCalendarService.build_month_grid(window, items_by_date)
        visible_count = sum(
            len(items_by_date.get(d, []))
            for wk in month_weeks
            for c in wk
            for d in [c['date']]
            if c['is_current_month']
        )
    else:
        from datetime import timedelta
        curr = window['period_start']
        while curr <= window['period_end']:
            day_items = items_by_date.get(curr, [])
            if view_mode != 'agenda' or day_items:
                days_list.append({
                    'date': curr,
                    'is_today': curr == window['today'],
                    'items': day_items,
                })
            curr += timedelta(days=1)
        visible_count = len(items)

    return render(request, 'modules/calendar/calendar.html', {
        'window': window,
        'view_mode': view_mode,
        'selected_sources': selected_sources,
        'sources_filtered': len(selected_sources) != len(SOURCE_DEFS),
        'clear_filter_url': f"{reverse('calendarapp:view')}?view={view_mode}&date={window['anchor'].isoformat()}",
        'source_options': [(k, v['label'], v['color']) for k, v in SOURCE_DEFS.items()],
        'record_type': record_type,
        'record_type_choices': RECORD_TYPE_CHOICES,
        'month_headers': month_headers,
        'month_weeks': month_weeks,
        'days_list': days_list,
        'visible_count': visible_count,
        'selected_day_items': items_by_date.get(window['anchor'], []),
    })


@login_required
@require_POST
def calendar_reschedule_view(request):
    """Safely delegate calendar inline rescheduling back to the original module service."""
    kind = (request.POST.get('kind') or '').strip()
    record_id = (request.POST.get('record_id') or '').strip()
    new_date = parse_date(request.POST.get('new_date') or '')
    reason = (request.POST.get('reason') or '').strip()
    next_view = (request.POST.get('view') or 'month').strip()
    next_date = (request.POST.get('current_date') or '').strip()

    if not new_date or not kind or not record_id:
        messages.error(request, "Invalid reschedule parameters provided.")
        return redirect('calendarapp:view')

    try:
        res = UnifiedCalendarService.reschedule_item(request.user, kind, record_id, new_date, reason=reason)
        if res is None:
            raise Http404("Calendar item not found.")
        messages.success(request, f"Rescheduled item to {new_date.isoformat()}.")
    except (ValidationError, PermissionError) as exc:
        msg = exc.messages[0] if hasattr(exc, 'messages') else str(exc)
        messages.error(request, msg)

    redirect_url = f"{reverse('calendarapp:view')}?view={next_view}&date={next_date or new_date.isoformat()}"
    return redirect(redirect_url)


@login_required
def today_view(request):
    """Focused daily action hub aggregating Tasks, Habits, Events/Reminders, Study, and Journal."""
    agenda = UnifiedCalendarService.get_today_agenda(request.user)
    return render(request, 'modules/calendar/today.html', agenda)
