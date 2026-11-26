import datetime
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth.decorators import login_required
from django.views.decorators.http import require_POST
from django.contrib import messages
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django.core.exceptions import ValidationError

from apps.common.services import RecycleBinService, ActivityLogger
from .models import (
    RoutineTemplate,
    RoutineTemplateItem,
    RecurringSchedule,
    ActivityOccurrence,
    ActivityCategory,
    OccurrenceOverride,
    ActivitySkipLog,
    ActivityRescheduleLog,
)
from .forms import (
    RoutineTemplateForm,
    RoutineTemplateItemForm,
    RecurringScheduleForm,
    ActivityOccurrenceForm,
    OccurrenceEditScopeForm,
    ActivityCompleteForm,
    ActivitySkipForm,
    ActivityRescheduleForm,
    ActivityCategoryForm,
)
from .services import RoutineService


# =============================================================================
# 1. DAILY PLANNER VIEW
# =============================================================================

@login_required
def planner_view(request):
    """
    Daily schedule planner timeline.
    Displays all activities for a selected date, generates recurrences idempotently,
    detects time overlap warnings, and allows completion, skipping, and rescheduling.
    """
    date_str = request.GET.get('date')
    if date_str:
        try:
            target_date = datetime.date.fromisoformat(date_str)
        except ValueError:
            target_date = timezone.localdate()
    else:
        target_date = timezone.localdate()

    # Idempotently generate occurrences for the selected date
    RoutineService.generate_occurrences_for_range(request.user, target_date, target_date)

    # Fetch all user occurrences for this date
    occurrences = list(ActivityOccurrence.objects.filter(
        user=request.user,
        date=target_date,
        is_deleted=False
    ).select_related('category', 'schedule', 'override').prefetch_related('skip_logs', 'reschedule_logs').order_by('is_superseded', 'start_time'))

    # Detect time overlap warnings (evaluated strictly across active occurrences)
    active_occurrences = [o for o in occurrences if not o.is_superseded]
    superseded_occurrences = [o for o in occurrences if o.is_superseded]
    overlap_warnings = RoutineService.detect_overlaps(active_occurrences)

    # Metrics (computed strictly on active occurrences so superseded historical duplicates never inflate counts)
    total_count = len(active_occurrences)
    completed_count = sum(1 for o in active_occurrences if o.status == 'COMPLETED')
    skipped_count = sum(1 for o in active_occurrences if o.status == 'SKIPPED')
    rescheduled_count = sum(1 for o in active_occurrences if o.status == 'RESCHEDULED')
    scheduled_count = sum(1 for o in active_occurrences if o.status == 'SCHEDULED')
    superseded_count = len(superseded_occurrences)

    # Routine templates for "Apply Template" modal
    templates = RoutineTemplate.objects.filter(user=request.user, is_active=True, is_deleted=False)

    prev_date = target_date - datetime.timedelta(days=1)
    next_date = target_date + datetime.timedelta(days=1)

    # Annotate occurrences with tracked time & active timer state without N+1 queries
    from apps.time_tracking.models import TimeEntry, TimerSession, format_duration_seconds
    from apps.time_tracking.services import TimeTrackingService
    occ_ids = [o.pk for o in occurrences]
    entry_totals_by_occ = {}
    if occ_ids:
        for entry in TimeEntry.objects.filter(user=request.user, is_deleted=False, activity_id__in=occ_ids):
            entry_totals_by_occ[entry.activity_id] = entry_totals_by_occ.get(entry.activity_id, 0) + entry.duration_seconds
        active_timer_by_occ = {
            ts.activity_id: ts
            for ts in TimerSession.objects.filter(user=request.user, activity_id__in=occ_ids, status__in=('RUNNING', 'PAUSED'))
        }
    else:
        active_timer_by_occ = {}
    for occ in occurrences:
        tracked_secs = entry_totals_by_occ.get(occ.pk, 0)
        occ.tracked_seconds = tracked_secs
        occ.tracked_formatted = format_duration_seconds(tracked_secs, include_seconds=False)
        occ.planned_minutes = TimeTrackingService.get_activity_planned_minutes(occ)
        occ.active_timer_session = active_timer_by_occ.get(occ.pk)
    today_date = timezone.localdate()

    context = {
        'target_date': target_date,
        'prev_date': prev_date,
        'next_date': next_date,
        'today_date': today_date,
        'is_today': (target_date == today_date),
        'occurrences': occurrences,
        'active_occurrences': active_occurrences,
        'superseded_occurrences': superseded_occurrences,
        'overlap_warnings': overlap_warnings,
        'total_count': total_count,
        'completed_count': completed_count,
        'skipped_count': skipped_count,
        'rescheduled_count': rescheduled_count,
        'scheduled_count': scheduled_count,
        'superseded_count': superseded_count,
        'templates': templates,
        'complete_form': ActivityCompleteForm(),
        'skip_form': ActivitySkipForm(),
        'reschedule_form': ActivityRescheduleForm(initial={'new_date': target_date}),
    }
    return render(request, 'modules/routines/planner.html', context)


