import datetime
from django.db import models
from django.utils import timezone
from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _

from apps.common.models import TimeStampedModel, SoftDeletableModel, UserScopedModel


class TaskCategory(TimeStampedModel, UserScopedModel):
    """
    Custom user-defined category for tasks and subtasks.
    """
    name = models.CharField(max_length=100)
    description = models.TextField(blank=True)
    color = models.CharField(max_length=7, default='#6366F1')  # Hex format #RRGGBB
    icon = models.CharField(max_length=50, default='tag', blank=True)

    class Meta:
        ordering = ['name']
        unique_together = ('user', 'name')
        verbose_name = _('task category')
        verbose_name_plural = _('task categories')

    def __str__(self):
        return self.name

    def clean(self):
        super().clean()
        if self.name:
            self.name = self.name.strip()
        if self.color and not self.color.startswith('#'):
            self.color = f"#{self.color}"


class Task(TimeStampedModel, SoftDeletableModel, UserScopedModel):
    """
    Universal hierarchical task model supporting arbitrary levels of nested subtasks.
    Root tasks have parent=None.
    Subtasks point to another Task belonging to the same user.
    """
    PRIORITY_CHOICES = [
        ('HIGH', _('High')),
        ('MEDIUM', _('Medium')),
        ('LOW', _('Low')),
    ]

    STATUS_CHOICES = [
        ('PENDING', _('Pending')),
        ('IN_PROGRESS', _('In Progress')),
        ('COMPLETED', _('Completed')),
    ]

    parent = models.ForeignKey(
        'self',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='subtasks'
    )
    category = models.ForeignKey(
        TaskCategory,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='tasks'
    )
    title = models.CharField(max_length=255)
    description = models.TextField(blank=True)
    priority = models.CharField(
        max_length=10,
        choices=PRIORITY_CHOICES,
        default='MEDIUM',
        db_index=True
    )
    status = models.CharField(
        max_length=15,
        choices=STATUS_CHOICES,
        default='PENDING',
        db_index=True
    )
    due_date = models.DateField(null=True, blank=True, db_index=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    progress = models.PositiveSmallIntegerField(default=0)
    order = models.PositiveIntegerField(default=0)
    estimated_duration_minutes = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text='Optional planned/estimated duration in minutes.',
    )

    # Many-to-many relationship with explicit through model for dependency tracking
    prerequisites = models.ManyToManyField(
        'self',
        symmetrical=False,
        through='TaskDependency',
        through_fields=('task', 'prerequisite'),
        related_name='dependent_tasks',
        blank=True
    )

    class Meta:
        ordering = ['due_date', 'priority', 'title']
        indexes = [
            models.Index(fields=['user', 'status']),
            models.Index(fields=['user', 'due_date']),
            models.Index(fields=['user', 'parent']),
            models.Index(fields=['user', 'category']),
            models.Index(fields=['user', 'priority']),
        ]
        verbose_name = _('task')
        verbose_name_plural = _('tasks')

    def __str__(self):
        return self.title

    @property
    def is_root(self):
        return self.parent_id is None

    @property
    def is_overdue(self):
        if self.due_date and self.status != 'COMPLETED':
            return self.due_date < timezone.localdate()
        return False

    @property
    def is_due_soon(self):
        if self.due_date and self.status != 'COMPLETED':
            today = timezone.localdate()
            return today <= self.due_date <= today + datetime.timedelta(days=3)
        return False

    def get_ancestors(self):
        """
        Returns a list of all ancestors from immediate parent up to the root task.
        """
        ancestors = []
        curr = self.parent
        visited_ids = set()
        if self.pk:
            visited_ids.add(self.pk)

        while curr is not None:
            if curr.pk in visited_ids:
                break
            visited_ids.add(curr.pk)
            ancestors.append(curr)
            curr = curr.parent
        return ancestors

    def get_descendants(self, include_self=False):
        """
        Returns all descendant tasks in depth-first order across arbitrary nesting levels.
        """
        descendants = [self] if include_self else []
        manager = getattr(Task, 'all_objects', Task.objects)
        children = list(manager.filter(parent=self, is_deleted=False).order_by('order', 'created_at'))
        for child in children:
            descendants.append(child)
            descendants.extend(child.get_descendants(include_self=False))
        return descendants

    def get_hierarchy_depth(self):
        """
        Returns depth level in hierarchy (0 for root task, 1 for subtask, etc.).
        """
        return len(self.get_ancestors())

    def clean(self):
        super().clean()
        if self.title:
            self.title = self.title.strip()

        if self.estimated_duration_minutes is not None and self.estimated_duration_minutes < 1:
            raise ValidationError({
                'estimated_duration_minutes': _("Estimated duration must be at least 1 minute.")
            })

        # Validate parent hierarchy
        if self.parent:
            if self.pk and self.parent_id == self.pk:
                raise ValidationError({'parent': _("A task cannot be its own parent.")})

            # Check for hierarchical cycle: parent must not be a descendant of self
            if self.pk:
                curr = self.parent
                visited = {self.pk}
                while curr is not None:
                    if curr.pk in visited:
                        raise ValidationError({
                            'parent': _("Cannot assign this parent; it would create a circular hierarchy.")
                        })
                    visited.add(curr.pk)
                    curr = curr.parent

            # Validate user ownership
            if self.parent.user_id != self.user_id:
                raise ValidationError({
                    'parent': _("Parent task must belong to the same account.")
                })

        # Validate category ownership
        if self.category and self.category.user_id != self.user_id:
            raise ValidationError({
                'category': _("Task category must belong to the same account.")
            })

    def save(self, *args, **kwargs):
        # Synchronize completed_at timestamp
        if self.status == 'COMPLETED' and not self.completed_at:
            self.completed_at = timezone.now()
        elif self.status != 'COMPLETED' and self.completed_at:
            self.completed_at = None

        super().save(*args, **kwargs)


