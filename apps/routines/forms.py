from django import forms
from django.utils.translation import gettext_lazy as _
from .models import (
    RoutineTemplate,
    RoutineTemplateItem,
    RecurringSchedule,
    ActivityOccurrence,
    ActivityCategory,
    FREQUENCY_CHOICES,
    PRIORITY_CHOICES,
)

WEEKDAY_CHOICES = [
    (0, _('Monday')),
    (1, _('Tuesday')),
    (2, _('Wednesday')),
    (3, _('Thursday')),
    (4, _('Friday')),
    (5, _('Saturday')),
    (6, _('Sunday')),
]


class ActivityCategoryForm(forms.ModelForm):
    class Meta:
        model = ActivityCategory
        fields = ['name', 'description', 'color', 'icon']
        widgets = {
            'name': forms.TextInput(attrs={'class': 'form-input', 'placeholder': 'Category Name'}),
            'description': forms.Textarea(attrs={'class': 'form-input', 'rows': 2, 'placeholder': 'Category Description (optional)'}),
            'color': forms.TextInput(attrs={'class': 'form-input', 'type': 'color'}),
            'icon': forms.TextInput(attrs={'class': 'form-input', 'placeholder': 'e.g., sun, book, dumbbell'}),
        }

    def __init__(self, *args, **kwargs):
        user = kwargs.pop('user', None)
        super().__init__(*args, **kwargs)
        if user and not getattr(self.instance, 'user_id', None):
            self.instance.user = user


class RoutineTemplateForm(forms.ModelForm):
    class Meta:
        model = RoutineTemplate
        fields = ['title', 'description', 'is_active']
        widgets = {
            'title': forms.TextInput(attrs={'class': 'form-input', 'placeholder': 'Template Title (e.g. Morning Routine)'}),
            'description': forms.Textarea(attrs={'class': 'form-input', 'rows': 3, 'placeholder': 'Description or notes...'}),
            'is_active': forms.CheckboxInput(attrs={'class': 'form-checkbox'}),
        }

    def __init__(self, *args, **kwargs):
        user = kwargs.pop('user', None)
        super().__init__(*args, **kwargs)
        if user and not getattr(self.instance, 'user_id', None):
            self.instance.user = user


class RoutineTemplateItemForm(forms.ModelForm):
    class Meta:
        model = RoutineTemplateItem
        fields = ['title', 'category', 'priority', 'start_time', 'end_time']
        widgets = {
            'title': forms.TextInput(attrs={'class': 'form-input', 'placeholder': 'Item Title (e.g. Meditation)'}),
            'category': forms.Select(attrs={'class': 'form-input'}),
            'priority': forms.Select(attrs={'class': 'form-input'}),
            'start_time': forms.TimeInput(attrs={'class': 'form-input', 'type': 'time'}),
            'end_time': forms.TimeInput(attrs={'class': 'form-input', 'type': 'time'}),
        }

    def __init__(self, *args, **kwargs):
        user = kwargs.pop('user', None)
        super().__init__(*args, **kwargs)
        if user:
            if not getattr(self.instance, 'user_id', None):
                self.instance.user = user
            self.fields['category'].queryset = ActivityCategory.objects.filter(user=user)


class RecurringScheduleForm(forms.ModelForm):
    weekdays_list = forms.MultipleChoiceField(
        choices=WEEKDAY_CHOICES,
        widget=forms.CheckboxSelectMultiple,
        required=False,
        label=_("Active Days")
    )

    class Meta:
        model = RecurringSchedule
        fields = [
            'title', 'description', 'category', 'priority',
            'start_time', 'end_time', 'start_date', 'end_date',
            'frequency', 'is_active'
        ]
        widgets = {
            'title': forms.TextInput(attrs={'class': 'form-input', 'placeholder': 'Activity Schedule Title'}),
            'description': forms.Textarea(attrs={'class': 'form-input', 'rows': 2, 'placeholder': 'Optional details...'}),
            'category': forms.Select(attrs={'class': 'form-input'}),
            'priority': forms.Select(attrs={'class': 'form-input'}),
            'start_time': forms.TimeInput(attrs={'class': 'form-input', 'type': 'time'}),
            'end_time': forms.TimeInput(attrs={'class': 'form-input', 'type': 'time'}),
            'start_date': forms.DateInput(attrs={'class': 'form-input', 'type': 'date'}),
            'end_date': forms.DateInput(attrs={'class': 'form-input', 'type': 'date'}),
            'frequency': forms.Select(attrs={'class': 'form-input', 'id': 'id_frequency'}),
            'is_active': forms.CheckboxInput(attrs={'class': 'form-checkbox'}),
        }

    def __init__(self, *args, **kwargs):
        user = kwargs.pop('user', None)
        super().__init__(*args, **kwargs)
        if user:
            if not getattr(self.instance, 'user_id', None):
                self.instance.user = user
            self.fields['category'].queryset = ActivityCategory.objects.filter(user=user)
        if self.instance and self.instance.pk and self.instance.weekdays:
            self.initial['weekdays_list'] = [str(d) for d in self.instance.weekdays]

    def clean(self):
        cleaned_data = super().clean()
        start_time = cleaned_data.get('start_time')
        end_time = cleaned_data.get('end_time')
        start_date = cleaned_data.get('start_date')
        end_date = cleaned_data.get('end_date')
        frequency = cleaned_data.get('frequency')
        weekdays_list = cleaned_data.get('weekdays_list') or []

        if start_time and end_time and start_time >= end_time:
            self.add_error('end_time', _("End time must be after start time."))

        if start_date and end_date and start_date > end_date:
            self.add_error('end_date', _("End date must be on or after start date."))

        int_weekdays = [int(w) for w in weekdays_list]
        if frequency == 'CUSTOM' and not int_weekdays:
            self.add_error('weekdays_list', _("Please select at least one day for custom recurring schedule."))
        elif frequency == 'WEEKLY' and not int_weekdays and start_date:
            int_weekdays = [start_date.weekday()]

        cleaned_data['weekdays'] = int_weekdays
        return cleaned_data


