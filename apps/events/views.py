import json
from datetime import timedelta

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from apps.habits.services import get_user_today, get_user_timezone

from .context_processors import serialize_due_reminder
from .forms import EventForm, EventReminderForm, EventRescheduleForm, StandaloneReminderForm
from .models import Event, EventReminder, PushSubscription
from .services import (
    EventReminderService,
    EventService,
    PushDeliveryService,
    get_effective_occurrence_date,
)


def _format_user_local_dt(dt_utc, user_tz, settings_obj):
    if dt_utc is None:
        return ''
    local_dt = dt_utc.astimezone(user_tz)
    time_fmt = '%H:%M' if (settings_obj and settings_obj.time_format == '24h') else '%I:%M %p'
    return local_dt.strftime(f'%d %b %Y, {time_fmt}')


def _decorate_event(event, today):
    eff_date = get_effective_occurrence_date(event, reference_date=today)
    event.effective_date = eff_date
    event.days_until = (eff_date - today).days if eff_date else None
    event.is_today = bool(eff_date == today and event.status == 'UPCOMING')
    event.is_past_date = bool(eff_date < today) if eff_date else False
    return event


def _decorate_reminder(rem, user_tz, settings_obj):
    rem.local_scheduled_label = _format_user_local_dt(rem.scheduled_for, user_tz, settings_obj)
    return rem


VALID_EVENT_TABS = ('hub', 'all')


def _event_tab_url(tab='hub'):
    base = reverse('events:dashboard')
    if tab and tab != 'hub':
        return f'{base}?tab={tab}'
    return base


def _redirect_event_tab(request, tab):
    params = request.GET.copy()
    params['tab'] = tab
    return redirect(f"{reverse('events:dashboard')}?{params.urlencode()}")


