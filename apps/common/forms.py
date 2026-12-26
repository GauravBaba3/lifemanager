from django import forms
from django.utils.translation import gettext_lazy as _

from .models import Tag


class AreaTagForm(forms.ModelForm):
    class Meta:
        model = Tag
        fields = ['name', 'color']
        widgets = {
            'name': forms.TextInput(attrs={
                'class': 'form-input',
                'placeholder': _('e.g. Health, Deep Work, Home, Urgent...'),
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

    def clean_name(self):
        name = (self.cleaned_data.get('name') or '').strip().lstrip('#').strip()
        if not name:
            raise forms.ValidationError(_("Area / Tag name is required."))
        if self.user and Tag.objects.filter(user=self.user, is_deleted=False, name__iexact=name).exclude(pk=self.instance.pk).exists():
            raise forms.ValidationError(_("An area or tag named '%(name)s' already exists.") % {'name': name})
        return name
