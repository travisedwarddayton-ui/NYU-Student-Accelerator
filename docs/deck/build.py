#!/usr/bin/env python3
"""Build the overview deck: inline every asset, then render a PDF.

    ~/.venvs/browser/bin/python docs/deck/build.py

Reads  docs/deck/deck.html          (source, relative asset paths)
Writes docs/deck/dist/NYU-Student-Accelerator-Overview.html   (self contained)
       docs/deck/dist/NYU-Student-Accelerator-Overview.pdf    (1280x720, 9 pages)

The self contained HTML is what gets published or attached; the PDF is what
gets emailed. Regenerate the screenshots with docs/deck/shots.py first if the
UI has moved on.
"""
from __future__ import annotations

import base64
import pathlib
import re
import sys

HERE = pathlib.Path(__file__).resolve().parent
DIST = HERE / "dist"
NAME = "NYU-Student-Accelerator-Overview"

MIME = {".woff2": "font/woff2", ".jpg": "image/jpeg", ".png": "image/png"}


def inline(html: str) -> str:
    """Replace url("...") and src="..." references with data URIs."""

    def data_uri(rel: str) -> str:
        path = HERE / rel
        mime = MIME[path.suffix.lower()]
        return f"data:{mime};base64," + base64.b64encode(path.read_bytes()).decode()

    html = re.sub(r'url\("(fonts/[^"]+)"\)', lambda m: f'url("{data_uri(m.group(1))}")', html)
    html = re.sub(r'src="(img/[^"]+)"', lambda m: f'src="{data_uri(m.group(1))}"', html)
    return html


def main() -> int:
    DIST.mkdir(parents=True, exist_ok=True)
    out_html = DIST / f"{NAME}.html"
    out_html.write_text(inline((HERE / "deck.html").read_text()))
    print(f"{out_html.relative_to(HERE.parent.parent)}  {out_html.stat().st_size/1024/1024:.2f} MB")

    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        b = p.chromium.launch()
        page = b.new_page(viewport={"width": 1280, "height": 720})
        page.emulate_media(media="print", color_scheme="light")
        page.goto(out_html.as_uri(), wait_until="networkidle")
        page.wait_for_timeout(1200)
        page.pdf(path=str(DIST / f"{NAME}.pdf"), width="1280px", height="720px",
                 print_background=True, margin={"top": "0", "right": "0", "bottom": "0", "left": "0"})
        b.close()

    pdf = DIST / f"{NAME}.pdf"
    print(f"{pdf.relative_to(HERE.parent.parent)}  {pdf.stat().st_size/1024:.0f} KB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
