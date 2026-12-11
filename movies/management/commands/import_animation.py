"""Resumable animation campaigns. Written with AI assistance (OpenAI Codex).

Reuses the existing HTTP/identity/fill-only importer. No production import is
triggered by importing this module; see README_import_animation.md.
"""

import hashlib
import json
import math
import os
import re
import signal
import sqlite3
import time
import uuid
from collections import Counter
from datetime import date, timedelta
from pathlib import Path

from django.conf import settings
from django.core.management.base import CommandError
from django.db import connection

from movies.services import animation_state
from movies.services.animation_state import AnimationState, IMPORTER, MAX_PAGES, RECENT, SCHEMA_VERSION, saved_config

from .import_anime import ANIMATION_GENRE, ANIME_KEYWORD, AnimeAPI, confirmed_format, validate_identity
from .import_popular_movies import (
    IMDB_FROM_WIKIDATA, MEDIA_FIELDS, REGIONS, RELATIONS, TMDB, Command as MovieCommand,
    ImportIssue, SearchBatch, claim_qids, clean, database_lock, import_one, indexed_batch, localized_movie, run_lock,
    stopping_signals,
)

BATCH_SIZE = 20
RETRY_REASON_HELP = "With --retry-skipped: only rows skipped with this reason_code (e.g. identity_conflict)."
RETRY_ONLY_HELP = ("With --retry-skipped: check only the skipped rows (of --retry-reason) once each and stop; "
                   "pending rows and discovery wait for a normal run.")
RECENT_DAYS_HELP = ("Nightly mode: only titles dated from today-N to today+--lookahead-days, no undated pass. "
                    "The window is scanned again on every run; use a state-dir of its own (dates are not "
                    "part of its selection). --target-new must be 0.")
LOOKAHEAD_HELP = "With --recent-days: days after today in the window (announced titles). Default 30."
CACHE_TTL_HELP = ("Hours a cached TMDB discover/details, SPARQL or Wikidata claims answer stays valid. "
                  "Default: 20 with --recent-days (each night sees fresh data), otherwise forever.")
AUTO_RETRIES_HELP = (f"With --recent-days: re-check skips {', '.join(animation_state.FRESH_RETRY_CODES)} "
                     "at most N times, 1, 2, 4, 8... days apart (a fresh title's Wikidata item often comes "
                     "later). Default 5 (about a month); 0 turns it off.")
DEFAULT_LOOKAHEAD = 30
DEFAULT_RECENT_TTL_HOURS = 20
DEFAULT_AUTO_RETRIES = 5


def add_window_arguments(parser) -> None:
    """Options of the nightly sliding window, shared by every campaign command."""
    parser.add_argument("--recent-days", type=int, help=RECENT_DAYS_HELP)
    parser.add_argument("--lookahead-days", type=int, default=DEFAULT_LOOKAHEAD, help=LOOKAHEAD_HELP)
    parser.add_argument("--cache-ttl-hours", type=float, help=CACHE_TTL_HELP)
    parser.add_argument("--auto-retries", type=int, default=DEFAULT_AUTO_RETRIES, help=AUTO_RETRIES_HELP)


# Verified Wikidata classes: film series, media franchise, fictional character.
# Individual films/shorts and whole TV/web series still require a format root.
COLLECTIVE_TYPES = {"Q24856", "Q196600", "Q95074"}


class CandidateIssue(ImportIssue):
    def __init__(self, code, message):
        self.code = code
        super().__init__(message)


