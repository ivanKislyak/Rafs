"""A user's reviews, /@<username>/reviews/: the author's own page ("My reviews") and everyone else's view.

Which reviews are listed is reviews_visible_to's decision (movies/test_review_visibility.py covers it);
these tests check that the page, its count on the profile and its links follow it.

Run with:
    python manage.py test movies.test_user_reviews
"""
from datetime import timedelta
from decimal import Decimal
from html import escape

from django.conf import settings
from django.core.cache import cache
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from movies.models import Movie, Review, ReviewReply
from movies.test_review_feed import add_reviews

OLD_URL = reverse("movies:my_reviews")
NOINDEX = '<meta name="robots" content="noindex">'


def reviews_url(user: User) -> str:
    return reverse("user_reviews", args=[user.username])


class UserReviewsTestCase(TestCase):
    longMessage = False

    def setUp(self):
        self.addCleanup(cache.clear)  # parler caches titles by pk; pks are reused between tests
        self.me = User.objects.create_user(username="me_reviewer", email="me@rafs.test")
        self.other = User.objects.create_user(username="other_reviewer", email="other@rafs.test")
        self.url = reviews_url(self.me)
        self.client.force_login(self.me)

    def review(self, name, rating, text="", *, user=None, days_ago=0):
        review = Review.objects.create(user=user or self.me, movie=Movie.objects.create(name=name),
                                       rating=Decimal(rating), text=text)
        Review.objects.filter(pk=review.pk).update(created_at=timezone.now() - timedelta(days=days_ago))
        return review

    def ids(self, response):
        return [review.pk for review in response.context["reviews"]]


class OwnPageTests(UserReviewsTestCase):
    def test_own_reviews_including_ratings_without_text(self):
        written = self.review("Written", "8", "Loved it", days_ago=2)
        rating_only = self.review("Rated", "6", days_ago=1)
        self.review("Not mine", "9", "Someone else's", user=self.other)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.ids(response), [rating_only.pk, written.pk])
        self.assertContains(response, "<h1>My reviews</h1>", html=True)
        self.assertContains(response, "2 reviews, ratings without text included")

    def test_rating_without_text_card(self):
        rating_only = self.review("Rated", "6")
        html = self.client.get(self.url).content.decode()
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
        response = self.client.get(self.url)
        self.assertContains(response, f'data-review-id="{written.pk}"')
        self.assertContains(response, f'data-reply-for="{written.pk}"')
        self.assertContains(response, f'href="{reverse("movies:review_form", args=[written.movie_id])}"')

    def test_noindex(self):
        self.review("Written", "8", "Loved it")
        self.assertContains(self.client.get(self.url), NOINDEX)

    def test_public_feed_still_skips_ratings_without_text(self):
        rating_only = self.review("Rated", "6")
        response = self.client.get(reverse("movies:show_reviews"))
        self.assertNotIn(rating_only.pk, self.ids(response))


class OldAddressTests(UserReviewsTestCase):
    def test_my_reviews_goes_to_the_own_page_keeping_sort_and_page(self):
        self.assertRedirects(self.client.get(OLD_URL), self.url, fetch_redirect_response=False)
        response = self.client.get(OLD_URL, {"sort": "old", "page": 2})
        self.assertRedirects(response, f"{self.url}?sort=old&page=2", fetch_redirect_response=False)

    def test_guest_is_sent_to_log_in(self):
        self.client.logout()
        response = self.client.get(OLD_URL)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["Location"].startswith(reverse("login") + "?next="))


