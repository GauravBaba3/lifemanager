from django.contrib import admin

from .models import JournalEntry


@admin.register(JournalEntry)
class JournalEntryAdmin(admin.ModelAdmin):
    list_display = ('date', 'user', 'title', 'created_at', 'updated_at', 'is_deleted')
    list_filter = ('is_deleted', 'date')
    search_fields = ('user__email', 'title')
