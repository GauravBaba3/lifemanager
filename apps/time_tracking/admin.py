from django.contrib import admin

from .models import TimeEntry, TimerInterval, TimerSession


@admin.register(TimerSession)
class TimerSessionAdmin(admin.ModelAdmin):
    list_display = ('target_title_snapshot', 'target_type', 'user', 'status', 'accumulated_seconds', 'started_at')
    list_filter = ('status', 'target_type')
    search_fields = ('target_title_snapshot', 'user__email')


@admin.register(TimerInterval)
class TimerIntervalAdmin(admin.ModelAdmin):
    list_display = ('session', 'interval_type', 'started_at', 'ended_at', 'duration_seconds')
    list_filter = ('interval_type',)


@admin.register(TimeEntry)
class TimeEntryAdmin(admin.ModelAdmin):
    list_display = ('target_title_snapshot', 'source', 'target_type', 'user', 'date', 'duration_seconds', 'is_deleted')
    list_filter = ('source', 'target_type', 'is_deleted')
    search_fields = ('target_title_snapshot', 'category_name_snapshot', 'user__email')
