import json
import signal
import smtplib
import tempfile
from unittest import skipUnless
from unittest.mock import MagicMock, patch

from celery.exceptions import SoftTimeLimitExceeded
from django.core import mail
from django.core.management import CommandError
from django.db import connection
from django.test import TestCase, TransactionTestCase, override_settings

from movies.management.commands import import_animation as animation
from movies.models import Movie
from movies.tasks import IMPORT_HARD_LIMIT, IMPORT_SOFT_LIMIT, import_counts, import_daily
from movies.test_import_catalogue import FixtureAPI, ImportFixtures


def _create_movie(label: str = "Test Title") -> Movie:
    return Movie.objects.create(name=label)


@override_settings(
    FEEDBACK_EMAIL="hello@rafs.app",
    DEFAULT_FROM_EMAIL="RAFS <noreply@rafs.app>",
)
class ImportDailyTaskTests(TestCase):
    @patch("movies.tasks.call_command")
    def test_import_daily_success_with_new_titles(self, mock_call_command: MagicMock):
        _create_movie("Existing Movie")

        def side_effect(command: str, **flags):
            if command == "import_series":
                _create_movie("New Series")
            elif command == "import_all_movies":
                _create_movie("New Movie 1")
                _create_movie("New Movie 2")

        mock_call_command.side_effect = side_effect

        import_daily()

        self.assertEqual(mock_call_command.call_count, 5)
        self.assertEqual(
            mock_call_command.call_args_list[0].args,
            ("import_series",),
        )
        self.assertEqual(
            mock_call_command.call_args_list[0].kwargs,
            {"recent_days": 7},
        )
        self.assertEqual(
            mock_call_command.call_args_list[1].args,
            ("import_all_movies",),
        )
        self.assertEqual(
            mock_call_command.call_args_list[1].kwargs,
            {"recent_days": 7},
        )
        self.assertEqual(
            mock_call_command.call_args_list[2].args,
            ("reindex_search",),
        )
        self.assertEqual(
            mock_call_command.call_args_list[2].kwargs,
            {"types": "movie,person,studio"},
        )

        self.assertEqual(len(mail.outbox), 1)
        sent = mail.outbox[0]
        self.assertEqual(sent.to, ["hello@rafs.app"])
        self.assertEqual(sent.from_email, "RAFS <noreply@rafs.app>")
        self.assertEqual(sent.subject, "[RAFS] Daily Import OK: +3 titles (total 4)")

        self.assertIn("Before: 1", sent.body)
        self.assertIn("After:  4", sent.body)
        self.assertIn("Added:  +3", sent.body)
        self.assertIn("[OK] import_series", sent.body)
        self.assertIn("[OK] import_all_movies", sent.body)
        self.assertIn("[OK] reindex_search", sent.body)

        self.assertIn("[OK] sync_imdb_ratings", sent.body)
        self.assertIn("[OK] recalculate_rank_scores", sent.body)

    @patch("movies.tasks.call_command")
    def test_import_daily_success_no_new_titles(self, mock_call_command: MagicMock):
        _create_movie("Existing Movie")

        import_daily()

        self.assertEqual(mock_call_command.call_count, 5)
        self.assertEqual(len(mail.outbox), 1)

        sent = mail.outbox[0]
        self.assertEqual(
            sent.subject,
            "[RAFS] Daily Import OK: no new titles (total 1)",
        )
        self.assertIn("Before: 1", sent.body)
        self.assertIn("After:  1", sent.body)
        self.assertIn("Added:  +0", sent.body)

    @patch("movies.tasks.logger")
    @patch("movies.tasks.call_command")
    def test_import_daily_continues_and_reports_when_commands_fail(
        self,
        mock_call_command: MagicMock,
        mock_logger: MagicMock,
    ):
        def side_effect(command: str, **flags):
            if command == "import_series":
                raise RuntimeError("TMDB timeout")
            if command == "import_all_movies":
                _create_movie("Recovered Movie")

        mock_call_command.side_effect = side_effect

        import_daily()

        # Subsequent commands must still run even after an earlier failure.
        self.assertEqual(mock_call_command.call_count, 5)
        mock_logger.exception.assert_called_once_with(
            "Command %s failed",
            "import_series",
        )

        self.assertEqual(len(mail.outbox), 1)
        sent = mail.outbox[0]
        self.assertEqual(
            sent.subject,
            "[RAFS] Daily Import FAILED (import_series): +1 titles (total 1)",
        )
        self.assertIn("[FAILED] import_series", sent.body)
        self.assertIn("RuntimeError: TMDB timeout", sent.body)
        self.assertIn("[OK] import_all_movies", sent.body)
        self.assertIn("[OK] reindex_search", sent.body)

    def run_with(self, mock_call_command: MagicMock, **errors: Exception) -> tuple[list[str], mail.EmailMessage]:
        """Runs the task with the given error per command; returns the commands called and the report."""
        def side_effect(command: str, **flags):
            if command in errors:
                raise errors[command]

        mock_call_command.side_effect = side_effect
        import_daily()
        self.assertEqual(len(mail.outbox), 1)
        return [call.args[0] for call in mock_call_command.call_args_list], mail.outbox[0]

    def test_hard_limit_leaves_time_for_the_report(self):
        self.assertEqual((import_daily.soft_time_limit, import_daily.time_limit), (5400, 5700))
        self.assertGreater(IMPORT_HARD_LIMIT, IMPORT_SOFT_LIMIT)

    @patch("movies.tasks.call_command")
    def test_soft_time_limit_stops_the_chain_and_sends_the_report(self, mock_call_command: MagicMock):
        called, sent = self.run_with(mock_call_command, import_series=SoftTimeLimitExceeded())

        self.assertEqual(called, ["import_series"])
        self.assertIn("FAILED (import_series)", sent.subject)
        self.assertIn("[INTERRUPTED] import_series", sent.body)
        self.assertIn("[SKIPPED] import_all_movies", sent.body)
        self.assertIn("[SKIPPED] reindex_search", sent.body)

    @patch("movies.tasks.call_command")
    def test_soft_time_limit_wrapped_by_the_importer_stops_the_chain(self, mock_call_command: MagicMock):
        error = CommandError("failed: SoftTimeLimitExceeded")
        with patch("movies.tasks.IMPORT_SOFT_LIMIT", 0):
            called, sent = self.run_with(mock_call_command, import_series=error)

        self.assertEqual(called, ["import_series"])
        self.assertIn("[INTERRUPTED] import_series", sent.body)

    @patch("movies.tasks.call_command")
    def test_stop_signal_stops_the_chain(self, mock_call_command: MagicMock):
        for returncode in (130, 143):
            with self.subTest(returncode=returncode):
                mail.outbox.clear()
                mock_call_command.reset_mock()
                error = CommandError("interrupted", returncode=returncode)
                called, sent = self.run_with(mock_call_command, import_all_movies=error)

                self.assertEqual(called, ["import_series", "import_all_movies"])
                self.assertIn("[INTERRUPTED] import_all_movies", sent.body)
                self.assertIn("[SKIPPED] reindex_search", sent.body)

    @patch("movies.tasks.call_command")
    def test_busy_lock_skips_imports_but_reindexes(self, mock_call_command: MagicMock):
        for message in ("Другой импорт RAFS уже работает с этой PostgreSQL.", "Импорт с этим state-dir уже запущен."):
            with self.subTest(message=message):
                mail.outbox.clear()
                mock_call_command.reset_mock()
                called, sent = self.run_with(mock_call_command, import_series=CommandError(message))

                self.assertEqual(called, ["import_series", "reindex_search", "sync_imdb_ratings", "recalculate_rank_scores"])
                self.assertIn("FAILED (import_series)", sent.subject)
                self.assertIn("[BUSY] import_series", sent.body)
                self.assertIn("[SKIPPED] import_all_movies", sent.body)
                self.assertIn("[OK] reindex_search", sent.body)

    @patch("movies.tasks.call_command")
    def test_report_shows_counts_from_the_last_json_line(self, mock_call_command: MagicMock):
        def side_effect(command: str, **flags):
            print("progress line")
            if command == "import_series":
                print(json.dumps({"status": "done", "run": {"created": 3, "skipped": 12}}))
            elif command == "import_all_movies":
                print("not json")
            else:
                print(json.dumps({"status": "done", "types": {}}))

        mock_call_command.side_effect = side_effect
        import_daily()

        steps = mail.outbox[0].body.split("Steps:\n")[1].splitlines()
        self.assertRegex(steps[0], r"^  \[OK\] import_series \(\d+\.\ds\), created=3, skipped=12$")
        self.assertRegex(steps[1], r"^  \[OK\] import_all_movies \(\d+\.\ds\)$")
        self.assertRegex(steps[2], r"^  \[OK\] reindex_search \(\d+\.\ds\)$")

    def test_import_counts_ignores_unexpected_output(self):
        for output in ("", "\n", "text", "[1, 2]", "5", "null", '{"run": null}', '{"run": 1}'):
            with self.subTest(output=output):
                self.assertEqual(import_counts(output), "")
        # A counter that never grew is absent from the summary.
        self.assertEqual(import_counts('{"run": {"created": 2}}\n'), ", created=2, skipped=0")

    @patch("movies.tasks.logger")
    @patch("movies.tasks.EmailMessage.send", side_effect=smtplib.SMTPServerDisconnected("down"))
    @patch("movies.tasks.call_command")
    def test_mail_failure_is_logged_and_does_not_fail_the_task(
        self,
        mock_call_command: MagicMock,
        mock_send: MagicMock,
        mock_logger: MagicMock,
    ):
        import_daily()

        mock_send.assert_called_once_with()
        mock_logger.exception.assert_called_once_with("Daily import report was not sent")


