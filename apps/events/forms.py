from django import forms
from django.utils.translation import gettext_lazy as _

from .models import Event, EventReminder


class EventForm(forms.Form):
    title = forms.CharField(
        label=_("Event Title"),
        max_length=255,
        widget=forms.TextInput(attrs={'class': 'form-input', 'placeholder': _('e.g., Operating Systems Final Exam, Mom Birthday...')}),
    )
    category = forms.ChoiceField(
        label=_("Event Type"),
        choices=Event.CATEGORY_CHOICES,
        initial='CUSTOM',
        widget=forms.Select(attrs={'class': 'form-select'}),
    )
    priority = forms.ChoiceField(
        label=_("Priority"),
        choices=Event.PRIORITY_CHOICES,
        initial='MEDIUM',
        widget=forms.Select(attrs={'class': 'form-select'}),
    )
    date = forms.DateField(
        label=_("Event Date"),
        widget=forms.DateInput(attrs={'class': 'form-input', 'type': 'date'}),
    )
    time = forms.TimeField(
        label=_("Start Time (Optional)"),
        required=False,
        widget=forms.TimeInput(attrs={'class': 'form-input', 'type': 'time'}),
        help_text=_("Leave blank for an all-day event (reminders anchor to 09:00 AM local time)."),
    )
    end_date = forms.DateField(
        label=_("End Date (Optional)"),
        required=False,
        widget=forms.DateInput(attrs={'class': 'form-input', 'type': 'date'}),
    )
    end_time = forms.TimeField(
        label=_("End Time (Optional)"),
        required=False,
        widget=forms.TimeInput(attrs={'class': 'form-input', 'type': 'time'}),
    )
    location = forms.CharField(
        label=_("Location (Optional)"),
        max_length=255,
        required=False,
        widget=forms.TextInput(attrs={'class': 'form-input', 'placeholder': _('Venue, Clinic, Room, or Meeting Link')}),
    )
    recurrence_type = forms.ChoiceField(
        label=_("Recurrence"),
        choices=Event.RECURRENCE_CHOICES,
        initial='NONE',
        widget=forms.Select(attrs={'class': 'form-select'}),
    )
    recurrence_end_date = forms.DateField(
        label=_("Recurrence End Date (Optional)"),
        required=False,
        widget=forms.DateInput(attrs={'class': 'form-input', 'type': 'date'}),
    )
    description = forms.CharField(
        label=_("Description / Notes (Private)"),
        required=False,
        widget=forms.Textarea(attrs={'class': 'form-input', 'rows': 4, 'placeholder': _('Preparation checklist, details, or personal notes...')}),
    )
    reminder_offsets = forms.MultipleChoiceField(
        label=_("Schedule Automatic Reminders"),
        required=False,
        choices=[(str(k), str(v)) for k, v in EventReminder.PRESET_OFFSETS],
        widget=forms.CheckboxSelectMultiple(),
    )

    def clean(self):
        cleaned = super().clean()
        d = cleaned.get('date')
        t = cleaned.get('time')
        ed = cleaned.get('end_date')
        et = cleaned.get('end_time')
        rec = cleaned.get('recurrence_type')
        rec_end = cleaned.get('recurrence_end_date')

        if ed and d and ed < d:
            self.add_error('end_date', _("End date must be on or after start date."))
        if et and not t:
            self.add_error('end_time', _("Start time is required when specifying an end time."))
        if t and et and (not ed or ed == d) and et <= t:
            self.add_error('end_time', _("End time must be after start time on the same day."))
        if rec == 'NONE' and rec_end:
            cleaned['recurrence_end_date'] = None
        if rec != 'NONE' and rec_end and d and rec_end < d:
            self.add_error('recurrence_end_date', _("Recurrence end date cannot be before event start date."))
        return cleaned


class EventRescheduleForm(forms.Form):
    new_date = forms.DateField(
        label=_("New Event Date"),
        widget=forms.DateInput(attrs={'class': 'form-input', 'type': 'date'}),
    )
    new_time = forms.TimeField(
        label=_("New Start Time (Optional)"),
        required=False,
        widget=forms.TimeInput(attrs={'class': 'form-input', 'type': 'time'}),
    )
    reason = forms.CharField(
        label=_("Reschedule Reason (Optional)"),
        required=False,
        widget=forms.Textarea(attrs={'class': 'form-input', 'rows': 3, 'placeholder': _('Why was the date or time changed?')}),
    )
    rearm_expired = forms.BooleanField(
        label=_("Re-arm previously expired/missed reminders for the new future schedule"),
        required=False,
        initial=False,
        widget=forms.CheckboxInput(attrs={'class': 'form-checkbox'}),
    )


class EventReminderForm(forms.Form):
    offset_minutes = forms.IntegerField(
        label=_("Lead Time (Minutes Before Event)"),
        min_value=0,
        max_value=525600,
        initial=60,
        widget=forms.NumberInput(attrs={'class': 'form-input', 'min': '0', 'max': '525600'}),
        help_text=_("0 = At event time, 15 = 15m before, 60 = 1h before, 1440 = 1 day before, 10080 = 1 week before."),
    )
    title = forms.CharField(
        label=_("Custom Reminder Label (Optional)"),
        max_length=255,
        required=False,
        widget=forms.TextInput(attrs={'class': 'form-input', 'placeholder': _('Leave empty to use Event Title')}),
    )
    notes = forms.CharField(
        label=_("Reminder Note (Private)"),
        required=False,
        widget=forms.Textarea(attrs={'class': 'form-input', 'rows': 2, 'placeholder': _('Optional reminder checklist...')}),
    )


class StandaloneReminderForm(forms.Form):
    title = forms.CharField(
        label=_("Reminder Title"),
        max_length=255,
        widget=forms.TextInput(attrs={'class': 'form-input', 'placeholder': _('e.g., Renew passport, Submit scholarship application...')}),
    )
    scheduled_date = forms.DateField(
        label=_("Reminder Date"),
        widget=forms.DateInput(attrs={'class': 'form-input', 'type': 'date'}),
    )
    scheduled_time = forms.TimeField(
        label=_("Reminder Time"),
        widget=forms.TimeInput(attrs={'class': 'form-input', 'type': 'time'}),
    )
    notes = forms.CharField(
        label=_("Private Notes (Optional)"),
        required=False,
        widget=forms.Textarea(attrs={'class': 'form-input', 'rows': 3, 'placeholder': _('Additional reminder context...')}),
    )
