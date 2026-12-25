# Fill people's photos (`fill_person_photos`)

`fill_person_photos` finds portraits of actors, directors and other people on
TMDB for the person pages (`/people/<id>/`). It fills `Person.photo_url` and
`Person.tmdb_id`. Only the link is stored, not the image.

It needs `TMDB_READ_TOKEN` or `TMDB_API_KEY` in `.env`.

```bash
python manage.py fill_person_photos --limit 200 --dry-run   # no database writes
python manage.py fill_person_photos --limit 200
python manage.py fill_person_photos                         # everyone left
```

The best-known people go first, so even a short run is useful.

## How a person is matched

By exact identifiers only, never by name:

1. Wikidata gives the person's TMDB ID (P4985) and IMDb ID (P345).
2. TMDB gives the portrait by its own ID or, when there is none, by the IMDb ID.
3. If TMDB lists a Wikidata or IMDb ID that differs from ours, the person is
   skipped.

People who cannot be matched are remembered in the state directory and skipped by
later runs. The summary at the end counts the reasons:

| Reason | Meaning |
|---|---|
| `no_ids` | Wikidata has neither a TMDB nor an IMDb ID |
| `several_tmdb_ids`, `several_imdb_ids` | Wikidata lists more than one |
| `find_none`, `find_ambiguous` | TMDB found nobody, or several people, by the IMDb ID |
| `tmdb_not_found` | The TMDB record no longer exists |
| `wikidata_mismatch`, `imdb_mismatch` | TMDB's identifiers differ from ours |
| `tmdb_id_taken` | Another person in the database already has this TMDB ID |

## Writes

One small `UPDATE` per person: `tmdb_id`, `photo_url` and `photo_checked_at`.
A person whom TMDB knows but has no portrait of is marked as checked, with an
empty `photo_url`; a recheck can therefore clear an older link. Photos uploaded
by staff (`Person.photo`) are not touched.

**`--dry-run` is not free of effects.** The database does not change, but people
who could not be matched are still added to the skipped list. A real run then
skips them too, unless you add `--retry-skipped`.

## Options

| Option | Default | Meaning |
|---|---|---|
| `--limit` | 0 | People per run; 0 means everyone |
| `--retry-skipped` | off | Forget the skipped list and ask again |
| `--recheck-days` | 0 | Also check people last checked more than N days ago; 0 means only new ones |
| `--batch` | 200 | People per Wikidata query, 1–400 |
| `--state-dir` | `.rafs_person_photos` | Cache and skipped list; belongs to one database |
| `--tmdb-delay` | 0.25 | Pause between TMDB requests in seconds, at least 0.1 |
| `--sparql-delay` | 5 | Pause between Wikidata queries in seconds, at least 1 |
| `--maxlag-wait` | 1800 | Seconds to wait while Wikidata reports that it is overloaded |

## Interrupting and repeating

`Ctrl+C` and `SIGTERM` are safe: people already checked are saved, and the same
command continues. Answers are cached for 30 days. If the network fails for
longer than the retries last, the run stops and marks nobody as checked; run it
again later.

TMDB allows keeping its data for at most six months. Run the command with
`--recheck-days 150` from time to time to refresh older portraits.

The command holds the importers' lock for the whole run, so no importer can work
at the same time. A long run can make the
[scheduled import](README.md#the-scheduled-import-import_daily) report `BUSY`;
use `--limit` to keep runs short.
