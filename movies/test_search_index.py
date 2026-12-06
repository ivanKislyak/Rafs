"""Rebuild checks use the isolated Django test database and no external APIs."""

from io import StringIO
from unittest import skipUnless
from unittest.mock import patch

from django.contrib.contenttypes.models import ContentType
from django.contrib.postgres.search import SearchQuery
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import DatabaseError, connection
from django.test import SimpleTestCase, TestCase

from accounts.models import User
from movies.models import GlobalSearchIndex, Movie, Playlist, Review
from movies.movie_models import Person, Studio


class RebuildDatabaseSupportTests(SimpleTestCase):
    def test_unsupported_database_fails_before_indexing(self):
        with patch("movies.management.commands.rebuild_search_index.connection") as database, patch(
            "movies.services.search_index.index_new_movies"
        ) as index_movies:
            database.vendor = "sqlite"
            with self.assertRaisesMessage(CommandError, "requires PostgreSQL"):
                call_command("rebuild_search_index", stdout=StringIO())
            index_movies.assert_not_called()


@skipUnless(connection.vendor == "postgresql", "Full-text rebuild requires PostgreSQL")
class RebuildSearchIndexTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username="previoususer", email="index@example.com")
        cls.movie = Movie.objects.create(name="previousmovie")
        cls.movie.set_current_language("en")
        cls.movie.wikidata_name = "previousmovie"
        cls.movie.save()
        cls.review = Review.objects.create(
            user=cls.user, movie=cls.movie, rating=8, text="previousreview",
        )
        cls.person = Person.objects.create(
            wikidata_id="CHECK_PERSON", _current_language="en", name="previousperson",
        )
        cls.studio = Studio.objects.create(
            wikidata_id="CHECK_STUDIO", _current_language="en", name="previousstudio",
        )
        for index, flags in enumerate([{"is_active": False}, {"is_deleted": True}]):
            user = User.objects.create_user(
                username=f"excludeduser{index}", email=f"excluded{index}@example.com", **flags,
            )
            Review.objects.create(user=user, movie=cls.movie, rating=7, text="Excluded review")
        for text in ["", " \t\n "]:
            movie = Movie.objects.create(name="Empty review movie")
            Review.objects.create(user=cls.user, movie=movie, rating=7, text=text)

    def rebuild(self):
        output = StringIO()
        call_command("rebuild_search_index", stdout=output)
        return output.getvalue()

    @staticmethod
    def source_snapshot():
        models = [User, Movie, Review, Person, Studio]
        models += [model._parler_meta.root_model for model in [Movie, Person, Studio]]
        return {model._meta.label: list(model.objects.order_by("pk").values()) for model in models}

    @staticmethod
    def document(instance):
        return GlobalSearchIndex.objects.filter(
            content_type=ContentType.objects.get_for_model(instance), object_id=instance.pk,
        )

    def test_initial_build_includes_all_five_types_and_only_eligible_records(self):
        before = self.source_snapshot()
        output = self.rebuild()
        expected = {
            (ContentType.objects.get_for_model(instance).pk, instance.pk)
            for instance in [*Movie.objects.all(), self.review, self.user, self.person, self.studio]
        }
        self.assertEqual(
            set(GlobalSearchIndex.objects.values_list("content_type_id", "object_id")), expected,
        )
        self.assertIn("7 current", output)
        self.assertIn("Movies: 3; reviews: 1; users: 1; persons: 1; studios: 1", output)
        self.assertEqual(self.source_snapshot(), before)

    def test_repeated_build_produces_same_documents_without_duplicates(self):
        self.rebuild()
        fields = ["content_type_id", "object_id", "search_vector"]
        before = list(GlobalSearchIndex.objects.order_by(*fields[:2]).values_list(*fields))
        self.rebuild()
        self.assertEqual(
            list(GlobalSearchIndex.objects.order_by(*fields[:2]).values_list(*fields)), before,
        )

    def test_changed_documents_are_rebuilt_for_every_type(self):
        self.rebuild()
        self.movie.name = self.movie.wikidata_name = "quasar"
        self.movie.save()
        self.review.text = "telescope"
        self.review.save()
        self.user.username = "novauser"
        self.user.save()
        self.person.name = "orion"
        self.person.save()
        self.studio.name = "compass"
        self.studio.save()
        sources = self.source_snapshot()

        self.rebuild()

        for instance, new_term, old_term in [
            (self.movie, "quasar", "previousmovie"),
            (self.review, "telescope", "previousreview"),
            (self.user, "novauser", "previoususer"),
            (self.person, "orion", "previousperson"),
            (self.studio, "compass", "previousstudio"),
        ]:
            with self.subTest(model=instance._meta.label):
                self.assertTrue(self.document(instance).filter(
                    search_vector=SearchQuery(new_term, config="english"),
                ).exists())
                self.assertFalse(self.document(instance).filter(
                    search_vector=SearchQuery(old_term, config="english"),
                ).exists())
        self.assertEqual(self.source_snapshot(), sources)

    def test_orphaned_document_is_removed(self):
        obsolete = Movie.objects.create(name="Obsolete movie")
        self.rebuild()
        document_pk = self.document(obsolete).get().pk
        obsolete.delete()
        self.assertTrue(GlobalSearchIndex.objects.filter(pk=document_pk).exists())

        self.rebuild()

        self.assertFalse(GlobalSearchIndex.objects.filter(pk=document_pk).exists())
        self.assertEqual(GlobalSearchIndex.objects.count(), 7)

    def test_newly_ineligible_users_and_reviews_are_removed(self):
        self.rebuild()
        self.user.is_active = False
        self.user.save()
        self.rebuild()
        self.assertFalse(self.document(self.user).exists())
        self.assertFalse(self.document(self.review).exists())

    def test_newly_empty_review_is_removed(self):
        self.rebuild()
        self.review.text = " \t\n "
        self.review.save()
        self.rebuild()
        self.assertFalse(self.document(self.review).exists())
        self.assertTrue(self.document(self.user).exists())

    def test_failure_restores_exact_previous_index_after_partial_build(self):
        self.rebuild()
        before = list(GlobalSearchIndex.objects.order_by("pk").values())
        self.movie.name = self.movie.wikidata_name = "changed before failed rebuild"
        self.movie.save()
        sources = self.source_snapshot()

        for error in [RuntimeError("fixture failure"), DatabaseError("fixture database failure")]:
            with self.subTest(error=type(error).__name__), patch(
                "movies.services.search_index.index_new_users", side_effect=error,
            ):
                output = StringIO()
                with self.assertRaisesMessage(CommandError, "previous index was preserved"):
                    call_command("rebuild_search_index", stdout=output)
                self.assertEqual(output.getvalue(), "")
                self.assertEqual(list(GlobalSearchIndex.objects.order_by("pk").values()), before)
                self.assertEqual(self.source_snapshot(), sources)

    def test_rebuild_indexes_only_public_playlists(self):
        public = Playlist.objects.create(owner=self.user, name="Rebuildpublic", is_public=True)
        private = Playlist.objects.create(owner=self.user, name="Rebuildprivate")
        GlobalSearchIndex.objects.filter(
            content_type=ContentType.objects.get_for_model(Playlist),
        ).delete()

        output = self.rebuild()

        self.assertIn("playlists: 1", output)
        self.assertTrue(self.document(public).filter(
            search_vector=SearchQuery("rebuildpublic", config="english"),
        ).exists())
        self.assertFalse(self.document(private).exists())