class ActivityOccurrenceForm(forms.ModelForm):
    class Meta:
        model = ActivityOccurrence
        fields = ['title', 'description', 'category', 'priority', 'date', 'start_time', 'end_time']
        widgets = {
            'title': forms.TextInput(attrs={'class': 'form-input', 'placeholder': 'Activity Title'}),
            'description': forms.Textarea(attrs={'class': 'form-input', 'rows': 2, 'placeholder': 'Details or notes...'}),
            'category': forms.Select(attrs={'class': 'form-input'}),
            'priority': forms.Select(attrs={'class': 'form-input'}),
            'date': forms.DateInput(attrs={'class': 'form-input', 'type': 'date'}),
            'start_time': forms.TimeInput(attrs={'class': 'form-input', 'type': 'time'}),
            'end_time': forms.TimeInput(attrs={'class': 'form-input', 'type': 'time'}),
        }

    def __init__(self, *args, **kwargs):
        user = kwargs.pop('user', None)
        super().__init__(*args, **kwargs)
        if user:
            if not getattr(self.instance, 'user_id', None):
                self.instance.user = user
            self.fields['category'].queryset = ActivityCategory.objects.filter(user=user)

    def clean(self):
        cleaned_data = super().clean()
        start_time = cleaned_data.get('start_time')
        end_time = cleaned_data.get('end_time')
        if start_time and end_time and start_time >= end_time:
            self.add_error('end_time', _("End time must be after start time."))
        return cleaned_data


class OccurrenceEditScopeForm(forms.Form):
    SCOPE_CHOICES = [
        ('THIS', _('This occurrence only')),
        ('FUTURE', _('This and future occurrences (Branches schedule from this date)')),
        ('ALL', _('Entire recurring schedule (Updates all current and future occurrences)')),
    ]
    edit_scope = forms.ChoiceField(
        choices=SCOPE_CHOICES,
        widget=forms.RadioSelect(attrs={'class': 'form-radio'}),
        initial='THIS',
        label=_("Edit Scope")
    )


class ActivityCompleteForm(forms.Form):
    notes = forms.CharField(
        widget=forms.Textarea(attrs={'class': 'form-input', 'rows': 2, 'placeholder': 'Optional completion notes...'}),
        required=False,
        label=_("Notes")
    )


class ActivitySkipForm(forms.Form):
    reason = forms.CharField(
        widget=forms.Textarea(attrs={'class': 'form-input', 'rows': 2, 'placeholder': 'Reason for skipping...'}),
        required=False,
        label=_("Reason")
    )


class ActivityRescheduleForm(forms.Form):
    new_date = forms.DateField(
        widget=forms.DateInput(attrs={'class': 'form-input', 'type': 'date'}),
        label=_("New Date")
    )
    new_start_time = forms.TimeField(
        widget=forms.TimeInput(attrs={'class': 'form-input', 'type': 'time'}),
        label=_("New Start Time")
    )
    new_end_time = forms.TimeField(
        widget=forms.TimeInput(attrs={'class': 'form-input', 'type': 'time'}),
        label=_("New End Time")
    )
    reason = forms.CharField(
        widget=forms.Textarea(attrs={'class': 'form-input', 'rows': 2, 'placeholder': 'Reason for rescheduling...'}),
        required=False,
        label=_("Reason")
    )

    def clean(self):
        cleaned_data = super().clean()
        start = cleaned_data.get('new_start_time')
        end = cleaned_data.get('new_end_time')
        if start and end and start >= end:
            self.add_error('new_end_time', _("End time must be after start time."))
        return cleaned_data
