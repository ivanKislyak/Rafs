"""Popular reviews in the public feed: reviews with text published within the period, by likes minus dislikes.

Run with:
    python manage.py test movies.test_popular_reviews
"""
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.core.cache import cache
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone, translation

from accounts.models import User
from movies.models import Movie, Review, ReviewVote
from movies.review_feed import POPULAR_SORTS
from movies.test_review_feed import add_reviews

URL = reverse("movies:show_reviews")
LIKE, DISLIKE = ReviewVote.VoteChoice.LIKE, ReviewVote.VoteChoice.DISLIKE


class PopularTestCase(TestCase):
    longMessage = False

    def setUp(self):
        # Parler caches titles by pk and pks are reused between tests; the ranking is cached too.
        cache.clear()
        self.addCleanup(cache.clear)
        # A request leaves its language active in the thread: do not hand German to the next test.
        self.addCleanup(translation.deactivate)
        self.author = User.objects.create_user(username="popular_author", email="author@rafs.test")
        self.voters = [User.objects.create_user(username=f"voter{n}", email=f"voter{n}@rafs.test") for n in range(8)]

    def review(self, name, *, text="A review", days_ago=0, likes=0, dislikes=0, user=None):
        review = Review.objects.create(user=user or self.author, movie=Movie.objects.create(name=name),
                                       rating=Decimal("7"), text=text)
        Review.objects.filter(pk=review.pk).update(created_at=timezone.now() - timedelta(days=days_ago))
        voters = iter(self.voters)
        for value, count in ((LIKE, likes), (DISLIKE, dislikes)):
            for _ in range(count):
                ReviewVote.objects.create(review=review, user=next(voters), value=value)
        return review

    def ids(self, sort="top-all", **data):
        cache.clear()
        response = self.client.get(URL, {"sort": sort, **data})
        self.assertEqual(response.status_code, 200)
        return [review.pk for review in response.context["reviews"]]


class RankingTests(PopularTestCase):
    def test_score_is_likes_minus_dislikes_and_only_above_zero(self):
        clean = self.review("Clean", likes=3)
        disputed = self.review("Disputed", likes=5, dislikes=3)
        self.review("Even", likes=2, dislikes=2)
        self.review("Disliked", likes=1, dislikes=4)
        self.review("No votes")
        self.assertEqual(self.ids(), [clean.pk, disputed.pk])

    def test_the_authors_own_vote_is_not_counted(self):
        self_liked = self.review("Self liked", likes=1)
        ReviewVote.objects.create(review=self_liked, user=self.author, value=LIKE)
        liked_by_others = self.review("Liked by others", likes=2)
        only_self = self.review("Only self")
        ReviewVote.objects.create(review=only_self, user=self.author, value=LIKE)
        self_disliked = self.review("Self disliked", likes=1)
        ReviewVote.objects.create(review=self_disliked, user=self.author, value=DISLIKE)
        self.assertEqual(self.ids(), [liked_by_others.pk, self_disliked.pk, self_liked.pk])

    def test_the_card_still_shows_the_full_counts(self):
        review = self.review("Self liked", likes=1)
        ReviewVote.objects.create(review=review, user=self.author, value=LIKE)
        cache.clear()
        card = self.client.get(URL, {"sort": "top-all"}).context["reviews"][0]
        self.assertEqual((card.pk, card.like_count), (review.pk, 2))

    def test_ties_go_to_more_likes_then_to_the_newer_review(self):
        older = self.review("Older", likes=2, days_ago=3)
        newer = self.review("Newer", likes=2, days_ago=1)
        more_likes = self.review("More likes", likes=4, dislikes=2, days_ago=5)
        self.assertEqual(self.ids(), [more_likes.pk, newer.pk, older.pk])

    def test_periods_count_reviews_published_within_them(self):
        week = self.review("This week", likes=1, days_ago=3)
        month = self.review("This month", likes=2, days_ago=20)
        old = self.review("Old", likes=3, days_ago=40)
        self.assertEqual(self.ids("top-week"), [week.pk])
        self.assertEqual(self.ids("top-month"), [month.pk, week.pk])
        self.assertEqual(self.ids("top-all"), [old.pk, month.pk, week.pk])

    def test_only_reviews_with_text(self):
        written = self.review("Written", likes=1)
        self.review("Rating only", text="", likes=5)
        self.assertEqual(self.ids(), [written.pk])

    def test_unknown_sort_is_the_newest_feed(self):
        liked = self.review("Liked", likes=3, days_ago=2)
        fresh = self.review("Fresh")
        self.assertEqual(self.ids("top-year"), [fresh.pk, liked.pk])
        self.assertEqual(self.ids(""), [fresh.pk, liked.pk])


