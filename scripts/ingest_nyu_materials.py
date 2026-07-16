"""Ingest local PDFs as course materials for the NYU test student, reusing the
app's own Populi materials pipeline (GridFS bucket `populi_materials` + the
(:LMSCourse)-[:HAS_RESOURCE]->(:LMSResource) graph shape). No Populi browser
session — we upload the bytes and write the same two graph statements
persist_course_files() writes, so the reader + local-Qwen embedder work unchanged.

Run INSIDE a container with the NYU env (MONGO_DB=nyu_accelerator, FALKOR_DB_PREFIX
=nyu_student_) and the books dir mounted at $NYU_BOOKS_DIR. Idempotent per (course,
filename): a resource whose lms_id already has a mongo_id is skipped.

    python scripts/ingest_nyu_materials.py            # ingest only (embed_status=pending)
    python scripts/ingest_nyu_materials.py --embed    # then drain-embed via local Qwen :8002
"""
from __future__ import annotations
import asyncio, os, re, sys
from pathlib import Path
from motor.motor_asyncio import AsyncIOMotorGridFSBucket

from app.mongo_driver import get_db
from app.neo4j_driver import get_student_graph

EMAIL = os.environ.get("NYU_TEST_EMAIL", "test@nyu.edu")
BOOKS = Path(os.environ.get("NYU_BOOKS_DIR", "/books"))

# course lms_id  ->  directory under BOOKS  (lms_id must match the seeded :LMSCourse)
COURSES = {
    "CCEA-UH-1009X": "CCEA-UH-1009X_1001-Nights",
    "CCOL-UH-1013":  "CCOL-UH-1013_Colonialism-Postcolonialism",
    "CCOL-UH-1026":  "CCOL-UH-1026_Migration",
    "CCOL-UH-1002":  "CCOL-UH-1002_Indigeneity",
    "CORE-UA-400":   "CORE-UA-400_Cosmopolitan-Imagination",
    "GWM-UF-201":    "GWM-UF-201_Global-Works-Modernity",
    "APRGS-UF-101":  "APRGS-UF-101_Global-Studies",
}

def _slug(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "-", s).strip("-")

async def ingest_course(course_id: str, subdir: str) -> int:
    d = BOOKS / subdir
    pdfs = sorted(d.glob("*.pdf"))
    if not pdfs:
        print(f"  [{course_id}] no PDFs in {d}")
        return 0
    db = get_db()
    bucket = AsyncIOMotorGridFSBucket(db, bucket_name="populi_materials")
    graph = get_student_graph(EMAIL)
    n = 0
    for p in pdfs:
        fid = f"{course_id}__{_slug(p.stem)}"[:120]
        # idempotency: skip if this resource already has bytes in GridFS
        existing = graph.query(
            "MATCH (:LMSCourse {lms_id:$off})-[:HAS_RESOURCE]->(r:LMSResource {lms_id:$fid}) "
            "RETURN r.mongo_id", {"off": course_id, "fid": fid})
        if existing.result_set and existing.result_set[0][0]:
            print(f"  [{course_id}] skip (already ingested) {p.name}")
            continue
        data = p.read_bytes()
        grid_id = await bucket.upload_from_stream(
            p.name, data,
            metadata={"student_email": EMAIL, "offering_id": course_id, "file_id": fid,
                      "filename": p.name, "content_type": "application/pdf", "source": "nyu-local"})
        # same two statements persist_course_files() writes
        graph.query(
            """
            MATCH (s:Student {email:$email})-[:ENROLLED_IN]->(c:LMSCourse {lms_id:$off})
            MERGE (c)-[:HAS_RESOURCE]->(r:LMSResource {lms_id:$fid})
            SET r.name=$name, r.kind='reading', r.size=$size, r.populi_file_id=$fid,
                r.url='', r.platform='populi', r.embed_status='pending', r.updated_at=$now
            """,
            {"email": EMAIL, "off": course_id, "fid": fid, "name": p.name,
             "size": len(data), "now": "2026-07-16"})
        graph.query(
            "MATCH (r:LMSResource {lms_id:$fid}) SET r.mongo_id=$mid, "
            "r.content_type='application/pdf', r.bytes=$b",
            {"fid": fid, "mid": str(grid_id), "b": len(data)})
        n += 1
        print(f"  [{course_id}] ingested {p.name} -> {fid} ({len(data)//1024} KB)")
    return n

async def main():
    do_embed = "--embed" in sys.argv
    total = 0
    for course_id, subdir in COURSES.items():
        total += await ingest_course(course_id, subdir)
    print(f"\nIngested {total} new PDF resources (embed_status=pending).")
    if do_embed:
        import re
        import app.populi.embed_materials as em
        from app.populi.embed_materials import embed_materials
        # IMPORTANT: put the 4090 in embed mode ON THE HOST first —
        #   curl -s -X POST localhost:8098/ensure -d '{"mode":"embed"}'
        # and swap back to chat when done. The in-container gpu_swap.ensure_mode()
        # can block, so we drive the swap externally and this script assumes the
        # Qwen3-Embedding-8B endpoint (:8002) is already resident.
        #
        # Bulk pass: extract with PyMuPDF (fitz) — seconds/book vs pdfplumber's
        # minutes — and skip the tesseract OCR rung, so the whole GPU-embed
        # window (Apostles chat is evicted during it) stays short. True image
        # scans (no text layer) yield "" and are marked 'unsupported' — they
        # still RENDER as PDFs; re-run with NYU_EMBED_OCR=1 to OCR them later.
        if os.environ.get("NYU_EMBED_OCR", "0") != "1":
            import fitz  # PyMuPDF
            def _fast_extract(data, name, ct, ocr=False):
                if em._looks_pdf(name or "", ct or "", data):
                    try:
                        doc = fitz.open(stream=data, filetype="pdf")
                        return "\n".join(p.get_text() for p in doc)
                    except Exception:
                        return ""
                low = (name or "").lower()
                if low.endswith(".docx"):
                    return em._extract_docx(data)
                if low.endswith((".txt", ".md", ".csv")) or (ct or "").startswith("text/"):
                    return data.decode("utf-8", "ignore")
                return ""
            em.extract_text = _fast_extract
            # Strip control bytes that break FalkorDB's Cypher param parser
            # (fitz text can carry NUL/formfeed); keep \t \n \r.
            _CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
            _orig_chunk = em.chunk_text
            em.chunk_text = lambda t: [_CTRL.sub(" ", c) for c in _orig_chunk(t)]
            print("Fast fitz extraction + chunk sanitize, OCR off "
                  "(set NYU_EMBED_OCR=1 for pdfplumber+OCR).", flush=True)
        for course_id in COURSES:
            try:
                print(f"  embed {course_id}: {await embed_materials(EMAIL, course_id)}", flush=True)
            except Exception as e:
                print(f"  FAIL {course_id}: {type(e).__name__}: {str(e)[:150]}", flush=True)

if __name__ == "__main__":
    asyncio.run(main())
