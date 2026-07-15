"""One-shot backfill: transcripts for every YouTube reading already synced.

Sweeps every student in Mongo and runs the same idempotent ingest the sync
uses, so it is safe to re-run (already-ingested resources are skipped; pass
--retry to re-attempt earlier failures). Run inside the web container:

    docker compose exec web python -m scripts.backfill_video_transcripts [--retry]
"""
import argparse
import asyncio
import logging

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")


async def main(retry: bool) -> None:
    from app.mongo_driver import get_students_collection
    from app.populi.video_ingest import ingest_student_videos
    totals = {"candidates": 0, "ingested": 0, "no_transcript": 0, "failed": 0}
    async for doc in get_students_collection().find({}, {"email": 1}):
        email = doc["email"]
        res = await ingest_student_videos(email, retry=retry)
        for k in totals:
            totals[k] += res.get(k, 0)
        print(f"{email}: {res}")
    print(f"TOTAL: {totals}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--retry", action="store_true",
                    help="re-attempt resources that previously failed or had no transcript")
    asyncio.run(main(ap.parse_args().retry))