def _translate(instance, field_name, names):
    for language, value in names.items():
        instance.set_current_language(language)
        setattr(instance, field_name, value)
        instance.save()


@skipUnless(connection.vendor == "postgresql", "Full-text documents require PostgreSQL")
class SearchTitleTests(TestCase):
    """Every indexing path fills search_title; people and studios get popularity from their titles."""

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username="Кислый_Ёж", email="title@example.com")
        cls.movie = Movie.objects.create(name="Leon plain", year=1994, tmdb_popularity=21.0)
        _translate(cls.movie, "wikidata_name", {
            "en": "Léon: The Professional", "ru": "Леон", "uk": "Леон-кілер", "kk": "Леон (фильм)",
        })
        cls.other = Movie.objects.create(name="Other", tmdb_popularity=4.0)
        cls.person = Person.objects.create(wikidata_id="TITLE_PERSON", _current_language="en", name="Jean Reno")
        _translate(cls.person, "name", {"ru": "Жан Рено", "uk": "Жан Рено"})
        cls.studio = Studio.objects.create(wikidata_id="TITLE_STUDIO", _current_language="en", name="Gaumont")
        _translate(cls.studio, "name", {"ru": "Гомон"})
        cls.movie.actors.add(cls.person)
        cls.other.actors.add(cls.person)
        cls.other.director.add(cls.person)
        cls.movie.studio.add(cls.studio)
        cls.review = Review.objects.create(user=cls.user, movie=cls.movie, rating=9, text="Отличный фильм")
        cls.playlist = Playlist.objects.create(owner=cls.user, name="Лучшее  за 90-е!", is_public=True)

    def setUp(self):
        call_command("rebuild_search_index", stdout=StringIO())

    @staticmethod
    def document(instance):
        return GlobalSearchIndex.objects.get(
            content_type=ContentType.objects.get_for_model(instance), object_id=instance.pk,
        )

    def test_every_document_type_gets_a_normalized_search_title(self):
        self.assertEqual(
            self.document(self.movie).search_title.split("\n"),
            ["leon plain", "leon the professional", "леон", "леон кілер", "леон фильм"],
        )
        self.assertEqual(self.document(self.person).search_title.split("\n"), ["jean reno", "жан рено"])
        self.assertEqual(self.document(self.studio).search_title.split("\n"), ["gaumont", "гомон"])
        self.assertEqual(self.document(self.user).search_title, "кислый еж")
        self.assertEqual(self.document(self.playlist).search_title, "лучшее за 90 е")
        # Reviews are found by full text only.
        self.assertEqual(self.document(self.review).search_title, "")
        self.assertFalse(GlobalSearchIndex.objects.filter(search_title__isnull=True).exists())

    def test_ukrainian_and_kazakh_titles_and_russian_names_are_in_the_vector(self):
        for instance, word in [(self.movie, "кілер"), (self.person, "рено"), (self.studio, "гомон")]:
            with self.subTest(word=word):
                document = GlobalSearchIndex.objects.filter(pk=self.document(instance).pk)
                self.assertTrue(document.filter(search_vector=SearchQuery(word, config="simple")).exists())

    def test_people_and_studios_sum_the_popularity_of_their_titles(self):
        # Actor in both titles and director of "Other", which counts once per role.
        self.assertEqual(self.document(self.person).tmdb_popularity, 21.0 + 4.0 + 4.0)
        self.assertEqual(self.document(self.studio).tmdb_popularity, 21.0)
        self.assertEqual(self.document(self.movie).tmdb_popularity, 21.0)

    def test_playlist_signal_keeps_the_title_in_step(self):
        self.playlist.name = "Новое имя"
        self.playlist.save()
        self.assertEqual(self.document(self.playlist).search_title, "новое имя")


