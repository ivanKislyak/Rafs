from accounts.models import User
from django.contrib.auth.models import AnonymousUser
from movies.models import Review
from django.db.models import QuerySet
from movies.review_feed import feed_queryset

def reviews_visible_to(viewer: User | AnonymousUser, author: User) -> QuerySet[Review]:
    """Reviews by the author that the viewer can see: their own—all of them; others’—only the text"""
    reviews = feed_queryset(viewer).filter(user=author)
    if viewer == author:
        return reviews
    else:
        return reviews.exclude(text="")