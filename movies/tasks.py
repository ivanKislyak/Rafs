import contextlib
import io
import json
import subprocess
import sys
import tempfile
import time

from django.conf import settings
from django.core.management import CommandError, call_command
from django.core.mail import EmailMessage
from django.db import connection
from django.utils import timezone

from celery import shared_task
from celery.exceptions import SoftTimeLimitExceeded
from celery.utils.log import get_task_logger
from typing import Any

from .services.wikidata import fetch_movie_details_raw
from movies.models import Movie

from requests.exceptions import Timeout

logger = get_task_logger(__name__)

IMPORT_SOFT_LIMIT = 5400
IMPORT_HARD_LIMIT = 5700  # 5 minutes after the soft limit to stop the step and send the report
LOCK_BUSY_MESSAGES = ("Другой импорт RAFS уже работает", "уже запущен")
STOP_RETURNCODES = (130, 143)  # SIGINT, SIGTERM

@shared_task(
    ignore_result=True,
    autoretry_for=(Timeout,),
    retry_kwargs={"max_retries": 1, "countdown": 3},
)
def check_wikidata_movie(qid: str):
    payload = fetch_movie_details_raw(qid)
    entities = payload["entities"]

    if qid not in entities:
        logger.warning("Warning! Missed Q-ID(%s)" % qid)
        return

    movie_data = entities.get(qid, {})

    if "missing" in movie_data:
        logger.warning("Warning! A missing key. Q-ID: %s" % qid)
        return

    title = movie_data.get("labels", {}).get("en", {}).get("value", qid)
    logger.info("qid=%s title=%s" % (qid, title))

@shared_task(ignore_result=True)
def dry_run_animation_import():
    out_dir = tempfile.mkdtemp()
    logger.info("Dry-run state dir: %s" % out_dir)
    subprocess.run(
            [sys.executable, "manage.py", "import_animation", "--dry-run", "--max-candidates=3", f"--state-dir={out_dir}"],
            cwd=settings.BASE_DIR,
            check=True,
        )

def import_counts(output: str) -> str:
    """Returns ", created=N, skipped=N" from the JSON summary in the last line of the output, or "" without one"""
    try:
        run = json.loads(output.strip().rsplit("\n", 1)[-1])["run"]
        return f", created={run.get('created', 0)}, skipped={run.get('skipped', 0)}"
    except (ValueError, KeyError, TypeError, AttributeError):
        return ""

@shared_task(
    ignore_result=True,
    soft_time_limit=IMPORT_SOFT_LIMIT,
    time_limit=IMPORT_HARD_LIMIT,
)
def import_daily():
    started_at = timezone.now()
    started = time.monotonic()
    step_logs: list[str] = []
    failed_commands: list[str] = []

    def soft_limit_passed() -> bool:
        # The importers catch every Exception themselves, so SoftTimeLimitExceeded may arrive here
        # as a CommandError or a database error. The clock recognises it in any wrapping
        # (minus 5 seconds: Celery starts its timer slightly before this code).
        return time.monotonic() - started >= IMPORT_SOFT_LIMIT - 5

    def try_except_call_command(command: str, **flags: Any) -> str:
        """Runs one step, logs it and returns its status: OK, FAILED, BUSY or INTERRUPTED"""
        t0 = time.monotonic()
        output = io.StringIO()
        status, error = "OK", ""
        try:
            with contextlib.redirect_stdout(output):
                call_command(command, **flags)
        except SoftTimeLimitExceeded as exc:
            status, error = "INTERRUPTED", f" — {type(exc).__name__}: {exc}"
            logger.warning("Command %s interrupted by the soft time limit", command)
        except Exception as exc:
            error = f" — {type(exc).__name__}: {exc}"
            if soft_limit_passed() or (isinstance(exc, CommandError) and exc.returncode in STOP_RETURNCODES):
                status = "INTERRUPTED"
                logger.warning("Command %s interrupted: %s", command, exc)
            elif isinstance(exc, CommandError) and any(text in str(exc) for text in LOCK_BUSY_MESSAGES):
                status = "BUSY"
                logger.warning("Command %s did not start: %s", command, exc)
            else:
                status = "FAILED"
                logger.exception("Command %s failed", command)

        elapsed = time.monotonic() - t0
        if status != "OK":
            failed_commands.append(command)
        step_logs.append(f"[{status}] {command} ({elapsed:.1f}s){import_counts(output.getvalue())}{error}")
        return status

    titles_on_start = Movie.objects.count()
    commands_list = (
        ("import_series", {"recent_days": 7}),
        ("import_all_movies", {"recent_days": 7}),
        ("reindex_search", {"types": "movie,person,studio"}),
        ("sync_imdb_ratings", {}),
        ("recalculate_rank_scores", {}),
    )

    skip_all = skip_imports = False
    for main, flag_cmd in commands_list:
        if skip_all:
            step_logs.append(f"[SKIPPED] {main} — the chain was stopped")
            continue
        if skip_imports and main.startswith("import_"):
            step_logs.append(f"[SKIPPED] {main} — another import is running")
            continue
        status = try_except_call_command(main, **flag_cmd)
        skip_all = status == "INTERRUPTED"
        skip_imports = skip_imports or status == "BUSY"

    if skip_all and not connection.in_atomic_block:
        # The limit may cut a query halfway and leave the connection unusable; the report needs a fresh one.
        connection.close()

    titles_at_the_end = Movie.objects.count()
    diff = titles_at_the_end - titles_on_start
    total_elapsed = (timezone.now() - started_at).total_seconds()
    status = f"FAILED ({', '.join(failed_commands)})" if failed_commands else "OK"

    if diff > 0:
        email_subject = f"[RAFS] Daily Import {status}: +{diff} titles (total {titles_at_the_end})"
    else:
        email_subject = f"[RAFS] Daily Import {status}: no new titles (total {titles_at_the_end})"

    started_at_local = timezone.localtime(started_at)
    body_lines = [
        f"Started: {started_at_local.strftime('%Y-%m-%d %H:%M:%S %Z')}",
        f"Duration: {total_elapsed / 60:.1f} min",
        "",
        "Catalog:",
        f"  Before: {titles_on_start}",
        f"  After:  {titles_at_the_end}",
        f"  Added:  {diff:+d}",
        "",
        "Steps:",
        *[f"  {line}" for line in step_logs],
    ]

    try:
        EmailMessage(
            subject=email_subject,
            body="\n".join(body_lines),
            to=[settings.FEEDBACK_EMAIL],
        ).send()
    except Exception:
        logger.exception("Daily import report was not sent")
