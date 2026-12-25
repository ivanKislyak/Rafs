# Link old titles to TMDB (`link_legacy_tmdb`)

Some titles still have no TMDB ID, mostly ones added before the importers.
`link_legacy_tmdb` looks for their TMDB records, writes the clear matches and
lists the rest for manual editing.

It needs `TMDB_READ_TOKEN` or `TMDB_API_KEY` in `.env`.

```bash
python manage.py link_legacy_tmdb           # report only, no database writes
python manage.py link_legacy_tmdb --apply   # also writes the clear matches
```

There is no `--dry-run`: a report is what the command does without `--apply`.
Read the report first; `--apply` then reuses the cached answers.

## Sources

| Source | Used for |
|---|---|
| Wikidata, P4947 (film) and P4983 (series) | Titles with a Wikidata ID |
| TMDB lookup by IMDb ID | Titles with an IMDb ID |
| The importers' saved state (`state.sqlite3`, read-only) | Titles an importer saved, and old titles with neither ID |
| TMDB search by exact name and year | Only titles with neither ID |

A match is clear only when every source that applies names the same single record
and no other title has it or claims it. Everything else is left to a person.

## Writes

With `--apply`, only `Movie.tmdb_type` and `Movie.tmdb_id`, and only where
`tmdb_id` is still empty. An existing value is never replaced. There is no undo
command; correct a wrong link in the admin.

## The report

Every complete run, with or without `--apply`, writes `legacy_tmdb.csv` to the
state directory. The `verdict` column says:

- `would_apply` – a clear match; `--apply` would write it;
- `applied` – written;
- `manual` – needs a person; see the `reason` column and the `admin` link.

## Options

| Option | Default | Meaning |
|---|---|---|
| `--apply` | off | Write the clear matches |
| `--state-dir` | `.rafs_import/legacy-tmdb` | Cache and report |
| `--import-state` | every `state.sqlite3` under `.rafs_import` | An importer's state file to read; can be repeated |
| `--max-age-days` | 7 | Ask again when a cached answer is older |
| `--tmdb-delay` | 0.6 | Pause between TMDB requests in seconds; also the minimum |
| `--wikidata-delay` | 1 | Pause between Wikidata requests in seconds; also the minimum |

## Interrupting and repeating

`Ctrl+C` is safe. Titles already written stay, cached answers are reused, and the
same command continues. The CSV is written at the very end, so an interrupted run
leaves the previous report in place.

The report can be made while an importer works. With `--apply` the command takes
the importers' lock just before writing and stops with an error if it is busy;
run it again when the importer has finished.