@login_required
def events_dashboard_view(request):
    EventReminderService.process_due_reminders(user=request.user)
    today = get_user_today(request.user)
    raw_tab = request.GET.get('tab', 'hub').strip().lower()
    if raw_tab in ('all', 'list'):
        active_tab = 'all'
    else:
        active_tab = 'hub'

    all_events_count = Event.objects.filter(user=request.user, is_deleted=False).count()
    context = {
        'active_tab': active_tab,
        'today': today,
        'all_events_count': all_events_count,
    }

    if active_tab == 'all':
        q = (request.GET.get('q') or '').strip()
        timeframe = request.GET.get('timeframe', 'all')
        category = request.GET.get('category', '')
        priority = request.GET.get('priority', '')
        status_filter = request.GET.get('status', '')
        recurrence = request.GET.get('recurrence', '')

        qs = Event.objects.filter(user=request.user, is_deleted=False).prefetch_related('reminders')
        if q:
            qs = qs.filter(Q(title__icontains=q) | Q(description__icontains=q) | Q(location__icontains=q))
        if category in dict(Event.CATEGORY_CHOICES):
            qs = qs.filter(category=category)
        if priority in dict(Event.PRIORITY_CHOICES):
            qs = qs.filter(priority=priority)
        if status_filter in dict(Event.STATUS_CHOICES):
            qs = qs.filter(status=status_filter)
        if recurrence == 'recurring':
            qs = qs.filter(is_recurring=True)
        elif recurrence == 'one_time':
            qs = qs.filter(is_recurring=False)

        decorated = [_decorate_event(ev, today) for ev in qs]
        if timeframe == 'today':
            decorated = [e for e in decorated if e.effective_date == today and e.status == 'UPCOMING']
        elif timeframe == 'upcoming':
            decorated = [e for e in decorated if e.effective_date >= today and e.status == 'UPCOMING']
            decorated.sort(key=lambda e: (e.effective_date, e.time or timezone.datetime.max.time()))
        elif timeframe == 'past':
            decorated = [e for e in decorated if e.effective_date < today or e.status in ('COMPLETED', 'CANCELLED')]
            decorated.sort(key=lambda e: e.effective_date, reverse=True)
        else:
            decorated.sort(key=lambda e: (0 if e.effective_date >= today else 1, e.effective_date))

        paginator = Paginator(decorated, 15)
        page_obj = paginator.get_page(request.GET.get('page'))

        context.update({
            'page_obj': page_obj,
            'q': q,
            'timeframe': timeframe,
            'category': category,
            'priority': priority,
            'status_filter': status_filter,
            'recurrence': recurrence,
            'category_choices': Event.CATEGORY_CHOICES,
            'priority_choices': Event.PRIORITY_CHOICES,
            'status_choices': Event.STATUS_CHOICES,
        })
    else:
        user_tz = get_user_timezone(request.user)
        settings_obj = getattr(request.user, 'settings', None)

        all_events = [
            _decorate_event(ev, today)
            for ev in Event.objects.filter(user=request.user, is_deleted=False).prefetch_related('reminders')
        ]
        upcoming_events = sorted(
            [e for e in all_events if e.status == 'UPCOMING' and e.effective_date >= today],
            key=lambda e: (e.effective_date, e.time or timezone.datetime.max.time(), e.title.lower()),
        )
        today_events = [e for e in upcoming_events if e.effective_date == today]
        past_events = sorted(
            [e for e in all_events if e.effective_date < today or e.status in ('COMPLETED', 'CANCELLED')],
            key=lambda e: (e.effective_date, e.created_at),
            reverse=True,
        )

        active_reminders_qs = EventReminder.objects.select_related('event').filter(
            user=request.user,
            is_deleted=False,
        ).filter(Q(event__isnull=True) | Q(event__is_deleted=False))

        due_unread = [
            _decorate_reminder(r, user_tz, settings_obj)
            for r in active_reminders_qs.filter(status='DISPATCHED').order_by('-dispatched_at', '-scheduled_for')
        ]
        pending_reminders = [
            _decorate_reminder(r, user_tz, settings_obj)
            for r in active_reminders_qs.filter(status='PENDING').order_by('scheduled_for')[:8]
        ]
        missed_count = active_reminders_qs.filter(status='EXPIRED').count()
        push_status = PushDeliveryService.get_environment_status()

        context.update({
            'upcoming_events': upcoming_events[:10],
            'upcoming_count': len(upcoming_events),
            'today_events': today_events,
            'today_count': len(today_events),
            'past_events': past_events[:6],
            'due_unread': due_unread,
            'due_unread_count': len(due_unread),
            'pending_reminders': pending_reminders,
            'missed_count': missed_count,
            'push_status': push_status,
            'browser_notifications_enabled': bool(settings_obj and settings_obj.enable_browser_notifications),
        })

    return render(request, 'modules/events/workspace.html', context)


@login_required
def event_list_view(request):
    return _redirect_event_tab(request, 'all')


@login_required
def event_create_view(request):
    today = get_user_today(request.user)
    if request.method == 'POST':
        form = EventForm(request.POST)
        if form.is_valid():
            data = form.cleaned_data
            try:
                event = EventService.create_event(
                    user=request.user,
                    title=data['title'],
                    date=data['date'],
                    time=data.get('time'),
                    end_date=data.get('end_date'),
                    end_time=data.get('end_time'),
                    description=data.get('description', ''),
                    location=data.get('location', ''),
                    category=data['category'],
                    priority=data['priority'],
                    recurrence_type=data['recurrence_type'],
                    recurrence_end_date=data.get('recurrence_end_date'),
                    reminder_offsets=data.get('reminder_offsets') or [],
                )
                messages.success(request, _("Event '%(title)s' saved.") % {'title': event.title})
                return redirect('events:detail', pk=event.pk)
            except ValidationError as exc:
                form.add_error(None, "; ".join(exc.messages))
    else:
        form = EventForm(initial={
            'date': today.isoformat(),
            'reminder_offsets': ['60', '1440'],
        })

    return render(request, 'modules/events/event_form.html', {
        'form': form,
        'is_edit': False,
    })


