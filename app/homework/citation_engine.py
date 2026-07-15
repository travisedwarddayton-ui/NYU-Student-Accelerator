"""Citation engine — format a source in MLA / APA / Chicago / Harvard.

This is the single source of truth for how a citation looks. The web
editor and the .docx export both render from it, so switching style
reflows the whole document identically everywhere.

A *source* is a plain dict (stored on the HomeworkDoc):

    {
      id, type: book|article|web|chapter|course_material|other,
      authors: [{family, given}] | ["Given Family"] | "Given Family",
      title, container, publisher, place, year,
      volume, issue, pages, url, accessed,
    }

In document text, citations are inline tokens:

    [[cite:ID]]            → (Ibsen 12) style in-text, no locator
    [[cite:ID|12]]         → locator 12 (page)
    [[cite:ID|pp. 12-14]]  → explicit locator label

`build_payload(sources, style)` returns everything the front-end needs
to render in-text marks + the bibliography for the current style;
`expand_tokens(text, by_id, style)` is the authoritative server-side
expansion used by the .docx exporter.
"""

from __future__ import annotations

import re
from typing import Iterable

STYLES = ("mla", "apa", "chicago", "harvard")

_BIB_TITLE = {
    "mla": "Works Cited",
    "apa": "References",
    "chicago": "Bibliography",
    "harvard": "References",
}

_CITE_TOKEN = re.compile(r"\[\[cite:([^\]\|]+?)(?:\|([^\]]*))?\]\]")


# ─────────────────────────────────────────────────────────────────────────
# Author parsing / normalisation
# ─────────────────────────────────────────────────────────────────────────

def _split_name(raw: str) -> dict:
    raw = (raw or "").strip()
    if not raw:
        return {"family": "", "given": ""}
    if "," in raw:                       # "Family, Given"
        fam, _, giv = raw.partition(",")
        return {"family": fam.strip(), "given": giv.strip()}
    parts = raw.split()                  # "Given Middle Family"
    if len(parts) == 1:
        return {"family": parts[0], "given": ""}
    return {"family": parts[-1], "given": " ".join(parts[:-1])}


def normalize_source(raw: dict) -> dict:
    s = dict(raw or {})
    authors = s.get("authors")
    norm: list[dict] = []
    if isinstance(authors, str):
        # allow "A; B" or "A and B"
        for part in re.split(r"\s*;\s*|\s+and\s+|\s*&\s*", authors):
            if part.strip():
                norm.append(_split_name(part))
    elif isinstance(authors, list):
        for a in authors:
            if isinstance(a, dict):
                norm.append({"family": (a.get("family") or "").strip(),
                             "given": (a.get("given") or "").strip()})
            elif isinstance(a, str) and a.strip():
                norm.append(_split_name(a))
    s["authors"] = [a for a in norm if a.get("family") or a.get("given")]
    s["year"] = str(s.get("year") or "").strip()
    for k in ("title", "container", "publisher", "place", "url",
              "accessed", "volume", "issue", "pages", "type"):
        s[k] = (str(s.get(k)) if s.get(k) is not None else "").strip()
    s["type"] = (s["type"] or "other").lower()
    return s


def _initials(given: str) -> str:
    return " ".join(f"{p[0]}." for p in given.split() if p) if given else ""


# ─────────────────────────────────────────────────────────────────────────
# In-text
# ─────────────────────────────────────────────────────────────────────────

def _short_label(src: dict) -> str:
    """Author-family / org / short-title used in the in-text mark."""
    authors = src.get("authors") or []
    if authors:
        fams = [a["family"] for a in authors if a.get("family")]
        if len(fams) == 1:
            return fams[0]
        if len(fams) == 2:
            return f"{fams[0]} and {fams[1]}"
        if len(fams) >= 3:
            return f"{fams[0]} et al."
    title = src.get("title") or "Untitled"
    words = title.split()
    return f'"{" ".join(words[:3])}"' if words else '"Untitled"'


def _amp_label(src: dict, sep: str) -> str:
    """Like _short_label but joins two authors with `sep` (& for APA)."""
    authors = src.get("authors") or []
    fams = [a["family"] for a in authors if a.get("family")]
    if len(fams) == 2:
        return f"{fams[0]} {sep} {fams[1]}"
    return _short_label(src)


_JUNK_LOCATORS = {"", "page unknown", "unknown", "n/a", "na", "none",
                  "no page", "n.p.", "p. unknown", "loc", "page", "tbd"}


def _clean_locator(locator: str | None) -> str:
    loc = (locator or "").strip()
    return "" if loc.lower() in _JUNK_LOCATORS else loc


def in_text(src: dict, style: str, locator: str | None = None) -> str:
    src = normalize_source(src)
    style = (style or "mla").lower()
    loc = _clean_locator(locator)
    year = src.get("year") or "n.d."

    if style == "mla":
        label = _short_label(src)
        return f"({label} {loc})" if loc else f"({label})"

    if style == "chicago":
        label = _short_label(src)
        inside = f"{label} {year}"
        return f"({inside}, {loc})" if loc else f"({inside})"

    # apa / harvard
    label = _amp_label(src, "&") if style == "apa" else _short_label(src)
    page = ""
    if loc:
        page = f", p. {loc}" if re.fullmatch(r"\d+", loc) else f", {loc}"
    return f"({label}, {year}{page})"


# ─────────────────────────────────────────────────────────────────────────
# Bibliography (titles wrapped in *…* so renderers can italicise)
# ─────────────────────────────────────────────────────────────────────────

