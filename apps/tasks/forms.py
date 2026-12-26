from django import forms
from django.utils.translation import gettext_lazy as _

from apps.common.models import Tag
from .models import Task


class TaskForm(forms.ModelForm):
    """
    Standard form for creating and editing tasks, repeating cadences, unified Areas/Tags,
    and parent hierarchy cleanly scoped to the authenticated user.
    """
    new_tags = forms.CharField(
        required=False,
        label=_("Add New Areas / Tags (Comma-Separated)"),
        widget=forms.TextInput(attrs={
            'class': 'form-input',
            'placeholder': _('e.g. Work, Health, Urgent'),
        }),
    )

    class Meta:
        model = Task
        fields = [
            'title', 'description', 'priority', 'status',
            'due_date', 'estimated_duration_minutes',
            'repeat_frequency', 'repeat_until',
            'tags', 'parent',
        ]
        widgets = {
            'title': forms.TextInput(attrs={
                'class': 'form-input',
                'placeholder': _('e.g. Redesign Landing Page...'),
                'required': 'required'
            }),
            'description': forms.Textarea(attrs={
                'class': 'form-input',
                'rows': 3,
                'placeholder': _('Detailed task scope, acceptance criteria, or notes...')
            }),
            'priority': forms.Select(attrs={'class': 'form-input'}),
            'status': forms.Select(attrs={'class': 'form-input'}),
            'due_date': forms.DateInput(attrs={
                'class': 'form-input',
                'type': 'date'
            }),
            'estimated_duration_minutes': forms.NumberInput(attrs={
                'class': 'form-input',
                'min': '1',
                'placeholder': _('e.g. 45 (optional minutes)')
            }),
            'repeat_frequency': forms.Select(attrs={'class': 'form-input'}),
            'repeat_until': forms.DateInput(attrs={
                'class': 'form-input',
                'type': 'date'
            }),
            'tags': forms.CheckboxSelectMultiple(),
            'parent': forms.Select(attrs={'class': 'form-input'}),
        }

    def __init__(self, *args, user=None, **kwargs):
        self.user = user
        super().__init__(*args, **kwargs)

        if user and not getattr(self.instance, 'user_id', None):
            self.instance.user = user

        if user:
            self.fields['tags'].queryset = Tag.objects.filter(user=user, is_deleted=False).order_by('name')
            parent_qs = Task.objects.filter(user=user, is_deleted=False)
            if self.instance and self.instance.pk:
                descendant_ids = [d.pk for d in self.instance.get_descendants(include_self=True)]
                parent_qs = parent_qs.exclude(pk__in=descendant_ids)

            self.fields['parent'].queryset = parent_qs
            self.fields['parent'].empty_label = _("None (Root Task)")
        else:
            self.fields['tags'].queryset = Tag.objects.none()
            self.fields['parent'].queryset = Task.objects.none()


class SubtaskForm(forms.ModelForm):
    """
    Form tailored for quickly creating a subtask under a designated parent.
    """
    class Meta:
        model = Task
        fields = ['title', 'description', 'priority', 'status', 'due_date', 'estimated_duration_minutes', 'tags']
        widgets = {
            'title': forms.TextInput(attrs={
                'class': 'form-input',
                'placeholder': _('Subtask title...'),
                'required': 'required'
            }),
            'description': forms.Textarea(attrs={
                'class': 'form-input',
                'rows': 2,
                'placeholder': _('Subtask details...')
            }),
            'priority': forms.Select(attrs={'class': 'form-input'}),
            'status': forms.Select(attrs={'class': 'form-input'}),
            'due_date': forms.DateInput(attrs={
                'class': 'form-input',
                'type': 'date'
            }),
            'estimated_duration_minutes': forms.NumberInput(attrs={
                'class': 'form-input',
                'min': '1',
                'placeholder': _('e.g. 45 (optional minutes)')
            }),
            'tags': forms.CheckboxSelectMultiple(),
        }

    def __init__(self, *args, user=None, **kwargs):
        self.user = user
        super().__init__(*args, **kwargs)
        if user and not getattr(self.instance, 'user_id', None):
            self.instance.user = user

        if user:
            self.fields['tags'].queryset = Tag.objects.filter(user=user, is_deleted=False).order_by('name')
        else:
            self.fields['tags'].queryset = Tag.objects.none()


class TaskDependencyForm(forms.Form):
    """
    Form to add a prerequisite task dependency.
    """
    prerequisite = forms.ModelChoiceField(
        queryset=Task.objects.none(),
        widget=forms.Select(attrs={'class': 'form-input'}),
        empty_label=_("Select prerequisite task..."),
        label=_("Prerequisite Task")
    )

    def __init__(self, *args, user=None, current_task=None, **kwargs):
        super().__init__(*args, **kwargs)
        if user and current_task:
            existing_prereq_ids = current_task.prerequisites.values_list('pk', flat=True)
            self.fields['prerequisite'].queryset = Task.objects.filter(
                user=user,
                is_deleted=False
            ).exclude(
                pk=current_task.pk
            ).exclude(
                pk__in=existing_prereq_ids
            )
