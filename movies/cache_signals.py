from django.db import transaction
from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver

from movies.models import Movie, Review
from movies.services.cache import invalidate_movie

@receiver(post_save, sender=Review, dispatch_uid="review_save_invalidates_movie")
def review_save_invalidates_movie(sender, instance, created, raw=False, **kwargs):
    if not raw:
        transaction.on_commit(lambda: invalidate_movie(instance.movie_id))
    
@receiver(post_delete, sender=Review, dispatch_uid="review_delete_invalidates_movie")
def review_delete_invalidates_movie(sender, instance, **kwargs):
    transaction.on_commit(lambda: invalidate_movie(instance.movie_id))

@receiver(post_save, sender=Movie, dispatch_uid="movie_changes_invalidate_movie")
def movie_changes_invalidate_movie(sender, instance, created, raw=False, **kwargs):
    if not created and not raw:
        transaction.on_commit(lambda: invalidate_movie(instance.pk))
