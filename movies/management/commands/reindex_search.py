"""Rebuild search documents in place, batch by batch, while search keeps working.

A document is "not rebuilt yet" while its search_title is NULL (the column came in
migration 0061). Each batch replaces its documents in one transaction, so a reader
sees either the old document (found by full text, as before) or the new one (also
found by trigrams), never a gap. Interrupt at any moment and run the command again:
it picks up the documents that still have NULL.

After the NULL documents, objects that have no document at all (imported while the
index was not maintained) are indexed too.

Unlike rebuild_search_index, nothing is deleted up front and no transaction spans
the whole run.
"""

import json
import time

from django.contrib.contenttypes.models import ContentType
from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.db import connection
from django.db.models import Model

from accounts.models import User
from movies.models import GlobalSearchIndex, Movie, Playlist, Review
from movies.management.commands.import_popular_movies import interrupted_error, stopping_signals
from movies.movie_models import Person, Studio
from movies.services.search_index import REFRESHABLE_MODELS, refresh_documents

DOCUMENT_TYPES: dict[str, type[Model]] = {
    "movie": Movie,
    "person": Person,
    "studio": Studio,
    "user": User,
    "playlist": Playlist,
    "review": Review,
}
DEFAULT_BATCH_SIZE = 500


class Command(BaseCommand):
    help = (
        "Fill search_title and rebuild search documents in batches, resumable. "
        "Search keeps working during the run. PostgreSQL only."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument(
            "--batch-size", type=int, default=DEFAULT_BATCH_SIZE,
            help=f"Documents per transaction (default {DEFAULT_BATCH_SIZE}).",
        )
        parser.add_argument(
            "--types", default=",".join(DOCUMENT_TYPES),
            help="Comma-separated document types, in this order. Default: all.",
        )
        parser.add_argument(
            "--dry-run", action="store_true",
            help="Only count what would be rebuilt; write nothing.",
        )

    def handle(self, *args, **options) -> None:
        if connection.vendor != "postgresql":
            raise CommandError("reindex_search requires PostgreSQL.")
        batch_size = options["batch_size"]
        if batch_size < 1:
            raise CommandError("--batch-size must be positive.")
        names = [name.strip() for name in options["types"].split(",") if name.strip()]
        unknown = sorted(set(names) - set(DOCUMENT_TYPES))
        if unknown or not names:
            raise CommandError(f"Unknown types: {', '.join(unknown) or '(none)'}. Known: {', '.join(DOCUMENT_TYPES)}.")

        plan = [(name, DOCUMENT_TYPES[name], self.pending(DOCUMENT_TYPES[name]).count()) for name in names]
        for name, _model, pending in plan:
            batches = -(-pending // batch_size)
            self.stdout.write(f"{name}: {pending} documents to rebuild in {batches} batches of {batch_size}.")
        self.results: dict[str, dict[str, int]] = {}
        started = time.monotonic()
        if options["dry_run"]:
            self.stdout.write("Dry run: nothing written. Objects without any document are added after the rebuild.")
            self.summary("dry_run", started, {name: pending for name, _model, pending in plan})
            return

        with stopping_signals() as stopped:  # SIGTERM stops between batches like Ctrl+C.
            try:
                for name, model, pending in plan:
                    self.rebuild_type(name, model, pending, batch_size)
            except KeyboardInterrupt:
                self.summary("interrupted", started)
                raise interrupted_error(stopped, "Interrupted. Finished batches are saved; run the command again to continue.") from None
        self.stdout.write(self.style.SUCCESS("Search documents rebuilt."))
        self.summary("done", started)

    def summary(self, status: str, started: float, pending: dict[str, int] | None = None) -> None:
        """The last line, for a scheduler's log: what each type got, machine-readable."""
        data = {"status": status, "types": self.results, "minutes": round((time.monotonic() - started) / 60, 1)}
        if pending is not None:
            data["pending"] = pending
        self.stdout.write(json.dumps(data))

    @staticmethod
    def pending(model: type[Model]):
        content_type = ContentType.objects.get_for_model(model)
        return GlobalSearchIndex.objects.filter(content_type=content_type, search_title__isnull=True)

    def rebuild_type(self, name: str, model: type[Model], total: int, batch_size: int) -> None:
        pending = self.pending(model)
        done = removed = 0
        last_object_id = 0
        started = time.monotonic()
        while True:
            # Keyset paging: each batch starts after the previous one instead of
            # rescanning the rows already rebuilt.
            object_ids = list(
                pending.filter(object_id__gt=last_object_id)
                .order_by("object_id")
                .values_list("object_id", flat=True)[:batch_size]
            )
            if not object_ids:
                break
            refresh_documents(model, object_ids)
            rebuilt = list(
                GlobalSearchIndex.objects.filter(
                    content_type=ContentType.objects.get_for_model(model), object_id__in=object_ids,
                ).values_list("search_title", flat=True)
            )
            if any(title is None for title in rebuilt):
                raise CommandError(f"{name}: a rebuilt document still has no search_title; stopping.")
            removed += len(object_ids) - len(rebuilt)
            done += len(object_ids)
            last_object_id = object_ids[-1]
            self.report_progress(name, done, total, started)

        before = GlobalSearchIndex.objects.filter(content_type=ContentType.objects.get_for_model(model)).count()
        REFRESHABLE_MODELS[model]()
        after = GlobalSearchIndex.objects.filter(content_type=ContentType.objects.get_for_model(model)).count()
        self.results[name] = {"rebuilt": done, "removed": removed, "added": after - before}
        self.stdout.write(
            f"{name}: done, {done} rebuilt, {removed} removed as no longer searchable, "
            f"{after - before} added for objects that had no document."
        )

    def report_progress(self, name: str, done: int, total: int, started: float) -> None:
        elapsed = time.monotonic() - started
        rate = done / elapsed if elapsed else 0.0
        left = max(total - done, 0)
        eta = f"{left / rate / 60:.1f} min" if rate else "?"
        percent = done / total if total else 1.0
        self.stdout.write(f"{name}: {done}/{total} ({percent:.0%}), {rate:.0f}/s, ~{eta} left")
        self.stdout.flush()
