"""paper_store (Mongo append-only version store) — behavioural contract.

Runs against the real Mongo on the compose network in a dedicated throwaway
database (dropped before and after every test). FalkorDB is not touched:
assignment ownership and tenant resolution are stubbed.

    docker compose run --rm --no-deps web pytest tests/test_paper_store.py -q
"""
from __future__ import annotations

import asyncio

import pytest
import pytest_asyncio

import app.mongo_driver as mongo_driver
from app.config import settings
from app.homework import paper_store

TEST_DB = "dio_test_paper_store"
EMAIL = "student1@test.local"
AID = "900001"

OUTLINE_5 = [{"title": f"Section {i}", "intent": f"intent {i}"} for i in range(1, 6)]


async def _fake_stamp(email: str) -> dict:
    return {"student_email": email, "institution_id": f"inst:{email.split('@')[-1]}"}


@pytest_asyncio.fixture(autouse=True)
async def fresh(monkeypatch):
    monkeypatch.setattr(settings, "mongo_db", TEST_DB)
    # motor clients bind to the creating event loop — reset per test
    mongo_driver._client = None
    paper_store._sync_client = None
    monkeypatch.setattr(paper_store, "_assignment_owned", lambda e, a: True)
    import app.schema.tenant_keys as tenant_keys
    monkeypatch.setattr(tenant_keys, "tenant_stamp", _fake_stamp)
    await mongo_driver.get_mongo_client().drop_database(TEST_DB)
    await paper_store.ensure_paper_indexes()
    yield
    await mongo_driver.get_mongo_client().drop_database(TEST_DB)
    mongo_driver._client = None


async def _paper(email=EMAIL, aid=AID, outline=None):
    p = await paper_store.get_or_create_paper(email, aid, "700", "Test Paper")
    if outline is not None:
        p = await paper_store.save_outline(email, aid, outline)
    return p


@pytest.mark.asyncio
async def test_create_load_round_trip():
    created = await _paper()
    assert created["version"] == 1
    loaded = await paper_store.load_paper(EMAIL, AID)
    for k in ("assignment_lms_id", "title", "criteria", "parked", "course_lms_id",
              "outline", "segments", "scope", "updated_at", "version"):
        assert k in loaded
    assert loaded["title"] == "Test Paper" and loaded["scope"] == "all"
    # idempotent create
    again = await paper_store.get_or_create_paper(EMAIL, AID, "700", "Test Paper")
    assert again["version"] == 1
    # tenant composite key pair stamped on head AND version docs
    head = await paper_store._heads().find_one({"student_email": EMAIL,
                                                "assignment_lms_id": AID})
    v1 = await paper_store._versions().find_one({"student_email": EMAIL,
                                                 "assignment_lms_id": AID,
                                                 "version": 1})
    assert head["institution_id"] == "inst:test.local"
    assert v1["institution_id"] == "inst:test.local" and v1["op"] == "create"


@pytest.mark.asyncio
async def test_composite_key_required_and_isolating():
    with pytest.raises(ValueError):
        await paper_store.load_paper("", AID)
    with pytest.raises(ValueError):
        await paper_store.load_paper(EMAIL, "")
    other = "student2@test.local"
    await _paper(EMAIL, AID, OUTLINE_5)
    await _paper(other, AID, OUTLINE_5)          # same assignment id, other student
    await paper_store.save_segment_blocks(
        EMAIL, AID, 0, [{"type": "paragraph", "text": "mine alone"}])
    theirs = await paper_store.load_paper(other, AID)
    assert theirs["segments"][0]["blocks"] == []
    mine = await paper_store.load_paper(EMAIL, AID)
    assert mine["segments"][0]["blocks"][0]["text"] == "mine alone"


@pytest.mark.asyncio
async def test_versions_append_and_noop_skip():
    await _paper(outline=OUTLINE_5)              # v1 create + v2 outline
    p = await paper_store.save_segment_blocks(
        EMAIL, AID, 1, [{"type": "paragraph", "text": "first words"}])
    assert p["version"] == 3
    # identical resave (autosave flush of unchanged text) appends NOTHING
    p = await paper_store.save_segment_blocks(
        EMAIL, AID, 1, [{"type": "paragraph", "text": "first words"}])
    assert p["version"] == 3
    history = await paper_store.list_versions(EMAIL, AID)
    assert [v["version"] for v in history] == [3, 2, 1]
    assert history[0]["op"] == "blocks" and history[0]["words"] == 2
    with pytest.raises(ValueError):
        await paper_store.save_segment_blocks(EMAIL, AID, 99, [])


