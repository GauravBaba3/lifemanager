from django.db.models.signals import post_save
from apps.tasks.models import Task
from apps.habits.models import Habit, HabitLog


def _sync_goals_on_task_change(sender, instance, raw=False, **kwargs):
    if raw or not instance or not instance.pk:
        return
    from .services import GoalService
    GoalService.sync_linked_goals_for_task(instance)


def _sync_goals_on_habit_log_change(sender, instance, raw=False, **kwargs):
    if raw or not instance or not instance.habit_id:
        return
    from .services import GoalService
    GoalService.sync_linked_goals_for_habit(instance.habit_id)


def _sync_goals_on_habit_change(sender, instance, raw=False, **kwargs):
    if raw or not instance or not instance.pk:
        return
    from .services import GoalService
    GoalService.sync_linked_goals_for_habit(instance.pk)


def connect_goal_signals():
    post_save.connect(
        _sync_goals_on_task_change,
        sender=Task,
        dispatch_uid='goals_sync_on_task_save'
    )
    post_save.connect(
        _sync_goals_on_habit_log_change,
        sender=HabitLog,
        dispatch_uid='goals_sync_on_habit_log_save'
    )
    post_save.connect(
        _sync_goals_on_habit_change,
        sender=Habit,
        dispatch_uid='goals_sync_on_habit_save'
    )
