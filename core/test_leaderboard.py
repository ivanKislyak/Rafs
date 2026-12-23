"""Top users by frames (/leaders/).

Run with:
    python manage.py test core.test_leaderboard
"""
from datetime import timedelta

from django.conf import settings
from django.core.cache import cache
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone, translation

from accounts.models import User
from core.leaderboard import CACHE_SECONDS, TOP_SIZE

URL = reverse("core:leaderboard")


class LeaderboardTestCase(TestCase):
    longMessage = False

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        # A request leaves its language active in the thread: do not hand German to the next test.
        self.addCleanup(translation.deactivate)

    def user(self, name, frames, *, joined_days_ago=0, **fields):
        user = User.objects.create_user(username=name, email=f"{name}@rafs.test", **fields)
        user.user_frames = frames
        user.date_joined = timezone.now() - timedelta(days=joined_days_ago)
        user.save()  # recalculates the level
        return user

    def get(self, **headers):
        cache.clear()
        response = self.client.get(URL, **headers)
        self.assertEqual(response.status_code, 200)
        return response

    def table(self, response):
        return [(row["place"], row["username"]) for row in response.context["rows"]]


class WhoAndOrderTests(LeaderboardTestCase):
    def test_deleted_deactivated_and_frameless_users_are_left_out(self):
        self.user("active", 300)
        self.user("staff", 200, is_staff=True)
        self.user("admin", 100, is_staff=True, is_superuser=True)
        self.user("deactivated", 900, is_active=False)
        deleted = self.user("deleted", 800)
        deleted.delete()  # soft delete
        self.user("frameless", 0)
        self.assertEqual(self.table(self.get()), [(1, "active"), (2, "staff"), (3, "admin")])

    def test_ties_share_a_place_and_the_earlier_sign_up_comes_first(self):
        self.user("first", 500, joined_days_ago=1)
        self.user("tied_newer", 300, joined_days_ago=2)
        self.user("tied_older", 300, joined_days_ago=9)
        self.user("fourth", 100, joined_days_ago=30)
        self.assertEqual(self.table(self.get()), [(1, "first"), (2, "tied_older"), (2, "tied_newer"), (4, "fourth")])

    def test_the_top_has_fifty_rows(self):
        for n in range(TOP_SIZE + 5):
            self.user(f"user{n:02}", 1000 - n)
        rows = self.get().context["rows"]
        self.assertEqual(len(rows), TOP_SIZE)
        self.assertEqual((rows[-1]["place"], rows[-1]["username"]), (TOP_SIZE, f"user{TOP_SIZE - 1:02}"))

    def test_row_shows_place_avatar_name_level_and_frames(self):
        self.user("framer", 12500)  # level int(0.1 * sqrt(12500)) = 11
        response = self.get()
        self.assertContains(response, f'<a href="{reverse("profile", args=["framer"])}">', count=1)
        self.assertContains(response, '<span class="leaderboard-username">framer</span>', html=True)
        self.assertContains(response, '<td class="leaderboard-number leaderboard-level">11</td>', html=True)
        self.assertContains(response, '<span class="leaderboard-level-inline">Level 11</span>', html=True)
        self.assertContains(response, '<td class="leaderboard-number">12,500</td>', html=True)
        self.assertContains(response, "images/default_profile_img.png")

    def test_uploaded_avatar(self):
        user = self.user("pictured", 10)
        user.avatar_image.name = "users/avatars/pictured.png"
        user.save(update_fields=["avatar_image"])
        self.assertContains(self.get(), 'src="/media/users/avatars/pictured.png"')


class ViewerTests(LeaderboardTestCase):
    def test_viewer_in_the_top_is_marked_there(self):
        self.user("leader", 500)
        me = self.user("me", 300)
        self.client.force_login(me)
        response = self.get()
        self.assertContains(response, 'class="is-viewer" aria-current="true"', count=1)
        self.assertNotContains(response, "leaderboard-viewer")
        self.assertIsNone(response.context["viewer_row"])

    def test_viewer_outside_the_top_sees_their_place_under_it(self):
        for n in range(TOP_SIZE + 1):
            self.user(f"user{n:02}", 1000 - n)
        self.user("tied_with_me", 10)
        me = self.user("me", 10)
        self.user("below_me", 5)
        self.client.force_login(me)
        response = self.get()
        self.assertEqual(response.context["viewer_row"]["place"], TOP_SIZE + 2)  # 51 users have more frames
        self.assertContains(response, '<tbody class="leaderboard-viewer">')
        self.assertContains(response, f'<td class="leaderboard-place">{TOP_SIZE + 2}</td>', html=True)
        self.assertContains(response, 'class="is-viewer" aria-current="true"', count=1)

    def test_the_viewers_place_follows_their_current_frames(self):
        for n in range(TOP_SIZE + 3):
            self.user(f"user{n:02}", 1000 - n)
        me = self.user("me", 10)
        self.client.force_login(me)
        self.client.get(URL)  # the top is cached now
        User.objects.filter(username__in=["user00", "user01"]).update(user_frames=5)
        self.assertEqual(self.client.get(URL).context["viewer_row"]["place"], TOP_SIZE + 2)

    def test_viewer_without_frames_gets_no_place(self):
        self.user("leader", 500)
        me = self.user("me", 0)
        self.client.force_login(me)
        response = self.get()
        self.assertIsNone(response.context["viewer_row"])
        self.assertNotContains(response, "is-viewer")
        self.assertContains(response, "You have no frames yet. Rate a title to get a place.")

    def test_guest_is_invited_to_log_in(self):
        self.user("leader", 500)
        response = self.get()
        self.assertContains(response, f'href="{reverse("login")}?next={URL}"')
        self.assertContains(response, "to see your place.")
        self.assertIsNone(response.context["viewer_row"])


