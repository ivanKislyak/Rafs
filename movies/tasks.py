import subprocess
import sys
import tempfile
from django.conf import settings
from django.core.management import call_command

from celery import shared_task
from celery.utils.log import get_task_logger
from .services.wikidata import fetch_movie_details_raw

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
    def try_except_call_command(command: str, **flags: Any):
        try:
            call_command(command, **flags)
        except Exception:
            logger.exception("Command %s failed", command)

    commands_list = (
        ("import_series", {"recent_days": 7}),
        ("import_all_movies", {"recent_days": 7}),
        ("reindex_search", {"types": "movie,person,studio"}),
    )

    for main, flag_cmd in commands_list:
        try_except_call_command(main, **flag_cmd)