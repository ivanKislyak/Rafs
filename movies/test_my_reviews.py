"""My reviews: every review of the signed-in user, ratings without text included.

Run with:
    python manage.py test movies.test_my_reviews
"""
from datetime import timedelta
from decimal import Decimal
from html import escape

from django.core.cache import cache
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from movies.models import Movie, Review, ReviewReply
from movies.test_review_feed import add_reviews

URL = reverse("movies:my_reviews")


class MyReviewsTestCase(TestCase):
    longMessage = False

    def setUp(self):
        self.addCleanup(cache.clear)  # parler caches titles by pk; pks are reused between tests
        self.me = User.objects.create_user(username="me_reviewer", email="me@rafs.test")
        self.other = User.objects.create_user(username="other_reviewer", email="other@rafs.test")
        self.client.force_login(self.me)

    def review(self, name, rating, text="", *, user=None, days_ago=0):
        review = Review.objects.create(user=user or self.me, movie=Movie.objects.create(name=name),
                                       rating=Decimal(rating), text=text)
        Review.objects.filter(pk=review.pk).update(created_at=timezone.now() - timedelta(days=days_ago))
        return review

    def ids(self, response):
        return [review.pk for review in response.context["reviews"]]


class AccessAndContentTests(MyReviewsTestCase):
    def test_guest_is_sent_to_log_in(self):
        self.client.logout()
        for data in ({}, {"format": "json", "page": 2}):
            with self.subTest(data=data):
                response = self.client.get(URL, data)
                self.assertEqual(response.status_code, 302)
                self.assertTrue(response["Location"].startswith(reverse("login") + "?next="))

    def test_only_own_reviews_including_ratings_without_text(self):
        written = self.review("Written", "8", "Loved it", days_ago=2)
        rating_only = self.review("Rated", "6", days_ago=1)
        self.review("Not mine", "9", "Someone else's", user=self.other)
        response = self.client.get(URL)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.ids(response), [rating_only.pk, written.pk])
        self.assertContains(response, "2 reviews, ratings without text included")

    def test_rating_without_text_card(self):
        rating_only = self.review("Rated", "6")
        html = self.client.get(URL).content.decode()
        card = html[html.index(f'id="review-{rating_only.pk}"'):]
        card = card[:card.index("</article>\n", card.index('class="review-reply-container"'))]
        self.assertIn("Only a rating, without review text.", card)
        self.assertIn("Add review text", card)
        self.assertIn(reverse("movies:review_form", args=[rating_only.movie_id]), card)
        self.assertIn(reverse("movies:delete_review", args=[rating_only.pk]), card)
        for absent in ("review-votes", "data-reply-for", "data-review-reply-form"):
            self.assertNotIn(absent, card, f"A rating without text has nothing to vote on or reply to: {absent}")

    def test_written_review_card_keeps_votes_replies_and_edit(self):
        written = self.review("Written", "8", "Loved it")
        response = self.client.get(URL)
        self.assertContains(response, f'data-review-id="{written.pk}"')
        self.assertContains(response, f'data-reply-for="{written.pk}"')
        self.assertContains(response, f'href="{reverse("movies:review_form", args=[written.movie_id])}"')

    def test_noindex(self):
        self.review("Written", "8", "Loved it")
        self.assertContains(self.client.get(URL), '<meta name="robots" content="noindex">')

    def test_public_feed_still_skips_ratings_without_text(self):
        rating_only = self.review("Rated", "6")
        response = self.client.get(reverse("movies:show_reviews"))
        self.assertNotIn(rating_only.pk, self.ids(response))


