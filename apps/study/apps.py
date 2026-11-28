from django.apps import AppConfig
from django.db.models import Q
from django.utils.translation import gettext_lazy as _


def _active_subject_scope(qs, user):
    return qs.filter(user=user, is_deleted=False)


def _active_topic_scope(qs, user):
    return qs.filter(user=user, is_deleted=False, subject__is_deleted=False)


def _active_subtopic_scope(qs, user):
    return qs.filter(
        user=user,
        is_deleted=False,
        topic__is_deleted=False,
        topic__subject__is_deleted=False,
    )


def _active_schedule_scope(qs, user):
    return qs.filter(user=user, is_deleted=False).filter(Q(subject__isnull=True) | Q(subject__is_deleted=False))


class StudyConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'apps.study'
    verbose_name = _('Study Management')

    def ready(self):
        try:
            from apps.common.services import search_registry
            from .models import StudySchedule, StudySubject, StudySubtopic, StudyTopic

            search_registry.register(
                model_class=StudySubject,
                search_fields=['name', 'description'],
                title_field='name',
                url_name='study:subject_detail',
                module_name='study',
                badge_text='Study Subject',
                date_field='created_at',
                ownership_resolver=_active_subject_scope,
                description_field=lambda s: (s.description[:120] + '...') if len(s.description or '') > 120 else (s.description or 'Curriculum subject'),
            )
            search_registry.register(
                model_class=StudyTopic,
                search_fields=['name', 'description', 'subject__name'],
                title_field='name',
                url_name='study:topic_redirect',
                module_name='study',
                badge_text='Study Topic',
                date_field='updated_at',
                ownership_resolver=_active_topic_scope,
                description_field=lambda t: f"Subject: {t.subject.name} · {'Completed' if t.is_completed else f'{t.progress_percentage}%'}",
            )
            search_registry.register(
                model_class=StudySubtopic,
                search_fields=['name', 'notes', 'topic__name'],
                title_field='name',
                url_name='study:subtopic_redirect',
                module_name='study',
                badge_text='Study Subtopic',
                date_field='updated_at',
                ownership_resolver=_active_subtopic_scope,
                description_field=lambda st: f"{st.topic.subject.name} · {st.topic.name}",
            )
            search_registry.register(
                model_class=StudySchedule,
                search_fields=['subject_name_snapshot', 'topic_name_snapshot', 'subtopic_name_snapshot', 'notes'],
                title_field='effective_subject_name',
                url_name='study:planner',
                module_name='study',
                badge_text='Study Plan',
                date_field='scheduled_date',
                ownership_resolver=_active_schedule_scope,
                description_field=lambda sc: f"{sc.scheduled_date.isoformat()} · {sc.formatted_allocated}" + (f" · {sc.effective_topic_name}" if sc.effective_topic_name else ""),
            )
        except Exception:
            pass
