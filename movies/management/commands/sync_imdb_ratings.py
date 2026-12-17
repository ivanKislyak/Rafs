import gzip
from pathlib import Path
import shutil
import tempfile
import urllib.request

from django.core.management.base import BaseCommand, CommandError

from movies.services.imdb_ratings import DATASET_RATING_URL, sync_imdb_ratings

DOWNLOAD_TIMEOUT = 60  # seconds without any data, not for the whole file


class Command(BaseCommand):
    help = "Fetch and update IMDb ratings and vote counts from title.ratings.tsv.gz"

    def add_arguments(self, parser):
        parser.add_argument('--file', type=Path, default=None)
        parser.add_argument('--dry-run', action="store_true", )

    def handle(self, *args, **options):
        file_path = options.get("file")
        dry_run = options["dry_run"]
        
        if file_path:
            path = Path(file_path)
            if not path.exists():
                raise CommandError(f"File not found: {path}")
            self._sync_from_path(path=path, dry_run=dry_run)
        else:
            with tempfile.NamedTemporaryFile(suffix=".tsv.gz") as tmp_file:
                self.stdout.write("Downloading a file...")
                with urllib.request.urlopen(DATASET_RATING_URL, timeout=DOWNLOAD_TIMEOUT) as response:
                    shutil.copyfileobj(response, tmp_file)
                tmp_file.flush()
                self._sync_from_path(path=Path(tmp_file.name), dry_run=dry_run)
    
    def _sync_from_path(self, path: Path, *, dry_run: bool):
        with gzip.open(path, mode="rt", encoding="utf-8", newline="") as f:
            stats = sync_imdb_ratings(f, dry_run=dry_run)
            mode = "The check is complete" if dry_run else "Import Complete"
            self.stdout.write(
                self.style.SUCCESS(
                    f"\n{mode} "
                    f"\nExamined Titles: {stats['examined']} "
                    f"\nMatched Titles: {stats['matched']} "
                    f"\nUpdated Titles: {stats['updated']} "
                    f"\nSkipped Titles: {stats['skipped']} "
                )
            )