class OtherViewersTests(UserReviewsTestCase):
    def setUp(self):
        super().setUp()
        self.written = self.review("Written", "8", "Loved it", days_ago=2)
        self.rating_only = self.review("Rated", "6", days_ago=1)

    def test_another_user_and_a_guest_see_only_reviews_with_text(self):
        self.client.force_login(self.other)
        for label in ("other user", "guest"):
            with self.subTest(label):
                response = self.client.get(self.url)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(self.ids(response), [self.written.pk])
                self.assertContains(response, f"<h1>Reviews by {self.me.username}</h1>", html=True)
                self.assertContains(response, "1 review")
                self.assertNotContains(response, "ratings without text included")
                self.assertNotContains(response, "My reviews</h1>")
                self.assertContains(response, NOINDEX)
                self.assertContains(response, f'href="{reverse("profile", args=[self.me.username])}"')
                self.client.logout()

    def test_no_edit_or_delete_on_someone_elses_reviews(self):
        self.client.force_login(self.other)
        html = self.client.get(self.url).content.decode()
        self.assertNotIn(reverse("movies:delete_review", args=[self.written.pk]), html)
        self.assertNotIn(reverse("movies:review_form", args=[self.written.movie_id]), html)

    def test_matches_reviews_visible_to_for_every_viewer(self):
        from django.contrib.auth.models import AnonymousUser

        from movies.services.review_visibility import reviews_visible_to

        for viewer in (self.me, self.other, None):
            with self.subTest(viewer=getattr(viewer, "username", "guest")):
                if viewer is None:
                    self.client.logout()
                else:
                    self.client.force_login(viewer)
                expected = set(reviews_visible_to(viewer or AnonymousUser(), self.me).values_list("pk", flat=True))
                self.assertEqual(set(self.ids(self.client.get(self.url))), expected)

    def test_deleted_or_unknown_author_is_404(self):
        self.me.is_deleted = True
        self.me.save(update_fields=["is_deleted"])
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.assertEqual(self.client.get(reverse("user_reviews", args=["nobody_here"])).status_code, 404)

    def test_empty_page_of_someone_else(self):
        self.client.force_login(self.me)
        response = self.client.get(reviews_url(self.other))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f"{self.other.username} has not written any reviews yet")
        self.assertNotContains(response, "You have not reviewed anything yet")
        self.assertContains(response, f'href="{reverse("profile", args=[self.other.username])}"')

    def test_only_a_rating_is_empty_for_others(self):
        Review.objects.filter(pk=self.written.pk).delete()
        self.client.force_login(self.other)
        response = self.client.get(self.url)
        self.assertEqual(self.ids(response), [])
        self.assertContains(response, f"{self.me.username} has not written any reviews yet")


class SortTests(UserReviewsTestCase):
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
                response = self.client.get(self.url, {"sort": sort} if sort else {})
                self.assertEqual(self.ids(response), [review.pk for review in expected])

    def test_the_same_sorts_for_others_over_what_they_see(self):
        self.client.force_login(self.other)
        response = self.client.get(self.url, {"sort": "rating_low"})
        self.assertEqual(self.ids(response), [self.new_low.pk, self.old_high.pk])

    def test_sort_links_mark_the_current_one(self):
        response = self.client.get(self.url, {"sort": "rating_low"})
        self.assertContains(response, f'<a href="{self.url}?sort=rating_low" aria-current="page">Lowest rating</a>',
                            html=True)
        self.assertContains(response, f'<a href="{self.url}">Newest</a>', html=True)
        self.assertContains(response, 'aria-label="Sort reviews"')

    def test_no_sort_links_for_a_single_review(self):
        Review.objects.exclude(pk=self.mid.pk).delete()
        self.assertNotContains(self.client.get(self.url), "my-reviews-sort")


class PagingTests(UserReviewsTestCase):
    def setUp(self):
        super().setUp()
        add_reviews(self.me, self.other, 0, 12)  # two pages of ten
        Review.objects.create(user=self.me, movie=Movie.objects.create(name="No text"), rating=5)  # 13th, rating only

    def test_next_page_keeps_the_sort(self):
        first = self.client.get(self.url, {"sort": "old"})
        self.assertContains(first, f'href="{self.url}?page=2&amp;sort=old"')
        page = self.client.get(self.url, {"sort": "old", "page": 2, "format": "json"})
        self.assertEqual(page.status_code, 200)
        data = page.json()
        self.assertIsNone(data["next_url"])
        self.assertEqual(data["html"].count('class="review-comment"'), 3)
        self.assertIn('name="source" value="user_reviews"', data["html"])
        self.assertIn(f'name="author" value="{self.me.username}"', data["html"])
        self.assertIn('name="sort" value="old"', data["html"])
        self.assertIn('name="page" value="2"', data["html"])

    def test_others_get_pages_of_what_they_see(self):
        self.client.force_login(self.other)
        data = self.client.get(self.url, {"page": 2, "format": "json"}).json()
        self.assertEqual(data["html"].count('class="review-comment"'), 2)  # 12 with text: 10 + 2

    def test_default_sort_is_not_repeated_in_links(self):
        data = self.client.get(self.url, {"format": "json"}).json()
        self.assertEqual(data["next_url"], f"{self.url}?page=2")
        self.assertNotIn('name="sort"', data["html"])

    def test_query_count_does_not_grow_with_reviews(self):
        def count(viewer):
            cache.clear()
            if viewer is None:
                self.client.logout()
            else:
                self.client.force_login(viewer)
            with CaptureQueriesContext(connection) as queries:
                response = self.client.get(self.url, {"sort": "rating_high"}, HTTP_ACCEPT_LANGUAGE="ru")
                self.assertEqual(response.status_code, 200)
            return len(queries)

        Review.objects.filter(user=self.me).delete()
        add_reviews(self.me, self.other, 100, 2)
        few = {label: count(viewer) for label, viewer in (("me", self.me), ("other", self.other), ("guest", None))}
        add_reviews(self.me, self.other, 200, 8)
        for label, viewer in (("me", self.me), ("other", self.other), ("guest", None)):
            with self.subTest(viewer=label):
                self.assertEqual(count(viewer), few[label])


