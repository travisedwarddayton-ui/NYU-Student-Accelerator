# Investor overview deck

Eleven slides for an investor audience: problem, solution, why it generalises
beyond a campus, product proof, why it is hard to copy, market, and status.
Built 2026-08-11.

**The artifact to send is `dist/RealTimeData-Grounded-Learning.pdf`.**

## The pitch this deck makes

The company is not an NYU product. It is a learning platform for **any body of
material an institution controls and must be able to defend**: university
coursework, regulated industry training, certification. One authoritative
corpus, an obligation to cite it, a hard prohibition on inventing. NYU is
deployment one, not the business.

Problem, stated explicitly on slide 2: students already use AI, and what they
use is not grounded in the material they are being taught or assessed on.
Solution, slide 3: ground the model in the corpus the institution controls,
cite every claim back to it, withhold when it cannot be supported.

## Every number is sourced

No invented figures and no mockups. Product screenshots are live captures from
`nyu-demo-proxy` on :8091, including the coach answer, which was produced by
asking a real question and waiting for it to ground.

| Claim | Source |
| --- | --- |
| 95% use AI, 94% on assessed work, 12% paste AI text in (3% in 2024) | HEPI and Kortext, Student Generative AI Survey 2026; Savanta, 1,054 full time UK undergraduates, Dec 2025 |
| 19.4M US postsecondary enrolments, autumn 2025 | National Student Clearinghouse Research Center, Final Fall Enrollment Trends |
| 60,525 students at NYU, autumn 2025 | nyu.edu, NYU at a Glance |
| 7 courses / 47 documents / 23,517 passages / 1 lesson / 1 assignment | Counted in `nyu_student_test_nyu_edu` on 2026-08-11 |

Demo graph queries, if the data moves and the closing slide needs recounting:

```
MATCH (c:LMSCourse)     RETURN count(c)
MATCH (r:LMSResource)   RETURN count(r)
MATCH (n:LMSChunk)      RETURN count(n)
MATCH (l:LMSLesson)     RETURN count(l)
MATCH (a:LMSAssignment) RETURN count(a)
```

## Deliberately not in the deck

- **A TAM build.** The adjacent markets are named and explicitly not sized. The
  published compliance training numbers disagree with each other by a factor of
  more than one and a half, so none of them is worth putting in front of an
  investor. A defensible number is a bottom up build off institution count,
  seats, and price, and price is not set yet.
- **A raise ask.** No amount, no use of funds, no valuation. Slide 11 closes on
  a pilot and a conversation instead. Add the ask when the number exists.
- **Any product name for the platform.** The deck is bylined RealTimeData.ai and
  the NYU build is referred to as deployment one.

## Rebuilding

```bash
~/.venvs/browser/bin/python docs/deck/shots.py        # capture (demo must be up)
~/.venvs/browser/bin/python docs/deck/prep_images.py  # crop + compress
~/.venvs/browser/bin/python docs/deck/subset_fonts.py # only if the faces change
~/.venvs/browser/bin/python docs/deck/build.py        # inline assets, render the PDF
```

`deck.html` is the source and keeps relative asset paths. `build.py` inlines the
fonts and images into a single self contained file in `dist/`, then prints it to
a 1280x720 PDF, one page per slide.

## Editing rules this deck follows

- Outbound copy carries no em dashes, no vertical bars, and no hyphens.
- Benefits only. No stack names, model names, or pipeline mechanics.
- The closing slide says plainly that this is a prototype rather than a product
  in service, and carries the line disclaiming any NYU affiliation. Keep both.