@skipUnless(connection.vendor == "postgresql", "The importers require PostgreSQL")
class ImportDailyRealCommandTests(ImportFixtures, TransactionTestCase):
    """The real import_series: it catches SoftTimeLimitExceeded itself, and the limit may cut a query halfway."""

    def test_soft_limit_in_the_middle_of_a_query_still_sends_the_report(self):
        def interrupt(number, frame):
            raise SoftTimeLimitExceeded()

        def slow_query(command):
            signal.setitimer(signal.ITIMER_REAL, 0.3)
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_sleep(5)")

        previous = signal.signal(signal.SIGALRM, interrupt)
        self.addCleanup(signal.signal, signal.SIGALRM, previous)
        self.addCleanup(signal.setitimer, signal.ITIMER_REAL, 0)

        with tempfile.TemporaryDirectory() as directory, override_settings(BASE_DIR=directory), \
                patch.dict("os.environ", {"TMDB_READ_TOKEN": "fixture-token", "TMDB_API_KEY": ""}), \
                patch.object(animation, "AnimeAPI", FixtureAPI), \
                patch("movies.services.catalogue_import.CatalogueCommand.run_campaign", slow_query), \
                patch("movies.tasks.IMPORT_SOFT_LIMIT", 5):
            import_daily()

        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("[INTERRUPTED] import_series", mail.outbox[0].body)
        self.assertIn("created=0, skipped=0", mail.outbox[0].body)
        self.assertIn("[SKIPPED] reindex_search", mail.outbox[0].body)
