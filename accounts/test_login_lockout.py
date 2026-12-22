"""django-axes on the login form: 10 failures -> 15 minutes of lockout per IP and per username + IP."""

from datetime import timedelta

from axes.models import AccessAttempt
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

User = get_user_model()
URL = reverse("login")
ATTACKER = {"HTTP_CF_CONNECTING_IP": "203.0.113.66"}
OWNER = {"HTTP_CF_CONNECTING_IP": "198.51.100.20"}


class LoginLockoutTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="leader", email="leader@example.com", password="right-password")

    def login(self, password: str, username: str = "leader", **ip: str):
        return self.client.post(URL, {"username": username, "password": password}, **ip)

    def fail(self, times: int, username: str = "leader", **ip: str) -> list[int]:
        return [self.login("wrong-password", username, **ip).status_code for _ in range(times)]

    def test_right_password_logs_in(self):
        self.assertRedirects(self.login("right-password", **OWNER), "/", fetch_redirect_response=False)

    def test_tenth_failure_locks_this_ip_out_for_15_minutes(self):
        self.assertEqual(self.fail(9, **ATTACKER), [200] * 9)
        response = self.login("wrong-password", **ATTACKER)
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response["Retry-After"], "900")
        self.assertContains(response, "Sign-in is paused", status_code=429)
        self.assertContains(response, "Please try again in 15 minutes.", status_code=429)
        # Even the right password is refused from this IP now.
        self.assertEqual(self.login("right-password", **ATTACKER).status_code, 429)

    def test_ip_lock_counts_every_username(self):
        for number in range(10):
            self.login("wrong-password", username=f"guess-{number}", **ATTACKER)
        self.assertEqual(self.login("right-password", **ATTACKER).status_code, 429)

    def test_owner_still_logs_in_while_someone_else_guesses_their_password(self):
        self.fail(10, **ATTACKER)
        self.assertEqual(self.login("right-password", **OWNER).status_code, 302)

    def test_logging_into_another_account_does_not_reset_the_counter(self):
        User.objects.create_user(username="attacker", email="attacker@example.com", password="own-password")
        self.fail(9, **ATTACKER)
        self.assertEqual(self.login("own-password", username="attacker", **ATTACKER).status_code, 302)
        self.client.logout()
        self.assertEqual(self.login("wrong-password", **ATTACKER).status_code, 429)

    def test_lockout_page_is_translated(self):
        self.fail(9, **ATTACKER)
        response = self.client.post(URL, {"username": "leader", "password": "x"}, HTTP_ACCEPT_LANGUAGE="ru", **ATTACKER)
        self.assertContains(response, "Вход временно приостановлен", status_code=429)
        self.assertContains(response, "Попробуйте через 15 минут.", status_code=429)

    def test_expired_failures_wait_for_the_next_sign_in_and_are_then_deleted(self):
        """/privacy/ says: kept 15 minutes after the last failure, then deleted at anyone's next sign-in attempt."""
        self.fail(1, **ATTACKER)
        attempts = AccessAttempt.objects.filter(ip_address="203.0.113.66")
        attempts.update(attempt_time=timezone.now() - timedelta(minutes=16))
        # Nothing runs on a timer: until somebody signs in, the expired record stays.
        self.assertTrue(attempts.exists())
        self.login("right-password", **OWNER)
        self.assertFalse(attempts.exists())

    def test_failures_younger_than_15_minutes_are_kept(self):
        self.fail(1, **ATTACKER)
        attempts = AccessAttempt.objects.filter(ip_address="203.0.113.66")
        attempts.update(attempt_time=timezone.now() - timedelta(minutes=14))
        self.login("right-password", **OWNER)
        self.assertTrue(attempts.exists())
