from django import forms
from django.utils.translation import gettext_lazy as _

from apps.habits.services import get_user_today
from apps.tasks.models import Task

from .models import StudySchedule, StudySubject, StudySubtopic, StudyTopic


class StudySubjectForm(forms.ModelForm):
    class Meta:
        model = StudySubject
        fields = ['name', 'color', 'icon', 'target_hours', 'description']
        widgets = {
            'name': forms.TextInput(attrs={'class': 'form-input', 'placeholder': _('e.g. Algorithms, System Design, Organic Chemistry...'), 'required': 'required'}),
            'color': forms.TextInput(attrs={'class': 'form-input', 'type': 'color', 'style': 'height: 42px; padding: 0.25rem 0.5rem; cursor: pointer;'}),
            'icon': forms.TextInput(attrs={'class': 'form-input', 'placeholder': _('e.g. book-open, cpu, code, flask...')}),
            'target_hours': forms.NumberInput(attrs={'class': 'form-input', 'step': '0.5', 'min': '0.5', 'placeholder': _('Optional target hours, e.g. 40.0')}),
            'description': forms.Textarea(attrs={'class': 'form-input', 'rows': 2, 'placeholder': _('Course syllabus overview, exam target, or reference books...')}),
        }

    def __init__(self, *args, user=None, **kwargs):
        self.user = user
        super().__init__(*args, **kwargs)
        if user is not None and not getattr(self.instance, 'user_id', None):
            self.instance.user = user


class StudyTopicForm(forms.ModelForm):
    class Meta:
        model = StudyTopic
        fields = ['name', 'order', 'description']
        widgets = {
            'name': forms.TextInput(attrs={'class': 'form-input', 'placeholder': _('e.g. Graph Algorithms & Shortest Paths...'), 'required': 'required'}),
            'order': forms.NumberInput(attrs={'class': 'form-input', 'min': '0', 'placeholder': '0'}),
            'description': forms.Textarea(attrs={'class': 'form-input', 'rows': 2, 'placeholder': _('Optional chapter notes or syllabus milestones...')}),
        }

    def __init__(self, *args, user=None, subject=None, **kwargs):
        self.user = user
        super().__init__(*args, **kwargs)
        if user is not None and not getattr(self.instance, 'user_id', None):
            self.instance.user = user
        if subject is not None and not getattr(self.instance, 'subject_id', None):
            self.instance.subject = subject


class StudySubtopicForm(forms.ModelForm):
    class Meta:
        model = StudySubtopic
        fields = ['name', 'order', 'notes']
        widgets = {
            'name': forms.TextInput(attrs={'class': 'form-input', 'placeholder': _('e.g. Dijkstra, Bellman-Ford, Topological Sort...'), 'required': 'required'}),
            'order': forms.NumberInput(attrs={'class': 'form-input', 'min': '0', 'placeholder': '0'}),
            'notes': forms.Textarea(attrs={'class': 'form-input', 'rows': 2, 'placeholder': _('Optional concise study key points...')}),
        }

    def __init__(self, *args, user=None, topic=None, **kwargs):
        self.user = user
        super().__init__(*args, **kwargs)
        if user is not None and not getattr(self.instance, 'user_id', None):
            self.instance.user = user
        if topic is not None and not getattr(self.instance, 'topic_id', None):
            self.instance.topic = topic


class StudyScheduleForm(forms.ModelForm):
    class Meta:
        model = StudySchedule
        fields = ['subject', 'topic', 'subtopic', 'scheduled_date', 'start_time', 'end_time', 'allocated_minutes', 'notes']
        widgets = {
            'subject': forms.Select(attrs={'class': 'form-input', 'required': 'required'}),
            'topic': forms.Select(attrs={'class': 'form-input'}),
            'subtopic': forms.Select(attrs={'class': 'form-input'}),
            'scheduled_date': forms.DateInput(attrs={'class': 'form-input', 'type': 'date', 'required': 'required'}),
            'start_time': forms.TimeInput(attrs={'class': 'form-input', 'type': 'time'}),
            'end_time': forms.TimeInput(attrs={'class': 'form-input', 'type': 'time'}),
            'allocated_minutes': forms.NumberInput(attrs={'class': 'form-input', 'min': '1', 'max': '1440', 'required': 'required'}),
            'notes': forms.Textarea(attrs={'class': 'form-input', 'rows': 2, 'placeholder': _('Chapters, problem sets, or revision plan...')}),
        }

    def __init__(self, *args, user=None, **kwargs):
        self.user = user
        super().__init__(*args, **kwargs)
        if user is not None:
            if not getattr(self.instance, 'user_id', None):
                self.instance.user = user
            self.fields['subject'].queryset = StudySubject.objects.filter(
                user=user, is_deleted=False, is_archived=False
            ).order_by('name')
            self.fields['topic'].queryset = StudyTopic.objects.filter(
                user=user, is_deleted=False, subject__is_deleted=False
            ).select_related('subject').order_by('subject__name', 'order', 'name')
            self.fields['topic'].empty_label = _("General Subject Study (No specific topic)")
            self.fields['subtopic'].queryset = StudySubtopic.objects.filter(
                user=user, is_deleted=False, topic__is_deleted=False, topic__subject__is_deleted=False
            ).select_related('topic').order_by('topic__name', 'order', 'name')
            self.fields['subtopic'].empty_label = _("Optional Subtopic")
            if not self.is_bound and not getattr(self.instance, 'pk', None):
                self.fields['scheduled_date'].initial = get_user_today(user)
                self.fields['allocated_minutes'].initial = 60