@login_required
def event_detail_view(request, pk):
    EventReminderService.process_due_reminders(user=request.user)
    event = get_object_or_404(Event, pk=pk, user=request.user, is_deleted=False)
    today = get_user_today(request.user)
    user_tz = get_user_timezone(request.user)
    settings_obj = getattr(request.user, 'settings', None)
    _decorate_event(event, today)

    reminders = [
        _decorate_reminder(r, user_tz, settings_obj)
        for r in event.reminders.filter(is_deleted=False).order_by('scheduled_for', 'offset_minutes')
    ]
    history_entries = event.history_entries.all()[:25]
    reminder_form = EventReminderForm(initial={'offset_minutes': 60})

    return render(request, 'modules/events/event_detail.html', {
        'event': event,
        'today': today,
        'reminders': reminders,
        'history_entries': history_entries,
        'reminder_form': reminder_form,
        'preset_offsets': EventReminder.PRESET_OFFSETS,
    })


@login_required
def event_edit_view(request, pk):
    event = get_object_or_404(Event, pk=pk, user=request.user, is_deleted=False)
    if request.method == 'POST':
        form = EventForm(request.POST)
        if form.is_valid():
            data = form.cleaned_data
            try:
                EventService.update_event(
                    user=request.user,
                    event=event,
                    title=data['title'],
                    date=data['date'],
                    time=data.get('time'),
                    end_date=data.get('end_date'),
                    end_time=data.get('end_time'),
                    description=data.get('description', ''),
                    location=data.get('location', ''),
                    category=data['category'],
                    priority=data['priority'],
                    recurrence_type=data['recurrence_type'],
                    recurrence_end_date=data.get('recurrence_end_date'),
                )
                messages.success(request, _("Event updated cleanly."))
                return redirect('events:detail', pk=event.pk)
            except ValidationError as exc:
                form.add_error(None, "; ".join(exc.messages))
    else:
        form = EventForm(initial={
            'title': event.title,
            'category': event.category,
            'priority': event.priority,
            'date': event.date,
            'time': event.time,
            'end_date': event.end_date,
            'end_time': event.end_time,
            'location': event.location,
            'recurrence_type': event.recurrence_type,
            'recurrence_end_date': event.recurrence_end_date,
            'description': event.description,
        })

    return render(request, 'modules/events/event_form.html', {
        'form': form,
        'event': event,
        'is_edit': True,
    })


@login_required
def event_reschedule_view(request, pk):
    event = get_object_or_404(Event, pk=pk, user=request.user, is_deleted=False)
    if request.method == 'POST':
        form = EventRescheduleForm(request.POST)
        if form.is_valid():
            data = form.cleaned_data
            try:
                EventService.reschedule_event(
                    user=request.user,
                    event=event,
                    new_date=data['new_date'],
                    new_time=data.get('new_time'),
                    reason=data.get('reason', ''),
                    rearm_expired=bool(data.get('rearm_expired')),
                )
                messages.success(request, _("Event rescheduled and pending reminders recalculated."))
                return redirect('events:detail', pk=event.pk)
            except ValidationError as exc:
                form.add_error(None, "; ".join(exc.messages))
    else:
        form = EventRescheduleForm(initial={
            'new_date': event.date,
            'new_time': event.time,
        })

    return render(request, 'modules/events/event_reschedule.html', {
        'form': form,
        'event': event,
    })


@login_required
@require_POST
def event_status_view(request, pk):
    event = get_object_or_404(Event, pk=pk, user=request.user, is_deleted=False)
    target_status = request.POST.get('status', '')
    try:
        EventService.set_status(request.user, event, target_status)
        messages.success(request, _("Event status updated to %(status)s.") % {'status': event.get_status_display()})
    except ValidationError as exc:
        messages.error(request, "; ".join(exc.messages))
    return redirect('events:detail', pk=event.pk)


@login_required
@require_POST
def event_delete_view(request, pk):
    event = get_object_or_404(Event, pk=pk, user=request.user, is_deleted=False)
    EventService.delete_event(request.user, event)
    messages.success(request, _("Event moved to Recycle Bin."))
    return redirect('events:dashboard')


