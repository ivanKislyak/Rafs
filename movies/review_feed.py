"""Shared code of the review feeds: the public feed (show_reviews) and a user's reviews (user_reviews).

The public feed is either the newest reviews or the popular ones over a period (popular_review_ids).
A user's feed is /@<username>/reviews/: which of the author's reviews a viewer gets is decided by
movies.services.review_visibility.reviews_visible_to alone.

A feed is a paged list of review cards (movies/_review_feed_page.html) that reviews.js loads page by page
from ?format=json. Delete forms on a card post back the feed's ``source``, page and sort (and the author of
a user's feed), so the reader returns to the same page of the same feed (feed_return_url).
"""
from dataclasses import dataclass
from datetime import timedelta
from urllib.parse import urlencode

from django.core.cache import cache
from django.core.paginator import Paginator
from django.db.models import Count, F, OuterRef, Prefetch, Q, Subquery, Value
from django.db.models.functions import Coalesce
from django.http import HttpRequest, JsonResponse
from django.shortcuts import render
from django.template.loader import render_to_string
from django.urls import NoReverseMatch, reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from .models import Review, ReviewReply, ReviewVote

PAGE_SIZE = 10


@dataclass(frozen=True)
class Feed:
    source: str  # value of the hidden "source" field of the delete forms on its cards
    url_name: str
    sorts: tuple[str, ...] = ()  # allowed ?sort= values, the first one is the default
    author: str = ""  # a user's feed: the author's username, in its address and in its delete forms

    def clean_sort(self, value):
        """A known sort, else the default ("" when the feed has no sorting)."""
        if value in self.sorts:
            return value
        return self.sorts[0] if self.sorts else ""

    def base_url(self) -> str:
        return reverse(self.url_name, kwargs={"username": self.author} if self.author else None)

    def url(self, sort=""):
        """First page of the feed in this sort."""
        if sort and sort != self.clean_sort(None):
            return f"{self.base_url()}?{urlencode([('sort', sort)])}"
        return self.base_url()

    def page_url(self, page, sort=""):
        params = [("page", page)]
        if sort and sort != self.clean_sort(None):
            params.append(("sort", sort))
        return f"{self.base_url()}?{urlencode(params)}"


# A user's reviews, the same sorts for the author and for everyone else. Ties go to the newer review.
USER_REVIEWS_SORTS = {
    "new": (_("Newest"), ("-created_at", "-pk")),
    "old": (_("Oldest"), ("created_at", "pk")),
    "rating_high": (_("Highest rating"), (F("avg_rating").desc(nulls_last=True), "-created_at", "-pk")),
    "rating_low": (_("Lowest rating"), (F("avg_rating").asc(nulls_last=True), "-created_at", "-pk")),
}

# Public feed, popular: reviews with text published within the period, by likes minus dislikes.
# sort: (label, period or None for all time, seconds the ranking stays cached)
POPULAR_SORTS = {
    "top-week": (_("Week"), timedelta(days=7), 10 * 60),
    "top-month": (_("Month"), timedelta(days=30), 30 * 60),
    "top-all": (_("All time"), None, 60 * 60),
}
POPULAR_DEFAULT = "top-all"  # the site is small: a week is often empty
POPULAR_LIMIT = 200  # ranked reviews kept per period, 20 pages

PUBLIC_FEED = Feed(source="reviews", url_name="movies:show_reviews", sorts=("new", *POPULAR_SORTS))
USER_FEED_SOURCE = "user_reviews"
# Cards rendered by My reviews before it moved to /@<username>/reviews/ still post this source.
OLD_MY_FEED_SOURCE = "my_reviews"


def user_feed(username: str) -> Feed:
    """The feed of one author's reviews: /@<username>/reviews/."""
    return Feed(source=USER_FEED_SOURCE, url_name="user_reviews", sorts=tuple(USER_REVIEWS_SORTS), author=username)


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