class CacheTests(PopularTestCase):
    def test_the_order_is_cached_but_the_cards_are_fresh(self):
        first = self.review("First", likes=2)
        second = self.review("Second", likes=1)
        self.assertEqual(self.ids(), [first.pk, second.pk])  # fills the cache
        ReviewVote.objects.create(review=second, user=self.voters[5], value=LIKE)
        ReviewVote.objects.create(review=second, user=self.voters[6], value=LIKE)
        Review.objects.filter(pk=first.pk).update(text="Edited")
        response = self.client.get(URL, {"sort": "top-all"})
        cards = response.context["reviews"]
        self.assertEqual([card.pk for card in cards], [first.pk, second.pk], "The order waits for the cache")
        self.assertEqual((cards[0].text, cards[1].like_count), ("Edited", 3))
        cache.clear()
        self.assertEqual(self.ids(), [second.pk, first.pk])

    def test_a_deleted_review_drops_out_of_the_cached_order(self):
        first = self.review("First", likes=2)
        second = self.review("Second", likes=1)
        self.ids()
        first.delete()
        response = self.client.get(URL, {"sort": "top-all"})
        self.assertEqual([card.pk for card in response.context["reviews"]], [second.pk])

    def test_each_period_has_its_own_cache_time(self):
        self.assertEqual({sort: seconds for sort, (_label, _period, seconds) in POPULAR_SORTS.items()},
                         {"top-week": 600, "top-month": 1800, "top-all": 3600})

    def test_the_cached_ranking_costs_no_ranking_query(self):
        self.review("Liked", likes=1)
        self.client.get(URL, {"sort": "top-week"})
        with CaptureQueriesContext(connection) as queries:
            self.client.get(URL, {"sort": "top-week"})
        self.assertFalse([q["sql"] for q in queries if "HAVING" in q["sql"]])


class SortLinksAndPagingTests(PopularTestCase):
    def test_sort_links_on_the_newest_feed(self):
        response = self.client.get(URL)
        self.assertContains(response, f'<a href="{URL}" aria-current="page">Newest</a>', html=True)
        self.assertContains(response, f'<a href="{URL}?sort=top-all">Popular</a>', html=True)
        self.assertNotContains(response, "feed-period")

    def test_popular_opens_all_time_and_offers_the_periods(self):
        response = self.client.get(URL, {"sort": "top-all"})
        self.assertContains(response, f'<a href="{URL}?sort=top-all" aria-current="page">Popular</a>', html=True)
        self.assertContains(response, f'<a href="{URL}">Newest</a>', html=True)
        self.assertContains(response, f'<a href="{URL}?sort=top-week">Week</a>', html=True)
        self.assertContains(response, f'<a href="{URL}?sort=top-month">Month</a>', html=True)
        self.assertContains(response, f'<a href="{URL}?sort=top-all" aria-current="page">All time</a>', html=True)
        self.assertContains(response, "<h1>Popular reviews</h1>", html=True)

    def test_next_page_keeps_the_period(self):
        reviews = [self.review(f"Liked {n}", likes=1, days_ago=1) for n in range(12)]
        self.client.force_login(self.author)  # the author's cards carry delete forms with the return fields
        response = self.client.get(URL, {"sort": "top-week"})
        self.assertEqual(len(response.context["reviews"]), 10)
        self.assertEqual(response.context["feed_next_url"], f"{URL}?page=2&sort=top-week")
        data = self.client.get(URL, {"sort": "top-week", "page": 2, "format": "json"}).json()
        self.assertIsNone(data["next_url"])
        for review in reviews[:2]:  # equal score and likes: the oldest two are on page 2
            self.assertIn(f'id="review-{review.pk}"', data["html"])
        self.assertIn('name="sort" value="top-week"', data["html"])

    def test_delete_returns_to_the_same_page_and_period(self):
        review = self.review("Mine", likes=1)
        self.client.force_login(self.author)
        response = self.client.post(reverse("movies:delete_review", args=[review.pk]),
                                    {"source": "reviews", "page": 2, "sort": "top-month"})
        self.assertRedirects(response, f"{URL}?page=2&sort=top-month", fetch_redirect_response=False)
        self.assertFalse(Review.objects.filter(pk=review.pk).exists())


