"""CLI for the syllabus calendar pipeline.

Examples:
    docker compose exec web python -m scripts.sweep_syllabus_calendars \
        --email=ksm6079@nyu.edu

    docker compose exec web python -m scripts.sweep_syllabus_calendars --all
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.sync.syllabus_calendar_pipeline.graph import run_for_student  # noqa: E402
from app.sync.syllabus_calendar_pipeline.dedup import ensure_indexes  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s",
                    force=True)
log = logging.getLogger("sweep_scp")


def _list_student_emails() -> list[str]:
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
    emails = _list_student_emails() if args.all else [args.email]
    log.info("sweeping %d students", len(emails))
    for email in emails:
        try:
            result = await run_for_student(email)
            log.info("[%s] %s", email, {
                k: v for k, v in result.items()
                if k in ("completed_syllabi", "total_meetings_written",
                         "total_events_written", "total_skipped")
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