class StudyManualHoursForm(forms.Form):
    subject = forms.ModelChoiceField(
        queryset=StudySubject.objects.none(),
        widget=forms.Select(attrs={'class': 'form-input', 'required': 'required'}),
    )
    topic = forms.ModelChoiceField(
        queryset=StudyTopic.objects.none(),
        required=False,
        empty_label=_("General Subject Study"),
        widget=forms.Select(attrs={'class': 'form-input'}),
    )
    subtopic = forms.ModelChoiceField(
        queryset=StudySubtopic.objects.none(),
        required=False,
        empty_label=_("Optional Subtopic"),
        widget=forms.Select(attrs={'class': 'form-input'}),
    )
    date = forms.DateField(
        widget=forms.DateInput(attrs={'class': 'form-input', 'type': 'date', 'required': 'required'}),
    )
    start_time = forms.TimeField(
        required=False,
        widget=forms.TimeInput(attrs={'class': 'form-input', 'type': 'time'}),
    )
    end_time = forms.TimeField(
        required=False,
        widget=forms.TimeInput(attrs={'class': 'form-input', 'type': 'time'}),
    )
    duration_minutes = forms.IntegerField(
        required=False,
        min_value=1,
        max_value=1440,
        widget=forms.NumberInput(attrs={'class': 'form-input', 'min': '1', 'max': '1440', 'placeholder': _('e.g. 90 (or set Start/End)')}),
    )
    crosses_midnight = forms.BooleanField(
        required=False,
        widget=forms.CheckboxInput(attrs={'class': 'form-checkbox'}),
    )
    notes = forms.CharField(
        required=False,
        widget=forms.Textarea(attrs={'class': 'form-input', 'rows': 2, 'placeholder': _('Optional study summary or problems solved...')}),
    )

    def __init__(self, *args, user=None, subject=None, instance=None, **kwargs):
        super().__init__(*args, **kwargs)
        if user is not None:
            self.fields['subject'].queryset = StudySubject.objects.filter(
                user=user, is_deleted=False
            ).order_by('is_archived', 'name')
            self.fields['topic'].queryset = StudyTopic.objects.filter(
                user=user, is_deleted=False, subject__is_deleted=False
            ).select_related('subject').order_by('subject__name', 'order', 'name')
            self.fields['subtopic'].queryset = StudySubtopic.objects.filter(
                user=user, is_deleted=False, topic__is_deleted=False, topic__subject__is_deleted=False
            ).select_related('topic').order_by('topic__name', 'order', 'name')
            if subject is not None and not self.is_bound:
                self.fields['subject'].initial = subject
            if not self.is_bound and instance is None:
                self.fields['date'].initial = get_user_today(user)
        if instance is not None and not self.is_bound:
            self.fields['subject'].initial = instance.study_subject
            self.fields['topic'].initial = instance.study_topic
            self.fields['subtopic'].initial = instance.study_subtopic
            self.fields['date'].initial = instance.date
            self.fields['start_time'].initial = instance.start_time
            self.fields['end_time'].initial = instance.end_time
            self.fields['crosses_midnight'].initial = instance.crosses_midnight
            self.fields['duration_minutes'].initial = max(1, round(instance.duration_seconds / 60))
            self.fields['notes'].initial = instance.notes


class StudyQuickTaskForm(forms.Form):
    title = forms.CharField(
        max_length=255,
        widget=forms.TextInput(attrs={'class': 'form-input', 'placeholder': _('e.g. Solve 15 Graph DP problems...'), 'required': 'required'}),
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
    estimated_duration_minutes = forms.IntegerField(
        required=False,
        min_value=1,
        max_value=1440,
        widget=forms.NumberInput(attrs={'class': 'form-input', 'min': '1', 'placeholder': _('Est. mins')}),
    )
    topic = forms.ModelChoiceField(
        queryset=StudyTopic.objects.none(),
        required=False,
        empty_label=_("Entire Subject"),
        widget=forms.Select(attrs={'class': 'form-input'}),
    )
    description = forms.CharField(
        required=False,
        widget=forms.TextInput(attrs={'class': 'form-input', 'placeholder': _('Assignment notes...')}),
    )

    def __init__(self, *args, user=None, subject=None, **kwargs):
        super().__init__(*args, **kwargs)
        if user is not None and subject is not None:
            self.fields['topic'].queryset = StudyTopic.objects.filter(
                user=user, subject=subject, is_deleted=False
            ).order_by('order', 'name')


class StudyQuickNoteForm(forms.Form):
    title = forms.CharField(
        max_length=255,
        widget=forms.TextInput(attrs={'class': 'form-input', 'placeholder': _('Revision note heading...'), 'required': 'required'}),
    )
    topic = forms.ModelChoiceField(
        queryset=StudyTopic.objects.none(),
        required=False,
        empty_label=_("Entire Subject"),
        widget=forms.Select(attrs={'class': 'form-input'}),
    )
    content = forms.CharField(
        widget=forms.Textarea(attrs={'class': 'form-input', 'rows': 3, 'placeholder': _('Key theorems, summary, or formulas (stored in Notes)...'), 'required': 'required'}),
    )

    def __init__(self, *args, user=None, subject=None, **kwargs):
        super().__init__(*args, **kwargs)
        if user is not None and subject is not None:
            self.fields['topic'].queryset = StudyTopic.objects.filter(
                user=user, subject=subject, is_deleted=False
            ).order_by('order', 'name')
