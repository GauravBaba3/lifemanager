from django.contrib import admin

from .models import Event, EventHistory, EventReminder, PushSubscription


@admin.register(Event)
class EventAdmin(admin.ModelAdmin):
    list_display = ('id', 'user', 'category', 'priority', 'date', 'time', 'recurrence_type', 'status', 'is_deleted')
    list_filter = ('category', 'priority', 'recurrence_type', 'status', 'is_deleted')
    search_fields = ('id', 'user__email')
    readonly_fields = ('id', 'created_at', 'updated_at', 'deleted_at')


@admin.register(EventReminder)
class EventReminderAdmin(admin.ModelAdmin):
    list_display = ('id', 'user', 'event_id', 'occurrence_date', 'offset_minutes', 'scheduled_for', 'status', 'is_deleted')
    list_filter = ('status', 'is_deleted')
    search_fields = ('id', 'user__email')
    readonly_fields = ('id', 'created_at', 'updated_at', 'dispatched_at', 'acknowledged_at', 'missed_at')


@admin.register(EventHistory)
class EventHistoryAdmin(admin.ModelAdmin):
    list_display = ('id', 'user', 'original_event_id', 'action_type', 'previous_date', 'new_date', 'recorded_at')
    list_filter = ('action_type',)
    readonly_fields = ('id', 'created_at', 'recorded_at')


@admin.register(PushSubscription)
class PushSubscriptionAdmin(admin.ModelAdmin):
    list_display = ('id', 'user', 'endpoint_hash', 'is_active', 'last_used_at', 'created_at')
    list_filter = ('is_active',)
    readonly_fields = ('id', 'endpoint_hash', 'created_at', 'updated_at')