# =============================================================================
# 2. ACTIVITY OCCURRENCE ACTIONS (CREATE, EDIT, COMPLETE, SKIP, RESCHEDULE, DELETE)
# =============================================================================

@login_required
def occurrence_create_view(request):
    """
    Create a standalone (one-off) activity occurrence.
    """
    initial_date = request.GET.get('date', timezone.localdate().isoformat())
    if request.method == 'POST':
        form = ActivityOccurrenceForm(request.POST, user=request.user)
        if form.is_valid():
            occ = form.save(commit=False)
            occ.user = request.user
            occ.original_date = occ.date
            occ.original_start_time = occ.start_time
            occ.original_end_time = occ.end_time
            occ.save()

            # Check overlap warnings
            overlaps = RoutineService.check_occurrence_overlap(
                user=request.user,
                date=occ.date,
                start_time=occ.start_time,
                end_time=occ.end_time,
                exclude_occurrence_id=occ.id
            )
            if overlaps:
                messages.warning(request, _("Activity created, but note: It overlaps with existing activities."))
            else:
                messages.success(request, _("Activity '%(title)s' created successfully.") % {'title': occ.title})

            ActivityLogger.log(
                user=request.user,
                action='CREATE',
                module_name='routines',
                record_id=occ.id,
                record_title=occ.title,
                changes={'date': occ.date.isoformat(), 'start_time': occ.start_time.strftime('%H:%M')}
            )
            return redirect(f"/routines/?date={occ.date.isoformat()}")
    else:
        form = ActivityOccurrenceForm(user=request.user, initial={'date': initial_date})

    return render(request, 'modules/routines/occurrence_form.html', {
        'form': form,
        'is_new': True,
        'target_date': initial_date,
    })


