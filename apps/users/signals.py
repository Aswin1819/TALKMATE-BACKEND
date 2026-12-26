from django.db.models.signals import m2m_changed, post_delete, post_save
from django.dispatch import receiver
from django.conf import settings
from django.core.cache import cache
from .models import UserProfile,UserSettings

@receiver(post_save, sender=settings.AUTH_USER_MODEL)
def create_user_profile_settings(sender, instance, created, **kwargs):
    """
    Create a UserProfile and UserSettings instance whenever a new user is created.
    """
    if created:
        UserProfile.objects.create(user=instance)
        UserSettings.objects.create(user=instance)

@receiver([post_save,post_delete],sender=UserProfile)
def invalidate_userprofile_cache(sender, instance, **kwargs):
    """
    Deleting the Cache for requested user 
    """
    cache_key = f"user_profile_{instance.user.id}"
    cache.delete(cache_key)




@receiver(m2m_changed, sender=UserProfile.following.through)
def invalidate_on_follow_change(sender, instance, action, reverse, pk_set, **kwargs):
    """Follow/unfollow changes counts on both profiles, without saving either row."""
    if action not in ('post_add', 'post_remove', 'post_clear'):
        return
    profile_ids = {instance.pk, *(pk_set or ())}
    user_ids = UserProfile.objects.filter(pk__in=profile_ids).values_list('user_id', flat=True)
    cache.delete_many([f"user_profile_{uid}" for uid in user_ids])
