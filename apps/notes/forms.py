from django import forms
from django.utils.translation import gettext_lazy as _

from apps.common.models import Tag

from .models import Note, NoteCategory


class NoteCategoryForm(forms.ModelForm):
    class Meta:
        model = NoteCategory
        fields = ['name', 'description', 'color', 'icon']
        widgets = {
            'name': forms.TextInput(attrs={
                'class': 'form-input',
                'placeholder': _('e.g. Work, Architecture, Reading...'),
                'required': 'required',
            }),
            'description': forms.Textarea(attrs={
                'class': 'form-input',
                'rows': 2,
                'placeholder': _('Optional category description...'),
            }),
            'color': forms.TextInput(attrs={
                'class': 'form-input',
                'type': 'color',
                'style': 'height: 42px; padding: 0.25rem 0.5rem; cursor: pointer;',
            }),
            'icon': forms.TextInput(attrs={
                'class': 'form-input',
                'placeholder': _('e.g. file-text, bookmark, folder...'),
            }),
        }

    def __init__(self, *args, user=None, **kwargs):
        self.user = user
        super().__init__(*args, **kwargs)
        if user is not None and not getattr(self.instance, 'user_id', None):
            self.instance.user = user


class TagForm(forms.ModelForm):
    class Meta:
        model = Tag
        fields = ['name', 'color']
        widgets = {
            'name': forms.TextInput(attrs={
                'class': 'form-input',
                'placeholder': _('Tag name (e.g. python, ideas, urgent)...'),
                'required': 'required',
            }),
            'color': forms.TextInput(attrs={
                'class': 'form-input',
                'type': 'color',
                'style': 'height: 42px; padding: 0.25rem 0.5rem; cursor: pointer;',
            }),
        }

    def __init__(self, *args, user=None, **kwargs):
        self.user = user
        super().__init__(*args, **kwargs)
        if user is not None and not getattr(self.instance, 'user_id', None):
            self.instance.user = user


class NoteForm(forms.ModelForm):
    new_tags = forms.CharField(
        required=False,
        label=_("Add New Tags (Comma-Separated, Optional)"),
        widget=forms.TextInput(attrs={
            'class': 'form-input',
            'placeholder': _('e.g. django, architecture, q4'),
        }),
    )

    class Meta:
        model = Note
        fields = ['title', 'content', 'category', 'tags', 'is_pinned']
        widgets = {
            'title': forms.TextInput(attrs={
                'class': 'form-input',
                'placeholder': _('Note title...'),
                'required': 'required',
            }),
            'content': forms.Textarea(attrs={
                'class': 'form-input',
                'rows': 10,
                'placeholder': _('Write your note content here...'),
                'required': 'required',
            }),
            'category': forms.Select(attrs={'class': 'form-input'}),
            'tags': forms.CheckboxSelectMultiple(),
            'is_pinned': forms.CheckboxInput(attrs={'class': 'form-checkbox'}),
        }

    def __init__(self, *args, user=None, **kwargs):
        self.user = user
        super().__init__(*args, **kwargs)
        if user is not None:
            if not getattr(self.instance, 'user_id', None):
                self.instance.user = user
            self.fields['category'].queryset = NoteCategory.objects.filter(user=user).order_by('name')
            self.fields['category'].empty_label = _("Uncategorized")
            self.fields['tags'].queryset = Tag.objects.filter(user=user, is_deleted=False).order_by('name')