@login_required
def occurrence_edit_view(request, pk):
    """
    Edit an activity occurrence.
    If part of a recurring schedule, allows user to choose:
    - This occurrence only
    - This and future occurrences (Branches schedule)
    - Entire schedule
    """
    occ = get_object_or_404(ActivityOccurrence, pk=pk, user=request.user, is_deleted=False)
    if occ.is_superseded:
        messages.error(request, _("Cannot modify a superseded historical record."))
        return redirect(f"/routines/?date={occ.date.isoformat()}")
    is_recurring = occ.schedule is not None

    if request.method == 'POST':
        form = ActivityOccurrenceForm(request.POST, instance=occ, user=request.user)
        scope_form = OccurrenceEditScopeForm(request.POST) if is_recurring else None

        if form.is_valid():
            if is_recurring and scope_form and scope_form.is_valid():
                scope = scope_form.cleaned_data['edit_scope']
                cleaned = form.cleaned_data

                if scope == 'THIS':
                    RoutineService.override_single_occurrence(
                        user=request.user,
                        occurrence=occ,
                        custom_title=cleaned['title'],
                        custom_start_time=cleaned['start_time'],
                        custom_end_time=cleaned['end_time'],
                        custom_priority=cleaned['priority'],
                        notes=cleaned.get('description', '')
                    )
                    messages.success(request, _("Updated this occurrence."))
                elif scope == 'FUTURE':
                    RoutineService.branch_schedule_this_and_future(
                        user=request.user,
                        occurrence=occ,
                        new_data={
                            'title': cleaned['title'],
                            'description': cleaned['description'],
                            'category': cleaned['category'],
                            'priority': cleaned['priority'],
                            'start_time': cleaned['start_time'],
                            'end_time': cleaned['end_time'],
                        }
                    )
                    messages.success(request, _("Branched schedule for this and future occurrences."))
                elif scope == 'ALL':
                    RoutineService.update_schedule_entire(
                        user=request.user,
                        schedule=occ.schedule,
                        new_data={
                            'title': cleaned['title'],
                            'description': cleaned['description'],
                            'category': cleaned['category'],
                            'priority': cleaned['priority'],
                            'start_time': cleaned['start_time'],
                            'end_time': cleaned['end_time'],
                        }
                    )
                    messages.success(request, _("Updated entire recurring schedule."))
            else:
                # Standalone activity
                old_title = occ.title
                old_priority = occ.priority
                old_category_id = occ.category_id
                old_start = occ.start_time
                old_end = occ.end_time
                form.save()
                occ.refresh_from_db()
                changes = {}
                if old_title != occ.title:
                    changes['old_title'] = old_title
                    changes['new_title'] = occ.title
                if old_priority != occ.priority:
                    changes['old_priority'] = old_priority
                    changes['new_priority'] = occ.priority
                if old_category_id != occ.category_id:
                    changes['category_changed'] = True
                    changes['new_category'] = occ.category.name if occ.category else None
                if old_start != occ.start_time:
                    changes['old_start_time'] = old_start.strftime('%H:%M')
                    changes['new_start_time'] = occ.start_time.strftime('%H:%M')
                if old_end != occ.end_time:
                    changes['old_end_time'] = old_end.strftime('%H:%M')
                    changes['new_end_time'] = occ.end_time.strftime('%H:%M')

                ActivityLogger.log(
                    user=request.user,
                    action='UPDATE',
                    module_name='routines',
                    record_id=occ.id,
                    record_title=occ.title,
                    changes=changes or {'updated': True}
                )
                messages.success(request, _("Activity updated."))

            return redirect(f"/routines/?date={occ.date.isoformat()}")
    else:
        form = ActivityOccurrenceForm(instance=occ, user=request.user)
        scope_form = OccurrenceEditScopeForm(initial={'edit_scope': 'THIS'}) if is_recurring else None

    # Fetch skip logs and reschedule logs for this occurrence
    skip_logs = occ.skip_logs.all()
    reschedule_logs = occ.reschedule_logs.all()

    return render(request, 'modules/routines/occurrence_form.html', {
        'form': form,
        'scope_form': scope_form,
        'occurrence': occ,
        'is_recurring': is_recurring,
        'is_new': False,
        'skip_logs': skip_logs,
        'reschedule_logs': reschedule_logs,
    })


@login_required
@require_POST
def occurrence_complete_view(request, pk):
    """
    Mark an activity occurrence as COMPLETED with optional notes.
    """
    occ = get_object_or_404(ActivityOccurrence, pk=pk, user=request.user, is_deleted=False)
    if occ.is_superseded:
        messages.error(request, _("Cannot modify a superseded historical record."))
        return redirect(f"/routines/?date={occ.date.isoformat()}")
    form = ActivityCompleteForm(request.POST)
    notes = ""
    if form.is_valid():
        notes = form.cleaned_data.get('notes', '')

    RoutineService.complete_occurrence(user=request.user, occurrence=occ, notes=notes)
    messages.success(request, _("Activity '%(title)s' marked as completed.") % {'title': occ.title})
    return redirect(f"/routines/?date={occ.date.isoformat()}")


@login_required
@require_POST
def occurrence_skip_view(request, pk):
    """
    Mark an activity occurrence as SKIPPED with optional reason.
    """
    occ = get_object_or_404(ActivityOccurrence, pk=pk, user=request.user, is_deleted=False)
    if occ.is_superseded:
        messages.error(request, _("Cannot modify a superseded historical record."))
        return redirect(f"/routines/?date={occ.date.isoformat()}")
    form = ActivitySkipForm(request.POST)
    reason = ""
    if form.is_valid():
        reason = form.cleaned_data.get('reason', '')

    RoutineService.skip_occurrence(user=request.user, occurrence=occ, reason=reason)
    messages.info(request, _("Activity '%(title)s' marked as skipped.") % {'title': occ.title})
    return redirect(f"/routines/?date={occ.date.isoformat()}")


