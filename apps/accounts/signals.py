from django.db.models.signals import post_save
from django.dispatch import receiver
from .models import User, UserProfile, UserSettings

@receiver(post_save, sender=User)
def create_or_update_user_profile_and_settings(sender, instance, created, **kwargs):
    """
    Ensure every User instance automatically has an associated UserProfile and UserSettings.
    """
    if created:
        UserProfile.objects.get_or_create(user=instance)
        UserSettings.objects.get_or_create(user=instance)
