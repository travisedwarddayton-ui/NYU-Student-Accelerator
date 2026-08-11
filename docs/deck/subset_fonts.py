#!/usr/bin/env python3
"""Subset the deck's two typefaces to a latin set and pack them as woff2.

    ~/.venvs/browser/bin/pip install fonttools brotli
    ~/.venvs/browser/bin/python docs/deck/subset_fonts.py

Cormorant carries the display voice (a Garamond descendant, which is the face
of the humanities monograph the product is built around); Archivo carries
everything else and is the app's own UI stack, so the deck and the product
read as one thing.

Both are variable fonts. Keep every OpenType feature: dropping `lnum` once
left the statistics slide rendering oldstyle figures, where "1" reads as a
small capital I.
"""
from __future__ import annotations

import pathlib
import subprocess
import sys

HERE = pathlib.Path(__file__).resolve().parent
OUT = HERE / "fonts"
PYFTSUBSET = pathlib.Path.home() / ".venvs/browser/bin/pyftsubset"

SOURCES = {
    "archivo": pathlib.Path.home() / ".local/share/fonts/Archivo-var.ttf",
    "cormorant": pathlib.Path.home() / ".local/share/fonts/cormorant/Cormorant.ttf",
}

UNICODES = (
    "U+0020-007E,U+00A0,U+00B7,U+2013,U+2014,U+2018,U+2019,U+201C,U+201D,"
    "U+2022,U+2026,U+00E9,U+00E8,U+00E7,U+00F1,U+00FC,U+00B0,U+2192,U+2713,U+00D7"
)


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    for name, src in SOURCES.items():
        dst = OUT / f"{name}.woff2"
        result = subprocess.run(
            [str(PYFTSUBSET), str(src), f"--output-file={dst}", "--flavor=woff2",
             f"--unicodes={UNICODES}", "--layout-features=*",
             "--no-hinting", "--desubroutinize"],
            capture_output=True, text=True,
        )
        if result.returncode != 0:
            print(f"{name}: FAILED\n{result.stderr[-800:]}", file=sys.stderr)
            return 1
        print(f"{name}: {dst.stat().st_size/1024:.0f} KB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
