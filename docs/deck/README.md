# Overview deck

A nine slide overview of the product for a faculty or administrator audience:
what it is, four use cases, what is different, and what a pilot looks like.
Built 2026-08-11 in answer to a prospect asking for "a mini deck with general
info, use cases, what's unique".

**The artifact to send is `dist/NYU-Student-Accelerator-Overview.pdf`.**

## Everything in it is taken from the running demo

No mockups and no invented numbers. Every screenshot is a live capture from
`nyu-demo-proxy` on :8091, including the coach answer, which was produced by
asking the coach a real question and waiting for it to ground. The figures on
the closing slide were counted in `nyu_student_test_nyu_edu` on the day the
deck was built:

| Claim on the deck | Query |
| --- | --- |
| 7 core courses | `MATCH (c:LMSCourse) RETURN count(c)` |
| 47 assigned readings | `MATCH (r:LMSResource) RETURN count(r)` |
| 23,517 passages indexed | `MATCH (n:LMSChunk) RETURN count(n)` |
| 1 week and 1 essay built out in full | `count(:LMSLesson)` and `count(:LMSAssignment)` |

If the demo data moves, recount before reusing the deck.

## Rebuilding

```bash
~/.venvs/browser/bin/python docs/deck/shots.py        # capture (demo must be up)
~/.venvs/browser/bin/python docs/deck/prep_images.py  # crop + compress
~/.venvs/browser/bin/python docs/deck/subset_fonts.py # only if the faces change
~/.venvs/browser/bin/python docs/deck/build.py        # inline assets, render the PDF
```

`deck.html` is the source and keeps relative asset paths so it stays readable.
`build.py` inlines the fonts and images into a single self contained file in
`dist/`, then prints it to a 1280x720 PDF, one page per slide.

## Editing rules this deck follows

- Outbound copy carries no em dashes, no vertical bars, and no hyphens.
- Benefits only. No stack names, model names, or pipeline mechanics.
- The closing slide states plainly that this is a prototype rather than a
  product in service, and carries the line disclaiming any NYU affiliation.
  Keep both.