class EmptyStateTests(PopularTestCase):
    def test_empty_week(self):
        self.review("Old", likes=2, days_ago=40)
        response = self.client.get(URL, {"sort": "top-week"})
        self.assertContains(response, "No popular reviews this week yet")
        self.assertContains(response, f'href="{URL}?sort=top-all">Popular of all time</a>')
        self.assertContains(response, f'href="{URL}">Newest reviews</a>')

    def test_empty_month(self):
        self.assertContains(self.client.get(URL, {"sort": "top-month"}), "No popular reviews this month yet")

    def test_empty_all_time_offers_only_the_newest(self):
        response = self.client.get(URL, {"sort": "top-all"})
        self.assertContains(response, "No popular reviews yet")
        self.assertNotContains(response, "Popular of all time")
        self.assertContains(response, "Newest reviews")


class SeoTests(PopularTestCase):
    def test_popular_is_noindex_and_self_canonical(self):
        self.review("Liked", likes=1)
        response = self.client.get(URL, {"sort": "top-week", "utm_source": "x"})
        self.assertContains(response, '<meta name="robots" content="noindex">', html=True)
        self.assertContains(response, '<link rel="canonical" href="https://rafs.app/movies/reviews/?sort=top-week">',
                            html=True)

    def test_newest_feed_stays_indexable(self):
        response = self.client.get(URL)
        self.assertNotContains(response, "noindex")
        self.assertContains(response, '<link rel="canonical" href="https://rafs.app/movies/reviews/">', html=True)


class QueryCountTests(PopularTestCase):
    def count_queries(self, data):
        cache.clear()  # a cold ranking and cold parler translations
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(URL, data, HTTP_ACCEPT_LANGUAGE="ru")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["reviews"] if "format" not in data else response.json()["html"])
        return len(queries)

    def assert_constant(self, data):
        reader = self.voters[0]
        add_reviews(self.author, reader, 0, 2)  # every review gets one like: all of them are popular
        few = self.count_queries(data)
        add_reviews(self.author, reader, 2, 8)
        many = self.count_queries(data)
        self.assertEqual(many, few, f"{data}: {few} queries for 2 reviews, {many} for 10")

    def test_guest(self):
        self.assert_constant({"sort": "top-all"})

    def test_signed_in(self):
        self.client.force_login(self.voters[1])
        self.assert_constant({"sort": "top-week"})

    def test_next_page_json(self):
        add_reviews(self.author, self.voters[0], 100, 10)
        self.client.force_login(self.voters[1])
        self.assert_constant({"sort": "top-month", "page": 2, "format": "json"})


class TranslationTests(PopularTestCase):
    ENGLISH = ("Popular reviews", "likes minus dislikes", '">Week</a>', '">Month</a>', '">All time</a>',
               '">Popular</a>')
    EMPTY_ENGLISH = ("No popular reviews this week yet", "more likes than dislikes", "Popular of all time",
                     "Newest reviews")

    def test_popular_feed_is_translated(self):
        self.review("Liked", likes=1)
        for language, _name in settings.LANGUAGES:
            if language == "en":
                continue
            with self.subTest(language=language):
                html = self.client.get(URL, {"sort": "top-week"}, HTTP_ACCEPT_LANGUAGE=language).content.decode()
                for english in self.ENGLISH:
                    self.assertNotIn(english, html, f"{language}: untranslated {english!r}")

    def test_empty_states_are_translated(self):
        for language, _name in settings.LANGUAGES:
            if language == "en":
                continue
            for sort in ("top-week", "top-month", "top-all"):
                with self.subTest(language=language, sort=sort):
                    html = self.client.get(URL, {"sort": sort}, HTTP_ACCEPT_LANGUAGE=language).content.decode()
                    for english in self.EMPTY_ENGLISH + ("No popular reviews this month yet", "No popular reviews yet"):
                        self.assertNotIn(english, html, f"{language}: untranslated {english!r}")