def _authors_bib(src: dict, style: str) -> str:
    authors = src.get("authors") or []
    if not authors:
        return ""
    def full(a, first):
        fam, giv = a.get("family", ""), a.get("given", "")
        if style in ("apa", "harvard"):
            ini = _initials(giv)
            return f"{fam}, {ini}".strip().rstrip(",") if fam else ini
        # mla / chicago: first author inverted, rest natural
        if first:
            return f"{fam}, {giv}".strip().rstrip(",") if giv else fam
        return f"{giv} {fam}".strip()
    names = [full(a, i == 0) for i, a in enumerate(authors)]
    if len(names) == 1:
        return names[0]
    if len(names) == 2:
        join = " & " if style in ("apa", "harvard") else (
            ", and " if style == "chicago" else ", and ")
        if style == "mla":
            return f"{names[0]}, and {names[1]}"
        return f"{names[0]}{join}{names[1]}"
    return f"{names[0]}, et al." if style == "mla" else \
        ", ".join(names[:-1]) + f", & {names[-1]}" if style in ("apa", "harvard") else \
        ", ".join(names[:-1]) + f", and {names[-1]}"


def _dot(s: str) -> str:
    s = s.strip()
    return s if not s or s.endswith((".", "!", "?")) else s + "."


def bibliography_entry(src: dict, style: str) -> str:
    src = normalize_source(src)
    style = (style or "mla").lower()
    title = src.get("title") or "Untitled"
    container = src.get("container")
    publisher = src.get("publisher")
    place = src.get("place")
    year = src.get("year")
    url = src.get("url")
    pages = src.get("pages")
    vol = src.get("volume")
    issue = src.get("issue")
    typ = src.get("type")
    authors = _authors_bib(src, style)
    title_it = f"*{title}*"               # italic for book/site/journal titles
    title_q = f'"{title}"'                # quoted for article/chapter titles
    is_short = typ in ("article", "chapter", "course_material")

    parts: list[str] = []
    if style == "mla":
        if authors:
            parts.append(_dot(authors))
        parts.append(_dot(title_q if is_short else title_it))
        meta = ", ".join(p for p in [container and f"*{container}*",
                                     publisher, year, pages and f"pp. {pages}"] if p)
        if meta:
            parts.append(_dot(meta))
        if url:
            parts.append(_dot(url))

    elif style in ("apa", "harvard"):
        if authors:
            parts.append(_dot(authors))
        parts.append(f"({year})." if year else "(n.d.).")
        if is_short:
            parts.append(_dot(title))
            jrn = ", ".join(p for p in [container and f"*{container}*",
                                        vol and f"{vol}" + (f"({issue})" if issue else ""),
                                        pages] if p)
            if jrn:
                parts.append(_dot(jrn))
        else:
            parts.append(_dot(title_it))
            pub = ", ".join(p for p in [place, publisher] if p)
            if pub:
                parts.append(_dot(pub))
        if url:
            parts.append(url)

    else:  # chicago
        if authors:
            parts.append(_dot(authors))
        parts.append(_dot(title_q if is_short else title_it))
        if container:
            parts.append(_dot(f"*{container}*"))
        pub = ", ".join(p for p in [place and publisher and f"{place}: {publisher}"
                                    or place or publisher, year] if p)
        if pub:
            parts.append(_dot(pub))
        if url:
            parts.append(_dot(url))

    return " ".join(p for p in parts if p).strip()


def _sort_key(src: dict) -> tuple:
    src = normalize_source(src)
    authors = src.get("authors") or []
    fam = authors[0]["family"].lower() if authors and authors[0].get("family") else ""
    return (fam or (src.get("title") or "").lower(), (src.get("title") or "").lower())


def bibliography_title(style: str) -> str:
    return _BIB_TITLE.get((style or "mla").lower(), "Works Cited")


# ─────────────────────────────────────────────────────────────────────────
# Public payload + token expansion
# ─────────────────────────────────────────────────────────────────────────

def build_payload(sources: Iterable[dict], style: str) -> dict:
    """Everything the front-end needs to render citations for `style`.

    meta[id] = {label, year} lets the client format in-text marks (with
    each token's own locator) without re-implementing author parsing;
    entries are the fully-formatted bibliography (titles in *italics*).
    """
    style = (style or "mla").lower()
    srcs = [normalize_source(s) for s in (sources or []) if s and s.get("id")]
    meta = {}
    for s in srcs:
        meta[s["id"]] = {
            "label": _short_label(s),
            "label_amp": _amp_label(s, "&"),
            "year": s.get("year") or "n.d.",
        }
    ordered = sorted(srcs, key=_sort_key)
    entries = [{"id": s["id"], "text": bibliography_entry(s, style)} for s in ordered]
    return {
        "style": style,
        "title": bibliography_title(style),
        "entries": entries,
        "meta": meta,
    }


def expand_tokens(text: str, by_id: dict, style: str) -> str:
    """Replace [[cite:ID|loc]] tokens with formatted in-text marks.
    Used server-side by the .docx exporter (authoritative)."""
    def repl(m):
        sid, loc = m.group(1), m.group(2)
        src = by_id.get(sid)
        if not src:
            return ""  # dangling citation → drop silently
        return in_text(src, style, loc)
    return _CITE_TOKEN.sub(repl, text or "")


def cited_ids(blocks: Iterable[dict]) -> list[str]:
    """Distinct source ids actually referenced across the document blocks,
    in first-appearance order."""
    seen: list[str] = []
    for b in blocks or []:
        for m in _CITE_TOKEN.finditer((b or {}).get("text") or ""):
            sid = m.group(1)
            if sid not in seen:
                seen.append(sid)
    return seen
