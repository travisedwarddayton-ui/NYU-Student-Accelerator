"""CLI driver for the syllabus resource pipeline.

Sweeps one student or all students (intended for cron / backfill).

Examples:
    docker compose exec web python -m scripts.sweep_syllabus_resources \
        --email=ksm6079@nyu.edu

    docker compose exec web python -m scripts.sweep_syllabus_resources \
        --all
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.sync.syllabus_resource_pipeline.graph import run_for_student  # noqa: E402
from app.sync.syllabus_resource_pipeline.dedup import ensure_indexes  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s",
                    force=True)
log = logging.getLogger("sweep_srp")


def _list_student_emails() -> list[str]:
    """All onboarded students (read Mongo `students` collection)."""
    import os as _os
    import redis
    cli = redis.Redis(
        host=_os.environ.get("FALKOR_HOST", "falkordb"),
        port=int(_os.environ.get("FALKOR_PORT", "6379")),
        decode_responses=True,
    )
    names = cli.execute_command("GRAPH.LIST")
    emails: list[str] = []
    for n in names:
        if not n.startswith("student_"):
            continue
        body = n[len("student_"):]
        if "_" not in body:
            continue
        head, tail = body.split("_", 1)
        emails.append(head + "@" + tail.replace("_", "."))
    return emails


async def main_async(args):
    await ensure_indexes()
    if args.all:
        emails = _list_student_emails()
        log.info("sweeping %d students", len(emails))
    else:
        emails = [args.email]
    for email in emails:
        try:
            result = await run_for_student(email)
            log.info("[%s] %s", email, {
                k: v for k, v in result.items()
                if k in ("completed_syllabi", "total_urls_fetched",
                         "total_urls_cached", "total_chunks_written")
            })
        except Exception as e:
            log.exception("[%s] FAILED: %s", email, e)


def main():
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--email", help="single student email")
    g.add_argument("--all", action="store_true",
                   help="sweep every onboarded student")
    args = ap.parse_args()
    asyncio.run(main_async(args))


if __name__ == "__main__":
    main()
