from django.contrib import admin

from .models import Note, NoteCategory, NoteRevision


@admin.register(NoteCategory)
class NoteCategoryAdmin(admin.ModelAdmin):
    list_display = ('name', 'user', 'color', 'created_at')
    search_fields = ('name', 'user__email')


@admin.register(Note)
class NoteAdmin(admin.ModelAdmin):
    list_display = ('title', 'user', 'category_name_snapshot', 'is_pinned', 'updated_at', 'is_deleted')
    list_filter = ('is_pinned', 'is_deleted')
    search_fields = ('title', 'category_name_snapshot', 'user__email')


@admin.register(NoteRevision)
class NoteRevisionAdmin(admin.ModelAdmin):
    list_display = ('note', 'revision_number', 'title_snapshot', 'created_at')
