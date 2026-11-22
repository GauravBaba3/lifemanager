from django.db.models.signals import m2m_changed
from django.dispatch import receiver
from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _

@receiver(m2m_changed)
def validate_m2m_ownership(sender, instance, action, reverse, model, pk_set, **kwargs):
    """
    Enforces tenant isolation across all user-scoped Many-to-Many relationships.
    Prevents User A from attaching User B's tags, categories, or entities.
    Works for add(), set(), and bulk assignments in both forward and reverse directions.
    """
    if action == 'pre_add' and pk_set:
        user_id = getattr(instance, 'user_id', None)
        if user_id and model and any(f.name == 'user' for f in model._meta.fields):
            manager = getattr(model, 'all_objects', model.objects)
            mismatched = manager.filter(pk__in=pk_set).exclude(user_id=user_id)
            if mismatched.exists():
                raise ValidationError(
                    _("Cannot attach %(model_name)s belonging to a different account.") % {
                        'model_name': model._meta.verbose_name
                    }
                )