class SortTests(MyReviewsTestCase):
    def setUp(self):
        super().setUp()
        self.old_high = self.review("Old high", "9", "a", days_ago=30)
        self.mid = self.review("Mid", "7", days_ago=20)
        self.new_low = self.review("New low", "3", "c", days_ago=10)
        self.newest_high = self.review("Newest high", "9", days_ago=1)

    def test_orders(self):
        cases = {
            None: [self.newest_high, self.new_low, self.mid, self.old_high],
            "new": [self.newest_high, self.new_low, self.mid, self.old_high],
            "old": [self.old_high, self.mid, self.new_low, self.newest_high],
            # Equal ratings: the newer review first.
            "rating_high": [self.newest_high, self.old_high, self.mid, self.new_low],
            "rating_low": [self.new_low, self.mid, self.newest_high, self.old_high],
            "nonsense": [self.newest_high, self.new_low, self.mid, self.old_high],
        }
        for sort, expected in cases.items():
            with self.subTest(sort=sort):
                response = self.client.get(URL, {"sort": sort} if sort else {})
                self.assertEqual(self.ids(response), [review.pk for review in expected])

    def test_sort_links_mark_the_current_one(self):
        response = self.client.get(URL, {"sort": "rating_low"})
        self.assertContains(response, f'<a href="{URL}?sort=rating_low" aria-current="page">Lowest rating</a>', html=True)
        self.assertContains(response, f'<a href="{URL}">Newest</a>', html=True)
        self.assertContains(response, 'aria-label="Sort reviews"')

    def test_no_sort_links_for_a_single_review(self):
        Review.objects.exclude(pk=self.mid.pk).delete()
        self.assertNotContains(self.client.get(URL), "my-reviews-sort")


class PagingTests(MyReviewsTestCase):
    def setUp(self):
        super().setUp()
        add_reviews(self.me, self.other, 0, 12)  # two pages of ten
        Review.objects.create(user=self.me, movie=Movie.objects.create(name="No text"), rating=5)  # 13th, rating only

    def test_next_page_keeps_the_sort(self):
        first = self.client.get(URL, {"sort": "old"})
        self.assertContains(first, f'href="{URL}?page=2&amp;sort=old"')
        page = self.client.get(URL, {"sort": "old", "page": 2, "format": "json"})
        self.assertEqual(page.status_code, 200)
        data = page.json()
        self.assertIsNone(data["next_url"])
        self.assertEqual(data["html"].count('class="review-comment"'), 3)
        self.assertIn('name="source" value="my_reviews"', data["html"])
        self.assertIn('name="sort" value="old"', data["html"])
        self.assertIn('name="page" value="2"', data["html"])

    def test_default_sort_is_not_repeated_in_links(self):
        data = self.client.get(URL, {"format": "json"}).json()
        self.assertEqual(data["next_url"], f"{URL}?page=2")
        self.assertNotIn('name="sort"', data["html"])

    def test_query_count_does_not_grow_with_reviews(self):
        def count():
            cache.clear()
            with CaptureQueriesContext(connection) as queries:
                self.assertEqual(self.client.get(URL, {"sort": "rating_high"}, HTTP_ACCEPT_LANGUAGE="ru").status_code, 200)
            return len(queries)

        Review.objects.filter(user=self.me).delete()
        add_reviews(self.me, self.other, 100, 2)
        few = count()
        add_reviews(self.me, self.other, 200, 8)
        self.assertEqual(count(), few)


