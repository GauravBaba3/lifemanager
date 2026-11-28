from django.contrib import admin

from .models import (
    StudyGoalLink,
    StudyHabitLink,
    StudyNoteLink,
    StudySchedule,
    StudySubject,
    StudySubtopic,
    StudyTaskLink,
    StudyTopic,
)


@admin.register(StudySubject)
class StudySubjectAdmin(admin.ModelAdmin):
    list_display = ('name', 'user', 'target_hours', 'is_archived', 'is_deleted', 'created_at')
    list_filter = ('is_archived', 'is_deleted')
    search_fields = ('name', 'user__email')


@admin.register(StudyTopic)
class StudyTopicAdmin(admin.ModelAdmin):
    list_display = ('name', 'subject', 'is_completed', 'order', 'is_deleted')
    list_filter = ('is_completed', 'is_deleted')
    search_fields = ('name', 'subject__name')


@admin.register(StudySubtopic)
class StudySubtopicAdmin(admin.ModelAdmin):
    list_display = ('name', 'topic', 'is_completed', 'order', 'is_deleted')
    list_filter = ('is_completed', 'is_deleted')
    search_fields = ('name', 'topic__name')


@admin.register(StudySchedule)
class StudyScheduleAdmin(admin.ModelAdmin):
    list_display = ('effective_subject_name', 'user', 'scheduled_date', 'allocated_minutes', 'is_completed', 'is_deleted')
    list_filter = ('is_completed', 'is_deleted', 'scheduled_date')


admin.site.register(StudyTaskLink)
admin.site.register(StudyGoalLink)
admin.site.register(StudyHabitLink)
admin.site.register(StudyNoteLink)
