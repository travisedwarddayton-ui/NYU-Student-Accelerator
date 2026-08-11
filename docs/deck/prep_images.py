#!/usr/bin/env python3
"""Crop and compress the raw screenshots into the deck's image set.

    ~/.venvs/browser/bin/python docs/deck/prep_images.py

Reads docs/deck/shots/<name>.png (2880x1900 retina captures from shots.py)
Writes docs/deck/img/<name>.jpg

Crops are deliberate: the deck's screen slots are a fixed shape, so every
image is cut to the same 2880x1500 window and scaled to 1500px wide. The
coach shot is cut shorter because its answer, sources and grounded badge all
sit in the top half and the concept diagram below is only a hint.
"""
from __future__ import annotations

import pathlib

from PIL import Image

HERE = pathlib.Path(__file__).resolve().parent
SRC = HERE / "shots"
OUT = HERE / "img"

# name -> (crop box, target width)
JOBS = {
    "coach_answer": ((0, 0, 2880, 1160), 1500),
    "paper":        ((0, 0, 2880, 1500), 1500),
    "week":         ((0, 0, 2880, 1500), 1500),
    "material":     ((0, 0, 2880, 1500), 1500),
    "courses":      ((0, 0, 2880, 1500), 1500),
}


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    for name, (box, width) in JOBS.items():
        im = Image.open(SRC / f"{name}.png").convert("RGB").crop(box)
        im = im.resize((width, round(im.height * width / im.width)), Image.LANCZOS)
        dst = OUT / f"{name}.jpg"
        im.save(dst, "JPEG", quality=90, optimize=True, progressive=True)
        print(f"{name}: {im.width}x{im.height}  {dst.stat().st_size/1024:.0f} KB")


if __name__ == "__main__":
    main()