@login_required
@require_POST
def event_reminder_add_view(request, event_pk):
    event = get_object_or_404(Event, pk=event_pk, user=request.user, is_deleted=False)
    form = EventReminderForm(request.POST)
    if form.is_valid():
        data = form.cleaned_data
        try:
            rem = EventReminderService.create_event_reminder(
                user=request.user,
                event=event,
                offset_minutes=data['offset_minutes'],
                title=data.get('title', ''),
                notes=data.get('notes', ''),
            )
            if rem.status == 'EXPIRED':
                messages.info(request, _("Reminder window was already in the past; recorded under Missed/Expired history without triggering an alert."))
            else:
                messages.success(request, _("Reminder scheduled cleanly."))
        except ValidationError as exc:
            messages.error(request, "; ".join(exc.messages))
    else:
        messages.error(request, _("Please enter a valid reminder lead time (0 to 525600 minutes)."))
    return redirect('events:detail', pk=event.pk)


@login_required
def standalone_reminder_create_view(request):
    today = get_user_today(request.user)
    if request.method == 'POST':
        form = StandaloneReminderForm(request.POST)
        if form.is_valid():
            data = form.cleaned_data
            try:
                EventReminderService.create_standalone_reminder(
                    user=request.user,
                    title=data['title'],
                    scheduled_date=data['scheduled_date'],
                    scheduled_time=data['scheduled_time'],
                    notes=data.get('notes', ''),
                )
                messages.success(request, _("Standalone reminder scheduled."))
                return redirect('events:notifications')
            except ValidationError as exc:
                form.add_error(None, "; ".join(exc.messages))
    else:
        form = StandaloneReminderForm(initial={'scheduled_date': today.isoformat()})

    return render(request, 'modules/events/reminder_form.html', {
        'form': form,
        'is_edit': False,
        'is_standalone': True,
    })


@login_required
def reminder_edit_view(request, pk):
    reminder = get_object_or_404(EventReminder, pk=pk, user=request.user, is_deleted=False)
    user_tz = get_user_timezone(request.user)

    if reminder.event_id and reminder.event and not reminder.event.is_deleted:
        if request.method == 'POST':
            form = EventReminderForm(request.POST)
            if form.is_valid():
                data = form.cleaned_data
                try:
                    EventReminderService.update_reminder(
                        user=request.user,
                        reminder=reminder,
                        title=data.get('title', ''),
                        notes=data.get('notes', ''),
                        offset_minutes=data['offset_minutes'],
                    )
                    messages.success(request, _("Reminder updated."))
                    return redirect('events:detail', pk=reminder.event_id)
                except ValidationError as exc:
                    form.add_error(None, "; ".join(exc.messages))
        else:
            form = EventReminderForm(initial={
                'offset_minutes': reminder.offset_minutes if reminder.offset_minutes is not None else 0,
                'title': reminder.title,
                'notes': reminder.notes,
            })
        return render(request, 'modules/events/reminder_form.html', {
            'form': form,
            'reminder': reminder,
            'is_edit': True,
            'is_standalone': False,
        })

    local_dt = reminder.scheduled_for.astimezone(user_tz)
    if request.method == 'POST':
        form = StandaloneReminderForm(request.POST)
        if form.is_valid():
            data = form.cleaned_data
            try:
                EventReminderService.update_reminder(
                    user=request.user,
                    reminder=reminder,
                    title=data['title'],
                    notes=data.get('notes', ''),
                    scheduled_date=data['scheduled_date'],
                    scheduled_time=data['scheduled_time'],
                )
                messages.success(request, _("Standalone reminder updated."))
                return redirect('events:notifications')
            except ValidationError as exc:
                form.add_error(None, "; ".join(exc.messages))
    else:
        form = StandaloneReminderForm(initial={
            'title': reminder.display_title,
            'scheduled_date': local_dt.date(),
            'scheduled_time': local_dt.time().replace(second=0, microsecond=0),
            'notes': reminder.notes,
        })
    return render(request, 'modules/events/reminder_form.html', {
        'form': form,
        'reminder': reminder,
        'is_edit': True,
        'is_standalone': True,
    })


@login_required
@require_POST
def reminder_acknowledge_view(request, pk):
    reminder = get_object_or_404(EventReminder, pk=pk, user=request.user, is_deleted=False)
    EventReminderService.acknowledge_reminder(request.user, reminder)
    messages.success(request, _("Reminder marked as read / acknowledged."))
    next_url = request.POST.get('next')
    if next_url:
        return redirect(next_url)
    return redirect('events:notifications')