class DeleteReturnTests(MyReviewsTestCase):
    def test_review_returns_to_the_same_page_and_sort(self):
        review = self.review("Gone", "7")
        response = self.client.post(reverse("movies:delete_review", args=[review.pk]),
                                    {"source": "my_reviews", "page": "2", "sort": "rating_low"})
        self.assertRedirects(response, f"{URL}?page=2&sort=rating_low", fetch_redirect_response=False)
        self.assertFalse(Review.objects.filter(pk=review.pk).exists())

    def test_unknown_sort_returns_to_the_default_order(self):
        review = self.review("Gone", "7")
        response = self.client.post(reverse("movies:delete_review", args=[review.pk]),
                                    {"source": "my_reviews", "page": "1", "sort": "<script>"})
        self.assertRedirects(response, f"{URL}?page=1", fetch_redirect_response=False)

    def test_reply_returns_with_the_thread_open(self):
        review = self.review("Discussed", "8", "Text")
        reply = ReviewReply.objects.create(review=review, user=self.me, text="My reply")
        response = self.client.post(reverse("movies:delete_reply", args=[reply.pk]),
                                    {"source": "my_reviews", "page": "1", "sort": "old"})
        self.assertRedirects(response, f"{URL}?page=1&sort=old&replies={review.pk}#review-{review.pk}",
                             fetch_redirect_response=False)

    def test_cards_post_back_to_my_reviews(self):
        review = self.review("Written", "8", "Text")
        response = self.client.get(URL, {"sort": "old"})
        self.assertContains(response, 'name="source" value="my_reviews"')
        self.assertContains(response, 'name="sort" value="old"')
        expected = escape(f"{URL}?page=1&sort=old&replies={review.pk}#review-{review.pk}")
        self.assertContains(response, f'data-success-url="{expected}"')

    def test_page_past_the_end_shows_the_last_page(self):
        # After the last review of a page is deleted, the return address may point past the end.
        self.review("Only one", "7")
        response = self.client.get(URL, {"page": 5})
        self.assertEqual(response.context["page_obj"].number, 1)


class EmptyStateAndLinksTests(MyReviewsTestCase):
    def test_empty_state(self):
        Review.objects.create(user=self.other, movie=Movie.objects.create(name="Not mine"), rating=8, text="x")
        response = self.client.get(URL)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "You have not reviewed anything yet")
        self.assertContains(response, f'href="{reverse("movies:catalog")}"')
        self.assertNotContains(response, "There are no reviews yet. Be the first to leave one!")
        self.assertNotContains(response, "my-reviews-sort")
        self.assertIsNone(response.context["feed_next_url"], "No next page: the Load more link stays hidden.")

    def test_header_menu_link(self):
        self.assertContains(self.client.get(reverse("core:home")), f'href="{URL}"')
        self.client.logout()
        self.assertNotContains(self.client.get(reverse("core:home")), f'href="{URL}"')

    def test_profile_link_only_for_the_owner(self):
        own = self.client.get(reverse("profile", args=[self.me.username]))
        self.assertContains(own, f'<a class="profile-button" href="{URL}">My reviews</a>', html=True)
        other = self.client.get(reverse("profile", args=[self.other.username]))
        self.assertNotContains(other, f'<a class="profile-button" href="{URL}">', html=False)


class TranslationTests(MyReviewsTestCase):
    ENGLISH = (
        "My reviews", "Sort reviews", "Newest", "Oldest", "Highest rating", "Lowest rating",
        "ratings without text included", "Only a rating, without review text.", "Add review text",
    )
    EMPTY_ENGLISH = (
        "You have not reviewed anything yet", "Rate a title or write a review on its page",
        "Open the catalog", "Your reviews and ratings will be collected here",
    )

    def test_page_is_translated(self):
        from django.conf import settings
        for count in (1, 2, 5, 21):  # every plural form of ru/uk (1, 2-4, 5+, 21)
            Review.objects.filter(user=self.me).delete()
            for index in range(count - 1):
                self.review(f"Written {index}", "8", "Text")
            self.review("Rated", "6")
            for language, _name in settings.LANGUAGES:
                if language == "en":
                    continue
                with self.subTest(count=count, language=language):
                    html = self.client.get(URL, HTTP_ACCEPT_LANGUAGE=language).content.decode()
                    strings = self.ENGLISH if count > 1 else [s for s in self.ENGLISH if s not in self.ENGLISH[1:6]]
                    for english in strings:
                        self.assertNotIn(english, html, f"{language}, {count} reviews: untranslated {english!r}")
                    self.assertIn(f"{count} ", html)

    def test_empty_state_is_translated(self):
        from django.conf import settings
        for language, _name in settings.LANGUAGES:
            if language == "en":
                continue
            with self.subTest(language=language):
                html = self.client.get(URL, HTTP_ACCEPT_LANGUAGE=language).content.decode()
                for english in self.EMPTY_ENGLISH:
                    self.assertNotIn(english, html, f"{language}: untranslated {english!r}")
