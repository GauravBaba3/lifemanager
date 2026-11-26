from django import forms
from django.utils.translation import gettext_lazy as _

from apps.habits.services import get_user_today

from .models import JournalEntry


class JournalEntryForm(forms.ModelForm):
    class Meta:
        model = JournalEntry
        fields = ['date', 'title', 'thoughts', 'experiences', 'achievements', 'mistakes', 'reflections']
        widgets = {
            'date': forms.DateInput(attrs={'class': 'form-input', 'type': 'date', 'required': 'required'}),
            'title': forms.TextInput(attrs={
                'class': 'form-input',
                'placeholder': _('Optional heading (e.g. Evening Reflection, Mid-day Check-in)...'),
            }),
            'thoughts': forms.Textarea(attrs={
                'class': 'form-input',
                'rows': 3,
                'placeholder': _('What thoughts, questions, or ideas were on your mind today?'),
            }),
            'experiences': forms.Textarea(attrs={
                'class': 'form-input',
                'rows': 3,
                'placeholder': _('Notable events, conversations, or moments experienced today...'),
            }),
            'achievements': forms.Textarea(attrs={
                'class': 'form-input',
                'rows': 3,
                'placeholder': _('Wins, progress, or milestones you are proud of...'),
            }),
            'mistakes': forms.Textarea(attrs={
                'class': 'form-input',
                'rows': 3,
                'placeholder': _('Missteps, friction, or mistakes to learn from...'),
            }),
            'reflections': forms.Textarea(attrs={
                'class': 'form-input',
                'rows': 3,
                'placeholder': _('Personal lessons, gratitude, or intentions moving forward...'),
            }),
        }

    def __init__(self, *args, user=None, **kwargs):
        self.user = user
        super().__init__(*args, **kwargs)
        if user is not None:
            if not getattr(self.instance, 'user_id', None):
                self.instance.user = user
            if not self.is_bound and not getattr(self.instance, 'pk', None):
                self.fields['date'].initial = get_user_today(user)