class DeleteReturnTests(UserReviewsTestCase):
    def post(self, name, pk, **data):
        return self.client.post(reverse(name, args=[pk]), data)

    def test_review_returns_to_the_same_page_and_sort(self):
        review = self.review("Gone", "7")
        response = self.post("movies:delete_review", review.pk, source="user_reviews", author=self.me.username,
                             page="2", sort="rating_low")
        self.assertRedirects(response, f"{self.url}?page=2&sort=rating_low", fetch_redirect_response=False)
        self.assertFalse(Review.objects.filter(pk=review.pk).exists())

    def test_unknown_sort_returns_to_the_default_order(self):
        review = self.review("Gone", "7")
        response = self.post("movies:delete_review", review.pk, source="user_reviews", author=self.me.username,
                             page="1", sort="<script>")
        self.assertRedirects(response, f"{self.url}?page=1", fetch_redirect_response=False)

    def test_reply_on_someone_elses_page_returns_there_with_the_thread_open(self):
        theirs = self.review("Theirs", "8", "Text", user=self.other)
        reply = ReviewReply.objects.create(review=theirs, user=self.me, text="My reply")
        response = self.post("movies:delete_reply", reply.pk, source="user_reviews", author=self.other.username,
                             page="1", sort="old")
        self.assertRedirects(response, f"{reviews_url(self.other)}?page=1&sort=old&replies={theirs.pk}#review-{theirs.pk}",
                             fetch_redirect_response=False)

    def test_a_card_posted_by_the_old_my_reviews_page_returns_to_the_own_page(self):
        review = self.review("Gone", "7")
        response = self.post("movies:delete_review", review.pk, source="my_reviews", page="1", sort="old")
        self.assertRedirects(response, f"{self.url}?page=1&sort=old", fetch_redirect_response=False)

    def test_a_missing_or_malformed_author_falls_back_to_the_title_page(self):
        for author in ("", "a/b"):
            with self.subTest(author=author):
                review = self.review(f"Gone {author}", "7")
                response = self.post("movies:delete_review", review.pk, source="user_reviews", author=author, page="1")
                self.assertRedirects(response, reverse("movies:detail", args=[review.movie_id]),
                                     fetch_redirect_response=False)

    def test_cards_post_back_to_this_page(self):
        review = self.review("Written", "8", "Text")
        response = self.client.get(self.url, {"sort": "old"})
        self.assertContains(response, 'name="source" value="user_reviews"')
        self.assertContains(response, f'name="author" value="{self.me.username}"')
        self.assertContains(response, 'name="sort" value="old"')
        expected = escape(f"{self.url}?page=1&sort=old&replies={review.pk}#review-{review.pk}")
        self.assertContains(response, f'data-success-url="{expected}"')

    def test_page_past_the_end_shows_the_last_page(self):
        # After the last review of a page is deleted, the return address may point past the end.
        self.review("Only one", "7")
        response = self.client.get(self.url, {"page": 5})
        self.assertEqual(response.context["page_obj"].number, 1)


class EmptyStateAndLinksTests(UserReviewsTestCase):
    def test_empty_state(self):
        Review.objects.create(user=self.other, movie=Movie.objects.create(name="Not mine"), rating=8, text="x")
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "You have not reviewed anything yet")
        self.assertContains(response, f'href="{reverse("movies:catalog")}"')
        self.assertNotContains(response, "There are no reviews yet. Be the first to leave one!")
        self.assertNotContains(response, "my-reviews-sort")
        self.assertIsNone(response.context["feed_next_url"], "No next page: the Load more link stays hidden.")

    def test_header_menu_link(self):
        self.assertContains(self.client.get(reverse("core:home")), f'href="{self.url}"')
        self.client.logout()
        self.assertNotContains(self.client.get(reverse("core:home")), f'href="{self.url}"')


