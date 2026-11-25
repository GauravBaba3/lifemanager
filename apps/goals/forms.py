from django import forms
from django.utils.translation import gettext_lazy as _
from apps.habits.models import Habit
from apps.habits.services import get_user_today
from apps.tasks.models import Task
from .models import Goal, GoalCategory


class GoalCategoryForm(forms.ModelForm):
    """
    Form for creating and editing user Goal Categories.
    """
    class Meta:
        model = GoalCategory
        fields = ['name', 'description', 'color', 'icon']
        widgets = {
            'name': forms.TextInput(attrs={
                'class': 'form-input',
                'placeholder': _('Category name (e.g. Career, Fitness, Financial)...'),
                'required': 'required'
            }),
            'description': forms.Textarea(attrs={
                'class': 'form-input',
                'rows': 2,
                'placeholder': _('Optional goal category description...')
            }),
            'color': forms.TextInput(attrs={
                'class': 'form-input',
                'type': 'color',
                'style': 'height: 38px; padding: 2px;'
            }),
            'icon': forms.TextInput(attrs={
                'class': 'form-input',
                'placeholder': _('target, award, briefcase, compass...')
            }),
        }

    def __init__(self, *args, user=None, **kwargs):
        self.user = user
        super().__init__(*args, **kwargs)
        if user and not getattr(self.instance, 'user_id', None):
            self.instance.user = user


class GoalForm(forms.ModelForm):
    """
    Form for creating and editing Goals with start date, deadline, priority,
    status, category, and progress mode.
    """
    class Meta:
        model = Goal
        fields = [
            'title', 'description', 'category', 'priority',
            'status', 'start_date', 'deadline', 'progress_mode'
        ]
        widgets = {
            'title': forms.TextInput(attrs={
                'class': 'form-input',
                'placeholder': _('e.g. Launch SaaS MVP, Run Half Marathon...'),
                'required': 'required'
            }),
            'description': forms.Textarea(attrs={
                'class': 'form-input',
                'rows': 3,
                'placeholder': _('Clear outcome definition, milestones, or motivation...')
            }),
            'category': forms.Select(attrs={'class': 'form-input'}),
            'priority': forms.Select(attrs={'class': 'form-input'}),
            'status': forms.Select(attrs={'class': 'form-input'}),
            'start_date': forms.DateInput(attrs={'class': 'form-input', 'type': 'date'}),
            'deadline': forms.DateInput(attrs={'class': 'form-input', 'type': 'date'}),
            'progress_mode': forms.Select(attrs={'class': 'form-input'}),
        }

    def __init__(self, *args, user=None, **kwargs):
        self.user = user
        super().__init__(*args, **kwargs)

        if user and not getattr(self.instance, 'user_id', None):
            self.instance.user = user

        if user:
            self.fields['category'].queryset = GoalCategory.objects.filter(user=user)
            self.fields['category'].empty_label = _("None (Uncategorized)")
            if not self.instance.pk:
                self.fields['start_date'].initial = get_user_today(user)
        else:
            self.fields['category'].queryset = GoalCategory.objects.none()


class GoalProgressForm(forms.Form):
    """
    Manual progress update form (0% to 100%) with optional progress notes.
    """
    progress = forms.IntegerField(
        min_value=0,
        max_value=100,
        widget=forms.NumberInput(attrs={
            'class': 'form-input',
            'min': 0,
            'max': 100,
            'step': 1,
        }),
        label=_("Progress (%)")
    )
    notes = forms.CharField(
        required=False,
        widget=forms.Textarea(attrs={
            'class': 'form-input',
            'rows': 2,
            'placeholder': _('Optional progress checkpoint notes...')
        }),
        label=_("Progress Notes")
    )


class GoalLinkTaskForm(forms.Form):
    """
    Selects an unlinked active Task belonging to the same user.
    """
    task = forms.ModelChoiceField(
        queryset=Task.objects.none(),
        widget=forms.Select(attrs={'class': 'form-input'}),
        empty_label=_("Select a task to link..."),
        label=_("Task")
    )

    def __init__(self, *args, user=None, goal=None, **kwargs):
        super().__init__(*args, **kwargs)
        if user:
            qs = Task.objects.filter(user=user, is_deleted=False)
            if goal:
                already_ids = goal.task_links.values_list('task_id', flat=True)
                qs = qs.exclude(pk__in=already_ids)
            self.fields['task'].queryset = qs


class GoalLinkHabitForm(forms.Form):
    """
    Selects an unlinked active Habit belonging to the same user.
    """
    habit = forms.ModelChoiceField(
        queryset=Habit.objects.none(),
        widget=forms.Select(attrs={'class': 'form-input'}),
        empty_label=_("Select a habit to link..."),
        label=_("Habit")
    )

    def __init__(self, *args, user=None, goal=None, **kwargs):
        super().__init__(*args, **kwargs)
        if user:
            qs = Habit.objects.filter(user=user, is_deleted=False)
            if goal:
                already_ids = goal.habit_links.values_list('habit_id', flat=True)
                qs = qs.exclude(pk__in=already_ids)
            self.fields['habit'].queryset = qs
