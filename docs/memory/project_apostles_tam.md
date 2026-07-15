---
name: project-apostles-tam
description: Apostles student TAM estimate — bottom-up from CRM enrollment + top-down Populi/Christian-HE anchors (2026-07-09).
metadata: 
  node_type: memory
  type: project
  originSessionId: 6aec0c06-155a-49e2-a46c-6228eeaebee3
---

Student TAM for [[project-apostles-crm]] (Apostles = Christian-HE AI product; Populi SIS install base is the go-to-market wedge). Built 2026-07-09; enrollment researched per-institution by 9 parallel agents (IPEDS/NCES/ATS/DataUSA-cited; 21% band-estimated for tiny non-IPEDS schools; never fabricated). Enrollment + `enrollment_estimated` written to every CRM row.

**Tier 1 — SAM (catalogued & enrollment-verified, FIRM):** 135 degree-granting Populi institutions in CRM = **~24,000 students total; ~19,000 at 98 Christian institutions** (avg ~177/school; biggest = Arizona Christian 1,064, Corban 1,029, Holy Apostles 719, Urshan 601). 37 secular/other-faith schools = ~5,000 (out-of-thesis). 3 non-degree (CrossTalk mission, Dauphin Island Sea Lab, Keenan CLE) excluded.

**Tier 2 — Populi-wide TAM (HARD COUNT, 2026-07-09):** Full base enumerated via **Wayback Machine CDX (779 subs) + Common Crawl + passive DNS = 817 distinct institutions**; ~680–735 active (82 churned HTTP-410/shutdown). Resolved 393 new named via curl logo-alt (3 passes; 429-ratelimit retries) + 149 active-SSO-unnamed + 66 unresolved. Merged 375 named → CRM now **513 rows**; enriched all 375 with tradition+enrollment via 25-agent workflow (cited). Catalogued researched: **458 degree-granting schools = ~74k students (51k Christian/319 schools)**, avg 161/school, Christian student-share 69%, 43% band-estimated. Adding ~195 uncounted active (SSO/unresolved) at sample avg → **FULL POPULI TAM ≈ 105k students total, ~73k Christian** (±15%: total 90–121k, Christian 62–84k). Trackers (Enlyft 336/ListEdTech 300+) undercount ~2×. Biggest Christian: Rochester U 1193, Westminster Theol Sem 1183, Arizona Christian 1064, Corban 1029, Underwood 800, Holy Apostles 719.

**Tier 3 — Total Christian-HE market (ultimate ceiling):** CCCU alone = ~600,000 students / 150 US-Canada institutions; +ABHE ~200 Bible colleges, +ATS ~270 seminaries, +1,000+ small Bible schools → **~1M+ students**. BUT most large CCCU schools run Ellucian/Anthology/Jenzabar, not Populi; reaching them means displacing an incumbent SIS, not riding the Populi wedge. Populi's sweet spot = the 10–2,500-student religious long tail.

**Takeaway:** the Populi wedge puts ~50–100k Christian students within realistic near-term reach; the broader Christian-HE ceiling is ~1M but gated behind incumbent-SIS displacement. Sources: Enlyft (336 Populi customers), ListEdTech (300+), CCCU (600k students/150 schools), ABHE (~200), per-institution IPEDS/ATS.
