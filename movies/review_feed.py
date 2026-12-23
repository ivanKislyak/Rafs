"""Shared code of the review feeds: the public feed (show_reviews) and the signed-in user's own reviews (my_reviews).

A feed is a paged list of review cards (movies/_review_feed_page.html) that reviews.js loads page by page
from ?format=json. Delete forms on a card post back the feed's ``source``, page and sort, so the reader
returns to the same page of the same feed (feed_return_url).
"""
from dataclasses import dataclass
from urllib.parse import urlencode

from django.core.paginator import Paginator
from django.db.models import Count, F, OuterRef, Prefetch, Q, Subquery, Value
from django.db.models.functions import Coalesce
from django.http import JsonResponse
from django.shortcuts import render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils.translation import gettext_lazy as _

from .models import Review, ReviewReply, ReviewVote

PAGE_SIZE = 10


@dataclass(frozen=True)
class Feed:
    source: str  # value of the hidden "source" field of the delete forms on its cards
    url_name: str
    sorts: tuple[str, ...] = ()  # allowed ?sort= values, the first one is the default

    def clean_sort(self, value):
        """A known sort, else the default ("" when the feed has no sorting)."""
        if value in self.sorts:
            return value
        return self.sorts[0] if self.sorts else ""

    def url(self, sort=""):
        """First page of the feed in this sort."""
        if sort and sort != self.clean_sort(None):
            return f"{reverse(self.url_name)}?{urlencode([('sort', sort)])}"
        return reverse(self.url_name)

    def page_url(self, page, sort=""):
        params = [("page", page)]
        if sort and sort != self.clean_sort(None):
            params.append(("sort", sort))
        return f"{reverse(self.url_name)}?{urlencode(params)}"


# My reviews: every review of the signed-in user, ratings without text included. Ties go to the newer review.
MY_REVIEWS_SORTS = {
    "new": (_("Newest"), ("-created_at", "-pk")),
    "old": (_("Oldest"), ("created_at", "pk")),
    "rating_high": (_("Highest rating"), (F("avg_rating").desc(nulls_last=True), "-created_at", "-pk")),
    "rating_low": (_("Lowest rating"), (F("avg_rating").asc(nulls_last=True), "-created_at", "-pk")),
}

PUBLIC_FEED = Feed(source="reviews", url_name="movies:show_reviews")
MY_FEED = Feed(source="my_reviews", url_name="movies:my_reviews", sorts=tuple(MY_REVIEWS_SORTS))
FEEDS = {feed.source: feed for feed in (PUBLIC_FEED, MY_FEED)}


def feed_queryset(viewer):
    """Reviews with everything a card shows, in a fixed number of queries per page.

    Slice (paginate) before evaluating: the prefetches then cover only the page.
    """
    reviews = (
        Review.objects.select_related("user", "movie")
        .annotate(
            like_count=Count("votes", filter=Q(votes__value=ReviewVote.VoteChoice.LIKE)),
            dislike_count=Count("votes", filter=Q(votes__value=ReviewVote.VoteChoice.DISLIKE)),
        )
        .prefetch_related("movie__translations", Prefetch(
            "replies",
            queryset=ReviewReply.objects.select_related("user").order_by("created_at", "pk"),
            to_attr="loaded_replies",
        ))
    )
    if viewer.is_authenticated:
        user_vote = ReviewVote.objects.filter(review_id=OuterRef("pk"), user=viewer).values("value")[:1]
        return reviews.annotate(user_vote=Coalesce(Subquery(user_vote), Value(0)))
    return reviews.annotate(user_vote=Value(0))


def render_feed(request, feed, reviews, template, *, sort="", context=None):
    """The feed page, or with ?format=json the next page of cards for reviews.js."""
    page_obj = Paginator(reviews, PAGE_SIZE).get_page(request.GET.get("page"))
    try:
        open_replies_id = int(request.GET.get("replies", ""))
    except (TypeError, ValueError):
        open_replies_id = None
    next_url = feed.page_url(page_obj.next_page_number(), sort) if page_obj.has_next() else None
    context = {
        **(context or {}),
        "reviews": page_obj.object_list,
        "page_obj": page_obj,
        "open_replies_id": open_replies_id,
        "feed_source": feed.source,
        "feed_sort": sort if sort != feed.clean_sort(None) else "",
        "feed_page_url": feed.page_url(page_obj.number, sort),
        "feed_prev_url": feed.page_url(page_obj.previous_page_number(), sort) if page_obj.has_previous() else None,
        "feed_next_url": next_url,
    }
    if request.GET.get("format") == "json":
        return JsonResponse({
            "html": render_to_string("movies/_review_feed_page.html", context, request=request),
            "next_url": next_url,
        })
    return render(request, template, context)


def feed_return_url(request, review_id=None):
    """Where a delete form posted from a feed card goes back to, or None if it came from elsewhere."""
    feed = FEEDS.get(request.POST.get("source"))
    if feed is None:
        return None
    try:
        page = max(1, int(request.POST.get("page", 1)))
    except (TypeError, ValueError):
        page = 1
    url = feed.page_url(page, feed.clean_sort(request.POST.get("sort")))
    if review_id is not None:
        url += f"&replies={review_id}#review-{review_id}"
    return url
