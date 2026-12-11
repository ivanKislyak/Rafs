"""Animation campaign manifest. Written with AI assistance (OpenAI Codex).

SQLite owns discovery cursors, cache, results and the practical creation count.
Movie writes commit separately; a crash between the two stores may undercount.
"""

import csv
import json
import sqlite3
import time
import uuid
from contextlib import closing
from datetime import date, timedelta
from itertools import zip_longest
from pathlib import Path

from django.core.management.base import CommandError
from django.utils import timezone

from movies.management.commands.import_popular_movies import State

IMPORTER = "animation-v2"
SCHEMA_VERSION = 2
MAX_PAGES = 500
RECENT = "recent"  # config["window"] of a sliding-window campaign (--recent-days).
# Skips that a fresh title often outgrows: its Wikidata item, label or type appears days or weeks later.
FRESH_RETRY_CODES = ("no_wikidata_match", "missing_title", "invalid_format")
# Columns added after schema 2; older manifests get them on open, older code ignores them.
ADDED_COLUMNS = {
    "manifest": ("checked_on", "TEXT NOT NULL DEFAULT ''"),
    "cache": ("stored_at", "REAL"),
}
# A sliding window revives a retired partition when it needs the same dates again.
REOPEN = "page=0,pages=NULL,status='pending',limited=0"


def today() -> date:
    """The campaign's calendar day (settings.TIME_ZONE); tests replace it."""
    return timezone.localdate()


def saved_config(directory, *, versions=None, command="import_animation"):
    """Inspect read-only, before touching a foreign manifest or even its lock."""
    path = Path(directory).resolve() / "state.sqlite3"
    if not path.exists() or not path.stat().st_size:
        return None
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not tables:
                return None  # Interrupted initialization, no campaign could have committed.
            if "meta" not in tables:
                raise ValueError
            values = dict(db.execute("SELECT key,value FROM meta"))
            config = json.loads(values.get("config", "null"))
            accepted = versions if versions is not None else {
                ("animation-v1", 1), (IMPORTER, SCHEMA_VERSION),
            }
            if not isinstance(config, dict) or (config.get("importer"), config.get("schema_version")) not in accepted:
                raise ValueError
            uuid.UUID(json.loads(values["campaign"]))
            required = {"position", "media_type", "tmdb_id", "status", "movie_pk", "wikidata_id",
                        "reason_code", "reason", "attempts", "partition_id", "source_page",
                        "dry_run_id", "dry_status", "dry_wikidata_id", "dry_reason_code", "dry_reason"}
            if not {"manifest", "partitions", "cache"} <= tables:
                raise ValueError
            if not {"key", "value"} <= {row[1] for row in db.execute("PRAGMA table_info(cache)")}:
                raise ValueError
            if not required <= {row[1] for row in db.execute("PRAGMA table_info(manifest)")}:
                raise ValueError
            partition_fields = {"id", "media_type", "mode", "lower_date", "upper_date", "page", "pages", "status", "limited"}
            if not partition_fields <= {row[1] for row in db.execute("PRAGMA table_info(partitions)")}:
                raise ValueError
            return config
    except (sqlite3.Error, ValueError, KeyError, TypeError):
        raise CommandError(f"State-dir is not a compatible {command} campaign; use a separate directory.") from None