@skipUnless(connection.vendor == "postgresql", "Full-text documents require PostgreSQL")
class ReindexSearchCommandTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username="reindexuser", email="reindex@example.com")
        cls.movies = [Movie.objects.create(name=f"Reindex movie {index}") for index in range(5)]
        cls.person = Person.objects.create(wikidata_id="REINDEX_PERSON", _current_language="en", name="Reindex person")

    def setUp(self):
        call_command("rebuild_search_index", stdout=StringIO())
        # The state right after migration 0061: documents exist, search_title is NULL.
        GlobalSearchIndex.objects.update(search_title=None)

    @staticmethod
    def run_command(*args):
        output = StringIO()
        call_command("reindex_search", *args, stdout=output)
        return output.getvalue()

    def pending(self):
        return GlobalSearchIndex.objects.filter(search_title__isnull=True)

    def test_dry_run_only_counts(self):
        before = list(GlobalSearchIndex.objects.order_by("pk").values())
        output = self.run_command("--dry-run", "--batch-size=2")
        self.assertIn("movie: 5 documents to rebuild in 3 batches of 2.", output)
        self.assertIn("person: 1 documents to rebuild in 1 batches of 2.", output)
        self.assertIn("Dry run: nothing written.", output)
        self.assertEqual(list(GlobalSearchIndex.objects.order_by("pk").values()), before)

    def test_rebuilds_every_document_in_batches_with_progress(self):
        total = GlobalSearchIndex.objects.count()
        output = self.run_command("--batch-size=2")
        self.assertFalse(self.pending().exists())
        self.assertEqual(GlobalSearchIndex.objects.count(), total)
        self.assertIn("movie: 2/5 (40%)", output)
        self.assertIn("movie: 5/5 (100%)", output)
        self.assertIn("Search documents rebuilt.", output)
        self.assertEqual(
            GlobalSearchIndex.objects.get(
                content_type=ContentType.objects.get_for_model(Movie), object_id=self.movies[0].pk,
            ).search_title,
            "reindex movie 0",
        )

    def test_interrupted_run_continues_where_it_stopped(self):
        from movies.management.commands import reindex_search

        real_refresh = reindex_search.refresh_documents
        calls = []

        def refresh_then_stop(model, object_ids):
            calls.append(list(object_ids))
            if len(calls) == 2:
                raise KeyboardInterrupt
            real_refresh(model, object_ids)

        with patch.object(reindex_search, "refresh_documents", side_effect=refresh_then_stop):
            with self.assertRaisesMessage(CommandError, "run the command again to continue"):
                self.run_command("--batch-size=2", "--types=movie")
        movie_type = ContentType.objects.get_for_model(Movie)
        self.assertEqual(self.pending().filter(content_type=movie_type).count(), 3)

        output = self.run_command("--batch-size=2", "--types=movie")
        self.assertIn("movie: 3 documents to rebuild in 2 batches of 2.", output)
        self.assertFalse(self.pending().filter(content_type=movie_type).exists())
        self.assertTrue(self.pending().exists(), "Types outside --types stay untouched")

    def test_stale_documents_go_and_missing_ones_are_added(self):
        movie_type = ContentType.objects.get_for_model(Movie)
        stale = self.movies[0]
        stale_pk = stale.pk
        stale.delete()
        missing = self.movies[1]
        GlobalSearchIndex.objects.filter(content_type=movie_type, object_id=missing.pk).delete()

        output = self.run_command("--types=movie")

        self.assertIn("movie: done, 4 rebuilt, 1 removed as no longer searchable, 1 added", output)
        self.assertFalse(GlobalSearchIndex.objects.filter(content_type=movie_type, object_id=stale_pk).exists())
        self.assertTrue(GlobalSearchIndex.objects.filter(
            content_type=movie_type, object_id=missing.pk, search_title__isnull=False,
        ).exists())

    def test_rejects_unknown_types_and_bad_batch_size(self):
        with self.assertRaisesMessage(CommandError, "Unknown types: country"):
            self.run_command("--types=movie,country")
        with self.assertRaisesMessage(CommandError, "--batch-size must be positive"):
            self.run_command("--batch-size=0")


class ReindexDatabaseSupportTests(SimpleTestCase):
    def test_unsupported_database_fails_before_reading(self):
        with patch("movies.management.commands.reindex_search.connection") as database:
            database.vendor = "sqlite"
            with self.assertRaisesMessage(CommandError, "requires PostgreSQL"):
                call_command("reindex_search", stdout=StringIO())
