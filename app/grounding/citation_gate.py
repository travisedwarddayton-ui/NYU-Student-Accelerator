"""Per-citation support gate — a wrong citation is worse than none.
====================================================================

The failure class this kills (caught live 2026-07-13): the model holds REAL
theology in its weights, sees a legitimate source label in its context, and
glues the two together — "the Eucharist is the living presence of the
Kingdom (Rock and Sand: Part 1)" when that video is about the Reformation
and says no such thing. Whole-answer faithfulness scoring (HHEM) is weakest
exactly here: the content is plausible, only the attribution is fabricated.

So the check is deterministic and per-citation: every parenthetical
"(Source Label)" must be SUPPORTED by that source's retrieved text —

  * any quoted span in the citing sentence must appear verbatim
    (whitespace-normalized) in that source's passages; a fabricated quote
    fails the citation regardless of anything else;
  * otherwise the sentence's rarest content words must actually occur in
    that source's passages (the sentence is ABOUT what the source says,
    so its distinctive vocabulary must be there).

Unsupported citations are STRIPPED and replaced with an honest marker —
the claim survives as the model's own reasoning, explicitly labeled for
verification, never as false scholarship. Fail-open on machinery errors
(the gate must never eat an answer), fail-CLOSED per citation.
"""
from __future__ import annotations

import logging
import re

logger = logging.getLogger(__name__)

_UNVERIFIED = "(general knowledge — not found in your sources; verify)"

_STOP = {
    "the", "and", "for", "are", "but", "not", "you", "all", "any", "can",
    "was", "one", "our", "out", "his", "her", "has", "had", "how", "what",
    "why", "who", "does", "did", "this", "that", "with", "from", "have",
    "them", "they", "will", "into", "than", "then", "when", "were", "been",
    "being", "about", "which", "while", "where", "there", "their", "these",
    "those", "because", "between", "through", "under", "over", "such",
    "sees", "seen", "means", "focused", "rather", "merely", "both",
}


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]+", " ", (s or "").lower())).strip()


def _label_key(label: str) -> str:
    s = re.sub(r"\.(pdf|docx?|txt|md|pptx?|rtf)$", "", label or "", flags=re.I)
    return _norm(s)


def _content_words(text: str) -> list[str]:
    words = re.findall(r"[A-Za-z]{4,}", text or "")
    return [w.lower() for w in words if w.lower() not in _STOP]


def _sentences(text: str) -> list[tuple[int, int]]:
    """(start, end) spans, split conservatively on sentence enders."""
    spans, start = [], 0
    for m in re.finditer(r"[.!?](?:\s+|$)", text):
        spans.append((start, m.end()))
        start = m.end()
    if start < len(text):
        spans.append((start, len(text)))
    return spans


def apply_citation_gate(answer: str, passages: list[dict]) -> tuple[str, dict]:
    """Verify every parenthetical citation in ``answer`` against the
    retrieved ``passages`` (each ``{material|work|father, text}``). Returns
    the gated answer and a report ``{checked, supported, stripped: [...]}``.
    """
    report = {"checked": 0, "supported": 0, "stripped": []}
    if not answer:
        return answer, report
    try:
        # source label -> concatenated retrieved text (normalized)
        sources: dict[str, str] = {}
        labels: dict[str, str] = {}     # normalized label key -> display label
        for p in passages or []:
            for raw in {p.get("material") or "",
                        p.get("work") or "",
                        f"{p.get('father') or ''}, {p.get('work') or ''}".strip(", ")}:
                key = _label_key(raw)
                if not key:
                    continue
                labels[key] = raw
                sources[key] = (sources.get(key, "") + " " + _norm(p.get("text") or "")).strip()

        if not sources:
            return answer, report

        spans = _sentences(answer)
        out = answer
        # walk citations right-to-left so span offsets stay valid while editing
        cites = list(re.finditer(r"\(([^()]{3,120})\)", answer))
        for m in reversed(cites):
            cited = m.group(1).strip()
            ck = _label_key(cited)
            if not ck:
                continue
            # match the cited text to a known source label (containment
            # either way — models abbreviate titles)
            hit = next((k for k in sources
                        if ck == k or ck in k or k in ck), None)
            if hit is None:
                continue                 # cites something we never provided → checkable below? No: strip.
            report["checked"] += 1
            sent = next((answer[a:b] for a, b in spans
                         if a <= m.start() < b), answer)
            claim = sent.replace(m.group(0), " ")
            src = sources[hit]

            supported = True
            # 1) fabricated-quote check: quoted spans must be verbatim
            for qm in re.finditer(r"[\"'‘“]([^\"'’”]{12,240})[\"'’”]", claim):
                if _norm(qm.group(1)) not in src:
                    supported = False
                    break
            # 2) vocabulary support: the sentence's distinctive words must
            #    occur in the source's retrieved text
            if supported:
                words = _content_words(claim)
                if words:
                    present = sum(1 for w in set(words) if w in src)
                    need = 1 if len(set(words)) < 4 else 2
                    supported = present >= need
            if supported:
                report["supported"] += 1
            else:
                report["stripped"].append({"label": cited,
                                           "claim": claim.strip()[:160]})
                out = out[:m.start()] + _UNVERIFIED + out[m.end():]

        # Citations to labels we never provided are fabrications too — but
        # only when the parenthetical actually POSES as a source citation:
        #   * prose asides start lowercase ("especially post-Vatican I",
        #     "e.g. …", "i.e. …") — never flagged;
        #   * Scripture references (Rom 8:19-23) are externally verifiable
        #     POINTERS, not corpus attributions — out of this gate's scope;
        #   * requirement chips (R2) are a different citation system.
        _scripture = re.compile(r"^(?:[1-3]\s?)?[A-Z][a-z]+\.?\s?\d+(?:[:.]\d+)?")
        for m in reversed(list(re.finditer(r"\(([^()]{3,120})\)", out))):
            cited = m.group(1).strip()
            ck = _label_key(cited)
            if not ck or cited == _UNVERIFIED[1:-1]:
                continue
            first = cited.split()[0] if cited.split() else ""
            if first and (first[0].islower() or first in {"cf.", "e.g.", "i.e."}):
                continue                              # prose aside
            if re.fullmatch(r"R\d+", cited):
                continue                              # requirement chip
            if _scripture.match(cited) and len(cited) <= 40:
                continue                              # scripture pointer
            looks_like_citation = bool(re.search(
                r"(part \d|\.pdf|\bch(apter)?\.? ?\d|\d{3,4}|:)", cited, re.I)) \
                or sum(1 for w in cited.split() if w and w[0].isupper()) >= 2
            known = any(ck == k or ck in k or k in ck for k in sources)
            if looks_like_citation and not known and len(ck.split()) >= 2:
                report["checked"] += 1
                report["stripped"].append({"label": cited, "claim": "(unknown source)"})
                out = out[:m.start()] + _UNVERIFIED + out[m.end():]
        return out, report
    except Exception as e:                # the gate must never eat an answer
        logger.warning("[citation-gate] failed open: %s", e)
        return answer, report
