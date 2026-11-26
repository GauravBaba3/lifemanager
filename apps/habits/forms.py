from django import forms
from django.utils.translation import gettext_lazy as _
from .models import Habit, HabitCategory
from .services import get_user_today


class HabitCategoryForm(forms.ModelForm):
    """
    Form for creating and editing user habit categories.
    """
    class Meta:
        model = HabitCategory
        fields = ['name', 'description', 'color', 'icon']
        widgets = {
            'name': forms.TextInput(attrs={
                'class': 'form-input',
                'placeholder': _('Category name (e.g. Health, Mindfulness, Reading)...'),
                'required': 'required'
            }),
            'description': forms.Textarea(attrs={
                'class': 'form-input',
                'rows': 2,
                'placeholder': _('Optional category notes or focus areas...')
            }),
            'color': forms.TextInput(attrs={
                'class': 'form-input',
                'type': 'color',
                'style': 'height: 38px; padding: 2px;'
            }),
            'icon': forms.TextInput(attrs={
                'class': 'form-input',
                'placeholder': _('repeat, heart, book, sun, activity...')
            }),
        }

    def __init__(self, *args, user=None, **kwargs):
        self.user = user
        super().__init__(*args, **kwargs)
        if user and not getattr(self.instance, 'user_id', None):
            self.instance.user = user


class HabitForm(forms.ModelForm):
    """
    Form for creating and editing habits with Daily, Weekly, and Custom schedule support
    and effective-date handling for edits.
    """
    weekdays = forms.MultipleChoiceField(
        choices=Habit.WEEKDAY_NAMES,
        widget=forms.CheckboxSelectMultiple(),
        required=False,
        label=_("Scheduled Weekdays")
    )
    interval_days = forms.IntegerField(
        min_value=1,
        max_value=365,
        required=False,
        label=_("Custom Interval (Every N Days, optional)"),
        widget=forms.NumberInput(attrs={
            'class': 'form-input',
            'placeholder': _('Optional: e.g. 2 for every other day')
        })
    )
    effective_date = forms.DateField(
        required=False,
        label=_("Schedule Change Effective Date"),
        widget=forms.DateInput(attrs={'class': 'form-input', 'type': 'date'}),
        help_text=_("When changing schedule/frequency, prior logs keep the historical schedule.")
    )

    class Meta:
        model = Habit
        fields = ['title', 'description', 'category', 'frequency', 'weekdays', 'start_date', 'end_date']
        widgets = {
            'title': forms.TextInput(attrs={
                'class': 'form-input',
                'placeholder': _('e.g. Morning Meditation, Read 20 Pages...'),
                'required': 'required'
            }),
            'description': forms.Textarea(attrs={
                'class': 'form-input',
                'rows': 3,
                'placeholder': _('Why this habit matters or execution cues...')
            }),
            'category': forms.Select(attrs={'class': 'form-input'}),
            'frequency': forms.Select(attrs={'class': 'form-input', 'id': 'id_frequency'}),
            'start_date': forms.DateInput(attrs={'class': 'form-input', 'type': 'date'}),
            'end_date': forms.DateInput(attrs={'class': 'form-input', 'type': 'date'}),
        }

    def __init__(self, *args, user=None, **kwargs):
        self.user = user
        super().__init__(*args, **kwargs)

        if user and not getattr(self.instance, 'user_id', None):
            self.instance.user = user

        if user:
            self.fields['category'].queryset = HabitCategory.objects.filter(user=user)
            self.fields['category'].empty_label = _("None (Uncategorized)")
            if not self.instance.pk:
                self.fields['start_date'].initial = get_user_today(user)
            else:
                self.fields['effective_date'].initial = get_user_today(user)
        else:
            self.fields['category'].queryset = HabitCategory.objects.none()

        if self.instance and self.instance.pk:
            self.fields['weekdays'].initial = [str(d) for d in (self.instance.weekdays or [])]
            cfg = self.instance.schedule_config or {}
            if cfg.get('interval_days'):
                self.fields['interval_days'].initial = cfg['interval_days']

    def clean_weekdays(self):
        raw = self.cleaned_data.get('weekdays') or []
        return sorted({int(v) for v in raw})

    def clean(self):
        cleaned = super().clean()
        freq = cleaned.get('frequency')
        interval = cleaned.get('interval_days')
        schedule_config = dict(self.instance.schedule_config or {}) if self.instance else {}
        if freq == 'CUSTOM' and interval:
            schedule_config['interval_days'] = interval
        else:
            schedule_config.pop('interval_days', None)
        cleaned['schedule_config'] = schedule_config
        self.instance.schedule_config = schedule_config

        weekdays = cleaned.get('weekdays') or []
        if freq in ('WEEKLY', 'CUSTOM') and not weekdays and not (freq == 'CUSTOM' and interval):
            self.add_error(
                'weekdays',
                _("Select at least one weekday (or provide custom interval days) for this schedule.")
            )
        return cleaned
