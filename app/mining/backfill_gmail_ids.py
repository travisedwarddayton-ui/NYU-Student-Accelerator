"""One-time backfill: match Gmail message IDs to existing EmailThread nodes."""

import asyncio
import logging

import httpx

from app.neo4j_driver import get_student_graph
from app.store import get_student_by_email
from app.sync.run import _ensure_fresh_token
from app.falkordb_helpers import rows_to_dicts, first_dict, node_props

logger = logging.getLogger(__name__)


async def backfill_gmail_ids(student_email: str):
    """Fetch Gmail message IDs and write them to matching EmailThread nodes."""
    student = get_student_by_email(student_email)
    if not student:
        logger.error(f"Student not found: {student_email}")
        return

    token = await _ensure_fresh_token(student)
    url = "https://gmail.googleapis.com/gmail/v1/users/me/messages"
    headers = {"Authorization": f"Bearer {token}"}
    # Use student-specific graph for isolation
    graph = get_student_graph(student_email)

    total_matched = 0
    params = {"maxResults": 100}

    async with httpx.AsyncClient(timeout=30.0) as client:
        while True:
            resp = await client.get(url, params=params, headers=headers)
            if resp.status_code != 200:
                break
            data = resp.json()
            msg_stubs = data.get("messages", [])

            # Fetch metadata for each message in this page
            for stub in msg_stubs:
                msg_id = stub["id"]
                detail = await client.get(
                    f"{url}/{msg_id}",
                    params={"format": "metadata", "metadataHeaders": ["Subject"]},
                    headers=headers,
                )
                if detail.status_code != 200:
                    continue

                msg = detail.json()
                subject = None
                for h in msg.get("payload", {}).get("headers", []):
                    if h["name"].lower() == "subject":
                        subject = h["value"]
                        break

                if not subject:
                    continue

                # Match to Neo4j EmailThread by subject + student_email
                result = graph.query("""
                    MATCH (e:EmailThread {subject: $subject, student_email: $email})
                    WHERE e.gmail_id IS NULL
                    SET e.gmail_id = $gmail_id
                    RETURN count(e) AS matched
                    """, {"subject": subject, "email": student_email, "gmail_id": msg_id})
                matched = result.result_set[0][0]
                total_matched += matched

            next_token = data.get("nextPageToken")
            if not next_token:
                break
            params["pageToken"] = next_token

            if total_matched % 100 == 0 and total_matched > 0:
                logger.info(f"Backfilled {total_matched} gmail_ids so far")

    logger.info(f"Backfill complete: {total_matched} EmailThread nodes updated with gmail_id")
    return total_matched


if __name__ == "__main__":
    import sys
    logging.basicConfig(level=logging.INFO)
    email = sys.argv[1] if len(sys.argv) > 1 else "tseal3@wgu.edu"
    asyncio.run(backfill_gmail_ids(email))
