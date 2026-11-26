from django import forms
from django.utils.translation import gettext_lazy as _
from .models import Task, TaskCategory, TaskDependency


class TaskForm(forms.ModelForm):
    """
    Standard Form for creating and editing root tasks and subtasks.
    Dynamically filters categories and parents to the authenticated user,
    preventing self-parenting and hierarchical cycle selection.
    """
    class Meta:
        model = Task
        fields = [
            'title', 'description', 'priority', 'status',
            'due_date', 'estimated_duration_minutes', 'category', 'parent',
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
            'category': forms.Select(attrs={'class': 'form-input'}),
            'parent': forms.Select(attrs={'class': 'form-input'}),
        }

    def __init__(self, *args, user=None, **kwargs):
        self.user = user
        super().__init__(*args, **kwargs)

        if user and not getattr(self.instance, 'user_id', None):
            self.instance.user = user

        if user:
            self.fields['category'].queryset = TaskCategory.objects.filter(user=user)
            self.fields['category'].empty_label = _("None (Uncategorized)")

            parent_qs = Task.objects.filter(user=user, is_deleted=False)
            if self.instance and self.instance.pk:
                # Exclude self and all descendants to prevent cycles in dropdown
                descendant_ids = [d.pk for d in self.instance.get_descendants(include_self=True)]
                parent_qs = parent_qs.exclude(pk__in=descendant_ids)

            self.fields['parent'].queryset = parent_qs
            self.fields['parent'].empty_label = _("None (Root Task)")
        else:
            self.fields['category'].queryset = TaskCategory.objects.none()
            self.fields['parent'].queryset = Task.objects.none()


class SubtaskForm(forms.ModelForm):
    """
    Form tailored for quickly creating a subtask under a designated parent.
    """
    class Meta:
        model = Task
        fields = ['title', 'description', 'priority', 'status', 'due_date', 'estimated_duration_minutes', 'category']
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
            'category': forms.Select(attrs={'class': 'form-input'}),
        }

    def __init__(self, *args, user=None, **kwargs):
        self.user = user
        super().__init__(*args, **kwargs)
        if user and not getattr(self.instance, 'user_id', None):
            self.instance.user = user

        if user:
            self.fields['category'].queryset = TaskCategory.objects.filter(user=user)
            self.fields['category'].empty_label = _("Inherit or Uncategorized")
        else:
            self.fields['category'].queryset = TaskCategory.objects.none()


class TaskCategoryForm(forms.ModelForm):
    """
    Form for creating and editing user task categories.
    """
    class Meta:
        model = TaskCategory
        fields = ['name', 'description', 'color', 'icon']
        widgets = {
            'name': forms.TextInput(attrs={
                'class': 'form-input',
                'placeholder': _('Category name (e.g. Engineering, Design)...'),
                'required': 'required'
            }),
            'description': forms.Textarea(attrs={
                'class': 'form-input',
                'rows': 2,
                'placeholder': _('Category description...')
            }),
            'color': forms.TextInput(attrs={
                'class': 'form-input',
                'type': 'color',
                'style': 'height: 42px; padding: 0.25rem 0.5rem; cursor: pointer;'
            }),
            'icon': forms.TextInput(attrs={
                'class': 'form-input',
                'placeholder': _('e.g. folder, code, zap, target, book...')
            }),
        }

    def __init__(self, *args, user=None, **kwargs):
        self.user = user
        super().__init__(*args, **kwargs)
        if user and not getattr(self.instance, 'user_id', None):
            self.instance.user = user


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
            # Cannot depend on self or already selected prerequisites
            self.fields['prerequisite'].queryset = Task.objects.filter(
                user=user,
                is_deleted=False
            ).exclude(
                pk=current_task.pk
            ).exclude(
                pk__in=existing_prereq_ids
            )
