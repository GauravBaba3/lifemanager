from django import forms
from django.utils.translation import gettext_lazy as _

from apps.habits.services import get_user_today
from apps.routines.models import ActivityOccurrence
from apps.tasks.models import Task

from .models import TimeEntry


class StartTimerForm(forms.Form):
    """Form for starting a live server-persisted timer linked to a Task or Activity."""

    task = forms.ModelChoiceField(
        queryset=Task.objects.none(),
        required=False,
        empty_label=_("Select a task..."),
        widget=forms.Select(attrs={'class': 'form-input'}),
    )
    activity = forms.ModelChoiceField(
        queryset=ActivityOccurrence.objects.none(),
        required=False,
        empty_label=_("Select an activity occurrence..."),
        widget=forms.Select(attrs={'class': 'form-input'}),
    )
    threshold_minutes = forms.IntegerField(
        required=False,
        min_value=1,
        max_value=1440,
        label=_("Alert Threshold (Minutes, Optional)"),
        widget=forms.NumberInput(attrs={
            'class': 'form-input',
            'min': '1',
            'max': '1440',
            'placeholder': _('e.g. 25 or 60 (optional active-tab alert)'),
        }),
    )
    notes = forms.CharField(
        required=False,
        widget=forms.Textarea(attrs={
            'class': 'form-input',
            'rows': 2,
            'placeholder': _('Optional session notes...'),
        }),
    )

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        if user is not None:
            self.fields['task'].queryset = Task.objects.filter(
                user=user, is_deleted=False
            ).select_related('category').order_by('status', 'due_date', 'title')
            self.fields['activity'].queryset = ActivityOccurrence.objects.filter(
                user=user, is_deleted=False, is_superseded=False
            ).select_related('category').order_by('-date', 'start_time', 'title')

    def clean(self):
        cleaned = super().clean()
        task = cleaned.get('task')
        activity = cleaned.get('activity')
        if bool(task) == bool(activity):
            raise forms.ValidationError(
                _("Select either a Task or an Activity Occurrence (not both).")
            )
        return cleaned


class ManualTimeEntryForm(forms.Form):
    """Form for creating and editing manual time entries (duration or start/end time)."""

    task = forms.ModelChoiceField(
        queryset=Task.objects.none(),
        required=False,
        empty_label=_("Select a task..."),
        widget=forms.Select(attrs={'class': 'form-input'}),
    )
    activity = forms.ModelChoiceField(
        queryset=ActivityOccurrence.objects.none(),
        required=False,
        empty_label=_("Select an activity occurrence..."),
        widget=forms.Select(attrs={'class': 'form-input'}),
    )
    date = forms.DateField(
        label=_("Date"),
        widget=forms.DateInput(attrs={'class': 'form-input', 'type': 'date', 'required': 'required'}),
    )
    start_time = forms.TimeField(
        required=False,
        label=_("Start Time (Optional)"),
        widget=forms.TimeInput(attrs={'class': 'form-input', 'type': 'time'}),
    )
    end_time = forms.TimeField(
        required=False,
        label=_("End Time (Optional)"),
        widget=forms.TimeInput(attrs={'class': 'form-input', 'type': 'time'}),
    )
    crosses_midnight = forms.BooleanField(
        required=False,
        label=_("Crosses Midnight (End time is next day)"),
        widget=forms.CheckboxInput(attrs={'class': 'form-checkbox'}),
    )
    duration_minutes = forms.IntegerField(
        required=False,
        min_value=1,
        max_value=10080,
        label=_("Duration (Minutes)"),
        widget=forms.NumberInput(attrs={
            'class': 'form-input',
            'min': '1',
            'max': '10080',
            'placeholder': _('Auto-calculated if Start/End set, or enter minutes'),
        }),
    )
    notes = forms.CharField(
        required=False,
        label=_("Session Notes (Optional)"),
        widget=forms.Textarea(attrs={
            'class': 'form-input',
            'rows': 3,
            'placeholder': _('What did you accomplish or observe during this time?'),
        }),
    )

    def __init__(self, *args, user=None, instance=None, **kwargs):
        self.user = user
        self.instance = instance
        super().__init__(*args, **kwargs)
        if user is not None:
            self.fields['task'].queryset = Task.objects.filter(
                user=user, is_deleted=False
            ).select_related('category').order_by('status', 'due_date', 'title')
            self.fields['activity'].queryset = ActivityOccurrence.objects.filter(
                user=user, is_deleted=False, is_superseded=False
            ).select_related('category').order_by('-date', 'start_time', 'title')
            if not self.is_bound and not instance:
                self.fields['date'].initial = get_user_today(user)
        if instance is not None and not self.is_bound:
            self.fields['task'].initial = instance.task
            self.fields['activity'].initial = instance.activity
            self.fields['date'].initial = instance.date
            if instance.start_time:
                self.fields['start_time'].initial = instance.start_time.strftime('%H:%M')
            if instance.end_time:
                self.fields['end_time'].initial = instance.end_time.strftime('%H:%M')
            self.fields['crosses_midnight'].initial = instance.crosses_midnight
            self.fields['duration_minutes'].initial = max(1, round(instance.duration_seconds / 60))
            self.fields['notes'].initial = instance.notes

    def clean(self):
        cleaned = super().clean()
        task = cleaned.get('task')
        activity = cleaned.get('activity')
        if bool(task) == bool(activity):
            raise forms.ValidationError(
                _("Select either a Task or an Activity Occurrence (not both).")
            )

        start_t = cleaned.get('start_time')
        end_t = cleaned.get('end_time')
        crosses_midnight = bool(cleaned.get('crosses_midnight'))
        duration_minutes = cleaned.get('duration_minutes')

        if (start_t is not None) != (end_t is not None):
            raise forms.ValidationError(
                _("Provide both Start Time and End Time, or leave both blank and enter Duration (Minutes).")
            )

        if start_t is not None and end_t is not None:
            if not crosses_midnight and end_t <= start_t:
                self.add_error(
                    'end_time',
                    _("End time must be after start time (or check 'Crosses Midnight' if ending next day)."),
                )
            elif crosses_midnight and end_t == start_t:
                self.add_error('end_time', _("Start time and end time cannot be identical."))
        elif not duration_minutes or duration_minutes < 1:
            self.add_error('duration_minutes', _("Enter a positive duration in minutes."))

        return cleaned