def popular_ranking(period=None):
    """Reviews with text published within `period` (None: all time), best first, with a positive score.

    Score = likes - dislikes, not counting the author's votes on their own review. Ties go to more likes,
    then to the newer review. Cards still show the full counts (feed_queryset), the author's vote included.
    """
    others = ~Q(votes__user=F("user"))
    reviews = Review.objects.exclude(text="")
    if period is not None:
        reviews = reviews.filter(created_at__gte=timezone.now() - period)
    return (
        reviews.annotate(
            ranking_likes=Count("votes", filter=Q(votes__value=ReviewVote.VoteChoice.LIKE) & others),
            ranking_dislikes=Count("votes", filter=Q(votes__value=ReviewVote.VoteChoice.DISLIKE) & others),
        )
        .annotate(ranking_score=F("ranking_likes") - F("ranking_dislikes"))
        .filter(ranking_score__gt=0)
        .order_by("-ranking_score", "-ranking_likes", "-created_at", "-pk")
    )


def popular_review_ids(sort):
    """Ids of the top POPULAR_LIMIT reviews in a popular sort, cached for the sort's time.

    Only the order is cached: the cards are read fresh, so a deleted review simply drops out.
    """
    _label, period, seconds = POPULAR_SORTS[sort]
    key = f"reviews:popular:v1:{sort}"
    ids = cache.get(key)
    if ids is None:
        ids = list(popular_ranking(period).values_list("pk", flat=True)[:POPULAR_LIMIT])
        cache.set(key, ids, seconds)
    return ids


class RankedReviews:
    """Cards of a ranked list of review ids for Paginator: a page reads only its own cards, in rank order."""

    def __init__(self, ids, cards):
        self.ids = ids
        self.cards = cards

    def count(self):
        return len(self.ids)

    def __len__(self):
        return len(self.ids)

    def __getitem__(self, index):
        ids = self.ids[index]
        cards = self.cards.in_bulk(ids)
        return [cards[pk] for pk in ids if pk in cards]


def public_feed_reviews(viewer, sort):
    """Cards of the public feed in a sort of PUBLIC_FEED: reviews with text only."""
    cards = feed_queryset(viewer).exclude(text="")
    if sort in POPULAR_SORTS:
        return RankedReviews(popular_review_ids(sort), cards)
    return cards.order_by("-created_at", "-pk")


def public_feed_context(sort):
    """Sort links of the public feed: Newest / Popular, and the period when Popular is chosen."""
    popular = sort in POPULAR_SORTS
    context = {
        "sort_options": [
            {"label": _("Newest"), "url": PUBLIC_FEED.url("new"), "current": not popular},
            {"label": _("Popular"), "url": PUBLIC_FEED.url(POPULAR_DEFAULT), "current": popular},
        ],
    }
    if popular:
        context.update({
            "popular_sort": sort,
            "period_options": [
                {"label": POPULAR_SORTS[key][0], "url": PUBLIC_FEED.url(key), "current": key == sort}
                for key in ("top-week", "top-month", "top-all")
            ],
            "all_time_url": PUBLIC_FEED.url(POPULAR_DEFAULT),
            "newest_url": PUBLIC_FEED.url("new"),
            "feed_empty_template": "movies/_popular_reviews_empty.html",
        })
    return context


def user_feed_sort_options(feed: Feed, sort: str) -> list[dict]:
    """Sort links of an author's feed, the current one marked."""
    return [
        {"label": label, "url": feed.url(key), "current": key == sort}
        for key, (label, _ordering) in USER_REVIEWS_SORTS.items()
    ]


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
        "feed_author": feed.author,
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


def posted_feed(request: HttpRequest) -> Feed | None:
    """The feed a delete form was posted from (its hidden fields), or None if it came from elsewhere."""
    source = request.POST.get("source")
    if source == PUBLIC_FEED.source:
        return PUBLIC_FEED
    if source == OLD_MY_FEED_SOURCE and request.user.is_authenticated:
        return user_feed(request.user.username)
    if source == USER_FEED_SOURCE:
        feed = user_feed(request.POST.get("author", ""))
        try:
            feed.base_url()
        except NoReverseMatch:  # no or a malformed author: no way back
            return None
        return feed
    return None


def feed_return_url(request, review_id=None):
    """Where a delete form posted from a feed card goes back to, or None if it came from elsewhere."""
    feed = posted_feed(request)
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