class EmptyStateTests(LeaderboardTestCase):
    def test_nobody_with_frames(self):
        self.user("frameless", 0)
        response = self.get()
        self.assertContains(response, "Nobody has earned frames yet")
        self.assertContains(response, f'href="{reverse("movies:catalog")}"')
        self.assertNotContains(response, '<table class="leaderboard"')

    def test_signed_in_without_frames_sees_only_the_empty_state(self):
        self.client.force_login(self.user("frameless", 0))
        response = self.get()
        self.assertContains(response, "Nobody has earned frames yet")
        self.assertNotContains(response, "You have no frames yet")


class CacheAndQueryTests(LeaderboardTestCase):
    def test_the_top_is_cached_for_five_minutes(self):
        self.assertEqual(CACHE_SECONDS, 300)
        self.user("first", 500)
        second = self.user("second", 300)
        self.get()
        second.user_frames = 900
        second.save()
        self.assertEqual(self.table(self.client.get(URL)), [(1, "first"), (2, "second")])
        self.assertEqual(self.table(self.get()), [(1, "second"), (2, "first")])

    def count_queries(self):
        cache.clear()
        with CaptureQueriesContext(connection) as queries:
            self.assertEqual(self.client.get(URL).status_code, 200)
        return len(queries)

    def assert_constant(self, viewer_frames, few_users, many_users):
        """Same viewer situation (in or outside the top) for a short and a full table."""
        if viewer_frames is not None:
            self.client.force_login(self.user("me", viewer_frames))
        for n in range(few_users):
            self.user(f"few{n}", 100 + n)
        few = self.count_queries()
        for n in range(many_users - few_users):
            self.user(f"many{n}", 200 + n)
        many = self.count_queries()
        self.assertEqual(many, few, f"{few} queries for {few_users} users, {many} for {many_users}")
        return self.client.get(URL).context

    def test_query_count_does_not_grow_for_a_guest(self):
        self.assert_constant(None, 5, TOP_SIZE + 10)

    def test_query_count_does_not_grow_for_a_viewer_in_the_top(self):
        context = self.assert_constant(10_000, 5, TOP_SIZE + 10)
        self.assertTrue(context["viewer_in_top"])

    def test_query_count_does_not_grow_for_a_viewer_outside_the_top(self):
        context = self.assert_constant(1, TOP_SIZE + 1, 3 * TOP_SIZE)
        self.assertIsNotNone(context["viewer_row"])

    def test_a_cached_top_costs_one_query_for_the_viewers_place(self):
        for n in range(TOP_SIZE + 2):
            self.user(f"user{n:02}", 1000 - n)
        me = self.user("me", 1)
        self.client.force_login(me)
        self.client.get(URL)
        with CaptureQueriesContext(connection) as queries:
            self.client.get(URL)
        user_queries = [q["sql"] for q in queries if 'FROM "accounts_user"' in q["sql"]]
        self.assertEqual(len(user_queries), 2, user_queries)  # the session's user and the COUNT of the place


class LinksTests(LeaderboardTestCase):
    def test_header_menu_link(self):
        self.assertContains(self.client.get(reverse("core:home")),
                            f'<a href="{URL}">Top users</a>', html=True)

    def test_profile_link_next_to_the_frames(self):
        user = self.user("someone", 100)
        response = self.client.get(reverse("profile", args=[user.username]))
        self.assertContains(response, f'<a class="profile-meta-link" href="{URL}">Top users</a>', html=True)

    def test_indexable(self):
        response = self.get()
        self.assertNotContains(response, "noindex")
        self.assertContains(response, '<link rel="canonical" href="https://rafs.app/leaders/">', html=True)


class TranslationTests(LeaderboardTestCase):
    ENGLISH = ("Top users", "Frames are earned", "The level grows", '">Place</th>', '">User</th>', ">You<",
               "The RAFS viewers with the most frames")

    def test_page_is_translated(self):
        self.user("leader", 500)
        me = self.user("me", 300)
        self.client.force_login(me)
        for language, _name in settings.LANGUAGES:
            if language == "en":
                continue
            with self.subTest(language=language):
                html = self.get(HTTP_ACCEPT_LANGUAGE=language).content.decode()
                for english in self.ENGLISH:
                    self.assertNotIn(english, html, f"{language}: untranslated {english!r}")

    def test_notes_and_empty_state_are_translated(self):
        frameless = self.user("frameless", 0)
        for language, _name in settings.LANGUAGES:
            if language == "en":
                continue
            with self.subTest(language=language, case="empty"):
                html = self.get(HTTP_ACCEPT_LANGUAGE=language).content.decode()
                for english in ("Nobody has earned frames yet", "Rate a title to be the first", "to see your place"):
                    self.assertNotIn(english, html, f"{language}: untranslated {english!r}")
        self.user("leader", 500)
        self.client.force_login(frameless)
        for language, _name in settings.LANGUAGES:
            if language == "en":
                continue
            with self.subTest(language=language, case="frameless viewer"):
                html = self.get(HTTP_ACCEPT_LANGUAGE=language).content.decode()
                self.assertNotIn("You have no frames yet", html, f"{language}: untranslated note")