@login_required
@require_POST
def occurrence_reschedule_view(request, pk):
    """
    Reschedule an activity occurrence to another date or time.
    """
    occ = get_object_or_404(ActivityOccurrence, pk=pk, user=request.user, is_deleted=False)
    if occ.is_superseded:
        messages.error(request, _("Cannot modify a superseded historical record."))
        return redirect(f"/routines/?date={occ.date.isoformat()}")
    form = ActivityRescheduleForm(request.POST)
    if form.is_valid():
        new_date = form.cleaned_data['new_date']
        new_start = form.cleaned_data['new_start_time']
        new_end = form.cleaned_data['new_end_time']
        reason = form.cleaned_data.get('reason', '')

        _, _, warnings = RoutineService.reschedule_occurrence(
            user=request.user,
            occurrence=occ,
            new_date=new_date,
            new_start_time=new_start,
            new_end_time=new_end,
            reason=reason
        )
        if warnings:
            messages.warning(request, _("Activity rescheduled to %(date)s, but note: It has time overlaps.") % {'date': new_date})
        else:
            messages.success(request, _("Activity rescheduled to %(date)s.") % {'date': new_date})

        return redirect(f"/routines/?date={new_date.isoformat()}")
    else:
        messages.error(request, _("Invalid reschedule form submission. Please check times."))
        return redirect(f"/routines/?date={occ.date.isoformat()}")


@login_required
@require_POST
def occurrence_delete_view(request, pk):
    """
    Soft-delete an activity occurrence via RecycleBinService.
    """
    occ = get_object_or_404(ActivityOccurrence, pk=pk, user=request.user, is_deleted=False)
    if occ.is_superseded:
        messages.error(request, _("Cannot delete a superseded historical audit record."))
        return redirect(f"/routines/?date={occ.date.isoformat()}")
    target_date = occ.date
    RecycleBinService.soft_delete(instance=occ, user=request.user, module_name='routines', record_title=occ.title)
    messages.success(request, _("Activity '%(title)s' moved to Recycle Bin.") % {'title': occ.title})
    return redirect(f"/routines/?date={target_date.isoformat()}")


# =============================================================================
# 3. RECURRING SCHEDULE MANAGEMENT
# =============================================================================

@login_required
def schedule_list_view(request):
    """
    List of all recurring schedules for the current user.
    """
    schedules = RecurringSchedule.objects.filter(
        user=request.user,
        is_deleted=False
    ).select_related('category', 'template').order_by('start_time', 'title')

    return render(request, 'modules/routines/schedule_list.html', {
        'schedules': schedules,
    })


@login_required
def schedule_create_view(request):
    """
    Create a new recurring schedule and generate its occurrences.
    """
    if request.method == 'POST':
        form = RecurringScheduleForm(request.POST, user=request.user)
        if form.is_valid():
            cleaned = form.cleaned_data
            schedule = RoutineService.create_schedule(
                user=request.user,
                title=cleaned['title'],
                start_time=cleaned['start_time'],
                end_time=cleaned['end_time'],
                start_date=cleaned['start_date'],
                end_date=cleaned.get('end_date'),
                frequency=cleaned['frequency'],
                weekdays=cleaned.get('weekdays', []),
                category=cleaned.get('category'),
                priority=cleaned.get('priority', 'MEDIUM'),
                description=cleaned.get('description', '')
            )
            messages.success(request, _("Recurring schedule '%(title)s' created.") % {'title': schedule.title})
            return redirect('routines:schedule_list')
    else:
        form = RecurringScheduleForm(user=request.user, initial={
            'start_date': timezone.localdate().isoformat(),
            'frequency': 'DAILY',
            'priority': 'MEDIUM',
        })

    return render(request, 'modules/routines/schedule_form.html', {
        'form': form,
        'is_new': True,
    })


