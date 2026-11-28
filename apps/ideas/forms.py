from django import forms
from django.utils.translation import gettext_lazy as _

from apps.common.models import Tag
from apps.tasks.models import Task

from .models import Idea, IdeaCategory


class IdeaCategoryForm(forms.ModelForm):
    class Meta:
        model = IdeaCategory
        fields = ['name', 'description', 'color', 'icon']
        widgets = {
            'name': forms.TextInput(attrs={'class': 'form-input', 'placeholder': _('e.g. Side Projects, Architecture, Writing...'), 'required': 'required'}),
            'description': forms.Textarea(attrs={'class': 'form-input', 'rows': 2, 'placeholder': _('Category description...')}),
            'color': forms.TextInput(attrs={'class': 'form-input', 'type': 'color', 'style': 'height: 42px; padding: 0.25rem 0.5rem; cursor: pointer;'}),
            'icon': forms.TextInput(attrs={'class': 'form-input', 'placeholder': _('e.g. lightbulb, rocket, cpu...')}),
        }

    def __init__(self, *args, user=None, **kwargs):
        self.user = user
        super().__init__(*args, **kwargs)
        if user is not None and not getattr(self.instance, 'user_id', None):
            self.instance.user = user


class IdeaForm(forms.ModelForm):
    new_tags = forms.CharField(
        required=False,
        label=_("Add New Tags (comma-separated)"),
        widget=forms.TextInput(attrs={'class': 'form-input', 'placeholder': _('e.g. django, mobile, efficiency')}),
    )
    rationale = forms.CharField(
        required=False,
        label=_("Transition / Evaluation Note (Optional)"),
        widget=forms.TextInput(attrs={'class': 'form-input', 'placeholder': _('Optional reason for stage change or feasibility note...')}),
    )

    class Meta:
        model = Idea
        fields = ['title', 'description', 'category', 'tags', 'priority', 'status', 'is_pinned']
        widgets = {
            'title': forms.TextInput(attrs={'class': 'form-input', 'placeholder': _('Clear idea headline...'), 'required': 'required'}),
            'description': forms.Textarea(attrs={'class': 'form-input', 'rows': 5, 'placeholder': _('Problem statement, core concept, trade-offs, and expected impact...'), 'required': 'required'}),
            'category': forms.Select(attrs={'class': 'form-input'}),
            'tags': forms.CheckboxSelectMultiple(),
            'priority': forms.Select(attrs={'class': 'form-input'}),
            'status': forms.Select(attrs={'class': 'form-input'}),
            'is_pinned': forms.CheckboxInput(attrs={'class': 'form-checkbox'}),
        }

    def __init__(self, *args, user=None, **kwargs):
        self.user = user
        super().__init__(*args, **kwargs)
        if user is not None:
            if not getattr(self.instance, 'user_id', None):
                self.instance.user = user
            self.fields['category'].queryset = IdeaCategory.objects.filter(user=user).order_by('name')
            self.fields['category'].empty_label = _("Uncategorized")
            self.fields['tags'].queryset = Tag.objects.filter(user=user, is_deleted=False).order_by('name')

        if getattr(self.instance, 'pk', None):
            current = self.instance.status
            allowed = {current} | Idea.ALLOWED_TRANSITIONS.get(current, set())
            self.fields['status'].choices = [(c, l) for c, l in Idea.STATUS_CHOICES if c in allowed]
        else:
            self.fields['status'].choices = [
                ('NEW', _('New')),
                ('EXPLORING', _('Exploring')),
                ('IN_PROGRESS', _('In Progress')),
            ]


class IdeaQuickTaskForm(forms.Form):
    title = forms.CharField(
        max_length=255,
        widget=forms.TextInput(attrs={'class': 'form-input', 'placeholder': _('Create execution task from this idea...'), 'required': 'required'}),
    )
    priority = forms.ChoiceField(
        choices=Task.PRIORITY_CHOICES,
        initial='MEDIUM',
        widget=forms.Select(attrs={'class': 'form-input'}),
    )
    due_date = forms.DateField(
        required=False,
        widget=forms.DateInput(attrs={'class': 'form-input', 'type': 'date'}),
    )
    description = forms.CharField(
        required=False,
        widget=forms.TextInput(attrs={'class': 'form-input', 'placeholder': _('Implementation step details...')}),
    )


class IdeaQuickNoteForm(forms.Form):
    title = forms.CharField(
        max_length=255,
        widget=forms.TextInput(attrs={'class': 'form-input', 'placeholder': _('Research / architecture note title...'), 'required': 'required'}),
    )
    content = forms.CharField(
        widget=forms.Textarea(attrs={'class': 'form-input', 'rows': 3, 'placeholder': _('Detailed brainstorm notes (saved in Notes module)...'), 'required': 'required'}),
    )