def validate_animation(item, media, tmdb_id, min_votes=0, exclude_anime=False):
    if not item:
        raise CandidateIssue("missing_details", "TMDB details is missing.")
    if type(item.get("id")) is not int or item["id"] != tmdb_id:
        raise CommandError("Unexpected TMDB details ID; campaign stopped.")
    if item.get("adult") or item.get("video"):
        raise CandidateIssue("adult_video", "TMDB marks this record adult/video.")
    if ANIMATION_GENRE not in {row.get("id") for row in item.get("genres", [])}:
        raise CandidateIssue("non_animation", "Animation genre is absent from TMDB details.")
    if (item.get("vote_count") or 0) < min_votes:
        raise CandidateIssue("min_votes", "Below --min-votes.")
    if exclude_anime:
        wrapper = "keywords" if media == "movie" else "results"
        payload = item.get("keywords")
        if not isinstance(payload, dict) or not isinstance(payload.get(wrapper), list):
            raise CommandError("TMDB keyword data is unavailable; exclusion cannot be checked safely. Resume later.")
        if ANIME_KEYWORD in {row.get("id") for row in payload[wrapper]}:
            raise CandidateIssue("excluded_anime", "Exact anime keyword is present in TMDB details.")


class Command(MovieCommand):
    importer = IMPORTER
    read_config = staticmethod(saved_config)
    state_class = AnimationState
    campaign_label = "animation"
    retrying_after_target = False  # True while skipped rows are retried in place (target reached or --retry-only).

    help = (
        "Import Animation movie/whole tv works with exact Wikidata identity. "
        "--target-new uses SQLite-recorded new Movie cards across resumes (practical goal, 1-15000); "
        "--max-candidates bounds this invocation, including skips. "
        "Written with AI assistance (OpenAI Codex). See README_import_animation.md."
    )

    def add_arguments(self, parser):
        parser.add_argument("--media-type", choices=["movie", "tv", "both"], default="both")
        parser.add_argument("--target-new", type=int, help="New cards to create, 1-15000 (default 15000); 0 and only 0 with --recent-days.")
        parser.add_argument("--max-candidates", type=int, default=0, help="Per invocation; 0 = unlimited. Not a new-card target.")
        parser.add_argument("--min-votes", type=int, default=0)
        parser.add_argument("--exclude-anime", action="store_true", help="Exclude the exact anime keyword, not Japanese language/country.")
        parser.add_argument("--languages", default="en,ru,uk,kk,es,de")
        parser.add_argument("--sort", choices=["popularity.desc", "vote_count.desc"], default="popularity.desc")
        parser.add_argument("--date-from", help="Inclusive dated-discovery bound, frozen in campaign. Default 0001-01-01.")
        parser.add_argument("--date-to", help="Inclusive dated-discovery bound, frozen in campaign. Default 9999-12-31.")
        parser.add_argument("--state-dir", help="Default .rafs_import/animation, with --recent-days .rafs_import/animation-recent.")
        parser.add_argument("--dry-run", action="store_true", help="Only local discovery/cache/report writes; no Django writes or indexing.")
        parser.add_argument("--retry-skipped", action="store_true")
        parser.add_argument("--retry-reason", help=RETRY_REASON_HELP)
        parser.add_argument("--retry-only", action="store_true", help=RETRY_ONLY_HELP)
        parser.add_argument("--refresh-cache", action="store_true", help="Refresh this campaign's API cache; preserve IDs, cursors and results.")
        parser.add_argument("--tmdb-delay", type=float, default=0.6)
        parser.add_argument("--wikidata-delay", type=float, default=1.0)
        parser.add_argument("--sparql-delay", type=float, default=5.0)
        parser.add_argument("--maxlag-wait", type=int, default=1800)
        add_window_arguments(parser)

    default_target = 15000

    def validate_target(self, target):
        if not 1 <= target <= 15000:
            raise CommandError("--target-new must be between 1 and 15000.")

    def selection_config(self, options):
        return {"genre": ANIMATION_GENRE, "exclude_anime": options["exclude_anime"]}

    def target_reached(self):
        # 0 = no target: a window or all partitions are scanned to the end.
        return bool(self.options["target_new"]) and self.created_count >= self.options["target_new"]

    def configuration(self, options, previous):
        recent = options.get("recent_days")
        if options.get("target_new") is None:
            options["target_new"] = 0 if recent is not None else self.default_target
        if recent is not None:
            if options["target_new"]:
                raise CommandError("--recent-days needs --target-new 0: new cards add up night after night, "
                                   "so a target would end the nightly runs for good.")
        else:
            self.validate_target(options["target_new"])
        reason = options.get("retry_reason")
        if reason is not None and (not options["retry_skipped"] or not re.fullmatch(r"[a-z_]+", reason)):
            raise CommandError("--retry-reason needs --retry-skipped and a reason_code such as identity_conflict.")
        if options.get("retry_only") and not options["retry_skipped"]:
            raise CommandError("--retry-only needs --retry-skipped.")
        if any(options[key] < 0 for key in ("min_votes", "max_candidates", "maxlag_wait")):
            raise CommandError("Votes, candidate budget and maxlag wait cannot be negative.")
        if any(not math.isfinite(options[key]) or options[key] < minimum for key, minimum in
               (("tmdb_delay", 0.6), ("wikidata_delay", 1.0), ("sparql_delay", 5.0))):
            raise CommandError("Minimum delays: TMDB 0.6s, Wikidata 1s, SPARQL 5s.")
        languages = list(dict.fromkeys(code.strip() for code in options["languages"].split(",") if code.strip()))
        if "en" not in languages or set(languages) - REGIONS.keys():
            raise CommandError("Supported languages: en,ru,uk,kk,es,de; en is required.")
        if options.get("cache_ttl_hours") is not None and not (math.isfinite(options["cache_ttl_hours"]) and options["cache_ttl_hours"] > 0):
            raise CommandError("--cache-ttl-hours must be a positive number of hours.")
        if recent is not None:
            if options["date_from"] or options["date_to"]:
                raise CommandError("--recent-days is a sliding window; it cannot be combined with --date-from/--date-to.")
            if not 1 <= recent <= 3650 or not 0 <= options["lookahead_days"] <= 3650 or options["auto_retries"] < 0:
                raise CommandError("--recent-days 1..3650, --lookahead-days 0..3650, --auto-retries >= 0.")
            dates = {"window": RECENT}
        else:
            if previous is not None and previous.get("window") == RECENT:
                raise CommandError("This state-dir is a --recent-days window; run it with --recent-days.")
            try:
                lower = date.fromisoformat(options["date_from"] or (previous or {}).get("date_from", date.min.isoformat()))
                upper = date.fromisoformat(options["date_to"] or (previous or {}).get("date_to", date.max.isoformat()))
                if lower > upper:
                    raise ValueError
            except ValueError:
                raise CommandError("Date bounds must be ordered ISO dates YYYY-MM-DD.") from None
            dates = {"date_from": lower.isoformat(), "date_to": upper.isoformat()}
        database = settings.DATABASES["default"]
        fingerprint = hashlib.sha256(json.dumps([
            database["ENGINE"], str(database["NAME"]), database.get("HOST", ""),
            str(database.get("PORT", "")), database.get("USER", ""),
        ]).encode()).hexdigest()
        config = {
            "importer": self.importer, "schema_version": SCHEMA_VERSION, "database_fingerprint": fingerprint,
            "sources": ["movie", "tv"] if options["media_type"] == "both" else [options["media_type"]],
            **self.selection_config(options),
            "min_votes": options["min_votes"], "languages": languages, "sort": options["sort"],
            **dates,  # A window's dates move every day: they are not part of the selection.
        }
        compatible = previous
        if previous is not None and self.importer == IMPORTER:
            compatible = {**previous, "importer": IMPORTER, "schema_version": SCHEMA_VERSION}
        if previous is not None and compatible != config:
            raise CommandError("State-dir belongs to another database, importer version or selection; use a separate directory.")
        return config

    def handle(self, *args, **options):
        if not options["state_dir"]:
            suffix = "-recent" if options.get("recent_days") is not None else ""
            options["state_dir"] = str(Path(settings.BASE_DIR) / ".rafs_import" / (self.campaign_label + suffix))
        directory = Path(options["state_dir"]).expanduser().resolve()
        previous = self.read_config(directory)
        config = self.configuration(options, previous)
        if connection.vendor != "postgresql":
            raise CommandError(f"import_{self.campaign_label} requires PostgreSQL for shared writer locking and search indexing.")
        token = clean(os.getenv("TMDB_READ_TOKEN") or getattr(settings, "TMDB_READ_TOKEN", ""))
        key = clean(os.getenv("TMDB_API_KEY") or getattr(settings, "TMDB_API_KEY", ""))
        if not token and not key:
            raise CommandError("Set TMDB_READ_TOKEN or TMDB_API_KEY in .env.")
        self.secrets = [value for value in (token, key) if value]
        self.options, self.config = options, config
        self.run_counts = Counter()
        self.retrying_after_target = False
        self.dry_id = str(uuid.uuid4()) if options["dry_run"] else None
        self.stdout.write(f"Written with AI assistance (OpenAI Codex). Resumable {self.campaign_label} campaign.")
        # Both locks fail immediately, rather than queuing behind another writer.
        with run_lock(directory), database_lock(), stopping_signals() as stopped:
            state = self.state_class(directory, config)
            self.state = state
            self.created_count = state.created_count()
            if previous and previous["schema_version"] == 1:
                self.output("State upgraded to animation-v2: IDs/cache/cursors preserved; creation counts now come only from SQLite.")
            api = AnimeAPI(state, token, key, config["languages"], self.output, {
                "tmdb": options["tmdb_delay"], "wikidata": options["wikidata_delay"], "sparql": options["sparql_delay"],
            }, maxlag_wait=options["maxlag_wait"])
            hours = options.get("cache_ttl_hours")
            if hours is None and config.get("window") == RECENT:
                hours = DEFAULT_RECENT_TTL_HOURS
            api.cache_ttl = hours * 3600 if hours else None
            self.api = api
            self.window = None
            failure, returncode, final = None, 1, "failed"
            try:
                self.last_checkpoint = time.monotonic()
                if config.get("window") == RECENT:
                    self.open_window()
                with state.db:
                    if options["refresh_cache"]:
                        state.db.execute("DELETE FROM cache")
                    # --retry-only reads the skipped rows in place: nothing goes back to the pending queue.
                    if options["retry_skipped"] and not self.dry_id and not self.target_reached() and not options.get("retry_only"):
                        retried = state.retry_skipped(options.get("retry_reason"))
                        self.output(f"Skipped rows returned to the queue: {retried}.")
                if not self.target_reached() or options["retry_skipped"]:
                    if options["exclude_anime"]:
                        keyword = api.get(f"{TMDB}/keyword/{ANIME_KEYWORD}")
                        if not keyword or keyword.get("id") != ANIME_KEYWORD or keyword.get("name") != "anime":
                            raise CommandError("TMDB does not confirm keyword 210024 = anime.")
                    images = (api.get(TMDB + "/configuration") or {}).get("images", {})
                    base, sizes = images.get("secure_base_url", ""), images.get("poster_sizes", [])
                    if not base.startswith("https://image.tmdb.org/") or not sizes:
                        raise CommandError("TMDB image configuration unavailable.")
                    self.image_base = base.rstrip("/") + "/" + ("w500" if "w500" in sizes else sizes[-1])
                final = self.run_campaign()
            except KeyboardInterrupt:
                final = "interrupted"
                returncode = 143 if stopped["signal"] == signal.SIGTERM else 130
                failure = "Interrupted; run the same command to resume."
                state.set_meta("interrupted_runs", state.meta("interrupted_runs", 0) + 1)
            except Exception as error:
                self.run_counts["errors"] += 1
                failure = self.redact(str(error)) if isinstance(error, CommandError) else type(error).__name__
                state.set_meta("failed_runs", state.meta("failed_runs", 0) + 1)
            finally:
                try:
                    summary = self.snapshot(final)
                    state.report(summary)
                    self.output(json.dumps(summary, ensure_ascii=False))
                except (OSError, sqlite3.Error) as error:
                    raise CommandError(
                        f"failed: local progress/report write failed ({type(error).__name__}). "
                        "Movie may already be committed; resume deduplicates by Wikidata/IMDb, but the counter may undercount."
                    ) from None
                finally:
                    api.session.close()
                    state.db.close()
            if failure:
                raise CommandError(f"{final}: {failure}", returncode=returncode) from None

    def redact(self, message):
        for secret in self.secrets:
            message = message.replace(secret, "[redacted]")
        return message

    def output(self, message):
        self.stdout.write(self.redact(message))

    def open_window(self) -> None:
        """--recent-days: expire old answers, reopen [today-N, today+L], re-queue fresh skips that are due."""
        day = animation_state.today()
        lower = day - timedelta(days=self.options["recent_days"])
        upper = day + timedelta(days=self.options["lookahead_days"])
        purged = self.state.purge_cache(self.api.cache_ttl) if self.api.cache_ttl else 0
        self.state.open_window(self.config, lower.isoformat(), upper.isoformat())
        retries = self.options["auto_retries"]
        # A dry run leaves the real statuses alone, as with --retry-skipped.
        requeued = self.state.requeue_fresh_skips(retries, day) if retries and not self.dry_id else 0
        self.window = {"from": lower.isoformat(), "to": upper.isoformat(), "requeued_skips": requeued,
                       "expired_cache_rows": purged}
        self.output(f"Window {lower}..{upper}: partitions reopened; fresh skips re-queued: {requeued}; "
                    f"expired cache answers dropped: {purged}.")

    def snapshot(self, status):
        created = self.state.created_count()
        target = self.options["target_new"]
        run = dict(self.run_counts)
        run["processed"] = sum(value for key, value in run.items() if key not in {"examined", "errors", IMDB_FROM_WIKIDATA})
        summary = {
            "status": status, "campaign": self.state.campaign, "dry_run": bool(self.dry_id),
            "created_in_campaign": created,
            # 0 = no target (scan everything / the whole window): nothing to fall short of.
            "target_new": target or None, "shortfall": max(0, target - created) if target else None,
            "run": run, "campaign_state": self.state.statistics(self.dry_id),
        }
        if self.window is not None:
            summary["window"] = self.window
        return summary

    def checkpoint(self):
        if time.monotonic() - self.last_checkpoint >= 60:
            self.state.write_summary(self.snapshot("running"))
            self.last_checkpoint = time.monotonic()

    def run_campaign(self):
        if self.options.get("retry_only"):
            return self.retry_in_place("Retry only: skipped rows are checked again; no pending rows, no discovery.",
                                       "retry_finished")
        if self.target_reached() and self.options["retry_skipped"]:
            return self.retry_in_place("Target reached: only skipped rows are checked again; no discovery.", "target_reached")
        while not self.target_reached():
            budget = self.options["max_candidates"]
            remaining = budget - self.run_counts["examined"] if budget else BATCH_SIZE
            if remaining <= 0:
                return "candidate_budget_reached"
            rows = self.state.candidates(min(BATCH_SIZE, remaining), self.dry_id, self.options["retry_skipped"],
                                         self.options.get("retry_reason"))
            if not rows:
                if not self.discover_round():
                    return "source_exhausted"
                continue
            self.import_batch(rows)
            self.checkpoint()
        return "target_reached"

    def retry_in_place(self, message: str, finished: str) -> str:
        """Check the chosen skips again, discover nothing, leave pending rows alone: after the new-card
        target is met, or with --retry-only. A created card still counts towards the target.

        Skipped rows are read in place rather than reset to pending, so an interrupted retry leaves nothing
        stuck: the next run with --retry-skipped walks them again.
        """
        self.retrying_after_target = True
        self.output(message)
        position = 0
        while True:
            budget = self.options["max_candidates"]
            remaining = budget - self.run_counts["examined"] if budget else BATCH_SIZE
            if remaining <= 0:
                return "candidate_budget_reached"
            rows = self.state.skipped_after(position, min(BATCH_SIZE, remaining), self.options.get("retry_reason"))
            if not rows:
                return finished
            position = rows[-1]["position"]
            self.import_batch(rows)
            self.checkpoint()

    def discover_round(self):
        pages = []
        for media in self.config["sources"]:
            part = self.state.next_partition(media)
            if part is None:
                continue
            page = part["page"] + 1
            if page > MAX_PAGES:
                raise CommandError("Invalid discovery cursor; page 501 is never requested.")
            parameters = {
                "language": "en-US", "sort_by": self.config["sort"], "page": page,
                "include_adult": "false",
                "vote_count.gte": self.config["min_votes"],
            }
            if self.config["exclude_anime"]:
                parameters["without_keywords"] = str(ANIME_KEYWORD)
            if media == "movie":
                parameters["include_video"] = "false"
            else:
                parameters["include_null_first_air_dates"] = "true" if part["mode"] == "unfiltered" else "false"
            if part["lower_date"]:  # Dated passes, and a window's country passes.
                field = "primary_release_date" if media == "movie" else "first_air_date"
                parameters[field + ".gte"] = part["lower_date"]
                parameters[field + ".lte"] = part["upper_date"]
            parameters.update(self.selection_parameters(part))
            self.output(f"Discovery {media}/{part['mode']} {part['lower_date']}..{part['upper_date']} page={page}")
            data = self.api.get(f"{TMDB}/discover/{media}", parameters)
            if (not isinstance(data, dict) or not isinstance(data.get("results"), list)
                    or type(data.get("total_pages")) is not int or data["total_pages"] < 0
                    or any(not isinstance(row, dict) or type(row.get("id")) is not int or row["id"] <= 0 for row in data["results"])):
                raise CommandError("Invalid TMDB discovery response; cursor preserved.")
            if not data["results"] and data["total_pages"] > page:
                raise CommandError("Unexpected empty TMDB discovery page; cursor preserved.")
            if data["results"] and not data["total_pages"]:
                raise CommandError("Inconsistent TMDB discovery totals; cursor preserved.")
            pages.append((part, data))
        if pages:
            self.state.save_pages(pages)
            if hasattr(self, "last_checkpoint"):
                self.checkpoint()
        return bool(pages)

    def selection_parameters(self, part):
        return {"with_genres": str(ANIMATION_GENRE)}

    def validate_item(self, item, row):
        validate_animation(item, row["media_type"], row["tmdb_id"], self.config["min_votes"], self.config["exclude_anime"])

    def validate_relations(self, row, item, qid, entity, related):
        """Optional selection-specific consistency check before any Movie write."""

    def finish(self, row, status, *, obj=None, qid="", code="", reason="", notes=None):
        # A note (the IMDb rule) is stored as the reason of a created/existing row, so it can be counted later.
        note = (notes or {}).get(IMDB_FROM_WIKIDATA, "")
        self.state.finish(row, status, movie_pk=obj.pk if obj else None, qid=qid, code=code,
                          reason=self.redact(reason or note), dry_run_id=self.dry_id)
        self.run_counts[status] += 1
        if note:
            self.run_counts[IMDB_FROM_WIKIDATA] += 1
        if status == "created" and not self.dry_id:
            self.created_count += 1
        identity = f"{qid} {code}".rstrip() + f" [{note}]" if note else f"{qid} {code}"  # Unmarked lines as before.
        self.output(f"{'DRY RUN ' if self.dry_id else ''}{status}: {row['media_type']}/{row['tmdb_id']} {identity}; "
                    f"partition={row['partition_id']} page={row['source_page']}; "
                    f"new={self.created_count}/{self.options['target_new'] or 'unlimited'}")

    def import_batch(self, rows) -> None:
        """Check and save one batch; what it committed is indexed when it ends, even halfway."""
        with indexed_batch() as batch:
            self.check_batch(rows, batch)

    def check_batch(self, rows: list[sqlite3.Row], batch: SearchBatch) -> None:
        prepared = []
        for row in rows:
            self.state.attempt(row)
            self.run_counts["examined"] += 1
            try:
                item = self.api.details(row["media_type"], row["tmdb_id"])
                self.validate_item(item, row)
                prepared.append((row, item))
            except CandidateIssue as error:
                self.finish(row, "skipped", code=error.code, reason=str(error))
        mappings, issues = {}, {}
        for media in self.config["sources"]:
            items = [item for row, item in prepared if row["media_type"] == media]
            if items:
                media_issues = {}
                result = self.api.resolve(items, media_type=media, issues=media_issues)
                mappings.update({(media, key): value for key, value in result.items()})
                issues.update({(media, key): value for key, value in media_issues.items()})
        entities = self.api.entities(mappings.values(), claims=True) if mappings else {}
        for row, item in prepared:
            if self.target_reached() and not self.retrying_after_target:
                break  # Every remaining page ID stays pending, even after a SIGKILL.
            pair = (row["media_type"], row["tmdb_id"])
            qid = mappings.get(pair)
            try:
                if not qid:
                    code = issues.get(pair, "no_wikidata_match")
                    raise CandidateIssue(code, "No unique Wikidata match by exact identifiers.")
                entity = entities.get(qid, {})
                if not entity or "missing" in entity:
                    raise CandidateIssue("no_wikidata_match", "The Wikidata identifier does not resolve to an existing entity.")
                validate_identity(entity, item, row["media_type"])
                try:
                    work_type = confirmed_format(entity, row["media_type"], self.api, forbidden_types=COLLECTIVE_TYPES)
                except ImportIssue as error:
                    raise CandidateIssue("invalid_format", str(error)) from None
                texts = localized_movie(item, entity, self.config["languages"], MEDIA_FIELDS[row["media_type"]][0])
                if not any(value.get("wikidata_name") for value in texts.values()):
                    raise CandidateIssue("missing_title", "No usable title in the configured languages.")
                related_ids = {work_type}
                for _, properties in RELATIONS.values():
                    related_ids.update(claim_qids(entity, properties))
                related = self.api.entities(related_ids)
                if not related.get(work_type) or "missing" in related[work_type]:
                    raise CandidateIssue("invalid_format", "The confirmed type entity is unavailable.")
                self.validate_relations(row, item, qid, entity, related)
                obj = self.save_candidate(row, item, qid, entity, related, work_type)
                if obj is not None:
                    batch.add(obj)
            except ImportIssue as error:
                code = getattr(error, "code", None)
                if code is None:
                    ambiguous = any(word in str(error).casefold() for word in ("неоднознач", "несколько"))
                    code = "ambiguous_identity" if ambiguous else "identity_conflict"
                self.finish(row, "skipped", qid=qid or "", code=code, reason=str(error))

    def save_candidate(self, row, item, qid, entity, related, work_type):
        arguments = (item, qid, entity, related, self.config["languages"], self.poster(item))
        notes = {}
        keywords = {"media_type": row["media_type"], "confirmed_type": work_type, "notes": notes}
        if self.dry_id:
            obj, created = import_one(*arguments, dry_run=True, **keywords)
            duplicate = self.state.db.execute(
                "SELECT 1 FROM manifest WHERE dry_run_id=? AND dry_wikidata_id=? LIMIT 1",
                (self.dry_id, entity["id"]),
            ).fetchone()
            status = "would_duplicate" if duplicate else "would_create" if created else "would_existing"
            self.finish(row, status, obj=obj, qid=entity["id"], notes=notes)
            return
        # import_one already commits Movie/translations/M2M atomically and does
        # exact-ID deduplication. SQLite is a separate commit; a crash here may
        # undercount, but resume finds the Movie instead of creating a duplicate.
        obj, created = import_one(*arguments, track_changes=True, **keywords)
        outcome = "created" if created else "updated" if obj._import_changed else "existing"
        self.finish(row, outcome, obj=obj, qid=entity["id"], notes=notes)
        return obj
