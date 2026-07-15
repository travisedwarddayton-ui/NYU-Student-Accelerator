"""YouTube transcript acquisition for Reading & Material videos.

A course material that is a YouTube link gets its TRANSCRIPT ingested — the
video itself is never downloaded or re-hosted (YouTube ToS; the player renders
in our own reader chrome via the IFrame API). Captions are the cheap path;
when a video has none, a CPU Whisper pass over the audio track is the
fallback (audio fetched to a temp file, transcribed, deleted).

Fail-closed: every path returns ``None`` rather than inventing text — a
missing transcript is recorded as absence and the reader says so honestly.

Transcript shape (the contract downstream chunking/enrichment relies on)::

    {"video_id": str, "source": "captions" | "whisper", "language": str,
     "title": str, "duration": float | None,
     "segments": [{"start": float, "dur": float, "text": str}, ...]}
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import tempfile
from pathlib import Path

import httpx

logger = logging.getLogger(__name__)

# watch?v= / youtu.be/ / shorts/ / embed/ / live/ — 11-char id, defensive on params.
_VIDEO_ID_RE = re.compile(
    r"(?:youtube\.com/(?:watch\?(?:[^#]*&)?v=|shorts/|embed/|live/)|youtu\.be/)"
    r"([A-Za-z0-9_-]{11})")

# Whisper fallback is opt-out (ACCELERATOR_WHISPER=0) — it is a real CPU cost.
_WHISPER_ENABLED = os.environ.get("ACCELERATOR_WHISPER", "1") == "1"
_WHISPER_MODEL = os.environ.get("ACCELERATOR_WHISPER_MODEL", "small")
# One Whisper job at a time — a second concurrent transcription on the web
# container's CPUs would starve request handling.
_whisper_lock = asyncio.Lock()


def extract_video_id(url: str) -> str | None:
    """The 11-char YouTube id, or None when the url is not a YouTube video."""
    m = _VIDEO_ID_RE.search(url or "")
    return m.group(1) if m else None


def is_youtube(url: str) -> bool:
    return extract_video_id(url) is not None


async def fetch_transcript(video_id: str) -> dict | None:
    """Captions first, Whisper fallback; None when neither yields text."""
    try:
        info = await asyncio.to_thread(_probe, video_id)
    except Exception as e:
        logger.warning("[video] probe failed for %s: %s", video_id, e)
        return None
    meta = {"video_id": video_id, "title": info.get("title") or video_id,
            "duration": info.get("duration")}
    segs, lang = await _captions(info)
    if segs:
        return {**meta, "source": "captions", "language": lang, "segments": segs}
    if _WHISPER_ENABLED:
        segs, lang = await _whisper(video_id)
        if segs:
            return {**meta, "source": "whisper", "language": lang, "segments": segs}
    logger.info("[video] no transcript obtainable for %s (captions absent, "
                "whisper %s)", video_id, "failed" if _WHISPER_ENABLED else "disabled")
    return None


def transcript_text(transcript: dict) -> str:
    """Plain text of a transcript (for embedding/enrichment prompts)."""
    return " ".join(s["text"] for s in transcript.get("segments", []) if s.get("text"))


# ── captions path ────────────────────────────────────────────────────────────

def _probe(video_id: str) -> dict:
    """yt-dlp metadata only — no media download."""
    import yt_dlp
    opts = {"quiet": True, "no_warnings": True, "skip_download": True}
    with yt_dlp.YoutubeDL(opts) as ydl:
        return ydl.extract_info(f"https://www.youtube.com/watch?v={video_id}",
                                download=False)


def _pick_track(info: dict) -> tuple[dict | None, str]:
    """Best caption track: manual English > auto English > any manual."""
    manual = info.get("subtitles") or {}
    auto = info.get("automatic_captions") or {}

    def best(tracks: dict, langs) -> tuple[dict | None, str]:
        for lang in langs:
            for t in tracks.get(lang, []):
                if t.get("ext") == "json3":
                    return t, lang
        return None, ""

    en_like = [l for l in ("en", "en-US", "en-GB") if l in manual] or \
              [l for l in manual if l.startswith("en")]
    for tracks, langs in ((manual, en_like),
                          (auto, [l for l in auto if l.startswith("en")]),
                          (manual, list(manual))):
        t, lang = best(tracks, langs)
        if t:
            return t, lang
    return None, ""


async def _captions(info: dict) -> tuple[list[dict], str]:
    track, lang = _pick_track(info)
    if not track or not track.get("url"):
        return [], ""
    try:
        async with httpx.AsyncClient(timeout=30) as c:
            r = await c.get(track["url"])
            r.raise_for_status()
            return _parse_json3(r.text), lang
    except Exception as e:
        logger.warning("[video] caption fetch failed (%s): %s",
                       info.get("id"), e)
        return [], ""


def _parse_json3(raw: str) -> list[dict]:
    """YouTube json3 caption events → [{start, dur, text}] (seconds)."""
    segs = []
    for ev in (json.loads(raw).get("events") or []):
        text = "".join(s.get("utf8", "") for s in (ev.get("segs") or []))
        text = re.sub(r"\s+", " ", text).strip()
        if not text:
            continue
        segs.append({"start": round(ev.get("tStartMs", 0) / 1000.0, 2),
                     "dur": round(ev.get("dDurationMs", 0) / 1000.0, 2),
                     "text": text})
    return segs


# ── whisper fallback (CPU, serialized) ───────────────────────────────────────

async def _whisper(video_id: str) -> tuple[list[dict], str]:
    async with _whisper_lock:
        try:
            return await asyncio.to_thread(_whisper_sync, video_id)
        except Exception as e:
            logger.warning("[video] whisper fallback failed for %s: %s",
                           video_id, e)
            return [], ""


def _whisper_sync(video_id: str) -> tuple[list[dict], str]:
    import yt_dlp
    from faster_whisper import WhisperModel
    with tempfile.TemporaryDirectory(prefix="yt-audio-") as td:
        opts = {"quiet": True, "no_warnings": True,
                "format": "bestaudio[filesize<200M]/bestaudio",
                "outtmpl": str(Path(td) / "%(id)s.%(ext)s")}
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.download([f"https://www.youtube.com/watch?v={video_id}"])
        audio = next(Path(td).iterdir(), None)
        if not audio:
            return [], ""
        # int8 on CPU: the 4090 belongs to the chat model; a lecture transcribes
        # in a few minutes in the background queue, which is fine.
        model = WhisperModel(_WHISPER_MODEL, device="cpu", compute_type="int8")
        raw, info = model.transcribe(str(audio), vad_filter=True)
        segs = [{"start": round(s.start, 2), "dur": round(s.end - s.start, 2),
                 "text": s.text.strip()}
                for s in raw if s.text.strip()]
        return segs, (info.language or "")