class ProfileCardTests(UserReviewsTestCase):
    def setUp(self):
        super().setUp()
        self.review("Written", "8", "Loved it")
        self.review("Rated", "6")
        self.review("Also written", "7", "Fine")

    def card(self, response) -> str:
        html = response.content.decode()
        start = html.index('<a class="profile-summary-card profile-summary-card--link"')
        return html[start:html.index("</a>", start)]

    def test_the_whole_card_links_to_the_page_with_the_number_it_lists(self):
        for label, viewer, expected in (("owner", self.me, 3), ("other", self.other, 2), ("guest", None, 2)):
            with self.subTest(viewer=label):
                if viewer is None:
                    self.client.logout()
                else:
                    self.client.force_login(viewer)
                card = self.card(self.client.get(reverse("profile", args=[self.me.username])))
                self.assertIn(f'href="{self.url}"', card)
                self.assertIn(f"<strong>{expected}</strong>", card)
                self.assertIn("Reviews", card)
                self.assertEqual(self.client.get(self.url).context["page_obj"].paginator.count, expected)

    def test_no_my_reviews_button_in_the_activity_block(self):
        response = self.client.get(reverse("profile", args=[self.me.username]))
        html = response.content.decode()
        activity = html[html.index('aria-labelledby="profile-activity-title"'):]
        activity = activity[:activity.index("</section>")]
        self.assertNotIn("My reviews", activity)
        self.assertNotIn(OLD_URL, html)


class TranslationTests(UserReviewsTestCase):
    ENGLISH = (
        "My reviews", "Sort reviews", "Newest", "Oldest", "Highest rating", "Lowest rating",
        "ratings without text included", "Only a rating, without review text.", "Add review text",
    )
    OTHERS_ENGLISH = ("Reviews by", "Sort reviews", "Newest", "Oldest", "Highest rating", "Lowest rating")
    EMPTY_ENGLISH = (
        "You have not reviewed anything yet", "Rate a title or write a review on its page",
        "Open the catalog", "Your reviews and ratings will be collected here",
    )

    def languages(self):
        return [code for code, _name in settings.LANGUAGES if code != "en"]

    def test_own_page_is_translated(self):
        for count in (1, 2, 5, 21):  # every plural form of ru/uk (1, 2-4, 5+, 21)
            Review.objects.filter(user=self.me).delete()
            for index in range(count - 1):
                self.review(f"Written {index}", "8", "Text")
            self.review("Rated", "6")
            for language in self.languages():
                with self.subTest(count=count, language=language):
                    html = self.client.get(self.url, HTTP_ACCEPT_LANGUAGE=language).content.decode()
                    strings = self.ENGLISH if count > 1 else [s for s in self.ENGLISH if s not in self.ENGLISH[1:6]]
                    for english in strings:
                        self.assertNotIn(english, html, f"{language}, {count} reviews: untranslated {english!r}")
                    self.assertIn(f"{count} ", html)

    def test_someone_elses_page_is_translated(self):
        self.client.force_login(self.other)
        for count in (1, 2, 5, 21):
            Review.objects.filter(user=self.me).delete()
            for index in range(count):
                self.review(f"Written {index}", "8", "Text")
            for language in self.languages():
                with self.subTest(count=count, language=language):
                    html = self.client.get(self.url, HTTP_ACCEPT_LANGUAGE=language).content.decode()
                    strings = self.OTHERS_ENGLISH if count > 1 else self.OTHERS_ENGLISH[:1]
                    for english in strings:
                        self.assertNotIn(english, html, f"{language}, {count} reviews: untranslated {english!r}")
                    self.assertNotIn(f"{count} review", html)
                    self.assertIn(self.me.username, html)

    def test_empty_states_are_translated(self):
        for language in self.languages():
            with self.subTest(language=language, page="own"):
                html = self.client.get(self.url, HTTP_ACCEPT_LANGUAGE=language).content.decode()
                for english in self.EMPTY_ENGLISH:
                    self.assertNotIn(english, html, f"{language}: untranslated {english!r}")
            with self.subTest(language=language, page="someone else's"):
                html = self.client.get(reviews_url(self.other), HTTP_ACCEPT_LANGUAGE=language).content.decode()
                for english in ("has not written any reviews yet", "Back to profile"):
                    self.assertNotIn(english, html, f"{language}: untranslated {english!r}")
