"""Faithful English rendering of non-English reading material.

The reader sends the EXACT blocks it displays (top-level paragraphs/headings of
the rendered sheet), so original and English interleave 1:1 with no server-side
re-segmentation drift. Language identification and every translated block are
Qwen-generated and cached in Mongo by content hash — a passage is translated
once, ever, and the cache carries no student data (safe to share across
students and across coursework/library surfaces).
"""
from __future__ import annotations

import hashlib
import logging

from app.mongo_driver import get_db
from app.qwen import QwenError, chat_json

logger = logging.getLogger(__name__)

_COLL = "doc_translations"
MAX_BLOCKS = 40          # per request — the client loops
# English output is roughly the size of the input, so batches must stay well
# under the response-token budget or the JSON truncates and the WHOLE batch is
# lost (observed: 14×1000-char Greek blocks → ~4k output tokens → 0/14).
_BATCH_BLOCKS = 6        # per LLM call
_BATCH_CHARS = 3000
_BLOCK_CAP = 4000
_CONCURRENCY = 4         # concurrent LLM calls — vLLM batches them


def _key(kind: str, text: str) -> str:
    return hashlib.sha256(f"{kind}\x00{text}".encode()).hexdigest()


async def probe_language(text: str) -> dict:
    """{lang, needed} for the dominant language of a sample. The model decides
    (no stopword heuristics); cached so a document is probed once."""
    sample = " ".join((text or "").split())[:700]
    if len(sample) < 40:
        return {"lang": "en", "needed": False}
    db = get_db()
    key = _key("probe", sample)
    hit = await db[_COLL].find_one({"_id": key})
    if hit:
        lang = hit["value"]
    else:
        try:
            out = await chat_json(
                [{"role": "system", "content":
                    '/no_think Output ONLY {"lang":"xx"} — the ISO 639-1 code of the '
                    "DOMINANT language of TEXT (the language most of its words are in). "
                    "Ancient/liturgical languages: grc=ancient Greek, la=Latin, cu=Church "
                    "Slavonic, sa=Syriac→syc."},
                 {"role": "user", "content": f"TEXT:\n{sample}"}],
                max_tokens=24, temperature=0.0)
        except QwenError as e:
            logger.warning("[translate] language probe unavailable: %s", e)
            return {"lang": "en", "needed": False}
        lang = (out.get("lang") or "en").strip().lower()[:8] or "en"
        try:
            await db[_COLL].update_one({"_id": key},
                                       {"$set": {"kind": "probe", "value": lang}},
                                       upsert=True)
        except Exception:
            pass
    return {"lang": lang, "needed": lang != "en"}


async def translate_blocks(blocks: list[str], lang: str) -> list[str | None]:
    """English for each block, aligned by index. Cache-first; misses go to the
    model in bounded batches. A batch the model can't serve returns None for its
    blocks — the client just retries them on the next tap, so a flaky window
    never poisons the cache."""
    blocks = [(b or "")[:_BLOCK_CAP] for b in blocks[:MAX_BLOCKS]]
    lang = (lang or "").strip().lower()[:8] or "unknown"
    db = get_db()
    out: list[str | None] = [None] * len(blocks)

    keys = [_key(f"en:{lang}", b) for b in blocks]
    async for doc in db[_COLL].find({"_id": {"$in": keys}}):
        for i, k in enumerate(keys):
            if k == doc["_id"]:
                out[i] = doc["value"]

    todo = [i for i, v in enumerate(out) if v is None and blocks[i].strip()]

    async def _store(i: int, text: str):
        out[i] = text
        try:
            await db[_COLL].update_one(
                {"_id": keys[i]},
                {"$set": {"kind": "block", "lang": lang, "value": text}},
                upsert=True)
        except Exception:
            pass

    async def _solo(i: int):
        """Single-block fallback — a long or awkward block can't sink siblings."""
        sys = ('/no_think Output ONLY {"en":"..."} — the faithful, clear modern '
               "English translation of BLOCK: no commentary, no additions, no "
               "omissions; keep names, numbers and citations as written.")
        try:
            res = await chat_json(
                [{"role": "system", "content": sys},
                 {"role": "user", "content": f"BLOCK:\n{blocks[i]}"}],
                max_tokens=2400, temperature=0.15)
        except QwenError as e:
            logger.warning("[translate] solo unavailable: %s", e)
            return
        text = res.get("en")
        text = (text or "").strip() if isinstance(text, str) else ""
        if text:
            await _store(i, text)

    async def _batch(batch: list[int]):
        src = [blocks[i] for i in batch]
        sys = ('/no_think Output ONLY {"en":["..."]} — one element per input block, '
               "same order, same count. Translate each block into clear modern English, "
               "faithfully: no commentary, no additions, no omissions; keep names, "
               "numbers and citations as written. A block already in English is "
               "returned unchanged.")
        en = []
        try:
            res = await chat_json(
                [{"role": "system", "content": sys},
                 {"role": "user", "content": "BLOCKS:\n" +
                  "\n".join(f"[{n}] {t}" for n, t in enumerate(src))}],
                max_tokens=3200, temperature=0.15)
            en = res.get("en") or []
        except QwenError as e:
            logger.warning("[translate] batch unavailable: %s", e)
        if len(en) == len(src):
            for i, text in zip(batch, en):
                text = (text or "").strip()
                if text:
                    await _store(i, text)
        for i in batch:                      # whatever the batch missed, retry solo
            if out[i] is None:
                await _solo(i)

    batches, cur, chars = [], [], 0
    for i in todo:
        if cur and (len(cur) >= _BATCH_BLOCKS or chars + len(blocks[i]) > _BATCH_CHARS):
            batches.append(cur)
            cur, chars = [], 0
        cur.append(i)
        chars += len(blocks[i])
    if cur:
        batches.append(cur)

    import asyncio
    sem = asyncio.Semaphore(_CONCURRENCY)

    async def _run(b):
        async with sem:
            await _batch(b)

    await asyncio.gather(*(_run(b) for b in batches))
    return out
