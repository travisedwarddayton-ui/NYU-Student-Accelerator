"""Universal agent-projection contract — `:LMSChunk` projections of
non-text graph nodes so every chat agent can find them via semantic
retrieval.

The invariant (committed 2026-05-28):

  Every graph node the platform reasons over has a `:LMSChunk`
  projection with a Voyage embedding, written at the same time the
  source node is written.

The projection chunk:
  * lives at id `{source_kind}:{source_node_id}:proj`
  * carries the same `embedding_model = 'voyage-3-large'` tag the
    canonical retrieval path filters on
  * is linked from the source node via `HAS_CHUNK` so
    `app/graph/semantic_search.py` picks it up uniformly without any
    new label awareness
  * is idempotent via MERGE — safe to re-run, safe to overwrite text
    if the source node's content drifted

Callers:
  * `project_one`  — single projection, caller provides the embedding
  * `project_batch` — many projections; helper batches one Voyage call

Pipelines that create graph nodes MUST call one of these in their write
step.  See AGENTS.md or any of:
  - app/sync/syllabus_calendar_pipeline/graph.py::_write_calendar
  - app/sync/syllabus_resource_pipeline/graph.py::_write_to_graph
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timezone

from app.graph.embedder import embed_texts

logger = logging.getLogger(__name__)


PROJECTION_MODEL = "voyage-3-large"


@dataclass
class ProjectionRecord:
    """One projection to write.  text is what gets embedded + indexed; the
    source_node_label + source_node_key_prop + source_node_id triple
    pins the MERGE to a specific node."""

    source_kind: str               # enum: see audit in the project plan
    source_node_label: str         # e.g. "SyllabusEvent"
    source_node_key_prop: str      # e.g. "event_id"
    source_node_id: str            # e.g. the hash-derived event_id
    text: str                      # natural-language projection text


def projection_chunk_id(source_kind: str, source_node_id: str) -> str:
    return f"{source_kind}:{source_node_id}:proj"


def project_one(
    graph,
    *,
    student_email: str,
    record: ProjectionRecord,
    embedding: list[float],
) -> str:
    """Write one projection chunk + HAS_CHUNK edge.  Returns the chunk id.

    Idempotent: re-running with the same record + embedding is a no-op
    on the link and refreshes the text/embedding on the chunk.
    """
    chunk_id = projection_chunk_id(record.source_kind, record.source_node_id)
    now = datetime.now(timezone.utc).isoformat()
    cypher = (
        f"MATCH (src:{record.source_node_label} "
        f"  {{{record.source_node_key_prop}: $sid, student_email: $email}}) "
        "MERGE (k:LMSChunk {id: $chunk_id, student_email: $email}) "
        "  ON CREATE SET k.text = $text, k.embedding = $emb, "
        "    k.embedding_model = $model, k.source_kind = $source_kind, "
        "    k.source_node_id = $sid, k.is_projection = true, "
        "    k.created_at = $now "
        "  ON MATCH SET k.text = $text, k.embedding = $emb, "
        "    k.embedding_model = $model "
        "MERGE (src)-[:HAS_CHUNK]->(k) "
        "RETURN k.id"
    )
    graph.query(cypher, {
        "sid": record.source_node_id,
        "email": student_email,
        "chunk_id": chunk_id,
        "text": record.text,
        "emb": embedding,
        "model": PROJECTION_MODEL,
        "source_kind": record.source_kind,
        "now": now,
    })
    return chunk_id


async def project_batch(
    graph,
    *,
    student_email: str,
    records: list[ProjectionRecord],
) -> int:
    """Embed all texts in one Voyage call, then write all projections.

    Per-record write failures are logged + counted but don't halt the
    batch — partial success is preferable to all-or-nothing because a
    single bad source node shouldn't lose the rest of a sweep.
    """
    if not records:
        return 0
    texts = [r.text for r in records]
    try:
        vecs = await asyncio.to_thread(
            embed_texts, texts, input_type="document",
        )
    except Exception as e:
        logger.exception("projection batch embed failed: %s", e)
        return 0
    if len(vecs) != len(records):
        logger.warning("projection batch embed returned %d vecs for %d records",
                       len(vecs), len(records))
        return 0
    written = 0
    for rec, vec in zip(records, vecs):
        try:
            project_one(graph, student_email=student_email,
                        record=rec, embedding=vec)
            written += 1
        except Exception as e:
            logger.warning("projection write failed for %s/%s: %s",
                           rec.source_kind, rec.source_node_id, e)
    return written


# ── Standard projection-text builders ──────────────────────────────────
# Pipelines call these so the projection text format is consistent
# across kinds. Adding a new kind?  Add its builder here.

_WEEKDAY_LABELS = {
    "mon": "Mon", "tue": "Tue", "wed": "Wed", "thu": "Thu",
    "fri": "Fri", "sat": "Sat", "sun": "Sun",
}


def text_for_class_meeting(*,
                           course_code: str,
                           section: str | None,
                           weekdays: list[str],
                           start_time: str | None,
                           end_time: str | None,
                           room: str | None,
                           instructor: str | None) -> str:
    days = "+".join(_WEEKDAY_LABELS.get((d or "").lower()[:3], d.title())
                    for d in weekdays or []) or "TBA"
    when = (f"{start_time}-{end_time}"
            if start_time and end_time else (start_time or end_time or "TBA"))
    section_label = f" (Section {section})" if section else ""
    where = (room or "").strip()
    who = (instructor or "").strip()
    parts = [
        f"Class meeting · {course_code or '(unknown course)'}{section_label}",
        f"{days} {when}",
    ]
    if where:
        parts.append(where)
    if who:
        parts.append(who)
    return " · ".join(parts)


def text_for_syllabus_event(*,
                            course_code: str,
                            date_iso: str,
                            kind: str,
                            title: str,
                            section: str | None = None) -> str:
    kind_pretty = (kind or "event").replace("_", " ").title()
    try:
        when = datetime.fromisoformat(date_iso)
        weekday = when.strftime("%A")
        date_label = f"{date_iso} ({weekday})"
    except Exception:
        date_label = date_iso
    section_label = f" §{section}" if section else ""
    return (f"{kind_pretty} · {course_code or '(unknown course)'}{section_label} "
            f"· {date_label} · {title or '(untitled)'}")


def text_for_lms_course(*, code: str, title: str, term: str | None) -> str:
    parts = [f"Course · {code or '(unknown code)'}"]
    if title:
        parts.append(title)
    if term:
        parts.append(term)
    return " · ".join(parts)


def text_for_lms_module(*, course_code: str, title: str) -> str:
    return f"Module · {course_code or '(unknown course)'} · {title or '(untitled)'}"


def text_for_lms_grade(*, course_code: str, item: str,
                       earned: float | None, possible: float | None,
                       pct: float | None, when_iso: str | None) -> str:
    score = ""
    if earned is not None and possible is not None and possible:
        score = f" · {earned:g}/{possible:g}"
    pct_label = ""
    if pct is not None:
        pct_label = f" ({pct:g}%)"
    when_label = f" · {when_iso}" if when_iso else ""
    return (f"Grade · {course_code or '(unknown course)'} · "
            f"{item or '(untitled)'}{score}{pct_label}{when_label}")


def text_for_office_hours(*, course_code: str | None,
                          instructor: str | None,
                          weekdays: list[str],
                          start_time: str | None,
                          end_time: str | None,
                          location: str | None,
                          notes: str | None) -> str:
    days = "+".join(_WEEKDAY_LABELS.get((d or "").lower()[:3], d.title())
                    for d in weekdays or [])
    when = (f"{start_time}-{end_time}"
            if start_time and end_time else (start_time or end_time or ""))
    parts = [f"Office hours · {course_code or '(unknown course)'}"]
    if instructor:
        parts.append(instructor)
    when_label = " ".join(p for p in (days, when) if p)
    if when_label:
        parts.append(when_label)
    elif notes:
        parts.append(notes)
    if location:
        parts.append(location)
    if notes and (days or when):
        parts.append(f"({notes})")
    return " · ".join(parts)


def text_for_email_action_item(*, description: str,
                               action_type: str | None,
                               priority: str | None,
                               due_date: str | None,
                               source_email_subject: str | None) -> str:
    parts = [f"Action item · {description or '(untitled)'}"]
    if due_date:
        parts.append(f"due {due_date}")
    if priority and priority.lower() != "normal":
        parts.append(f"priority: {priority}")
    if action_type and action_type.lower() != "other":
        parts.append(action_type)
    if source_email_subject:
        parts.append(f"from email: {source_email_subject[:60]}")
    return " · ".join(parts)


def text_for_email_deadline(*, title: str,
                            due_date: str | None,
                            course_code: str | None,
                            deadline_type: str | None,
                            source_email_subject: str | None) -> str:
    parts = [f"Deadline · {title or '(untitled)'}"]
    if due_date:
        parts.append(f"due {due_date}")
    if course_code:
        parts.append(course_code)
    if deadline_type and deadline_type.lower() != "other":
        parts.append(deadline_type)
    if source_email_subject:
        parts.append(f"from email: {source_email_subject[:60]}")
    return " · ".join(parts)


def text_for_lms_calendar_event(*, course_code: str | None,
                                start_iso: str, end_iso: str | None,
                                title: str, location: str | None) -> str:
    when_label = start_iso
    try:
        s = datetime.fromisoformat(start_iso.replace("Z", "+00:00"))
        when_label = s.strftime("%Y-%m-%d %H:%M (%A)")
    except Exception:
        pass
    parts = [f"Calendar · {course_code or '(no course)'}",
             when_label, title or "(untitled)"]
    if location:
        parts.append(location)
    return " · ".join(parts)
