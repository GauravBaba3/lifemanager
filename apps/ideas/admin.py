from django.contrib import admin

from .models import (
    Idea,
    IdeaCategory,
    IdeaGoalLink,
    IdeaNoteLink,
    IdeaStatusHistory,
    IdeaTaskLink,
)


@admin.register(IdeaCategory)
class IdeaCategoryAdmin(admin.ModelAdmin):
    list_display = ('name', 'user', 'color', 'created_at')
    search_fields = ('name', 'user__email')


@admin.register(Idea)
class IdeaAdmin(admin.ModelAdmin):
    list_display = ('title', 'user', 'status', 'priority', 'is_pinned', 'is_deleted', 'updated_at')
    list_filter = ('status', 'priority', 'is_pinned', 'is_deleted')
    search_fields = ('title', 'description')


@admin.register(IdeaStatusHistory)
class IdeaStatusHistoryAdmin(admin.ModelAdmin):
    list_display = ('idea_title_snapshot', 'previous_status', 'new_status', 'changed_at')
    list_filter = ('new_status',)


admin.site.register(IdeaTaskLink)
admin.site.register(IdeaGoalLink)
admin.site.register(IdeaNoteLink)
