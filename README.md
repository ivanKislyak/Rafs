# RAFS

<p align="center">
  <img src="static/images/rafs-preview-v3.png" alt="RAFS wasp mascot" width="760">
</p>

RAFS is a Django web application for discovering, rating, and discussing films,
series, and anime.

The project is in active development and is built as an educational portfolio
project.

## Live demo

RAFS is available at [https://rafs.app](https://rafs.app/).

The public version is actively updated and may contain unfinished interfaces or
temporary development data.

## Current features

**Catalog and titles**

- Responsive catalog with poster cards and incremental loading, ordered by a
  [rank score](#tops-and-rankings)
- Title pages with ratings, reviews, watch status, cast and crew, "Other parts"
  and "From the same universe"
- [Person pages](#person-pages) with a photo and filmography
- Home page with administrator-curated, translated collections and the top titles
- Full-text and typo-tolerant search over titles, people, studios, users,
  playlists and reviews (PostgreSQL only), with recent queries for signed-in users

**Reviews**

- Ratings based on an overall score and optional criteria, with or without text;
  spoiler warnings
- Replies, inline reply editing, likes and dislikes without a page reload
- Public review feed, newest or most popular, and a page of each user's reviews
  at `/@<username>/reviews/`

**Accounts**

- Registration, login, and public profiles at `/@<username>/`
- Avatars, levels, achievements, and Frames – the RAFS experience points (100 for
  the first review of a title)
- Watch statuses, and public or private playlists that others can save; every
  user has a private "Liked Titles" playlist
- [Notifications](#notifications) in the header
- Owner-only settings at `/settings/`
- Feedback form at `/feedback/`

**Site**

- Interface in English, Russian, Ukrainian, Kazakh, Spanish, and German
- Dark interface, and an optional [seasonal theme](#seasonal-theme-and-award)
- [Privacy policy](#privacy) with recorded consent, and community guidelines
- Rate limits on writing and search, and a lockout after repeated failed logins
- Sitemaps, `robots.txt`, canonical URLs, Open Graph and JSON-LD metadata

**Data**

- Staff page that adds a title from TMDB or Wikidata, with its poster and
  translations
- [Import and maintenance commands](movies/management/commands/README.md) with
  previews, caching and resume, and a [scheduled import](#background-tasks)

Some features need PostgreSQL, Redis or API credentials. See
[Current limitations](#current-limitations) before a first run.

## Technologies

- Python 3.11+, Django 5.2, Django REST Framework
- PostgreSQL (18 in CI, 17 in the development Docker setup); SQLite for
  lightweight local development
- Celery for background tasks; Redis as its broker and as the Django cache
- Django templates, component-based CSS, and vanilla JavaScript with no bundler
- django-parler (translated metadata), django-taggit (tags), django-axes (login
  lockout), Pillow (images), WhiteNoise (static files), Requests (TMDB and
  Wikidata)
- Docker and Docker Compose for development

The complete list of Python dependencies is in `requirements.txt`.

## Current limitations

- **A fresh clone has no catalog or user activity.** Titles, covers, users and
  reviews from the live site are not included.
- **Search needs PostgreSQL and a filled index.** See [Search index](#search-index).
- **TMDB images need a proxy.** Pages load them from `/tmdb-media/…`, which the web
  server must forward to `https://image.tmdb.org/t/p/…`. Django's development
  server does not do this, so posters from TMDB appear as placeholders there.
- **Email changes are not verified.** Changing the address requires the current
  password, but no confirmation email is sent.
- **Changing a username changes the profile URL.** The old address is not
  redirected.
- **Catalog filters have no form.** The page accepts `query`, `min_rating`,
  `year_from`, and `year_to` in the URL.
- **Replies have no reactions**, and moderation tools are basic.
- **Imports are conservative.** Titles with missing or conflicting identifiers are
  skipped, and individual episodes are not imported.
- **The Docker setup is for development only.** It runs Django's development
  server and has no Redis or Celery.

## Running with Docker

The setup runs the Django development server and PostgreSQL 17, and mounts the
project directory, so code changes need no rebuild.

```powershell
git clone https://github.com/ivanKislyak/Rafs.git
cd Rafs
Copy-Item .env.example .env
```

In `.env`:

- replace `SECRET_KEY` and `DB_PASSWORD`;
- set `CACHE_URL=` (empty), because this setup has no Redis and pages that use the
  cache would fail;
- remove `EMAIL_BACKEND`, so that emails are printed to the console.

Compose sets `DB_ENGINE`, `DB_HOST` and `DB_PORT` itself. Then:

```powershell
docker compose build
docker compose run --rm web python manage.py migrate
docker compose up
```

RAFS opens at <http://127.0.0.1:8000/>. PostgreSQL is also available to the host at
`127.0.0.1:5433`. While the containers are running, create an administrator:

```powershell
docker compose exec web python manage.py createsuperuser
```

Stop with `Ctrl+C`, then `docker compose down`. The database is kept in the
`postgres_data` volume; `docker compose down -v` **permanently deletes it**.

## Running locally without Docker

```powershell
git clone https://github.com/ivanKislyak/Rafs.git
cd Rafs
python -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
```

A minimal `.env` for SQLite without Redis:

```dotenv
SECRET_KEY=your-local-secret-key
DJANGO_DEBUG=True
DB_ENGINE=sqlite
CACHE_URL=
CELERY_BROKER_URL=
```

To use PostgreSQL from Docker instead, set `DB_ENGINE=postgres`,
`DB_HOST=127.0.0.1` and `DB_PORT=5433`.

```powershell
python manage.py migrate
python manage.py createsuperuser
python manage.py runserver
```

Useful addresses, starting from <http://127.0.0.1:8000>:

| Page | Address |
| --- | --- |
| Catalog and reviews | `/movies/`, `/movies/reviews/` |
| Top users | `/leaders/` |
| Profile and settings | `/@<username>/`, `/settings/` |
| Privacy policy | `/privacy/` |
| Add a title (staff) | `/movies/wikidata/search/` |
| Django admin | `/rafs-staff/`, or the value of `ADMIN_URL_PATH` |

## Background tasks

Celery runs the slow and scheduled work. The site itself opens without it, but
then feedback is only saved, not emailed, and nothing below runs.

| Task | When (Asia/Almaty) | What it does |
| --- | --- | --- |
| `import_daily` | 22:32 on days 1, 4, 7, … of the month | Imports new titles, indexes them, updates IMDb ratings and rank scores, emails a report |
| `cleanup_read_notifications` | Every day at 14:40 | Deletes read notifications older than 90 days |
| `resend_unsent_feedback` | Every 30 minutes | Sends feedback emails that failed earlier |

The schedule is `CELERY_BEAT_SCHEDULE` in
[`config/settings.py`](config/settings.py). Order of the import steps, failures and
the import lock:
[The scheduled import](movies/management/commands/README.md#the-scheduled-import-import_daily).

To run it locally, start Redis on the port from `.env.example`, set
`CELERY_BROKER_URL` and `CACHE_URL` as in that file, and start a worker:

```powershell
docker run --rm -p 127.0.0.1:6381:6379 redis
celery -A config worker -l info --pool=solo
```

`--pool=solo` is for Windows; leave it out elsewhere. The schedule needs a second
process, `celery -A config beat -l info`. With TMDB credentials in `.env`, it also
starts the real import at the scheduled time.

## Catalog data

Titles can be added in three ways:

- **One title:** the staff page `/movies/wikidata/search/`.
- **By hand:** Django admin. A title can have an uploaded `cover` or a remote
  `cover_url`; without either, a placeholder is shown.
- **In bulk:** the import commands. They need `TMDB_READ_TOKEN` (or
  `TMDB_API_KEY`) in `.env`:

```powershell
python manage.py import_popular_movies --limit 20 --backfill-limit 20 --dry-run
python manage.py import_popular_movies --limit 20 --backfill-limit 20
```

**Before running any other command, read the
[command reference](movies/management/commands/README.md).** It says what each one
writes, whether it has a preview, and whether it can be interrupted.

The local `db.sqlite3` and the `media/` directory are not in Git. WhiteNoise
serves static files only; in production, uploaded media needs its own delivery.

### Search index

Search reads a separate table, `GlobalSearchIndex`. After the first data load,
fill it with:

```powershell
python manage.py reindex_search
```

Importers, the staff page and playlists update the index themselves. New users and
reviews, and later edits to titles, do not reach it on their own:
[which command to use](movies/management/commands/README.md#reindex_search-or-rebuild_search_index).

### Homepage collections

Collections are managed in Django admin (`HomepageCollection`): add a translated
title, add titles with positions, and enable `is_published`. Empty and unpublished
collections are not shown.

## Person pages

`/people/<id>/` shows a person's photo and filmography by role. Title pages link to
it from the cast and crew, with a preview card on hover. The names come from
Wikidata; portraits come from TMDB and are filled by
[`fill_person_photos`](movies/management/commands/README_fill_person_photos.md).

## Tops and rankings

| Where | Order |
| --- | --- |
| Home page | Ten titles with an average RAFS rating of 8 or more, by number of reviews; cached for 10 minutes |
| Catalog | `rank_score`: RAFS reviews, the IMDb rating and the site average combined, so one high rating does not win ([`ranking.py`](movies/services/ranking.py)) |
| `/leaders/` | The 50 users with the most Frames, and your own place; cached for 5 minutes |
| `/movies/reviews/` | Newest, or by likes minus dislikes for a week, a month or all time |

`rank_score` is stored, not computed on each request. It changes only when
`recalculate_rank_scores` runs, alone or in the scheduled import.

## Notifications

The bell in the header shows replies to your reviews, received Frames and new
levels. The server prepares each text and link in the reader's language
([`notifications/formatters.py`](notifications/formatters.py)). Read notifications
are deleted after 90 days.

## Privacy

The policy is at `/privacy/`; its version and date are in
[`core/privacy.py`](core/privacy.py). Sign-up requires consent and stores its date
and version. When the version changes, signed-in users see a notice with "I agree"
and "Later" (hides it for 7 days).

To publish a new version, change the policy text, `POLICY_VERSION`, `POLICY_DATE`
and the summary of changes in
[`_privacy_notice.html`](core/templates/core/_privacy_notice.html).

Requests to delete personal data are handled with
[`erase_user`](accounts/management/commands/README_erase_user.md).

## Profiles and settings

A profile shows the display name, biography, reviews, watch statuses, playlists and
achievements. Email, sex and date of birth are never shown to others.

**Save changes** on `/settings/` sends the changed fields and the avatar together;
if anything is invalid, nothing is saved. An avatar can be up to 12 MB; it is
cropped to a square in the browser and stored as a small WebP. Email is changed
separately and requires the current password.

These APIs always work with the signed-in user:

| Endpoint | Purpose |
| --- | --- |
| `/accounts/api/v1/me/settings/` | Profile fields and avatar |
| `/accounts/api/v1/me/email/` | Email; needs `current_password` |
| `/accounts/api/v1/me/username/` | Username and the new `profile_url` |
| `/accounts/api/v1/me/` | `name`, `about`, `sex`, `bd_date` |

### Seasonal theme and award

Set `SITE_EVENT=halloween-2026` in `.env` and restart the site to turn on the
Halloween look; an empty value turns it off. It is dark, like the rest of the site.
Its styles are in
[`static/css/halloween.css`](static/css/halloween.css).

The "Review or Treat" achievement is independent of the theme. It is given once per
user when a review first gets text during the event. It needs an achievement in
admin with the code `review-or-treat-2026` and valid `starts_at` and `ends_at`;
without them, reviews work as usual and no award is given
([`achievements.py`](accounts/services/achievements.py)).

## Project checks

```powershell
python manage.py check
python manage.py makemigrations --check --dry-run
python manage.py test
```

Tests create their own database. On SQLite, tests that need PostgreSQL are skipped;
to run them all, use PostgreSQL with a role that may create databases. CI runs the
checks, `ruff` and all tests on PostgreSQL 18 for every pull request to `master`
([`ci.yml`](.github/workflows/ci.yml)).

In Docker, put `docker compose exec web` before the command. For deployment,
collect static files with `python manage.py collectstatic --noinput`.

## Planned features

- Email-address verification for email changes
- Reply reactions and expanded moderation tools
- Expanded Wikidata synchronization
- Automatic search indexing of new users and reviews, and catalog autocomplete
- Personalized movie recommendations
- Production-ready container startup and deployment configuration
- Dedicated production media-file storage
- Expanded PostgreSQL-search and browser-interaction test coverage

## Project structure

- `accounts/` – users, profiles, settings, achievements, search history
- `movies/` – titles, people, reviews, playlists, watch statuses, search
- `movies/services/` – imports, ranking, search index, and other shared logic
- `movies/management/commands/` – commands and their
  [reference](movies/management/commands/README.md)
- `notifications/` – notifications and their texts
- `feedback/` – feedback form and its emails
- `core/` – home page, top users, privacy policy, SEO, sitemaps, rate limits
- `config/` – settings, root URLs, Celery
- `templates/`, `static/` – shared templates, styles, scripts, and images
- `locale/` – interface translations
- `Dockerfile`, `compose.yaml` – development containers

## License

The source code is available under the PolyForm Noncommercial License 1.0.0; see
[`LICENSE.md`](LICENSE.md).

Running a paid or advertising-supported derivative service requires prior written
permission.

The RAFS name, logo, and wasp mascot are not included in the software license. See
[`BRAND_ASSETS.md`](BRAND_ASSETS.md).

Movie posters, fonts, and other third-party materials remain the property of their
respective owners.