@login_required
def schedule_edit_view(request, pk):
    """
    Edit an entire recurring schedule.
    """
    schedule = get_object_or_404(RecurringSchedule, pk=pk, user=request.user, is_deleted=False)

    if request.method == 'POST':
        form = RecurringScheduleForm(request.POST, instance=schedule, user=request.user)
        if form.is_valid():
            cleaned = form.cleaned_data
            RoutineService.update_schedule_entire(
                user=request.user,
                schedule=schedule,
                new_data={
                    'title': cleaned['title'],
                    'description': cleaned['description'],
                    'category': cleaned.get('category'),
                    'priority': cleaned.get('priority', 'MEDIUM'),
                    'start_time': cleaned['start_time'],
                    'end_time': cleaned['end_time'],
                    'start_date': cleaned['start_date'],
                    'end_date': cleaned.get('end_date'),
                    'frequency': cleaned['frequency'],
                    'weekdays': cleaned.get('weekdays', []),
                    'is_active': cleaned.get('is_active', True),
                }
            )
            messages.success(request, _("Recurring schedule updated."))
            return redirect('routines:schedule_list')
    else:
        form = RecurringScheduleForm(instance=schedule, user=request.user)

    return render(request, 'modules/routines/schedule_form.html', {
        'form': form,
        'schedule': schedule,
        'is_new': False,
    })


@login_required
@require_POST
def schedule_delete_view(request, pk):
    """
    Soft-delete a recurring schedule via RecycleBinService.
    """
    schedule = get_object_or_404(RecurringSchedule, pk=pk, user=request.user, is_deleted=False)
    RecycleBinService.soft_delete(instance=schedule, user=request.user, module_name='routines', record_title=schedule.title)
    messages.success(request, _("Recurring schedule '%(title)s' moved to Recycle Bin.") % {'title': schedule.title})
    return redirect('routines:schedule_list')


# =============================================================================
# 4. ROUTINE TEMPLATES MANAGEMENT
# =============================================================================

@login_required
def template_list_view(request):
    """
    List of all Routine Templates for the user.
    """
    templates = RoutineTemplate.objects.filter(
        user=request.user,
        is_deleted=False
    ).prefetch_related('items').order_by('title')

    return render(request, 'modules/routines/template_list.html', {
        'templates': templates,
    })


@login_required
def template_create_view(request):
    """
    Create a new routine template.
    """
    if request.method == 'POST':
        form = RoutineTemplateForm(request.POST, user=request.user)
        if form.is_valid():
            tpl = form.save(commit=False)
            tpl.user = request.user
            tpl.save()
            ActivityLogger.log(
                user=request.user,
                action='CREATE',
                module_name='routines',
                record_id=tpl.id,
                record_title=tpl.title,
                changes={'is_active': tpl.is_active}
            )
            messages.success(request, _("Template '%(title)s' created. Now add routine items.") % {'title': tpl.title})
            return redirect('routines:template_edit', pk=tpl.pk)
    else:
        form = RoutineTemplateForm(user=request.user, initial={'is_active': True})

    return render(request, 'modules/routines/template_create.html', {
        'form': form,
    })


@login_required
def template_edit_view(request, pk):
    """
    Edit a routine template and its items.
    """
    template = get_object_or_404(RoutineTemplate, pk=pk, user=request.user, is_deleted=False)
    items = template.items.all().select_related('category').order_by('start_time')

    if request.method == 'POST':
        action = request.POST.get('action')
        if action == 'update_template':
            form = RoutineTemplateForm(request.POST, instance=template, user=request.user)
            if form.is_valid():
                form.save()
                ActivityLogger.log(
                    user=request.user,
                    action='UPDATE',
                    module_name='routines',
                    record_id=template.id,
                    record_title=template.title,
                    changes={'is_active': template.is_active}
                )
                messages.success(request, _("Template updated."))
                return redirect('routines:template_edit', pk=template.pk)
        elif action == 'add_item':
            item_form = RoutineTemplateItemForm(request.POST, user=request.user)
            if item_form.is_valid():
                item = item_form.save(commit=False)
                item.user = request.user
                item.template = template
                item.save()
                ActivityLogger.log(
                    user=request.user,
                    action='CREATE',
                    module_name='routines',
                    record_id=item.id,
                    record_title=item.title,
                    changes={
                        'template': template.title,
                        'priority': item.priority,
                        'start_time': item.start_time.strftime('%H:%M'),
                        'end_time': item.end_time.strftime('%H:%M')
                    }
                )
                messages.success(request, _("Item '%(title)s' added to template.") % {'title': item.title})
                return redirect('routines:template_edit', pk=template.pk)
            else:
                form = RoutineTemplateForm(instance=template, user=request.user)
                return render(request, 'modules/routines/template_form.html', {
                    'template': template,
                    'form': form,
                    'item_form': item_form,
                    'items': items,
                })
        elif action == 'delete_item':
            item_id = request.POST.get('item_id')
            item = get_object_or_404(RoutineTemplateItem, pk=item_id, template=template, user=request.user)
            item_title = item.title
            item.delete()
            ActivityLogger.log(
                user=request.user,
                action='HARD_DELETE',
                module_name='routines',
                record_id=item_id,
                record_title=item_title,
                changes={'deleted_from_template': template.title}
            )
            messages.success(request, _("Item removed from template."))
            return redirect('routines:template_edit', pk=template.pk)

    form = RoutineTemplateForm(instance=template, user=request.user)
    item_form = RoutineTemplateItemForm(user=request.user)

    return render(request, 'modules/routines/template_form.html', {
        'template': template,
        'form': form,
        'item_form': item_form,
        'items': items,
    })


