# How many students are on Discord

2026-08-11. Asked while working the investor deck, to decide whether Discord is
worth a claim on the market slide or a line in the go to market.

**Answer: roughly 12 million US students, and roughly 40 million worldwide.**
Wide error bars, and the number is a distribution observation rather than a
market claim. Do not put it on the market slide. Reasoning below.

## Why this had to be estimated

Discord publishes no student figure. It publishes exactly one first party
usage number, `90M+ daily active users` as of Q4 2025, on its own company
page. No monthly actives, no age breakdown, no occupation breakdown. Pew
measured Discord among US teens in 2023 and then dropped it from the 2024 and
2025 teen reports. There is no published survey of Discord use among US
college students at all. Everything else in search results is aggregator sites
quoting each other, and they disagree with Discord's own page.

## Bottom up

| Segment | Base | Penetration | Users |
| --- | --- | --- | --- |
| US high school (grades 9 to 12) | 15.6M public, fall 2023, NCES | 28% (Pew 2023) | 4.4M |
| US postsecondary | 19.4M, autumn 2025, National Student Clearinghouse | 28% to 45%, assumed | 5.4M to 8.7M |
| **US students total** | | | **10M to 13M** |

The 28% teen figure is derived from Pew's published gender split, boys 34% and
girls 22%, weighted to roughly 28%. Pew's own field dates are 26 September to
23 October 2023, n = 1,453 US teens aged 13 to 17.

The postsecondary penetration band is **the one input with no source behind
it**. The floor assumes college students use Discord no more than teenagers do;
the ceiling assumes they over index, which is what the platform's own 16 to 24
skew and the existence of Student Hubs imply. This assumption alone swings the
US answer by about 3 million.

## Top down cross check

Discord's reported monthly actives are 200M to 250M; the 250M number comes from
IPO coverage rather than from Discord. Similarweb puts the US at 29.76% of
discord.com traffic as of November 2025, which implies 60M to 75M US monthly
actives. US high school plus postsecondary enrolment is about 35M against a
resident population near 342M, so students are roughly 10% of the population.
Discord skews heavily young, so students should over index; at 1.5x to 2.5x
population share they would be 15% to 25% of US Discord users, or 9M to 19M.

The bottom up centre of 11.5M sits in the lower half of that band. The two
methods converge, which is the only reason this estimate is worth quoting.

## Sensitivity

| Move this | And the US answer moves |
| --- | --- |
| College penetration 28% to 45% | 10M to 13M |
| Discord MAU 200M to 250M | affects only the cross check, not the bottom up |
| Similarweb US share 30% to 20% | global rises from about 40M to about 55M |

## What it means for the pitch

Even at the top of the range, US students on Discord are fewer than the 19.4M
already enrolled in US postsecondary education. Discord is not a market that
adds to the beachhead; it is a place some of that same beachhead already talks.

It is also not addressable in the way an investor would assume. There is no ad
product that targets students, and Student Hubs are gated per school by email
domain, so reach has to be earned school by school. That is the same motion as
selling the institution, without the institution's budget attached.

**If Discord earns a line anywhere, it is go to market, not market sizing, and
the credible version is a number from our own pilot rather than a borrowed
one.** Instrument a hub or server for the pilot course and report the observed
take rate.

## Sources

- Discord, company page, `90M+ daily active users`, Q4 2025, Discord internal data. https://discord.com/company
- Pew Research Center, Teens, Social Media and Technology 2023, 11 December 2023. https://www.pewresearch.org/internet/2023/12/11/teens-social-media-and-technology-2023/
- National Center for Education Statistics, public school enrolment grades 9 to 12, 15.6 million in fall 2023. https://nces.ed.gov/programs/coe/indicator/cga/public-school-enrollment
- National Student Clearinghouse Research Center, Final Fall Enrollment Trends, 19.4 million postsecondary enrolments, autumn 2025. https://nscresearchcenter.org/final-fall-enrollment-trends/
- Similarweb, discord.com traffic analytics, US share of traffic, November 2025. https://www.similarweb.com/website/discord.com/
- Discord, Student Hubs FAQ (support site returned 403 to automated fetch; status not confirmed first hand). https://support.discord.com/hc/en-us/articles/4406046651927-Discord-Student-Hubs-FAQ