@login_required
@require_POST
def reminder_acknowledge_all_view(request):
    count = EventReminderService.acknowledge_all_unread(request.user)
    messages.success(request, _("Acknowledged %(count)s unread reminder(s).") % {'count': count})
    return redirect('events:notifications')


@login_required
@require_POST
def reminder_cancel_view(request, pk):
    reminder = get_object_or_404(EventReminder, pk=pk, user=request.user, is_deleted=False)
    EventReminderService.cancel_reminder(request.user, reminder)
    messages.info(request, _("Reminder cancelled."))
    if reminder.event_id:
        return redirect('events:detail', pk=reminder.event_id)
    return redirect('events:notifications')


@login_required
@require_POST
def reminder_delete_view(request, pk):
    reminder = get_object_or_404(EventReminder, pk=pk, user=request.user, is_deleted=False)
    event_id = reminder.event_id
    EventReminderService.delete_reminder(request.user, reminder)
    messages.success(request, _("Reminder moved to Recycle Bin."))
    if event_id and Event.objects.filter(pk=event_id, user=request.user, is_deleted=False).exists():
        return redirect('events:detail', pk=event_id)
    return redirect('events:notifications')


@login_required
def notifications_center_view(request):
    EventReminderService.process_due_reminders(user=request.user)
    user_tz = get_user_timezone(request.user)
    settings_obj = getattr(request.user, 'settings', None)
    tab = request.GET.get('tab', 'all')

    base_qs = EventReminder.objects.select_related('event').filter(
        user=request.user,
        is_deleted=False,
    ).filter(Q(event__isnull=True) | Q(event__is_deleted=False))

    unread = [_decorate_reminder(r, user_tz, settings_obj) for r in base_qs.filter(status='DISPATCHED').order_by('-dispatched_at', '-scheduled_for')]
    upcoming = [_decorate_reminder(r, user_tz, settings_obj) for r in base_qs.filter(status='PENDING').order_by('scheduled_for')]
    missed = [_decorate_reminder(r, user_tz, settings_obj) for r in base_qs.filter(status='EXPIRED').order_by('-missed_at', '-scheduled_for')]
    history = [_decorate_reminder(r, user_tz, settings_obj) for r in base_qs.filter(status__in=['ACKNOWLEDGED', 'CANCELLED', 'FAILED']).order_by('-updated_at')[:30]]

    push_status = PushDeliveryService.get_environment_status()
    subscriptions = PushSubscription.objects.filter(user=request.user, is_active=True)

    return render(request, 'modules/events/notifications.html', {
        'tab': tab,
        'unread_reminders': unread,
        'upcoming_reminders': upcoming,
        'missed_reminders': missed,
        'history_reminders': history,
        'push_status': push_status,
        'active_subscriptions': subscriptions,
        'browser_notifications_enabled': bool(settings_obj and settings_obj.enable_browser_notifications),
        'user_timezone_name': user_tz.key,
    })


@login_required
def notifications_poll_api(request):
    eval_res = EventReminderService.process_due_reminders(user=request.user)
    user_tz = get_user_timezone(request.user)
    settings_obj = getattr(request.user, 'settings', None)
    browser_enabled = bool(settings_obj and settings_obj.enable_browser_notifications)

    unread_qs = (
        EventReminder.objects.select_related('event')
        .filter(user=request.user, is_deleted=False, status='DISPATCHED')
        .filter(Q(event__isnull=True) | Q(event__is_deleted=False))
        .order_by('-dispatched_at', '-scheduled_for')
    )
    due_items = [
        serialize_due_reminder(r, user_tz, settings_obj, browser_enabled=browser_enabled)
        for r in unread_qs[:8]
    ]
    return JsonResponse({
        'status': 'ok',
        'unread_count': unread_qs.count(),
        'newly_dispatched_count': len(eval_res['dispatched']),
        'expired_count': eval_res['expired_count'],
        'browser_notifications_enabled': browser_enabled,
        'due_items': due_items,
        'server_now_iso': timezone.now().isoformat(),
    })


