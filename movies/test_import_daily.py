from unittest.mock import MagicMock, patch

from django.core import mail
from django.test import TestCase, override_settings

from movies.models import Movie
from movies.tasks import import_daily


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

        self.assertEqual(mock_call_command.call_count, 3)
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

    @patch("movies.tasks.call_command")
    def test_import_daily_success_no_new_titles(self, mock_call_command: MagicMock):
        _create_movie("Existing Movie")

        import_daily()

        self.assertEqual(mock_call_command.call_count, 3)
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
        self.assertEqual(mock_call_command.call_count, 3)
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