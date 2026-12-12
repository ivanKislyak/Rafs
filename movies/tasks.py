import subprocess
import sys
import tempfile
import time

from django.conf import settings
from django.core.management import call_command
from django.core.mail import EmailMessage
from django.utils import timezone

from celery import shared_task
from celery.utils.log import get_task_logger
from typing import Any

from .services.wikidata import fetch_movie_details_raw
from movies.models import Movie

from requests.exceptions import Timeout

logger = get_task_logger(__name__)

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

@shared_task(
    ignore_result=True,
    soft_time_limit=5400,
)
def import_daily():
    started_at = timezone.now()
    step_logs: list[str] = []
    failed_commands: list[str] = []

    def try_except_call_command(command: str, **flags: Any):
        t0 = time.monotonic()
        try:
            call_command(command, **flags)
            elapsed = time.monotonic() - t0
            step_logs.append(f"[OK] {command} ({elapsed:.1f}s)")
        except Exception as exc:
            elapsed = time.monotonic() - t0
            failed_commands.append(command)
            step_logs.append(f"[FAILED] {command} ({elapsed:.1f}s) — {type(exc).__name__}: {exc}")
            logger.exception("Command %s failed", command)

    titles_on_start = Movie.objects.count()
    commands_list = (
        ("import_series", {"recent_days": 7}),
        ("import_all_movies", {"recent_days": 7}),
        ("reindex_search", {"types": "movie,person,studio"}),
    )

    for main, flag_cmd in commands_list:
        try_except_call_command(main, **flag_cmd)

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

    EmailMessage(
        subject=email_subject,
        body="\n".join(body_lines),
        to=[settings.FEEDBACK_EMAIL],
    ).send(fail_silently=True)