class AnimationState(State):
    read_config = staticmethod(saved_config)
    importer = IMPORTER

    def __init__(self, directory, config):
        previous = self.read_config(directory)
        if previous is not None and {**previous, "importer": self.importer, "schema_version": SCHEMA_VERSION} != config:
            raise CommandError("State-dir belongs to another database or selection; use a separate directory.")
        self.directory = Path(directory).resolve()
        self.directory.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.directory / "state.sqlite3")
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript("""
            BEGIN;
            CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS cache (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS manifest (
                position INTEGER PRIMARY KEY AUTOINCREMENT,
                media_type TEXT NOT NULL, tmdb_id INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending', movie_pk INTEGER,
                partition_id INTEGER, source_page INTEGER NOT NULL DEFAULT 0,
                wikidata_id TEXT NOT NULL DEFAULT '', reason_code TEXT NOT NULL DEFAULT '',
                reason TEXT NOT NULL DEFAULT '', attempts INTEGER NOT NULL DEFAULT 0,
                dry_run_id TEXT NOT NULL DEFAULT '', dry_status TEXT NOT NULL DEFAULT '',
                dry_wikidata_id TEXT NOT NULL DEFAULT '',
                dry_reason_code TEXT NOT NULL DEFAULT '', dry_reason TEXT NOT NULL DEFAULT '',
                UNIQUE(media_type,tmdb_id)
            );
            CREATE INDEX IF NOT EXISTS animation_pending ON manifest(status,position);
            CREATE TABLE IF NOT EXISTS partitions (
                id INTEGER PRIMARY KEY, media_type TEXT NOT NULL, mode TEXT NOT NULL,
                lower_date TEXT NOT NULL DEFAULT '', upper_date TEXT NOT NULL DEFAULT '',
                page INTEGER NOT NULL DEFAULT 0, pages INTEGER,
                status TEXT NOT NULL DEFAULT 'pending', limited INTEGER NOT NULL DEFAULT 0,
                UNIQUE(media_type,mode,lower_date,upper_date)
            );
        """)
        for table, (column, definition) in ADDED_COLUMNS.items():
            if column not in {row[1] for row in self.db.execute(f"PRAGMA table_info({table})")}:
                self.db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
        if previous is None:
            self._meta("config", config)
            self._meta("campaign", str(uuid.uuid4()))
            self.db.executemany(
                "INSERT INTO partitions(media_type,mode,lower_date,upper_date) VALUES (?,?,?,?)",
                self.initial_partitions(config),
            )
        elif previous.get("schema_version") == 1:
            # Same manifest layout: keep all IDs, results, cache and cursors.
            # No reading or reconstruction from the removed Django journal.
            self._meta("config", config)
        self.db.commit()
        self.campaign = self.meta("campaign")

    def initial_partitions(self, config):
        if config.get("window") == RECENT:
            return  # open_window adds this run's window instead.
        for media in config["sources"]:
            yield media, "unfiltered", "", ""
            yield media, "dated", config["date_from"], config["date_to"]

    def window_partitions(self, config: dict, lower: str, upper: str):
        """The partitions of one sliding window: dated only, no unfiltered pass."""
        for media in config["sources"]:
            yield media, "dated", lower, upper

    def open_window(self, config: dict, lower: str, upper: str) -> None:
        """Retire every earlier partition and open this run's window from page 1.

        The window is scanned again on every run, even an interrupted one; IDs already in the
        manifest stay where they are, so a rescan adds only new titles.
        """
        with self.db:
            self.db.execute("UPDATE partitions SET status='retired' WHERE status!='retired'")
            for partition in self.window_partitions(config, lower, upper):
                self.db.execute("INSERT INTO partitions(media_type,mode,lower_date,upper_date) VALUES (?,?,?,?) "
                                f"ON CONFLICT(media_type,mode,lower_date,upper_date) DO UPDATE SET {REOPEN}", partition)

    def cached(self, key: str, max_age: float | None = None) -> tuple[bool, object]:
        """A cached response; with max_age (seconds) an older one, or one of unknown age, is a miss."""
        row = self.db.execute("SELECT value,stored_at FROM cache WHERE key=?", (key,)).fetchone()
        if row is None:
            return False, None
        if max_age is not None and (row[1] is None or time.time() - row[1] > max_age):
            return False, None
        return True, json.loads(row[0])

    def put(self, key: str, value: object) -> None:
        self.db.execute("INSERT OR REPLACE INTO cache(key,value,stored_at) VALUES (?,?,?)",
                        (key, json.dumps(value, ensure_ascii=False), time.time()))
        self.db.commit()

    def purge_cache(self, max_age: float) -> int:
        """Drop responses older than max_age seconds, so a permanent state-dir does not grow forever."""
        with self.db:
            return self.db.execute("DELETE FROM cache WHERE stored_at IS NULL OR stored_at<?",
                                   (time.time() - max_age,)).rowcount

    def requeue_fresh_skips(self, retries: int, day: date) -> int:
        """Skips of FRESH_RETRY_CODES go back to pending, each at most `retries` times, ever more spaced.

        A row checked n times waits 2**(n-1) days since its last check: with 5 retries the checks
        fall on days 0, 1, 3, 7, 15 and 31 after discovery. Rows checked before checked_on existed
        count as checked long ago.
        """
        marks = ",".join("?" * len(FRESH_RETRY_CODES))
        with self.db:
            return self.db.execute(
                f"UPDATE manifest SET status='pending' WHERE status='skipped' AND reason_code IN ({marks}) "
                "AND attempts BETWEEN 1 AND ? "
                "AND (checked_on='' OR julianday(?)-julianday(checked_on) >= (1 << (attempts-1)))",
                (*FRESH_RETRY_CODES, retries, day.isoformat()),
            ).rowcount

    def _meta(self, key, value):
        self.db.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (key, json.dumps(value)))

    def next_partition(self, media):
        return self.db.execute("SELECT * FROM partitions WHERE media_type=? AND status='pending' ORDER BY id LIMIT 1",
                               (media,)).fetchone()

    def save_pages(self, pages):
        """Store every ID AND all page/split cursors in a single durable commit."""
        with self.db:
            streams = [[(part["media_type"], row["id"], part["id"], part["page"] + 1)
                        for row in data["results"]] for part, data in pages]
            for group in zip_longest(*streams):
                for pair in group:
                    if pair:
                        self.db.execute("INSERT OR IGNORE INTO manifest(media_type,tmdb_id,partition_id,source_page) VALUES (?,?,?,?)", pair)
            for part, data in pages:
                page = part["page"] + 1
                total = data["total_pages"]
                overflow = total > MAX_PAGES or data.get("total_results", 0) > MAX_PAGES * 20
                # Any partition with dates splits (country passes of a window too); a retired half is reopened.
                if part["lower_date"] and page == 1 and overflow and part["lower_date"] != part["upper_date"]:
                    start, stop = date.fromisoformat(part["lower_date"]), date.fromisoformat(part["upper_date"])
                    middle = start + (stop - start) // 2
                    for lower, upper in [(start, middle), (middle + timedelta(days=1), stop)]:
                        self.db.execute("INSERT INTO partitions(media_type,mode,lower_date,upper_date) VALUES (?,?,?,?) "
                                        f"ON CONFLICT(media_type,mode,lower_date,upper_date) DO UPDATE SET {REOPEN} "
                                        "WHERE status='retired'",
                                        (part["media_type"], part["mode"], lower.isoformat(), upper.isoformat()))
                    self.db.execute("UPDATE partitions SET page=1,pages=?,status='split' WHERE id=?", (total, part["id"]))
                    continue
                # Freeze the size observed on the first page, never request 501.
                pages_count = part["pages"] if part["pages"] is not None else min(total, MAX_PAGES)
                done = page >= pages_count or not data["results"]
                self.db.execute("UPDATE partitions SET page=?,pages=?,status=?,limited=? WHERE id=?",
                                (page, pages_count, "done" if done else "pending",
                                 int(overflow or part["limited"]), part["id"]))

    def candidates(self, limit, dry_run_id=None, retry_skipped=False, retry_reason=None):
        query = "SELECT * FROM manifest WHERE (status IN ('pending','error')"
        parameters = []
        if dry_run_id and retry_skipped:
            # A dry run leaves the real statuses alone, so it reads the skipped rows directly.
            query += " OR (status='skipped' AND reason_code=?)" if retry_reason else " OR status='skipped'"
            parameters += [retry_reason] if retry_reason else []
        query += ")"
        if dry_run_id:
            query += " AND dry_run_id!=?"
            parameters.append(dry_run_id)
        return self.db.execute(query + " ORDER BY position LIMIT ?", [*parameters, limit]).fetchall()

    def skipped_after(self, position: int, limit: int, retry_reason: str | None = None) -> list[sqlite3.Row]:
        """Skipped rows after a position, in order: a retry walks each once, even a row that is skipped again."""
        query, parameters = "SELECT * FROM manifest WHERE status='skipped' AND position>?", [position]
        if retry_reason:
            query += " AND reason_code=?"
            parameters.append(retry_reason)
        return self.db.execute(query + " ORDER BY position LIMIT ?", [*parameters, limit]).fetchall()

    def retry_skipped(self, retry_reason: str | None = None) -> int:
        """Skipped rows go back to pending; with retry_reason only those skipped for that reason_code."""
        query, parameters = "UPDATE manifest SET status='pending' WHERE status='skipped'", []
        if retry_reason:
            query += " AND reason_code=?"
            parameters.append(retry_reason)
        return self.db.execute(query, parameters).rowcount

    def attempt(self, row):
        with self.db:
            self.db.execute("UPDATE manifest SET attempts=attempts+1,checked_on=? WHERE position=?",
                            (today().isoformat(), row["position"]))

    def finish(self, row, status, *, movie_pk=None, qid="", code="", reason="", dry_run_id=None):
        with self.db:
            if dry_run_id:
                self.db.execute("UPDATE manifest SET dry_run_id=?,dry_status=?,dry_wikidata_id=?,dry_reason_code=?,dry_reason=? WHERE position=?",
                                (dry_run_id, status, qid, code, reason, row["position"]))
            else:
                self.db.execute("UPDATE manifest SET status=?,movie_pk=?,wikidata_id=?,reason_code=?,reason=? WHERE position=?",
                                (status, movie_pk, qid, code, reason, row["position"]))

    def created_count(self):
        return self.db.execute("SELECT COUNT(*) FROM manifest WHERE status='created'").fetchone()[0]

    def statistics(self, dry_run_id=None):
        candidates = dict(self.db.execute("SELECT status,COUNT(*) FROM manifest GROUP BY status").fetchall())
        result = {
            "failed_runs": self.meta("failed_runs", 0),
            "interrupted_runs": self.meta("interrupted_runs", 0),
            "candidates": candidates,
            "discovered": sum(candidates.values()),
            "processed": sum(value for key, value in candidates.items() if key not in {"pending", "error"}),
            "skips_by_reason": dict(self.db.execute("SELECT reason_code,COUNT(*) FROM manifest WHERE status='skipped' GROUP BY reason_code").fetchall()),
            "attempts": self.db.execute("SELECT COALESCE(SUM(attempts),0) FROM manifest").fetchone()[0],
            "coverage_limited_partitions": self.db.execute("SELECT COUNT(*) FROM partitions WHERE limited=1 AND status!='retired'").fetchone()[0],
            "pending_partitions": self.db.execute("SELECT COUNT(*) FROM partitions WHERE status='pending'").fetchone()[0],
        }
        if dry_run_id:
            result["dry_run"] = dict(self.db.execute("SELECT dry_status,COUNT(*) FROM manifest WHERE dry_run_id=? GROUP BY dry_status",
                                                     (dry_run_id,)).fetchall())
            result["dry_skips_by_reason"] = dict(self.db.execute("SELECT dry_reason_code,COUNT(*) FROM manifest WHERE dry_run_id=? AND dry_status='skipped' GROUP BY dry_reason_code",
                                                                 (dry_run_id,)).fetchall())
        return result

    def report(self, summary=None):
        for filename, table, order in [("import_report.csv", "manifest", "position"), ("discovery_report.csv", "partitions", "id")]:
            cursor = self.db.execute(f"SELECT * FROM {table} ORDER BY {order}")
            temporary = self.directory / (filename + ".tmp")
            with temporary.open("w", encoding="utf-8-sig", newline="") as stream:
                writer = csv.writer(stream)
                writer.writerow([column[0] for column in cursor.description])
                writer.writerows(cursor)
            temporary.replace(self.directory / filename)
        if summary is not None:
            self.write_summary(summary)

    def write_summary(self, summary):
        temporary = self.directory / "summary.json.tmp"
        temporary.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        temporary.replace(self.directory / "summary.json")