@login_required
@require_POST
def template_delete_view(request, pk):
    """
    Soft-delete a routine template via RecycleBinService.
    """
    template = get_object_or_404(RoutineTemplate, pk=pk, user=request.user, is_deleted=False)
    RecycleBinService.soft_delete(instance=template, user=request.user, module_name='routines', record_title=template.title)
    messages.success(request, _("Template '%(title)s' moved to Recycle Bin.") % {'title': template.title})
    return redirect('routines:template_list')


@login_required
@require_POST
def template_apply_view(request, pk):
    """
    Apply a routine template to a target date.
    """
    template = get_object_or_404(RoutineTemplate, pk=pk, user=request.user, is_deleted=False)
    date_str = request.POST.get('target_date')
    try:
        target_date = datetime.date.fromisoformat(date_str)
    except (ValueError, TypeError):
        target_date = timezone.localdate()

    generated, overlap_warnings = RoutineService.apply_template_to_date(
        user=request.user,
        template=template,
        target_date=target_date
    )

    if overlap_warnings:
        messages.warning(
            request,
            _("Applied template '%(title)s' with %(count)d activities, but %(warns)d time overlaps were detected.") % {
                'title': template.title,
                'count': len(generated),
                'warns': len(overlap_warnings)
            }
        )
    else:
        messages.success(
            request,
            _("Successfully applied template '%(title)s' (%(count)d activities added).") % {
                'title': template.title,
                'count': len(generated)
            }
        )

    return redirect(f"/routines/?date={target_date.isoformat()}")


# =============================================================================
# 5. ACTIVITY CATEGORIES MANAGEMENT
# =============================================================================

@login_required
def category_list_view(request):
    """
    Manage activity categories.
    """
    categories = ActivityCategory.objects.filter(user=request.user).order_by('name')

    if request.method == 'POST':
        form = ActivityCategoryForm(request.POST, user=request.user)
        if form.is_valid():
            cat = form.save(commit=False)
            cat.user = request.user
            cat.save()
            ActivityLogger.log(
                user=request.user,
                action='CREATE',
                module_name='routines',
                record_id=cat.id,
                record_title=cat.name,
                changes={'description': cat.description, 'color': cat.color, 'icon': cat.icon}
            )
            messages.success(request, _("Category '%(name)s' created.") % {'name': cat.name})
            return redirect('routines:category_list')
    else:
        form = ActivityCategoryForm(user=request.user)

    return render(request, 'modules/routines/category_list.html', {
        'categories': categories,
        'form': form,
    })


@login_required
@require_POST
def category_delete_view(request, pk):
    """
    Delete an activity category.
    """
    cat = get_object_or_404(ActivityCategory, pk=pk, user=request.user)
    name = cat.name
    cat.delete()
    ActivityLogger.log(
        user=request.user,
        action='HARD_DELETE',
        module_name='routines',
        record_id=pk,
        record_title=name
    )
    messages.success(request, _("Category '%(name)s' deleted.") % {'name': name})
    return redirect('routines:category_list')
