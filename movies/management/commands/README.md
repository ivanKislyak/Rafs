# Management commands

Every command of the project, including those in `accounts` and `core`. Read the
table and the notes under it before running anything against a database with real
data. All commands run from the project root: `python manage.py <command>`.

## Before you run anything

- **These lose data for good:** `erase_user --apply`, `import_movies`,
  `sync_wikidata_movie`. The last two are obsolete; do not run them.
- `optimize_media` replaces image files with smaller, lossy ones. Originals
  survive only in `--backup-dir`.
- `rebuild_search_index`, `recalculate_rank_scores`, `import_movies` and
  `sync_wikidata_movie` have no preview: they write as soon as they start.
- `--dry-run` never changes the Django database, but it is not free: importers
  still call TMDB and Wikidata and save their cache, candidates and skipped rows
  in the state directory.
- Importers take a shared PostgreSQL lock. A second one stops at once with
  "Другой импорт RAFS уже работает с этой PostgreSQL."; it does not wait.

## All commands

"Writes" means the Django database, without `--dry-run`. "Network" means outside
sites. "Interrupt" means `Ctrl+C`.

| Command | What it does | Writes | Network | `--dry-run` | Interrupt | Guide |
|---|---|---|---|---|---|---|
| `import_series` | Whole TV and mini-series from TMDB, checked against Wikidata | Yes; adds titles, fills empty fields only | Yes | Yes | Safe; the same command resumes | [guide](README_import_series.md) |
| `import_all_movies` | Films of all countries and genres; meant for `--recent-days` | Yes; adds titles, fills empty fields only | Yes | Yes | Safe; the same command resumes | [guide](README_import_all_movies.md) |
| `import_country_movies` | Films produced in RU, UA or KZ | Yes; adds titles, fills empty fields only | Yes | Yes | Safe; the same command resumes | [guide](README_import_country_movies.md) |
| `import_animation` | Animated films and series | Yes; adds titles, fills empty fields only | Yes | Yes | Safe; the same command resumes | [guide](README_import_animation.md) |
| `import_anime` | Anime films and series | Yes; adds titles, fills empty fields only | Yes | Yes | Safe; the same command resumes | [guide](README_import_anime.md) |
| `import_popular_movies` | Popular films, and posters for titles without one | Yes; adds titles, fills empty fields only | Yes | Yes | Safe; the same command resumes | [guide](README_import_popular_movies.md) |
| `fill_collections` | TMDB IDs and title series ("Other parts") | Yes; also removes missing parts the source dropped | Yes | Yes | Safe; the same command resumes | [guide](README_fill_collections.md) |
| `fill_universes` | "From the same universe" groups | Yes; also deletes its own outdated groups | Yes | Yes | Safe; the same command resumes | [guide](README_fill_universes.md) |
| `fill_person_photos` | People's portraits and TMDB IDs | Yes | Yes | Yes | Safe; the same command resumes | [guide](README_fill_person_photos.md) |
| `fill_wikidata_translations` | Missing names of people, studios, genres, countries and types | Yes, fills empty names only | Yes | Yes | Safe; a rerun fills the rest | [below](#fill_wikidata_translations) |
| `link_legacy_tmdb` | TMDB IDs for titles that have none | Only with `--apply` | Yes | No; a report is the default | Safe; the report is written only at the end | [guide](README_link_legacy_tmdb.md) |
| `backfill_tmdb_popularity` | Popularity from TMDB's daily export files | Yes | Only with `--resolve-missing` | Yes | Safe; continue with `--after-pk` | [guide](README_backfill_tmdb_popularity.md) |
| `sync_imdb_ratings` | IMDb ratings and vote counts | Yes, overwrites both fields | Yes, unless `--file` | Yes | Safe; one transaction | [below](#sync_imdb_ratings) |
| `recalculate_rank_scores` | `rank_score`, the order of the catalogue | Yes, overwrites the field | No | No | Safe; one transaction | [below](#recalculate_rank_scores) |
| `reindex_search` | Adds missing search documents | Yes, search index only | No | Yes | Safe; the same command resumes | [below](#reindex_search-or-rebuild_search_index) |
| `rebuild_search_index` | Builds the whole search index again | Yes, search index only | No | No | Safe; the old index stays | [below](#reindex_search-or-rebuild_search_index) |
| `optimize_media` | Shrinks stored avatars and movie covers | Yes, file names; also the files | No | Yes | **No**; a file can be lost from `media/` | [below](#optimize_media) |
| `erase_user` | Erases an account and all its data | **Only with `--apply`; irreversible** | No | No; a list is the default | Safe until the deletion commits | [guide](../../../accounts/management/commands/README_erase_user.md) |
| `check_wikidata` | Queues a Celery task that logs one title's name | No | Yes, in the worker | No | Safe | [below](#check_wikidata) |
| `import_movies` | **Obsolete.** Loads `movies/movies.json` | **Yes, overwrites** | No | No | Leaves part of the list loaded | [below](#import_movies-obsolete) |
| `sync_wikidata_movie` | **Obsolete.** Loads one title from Wikidata | **Yes, overwrites and damages the name** | Yes | No | Safe | [below](#sync_wikidata_movie-obsolete) |

What the commands need:

- **PostgreSQL:** `reindex_search`, `rebuild_search_index`, `import_animation`,
  `import_series`, `import_country_movies`, `import_all_movies`.
- **`TMDB_READ_TOKEN` or `TMDB_API_KEY` in `.env`:** every `import_*` except
  `import_movies`, plus `fill_collections`, `fill_person_photos`,
  `link_legacy_tmdb` and `backfill_tmdb_popularity --resolve-missing`.
- **A Celery broker and a running worker:** `check_wikidata`.

`fill_universes --help` currently fails with a `TypeError` (a `%` in the help
text of one option). The command itself is not affected; its options are in
[its guide](README_fill_universes.md) and at the top of its code.

## The scheduled import (`import_daily`)

`import_daily` is a Celery task in [`movies/tasks.py`](../../tasks.py), not a
command. Despite the name, Celery Beat starts it at **22:32 Asia/Almaty on days
1, 4, 7, … 31 of each month** (`CELERY_BEAT_SCHEDULE` in
[`config/settings.py`](../../../config/settings.py)). It runs, in this order:

1. `import_series --recent-days 7`
2. `import_all_movies --recent-days 7`
3. `reindex_search --types movie,person,studio`
4. `sync_imdb_ratings`
5. `recalculate_rank_scores` (after the ratings, because it uses them)

Then it emails a report: the number of titles before and after, and one line per
step with its status.

| Status | When | What happens next |
|---|---|---|
| `OK` | The step finished | The next step runs |
| `FAILED` | The step raised an error | The next step still runs |
| `BUSY` | Another importer holds the lock | The other `import_*` steps are skipped; steps 3–5 run |
| `INTERRUPTED` | The 90-minute limit, `SIGTERM` or `Ctrl+C` | All later steps are skipped |
| `SKIPPED` | See the two rows above | – |

- Nothing is retried before the next scheduled date. Each run looks 7 days back,
  so the next one covers a single missed run. After a longer break, run the steps
  by hand with a larger `--recent-days`.
- At 95 minutes Celery kills the task, and no report is sent.
- If the email cannot be sent, the error is only in the Celery log.
- The chain does not index new users and reviews. Run `reindex_search` for them.

To repeat the chain by hand, run the five commands above in the same order. The
imports reuse the scheduled runs' state directories.

## `reindex_search` or `rebuild_search_index`

Both need PostgreSQL, use no network and change only the search index. Search
keeps working with the old documents during either run.

| | `reindex_search` | `rebuild_search_index` |
|---|---|---|
| Processes | Objects with no document, and documents whose `search_title` is empty (`NULL`) | Everything |
| Changed names, descriptions, translations | **Not picked up** | Picked up |
| Documents of deleted objects | Stay (except playlists) | Removed |
| Transactions | One per batch | One for the whole run |
| Interrupted | Finished batches stay | Everything rolls back to the old index |
| `--dry-run` | Yes | No |

**Use `reindex_search`** when something new cannot be found: new users and
reviews, or titles whose indexing failed. It is the usual choice.

```bash
python manage.py reindex_search --dry-run
python manage.py reindex_search                          # all six types
python manage.py reindex_search --types user,review
```

The dry run counts only documents with an empty `search_title`, not objects that
have no document. Other options: `--batch-size` (500). The last output line is a
JSON summary.

**Use `rebuild_search_index`** when existing documents are out of date: after
editing titles or reviews, after `fill_wikidata_translations`, after deleting
records, or when the indexing code changes. Do not run it during an import: both
change the same documents.

```bash
python manage.py rebuild_search_index
```

Importers and the staff import index the titles they save, and playlists update
themselves, so neither command is needed after those.

## `fill_wikidata_translations`

Fills missing names of people, studios, genres, countries and types of work from
Wikidata labels. Existing names are never replaced, and a missing language is not
filled from English.

```bash
python manage.py fill_wikidata_translations --model genre --languages ru,kk --dry-run
python manage.py fill_wikidata_translations --model genre --languages ru,kk
```

- `--model`: `all` (default), `type_of_work`, `genre`, `country`, `studio`,
  `person`. `--limit` applies to each of them separately.
- It does not retry: the first network error stops it. Run it again; names that
  are already saved are kept.
- It does not take the importers' lock, so do not run it during an import.
- Search does not see the new names until `rebuild_search_index`.

## `sync_imdb_ratings`

Downloads IMDb's `title.ratings.tsv.gz` and updates `imdb_rating` and
`imdb_votes` of titles with an IMDb ID. Titles missing from the file keep their
values.

```bash
python manage.py sync_imdb_ratings --dry-run     # still downloads the file
python manage.py sync_imdb_ratings
python manage.py sync_imdb_ratings --file title.ratings.tsv.gz
```

Run `recalculate_rank_scores` afterwards: the catalogue order depends on it.

## `recalculate_rank_scores`

Recalculates `rank_score` of every title from RAFS reviews and IMDb ratings
([`movies/services/ranking.py`](../../services/ranking.py)). It has no options.
The score is always computed from scratch, so repeating it is harmless.

```bash
python manage.py recalculate_rank_scores
```

## `optimize_media`

Shrinks stored avatars (to WebP) and uploaded movie covers (to JPEG). Files that
would lose less than 10% are left alone. It refuses to start without `--dry-run`
or `--backup-dir`.

```bash
python manage.py optimize_media --dry-run
python manage.py optimize_media --backup-dir ../media-originals
```

- Use a new, empty backup directory for each run: files with the same name are
  overwritten, so a second run could replace an original with a smaller copy.
- Keep it outside `media/`, which is public.
- Do not interrupt it. When a file keeps its name, the old one is deleted before
  the new one is saved. If that happens, copy the file back from the backup.

## `check_wikidata`

A check that Celery works. It queues a task that asks Wikidata for one title and
writes its name to the **worker's** log. It changes nothing.

```bash
python manage.py check_wikidata Q172241
```

## `import_movies` (obsolete)

Do not run it. It loads the 135 titles of `movies/movies.json`, an early sample
list, matching by exact name and year. For a title that already exists it
replaces the rating and description and **clears the uploaded cover**, because
the file has no `cover` values. Use the importers in the table instead.

## `sync_wikidata_movie` (obsolete)

Do not run it. It saves the names in all languages as one piece of text, so the
title's English name becomes `{'ru': '…', 'en': '…'}`; the English description is
damaged in the same way. Its warning recommends `migrate_movies`,
which does not exist. To add one title, use the staff page
`/movies/wikidata/search/`.
