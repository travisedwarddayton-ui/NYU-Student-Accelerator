#!/usr/bin/env python3
"""Capture the deck screenshots from the running demo.

    ~/.venvs/browser/bin/python docs/deck/shots.py

Points at the demo proxy on :8091, which auto authenticates as test@nyu.edu.
Raw captures land in docs/deck/shots/ (gitignored); run prep_images.py next to
crop and compress them into docs/deck/img/.

The coach capture asks a real question and waits for a real grounded answer,
so it can take a couple of minutes. Nothing here is mocked.
"""
from __future__ import annotations

import asyncio
import pathlib

from playwright.async_api import async_playwright

BASE = "http://localhost:8091"
OUT = pathlib.Path(__file__).resolve().parent / "shots"

PAGES = [
    ("dashboard", "/dashboard"),
    ("courses", "/courses"),
    ("course", "/course/CCEA-UH-1009X"),
    ("week", "/course/CCEA-UH-1009X/week/nyu-demo-ccea1009x-week1"),
    ("assignments", "/assignments"),
    ("paper", "/paper/nyu-demo-ccea1009x-essay1"),
    ("material", "/material/CCEA-UH-1009X__Haddawy_Arabian-Nights"),
    ("mastery", "/mastery"),
    ("library", "/library"),
    ("quizlets", "/quizlets"),
]

QUESTION = "What does the frame tale of Shahrazad accomplish in the Arabian Nights?"


async def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    async with async_playwright() as p:
        browser = await p.chromium.launch()
        ctx = await browser.new_context(viewport={"width": 1440, "height": 950}, device_scale_factor=2)
        page = await ctx.new_page()

        for name, path in PAGES:
            try:
                await page.goto(BASE + path, wait_until="networkidle", timeout=90_000)
            except Exception:
                await page.goto(BASE + path, wait_until="domcontentloaded", timeout=60_000)
            await page.wait_for_timeout(3_500)
            await page.screenshot(path=str(OUT / f"{name}.png"))
            print(f"{name}: {await page.title()!r}")

        await page.goto(BASE + "/coach", wait_until="networkidle", timeout=90_000)
        await page.wait_for_timeout(2_500)
        await page.fill("#qbox", QUESTION)
        await page.click("#sendBtn")
        print("coach: asked, waiting for a grounded answer")
        try:
            await page.wait_for_selector(".cites, .refs", timeout=300_000)
            await page.wait_for_timeout(6_000)
        except Exception:
            print("coach: no citations rendered; check the answer before shipping this shot")
        await page.screenshot(path=str(OUT / "coach_answer.png"))

        await browser.close()


if __name__ == "__main__":
    asyncio.run(main())