@pytest.mark.asyncio
async def test_replan_keeps_approved_and_parks_dropped_words():
    await _paper(outline=OUTLINE_5)
    await paper_store.save_segment_blocks(
        EMAIL, AID, 0, [{"type": "paragraph", "text": "kept because approved"}])
    await paper_store.set_segment_status(EMAIL, AID, 0, "approved")
    await paper_store.save_segment_blocks(
        EMAIL, AID, 1, [{"type": "paragraph", "text": "these words get parked"}])
    new_outline = [{"title": "Section 1", "intent": "same title survives"},
                   {"title": "Brand New", "intent": "fresh"}]
    p = await paper_store.save_outline(EMAIL, AID, new_outline)
    assert p["segments"][0]["status"] == "approved"
    assert p["segments"][0]["blocks"][0]["text"] == "kept because approved"
    assert p["segments"][1]["blocks"] == []
    assert any("these words get parked" in park["text"] for park in p["parked"])
    p = await paper_store.clear_parked(EMAIL, AID)
    assert p["parked"] == []


@pytest.mark.asyncio
async def test_concurrent_writers_lose_nothing():
    """The scale contract: concurrent section saves + approvals on ONE paper
    (the worst case — different students never contend) all land, with a
    contiguous version history and no lost update."""
    await _paper(outline=OUTLINE_5)
    writes = [paper_store.save_segment_blocks(
                  EMAIL, AID, i, [{"type": "paragraph", "text": f"section {i} words"}])
              for i in range(5)]
    writes += [paper_store.set_segment_status(EMAIL, AID, i, "draft")
               for i in range(3)]
    await asyncio.gather(*writes)
    p = await paper_store.load_paper(EMAIL, AID)
    for i in range(5):
        assert p["segments"][i]["blocks"][0]["text"] == f"section {i} words"
    for i in range(3):
        assert p["segments"][i]["status"] == "draft"
    history = await paper_store.list_versions(EMAIL, AID)
    versions = sorted(v["version"] for v in history)
    assert versions == list(range(1, len(versions) + 1))     # contiguous
    assert p["version"] == versions[-1]


@pytest.mark.asyncio
async def test_crash_between_version_and_head_is_repaired():
    await _paper(outline=OUTLINE_5)
    head = await paper_store._heads().find_one({"student_email": EMAIL,
                                                "assignment_lms_id": AID})
    orphan = paper_store._state_of(head)
    orphan["segments"][2]["blocks"] = [{"type": "paragraph", "text": "orphaned words"}]
    await paper_store._versions().insert_one({
        "student_email": EMAIL, "assignment_lms_id": AID,
        "institution_id": head["institution_id"],
        "version": head["version"] + 1, "op": "blocks",
        "ts": "2026-07-14T00:00:00+00:00", "snapshot": orphan})
    # next ordinary write must roll the head forward, then commit on top
    p = await paper_store.save_segment_blocks(
        EMAIL, AID, 0, [{"type": "paragraph", "text": "after the crash"}])
    assert p["version"] == head["version"] + 2
    assert p["segments"][2]["blocks"][0]["text"] == "orphaned words"
    assert p["segments"][0]["blocks"][0]["text"] == "after the crash"


@pytest.mark.asyncio
async def test_revert_is_non_destructive():
    await _paper(outline=OUTLINE_5)
    await paper_store.save_segment_blocks(
        EMAIL, AID, 0, [{"type": "paragraph", "text": "draft one"}])
    await paper_store.save_segment_blocks(
        EMAIL, AID, 0, [{"type": "paragraph", "text": "draft two"}])
    p = await paper_store.revert_to_version(EMAIL, AID, 3)   # back to "draft one"
    assert p["segments"][0]["blocks"][0]["text"] == "draft one"
    assert p["version"] == 5                                  # appended, not rewritten
    v4 = await paper_store.get_version(EMAIL, AID, 4)         # "draft two" survives
    assert v4["segments"][0]["blocks"][0]["text"] == "draft two"
    with pytest.raises(ValueError):
        await paper_store.revert_to_version(EMAIL, AID, 999)


@pytest.mark.asyncio
async def test_block_sanitization_and_word_count():
    await _paper(outline=OUTLINE_5)
    p = await paper_store.save_segment_blocks(EMAIL, AID, 0, [
        {"type": "paragraph", "text": "bold words here",
         "html": 'bold <b>words</b> <script>evil()</script>here <b style="x">no</b>'},
        {"type": "heading", "text": "A Heading", "level": "2"},
        {"type": "paragraph", "text": "   "},                 # empty → dropped
    ])
    seg = p["segments"][0]
    assert len(seg["blocks"]) == 2
    html = seg["blocks"][0]["html"]
    assert "<b>words</b>" in html and "script" not in html and "style" not in html
    assert seg["blocks"][1] == {"type": "heading", "level": 2, "text": "A Heading"}
    assert seg["word_count"] == 3                             # headings don't count


@pytest.mark.asyncio
async def test_progress_read_models():
    await _paper(outline=OUTLINE_5)
    await paper_store.save_segment_blocks(
        EMAIL, AID, 0, [{"type": "paragraph", "text": "started"}])
    await paper_store.set_segment_status(EMAIL, AID, 0, "approved")
    prog = await paper_store.papers_progress(EMAIL)
    assert prog[AID] == {"total": 5, "approved": 1, "started": True}
    sync = paper_store.paper_progress_sync(EMAIL, AID)
    assert sync == {"total": 5, "approved": 1, "started": True}
    assert paper_store.paper_progress_sync(EMAIL, "nope") is None
