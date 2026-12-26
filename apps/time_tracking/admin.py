from django.contrib import admin

from .models import TimeEntry


@admin.register(TimeEntry)
class TimeEntryAdmin(admin.ModelAdmin):
    list_display = ('target_title_snapshot', 'source', 'target_type', 'user', 'date', 'duration_seconds', 'is_deleted')
    list_filter = ('source', 'target_type', 'is_deleted')
    search_fields = ('target_title_snapshot', 'category_name_snapshot', 'user__email')