class TaskDependency(TimeStampedModel, UserScopedModel):
    """
    Represents a directed dependency relationship where 'prerequisite' must finish before 'task'.
    task: The dependent task (blocked until prerequisite is done).
    prerequisite: The required prerequisite task.
    """
    task = models.ForeignKey(
        Task,
        on_delete=models.CASCADE,
        related_name='dependency_records'
    )
    prerequisite = models.ForeignKey(
        Task,
        on_delete=models.CASCADE,
        related_name='prerequisite_records'
    )

    class Meta:
        unique_together = ('task', 'prerequisite')
        indexes = [
            models.Index(fields=['user', 'task']),
            models.Index(fields=['user', 'prerequisite']),
        ]
        verbose_name = _('task dependency')
        verbose_name_plural = _('task dependencies')

    def __str__(self):
        return f"{self.prerequisite.title} -> {self.task.title}"

    def clean(self):
        super().clean()
        if self.task_id and self.prerequisite_id:
            if self.task_id == self.prerequisite_id:
                raise ValidationError(_("A task cannot depend on itself."))

            if self.task.user_id != self.user_id or self.prerequisite.user_id != self.user_id:
                raise ValidationError(_("Both tasks in a dependency must belong to your account."))

            # Prevent circular dependencies via Graph DFS
            if self._creates_dependency_cycle(self.task, self.prerequisite):
                raise ValidationError(_(
                    "Cannot add prerequisite: this would create a circular dependency between tasks."
                ))

    @classmethod
    def _creates_dependency_cycle(cls, task, prerequisite):
        """
        Detects if adding edge (prerequisite -> task) creates a cycle.
        A cycle would form if 'task' can already reach 'prerequisite' through existing dependencies.
        Uses DFS traversal over the dependency graph.
        """
        visited = set()
        stack = [task.pk]

        while stack:
            curr_pk = stack.pop()
            if curr_pk == prerequisite.pk:
                return True
            if curr_pk not in visited:
                visited.add(curr_pk)
                # Find all tasks that depend on curr_pk (i.e. where curr_pk is prerequisite)
                dependent_pks = TaskDependency.objects.filter(
                    prerequisite_id=curr_pk
                ).values_list('task_id', flat=True)
                for dep_pk in dependent_pks:
                    if dep_pk not in visited:
                        stack.append(dep_pk)

        return False
