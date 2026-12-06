# Fill title series ("Other parts")

`fill_collections` fills `Movie.tmdb_id` / `Movie.tmdb_type` and the title series
(`Collection`, `CollectionPart`) shown as "Other parts" on the title page.
Apply migration `0062_title_collections` first.

```bash
python manage.py fill_collections --dry-run   # everything except database writes
python manage.py fill_collections
```

## Sources

- **TMDB identity.** The importers' manifests (`.rafs_import/**/state.sqlite3`,
  opened read-only, the same checks as `backfill_tmdb_popularity`) and Wikidata
  P4947/P4983. When they disagree the title keeps an empty `tmdb_id`; the list is
  printed and saved to `conflicts.csv` in the state directory. Titles with no link
  at all are looked up with TMDB `/find` by IMDb ID and QID.
- **TMDB collections** (films only) are the main source. `belongs_to_collection`
  is read from the importers' cached `/movie` details; `/collection/{id}` is
  always requested by this command, so new parts appear even with an old importer
  cache. Parts we do not have get titles in all six site languages (5 extra
  requests per such collection); undated announcements are skipped.
- **Wikidata series** (P179) add what TMDB lacks (shorts, TV films, series). The
  series item must be a film series by P31 (list articles and franchises are
  rejected); parts we do not have must be screen works with a date, not film
  projects. A series whose titles mostly (≥ 50 %) sit in one TMDB collection is
  merged into it: only its QID and numbers (P1545) are kept. A Wikidata-only
  series with more than 25 of our titles starts hidden (`is_visible`), as a
  catalogue rather than a series.
- Media franchises (P8345) are never used for series; they feed the separate
  "From the same universe" block (`fill_universes`, `README_fill_universes.md`).
  This command reads and writes only `kind = series`.

## Writes

Only after all network work, under the importers' PostgreSQL advisory lock
(no importer runs at the same time):

- `tmdb_id` with `QuerySet.bulk_update` in batches of `--write-batch`: no
  `Movie.save()`, so no `post_save` (cache reset) runs. Existing values are never
  overwritten.
- each series in its own transaction. Names and visibility are fill-only, so staff
  edits in the admin survive the next run; `order_locked` keeps manual positions.
  Missing parts that the source no longer lists are removed; parts that are RAFS
  titles are never removed automatically.

## Interrupting and repeating

`Ctrl+C` is safe at any point. Every network answer is stored in
`--state-dir` (default `<BASE_DIR>/.rafs_import/collections`, independent of the
working directory) before it is used, so the same command continues without
repeating requests. Writes are idempotent: a repeated run reports
"unchanged" for series already written. Answers older than `--max-age-days`
(7) are requested again; `--refresh` forgets them all.

Pauses are the importers' minimums: TMDB 0.6 s, Wikidata 1 s, SPARQL 5 s.

## New imports

`import_one` (every bulk importer and the staff import) now fills `tmdb_id` when
it is empty and adds the title to its TMDB collection from `belongs_to_collection`.
Without network it creates an English-only collection (`fetched_at` empty) that
the next `fill_collections` completes; the staff import loads it at once, after
commit. A part we did not have becomes the new title by QID or TMDB film ID.