@login_required
@require_POST
def reminder_browser_notified_api(request, pk):
    reminder = get_object_or_404(EventReminder, pk=pk, user=request.user, is_deleted=False)
    EventReminderService.mark_browser_notified(request.user, reminder)
    return JsonResponse({'status': 'ok', 'reminder_id': str(reminder.pk)})


@login_required
@require_POST
def reminder_acknowledge_api(request, pk):
    reminder = get_object_or_404(EventReminder, pk=pk, user=request.user, is_deleted=False)
    EventReminderService.acknowledge_reminder(request.user, reminder)
    unread_count = (
        EventReminder.objects.filter(user=request.user, is_deleted=False, status='DISPATCHED')
        .filter(Q(event__isnull=True) | Q(event__is_deleted=False))
        .count()
    )
    return JsonResponse({'status': 'ok', 'reminder_id': str(reminder.pk), 'unread_count': unread_count})


@login_required
@require_POST
def push_subscribe_api(request):
    try:
        data = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'status': 'error', 'message': 'Invalid JSON payload.'}, status=400)

    endpoint = data.get('endpoint', '')
    keys = data.get('keys') or {}
    p256dh = keys.get('p256dh', '')
    auth = keys.get('auth', '')
    env = PushDeliveryService.get_environment_status()

    try:
        sub = PushDeliveryService.register_subscription(
            user=request.user,
            endpoint=endpoint,
            p256dh_key=p256dh,
            auth_key=auth,
            user_agent=request.META.get('HTTP_USER_AGENT', ''),
        )
    except ValidationError as exc:
        return JsonResponse({'status': 'error', 'message': "; ".join(exc.messages)}, status=400)

    return JsonResponse({
        'status': 'ok',
        'subscription_id': str(sub.pk),
        'active_subscription_count': PushSubscription.objects.filter(user=request.user, is_active=True).count(),
        'closed_browser_ready': env['closed_browser_ready'],
        'vapid_configured': env['vapid_configured'],
    })


@login_required
@require_POST
def push_unsubscribe_api(request):
    try:
        data = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'status': 'error', 'message': 'Invalid JSON payload.'}, status=400)
    deactivated = PushDeliveryService.deactivate_subscription(request.user, data.get('endpoint', ''))
    return JsonResponse({
        'status': 'ok',
        'deactivated': deactivated,
        'active_subscription_count': PushSubscription.objects.filter(user=request.user, is_active=True).count(),
    })


@login_required
@require_POST
def push_test_api(request):
    res = PushDeliveryService.send_test_push(request.user)
    ok = res['sent'] > 0
    return JsonResponse({
        'status': 'ok' if ok else 'error',
        'sent': res['sent'],
        'failed': res['failed'],
        'deactivated': res['deactivated'],
        'reason': res['reason'],
        'last_error': res['last_error'],
    }, status=200 if ok or res['reason'] in ('no_active_subscriptions', 'user_notifications_disabled') else 502)


@csrf_exempt
@require_POST
def internal_dispatch_reminders_api(request):
    valid, reason = PushDeliveryService.verify_cron_token(request)
    if reason == 'cron_token_unconfigured':
        return JsonResponse(
            {'status': 'unavailable', 'reason': 'INTERNAL_CRON_TOKEN is not configured on this instance.'},
            status=503,
        )
    if not valid:
        return JsonResponse({'status': 'forbidden', 'reason': 'Invalid cron token.'}, status=403)

    env = PushDeliveryService.get_environment_status()
    res = EventReminderService.process_due_reminders(send_push=env['closed_browser_ready'])
    return JsonResponse({
        'status': 'ok',
        'evaluated': res['evaluated'],
        'dispatched_count': len(res['dispatched']),
        'expired_count': res['expired_count'],
        'cancelled_count': res['cancelled_count'],
        'push_sent': res['push_sent'],
        'push_failed': res['push_failed'],
        'push_deactivated': res['push_deactivated'],
        'closed_browser_ready': env['closed_browser_ready'],
    })
