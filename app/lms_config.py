"""University → LMS mapping (Python side).

Mirrors `agents/src/university-portals.ts` so the FastAPI side can answer
"what LMS does this student use?" without making a round-trip to the agent
service. Used to:
  - Stamp Student.lms_type / lms_domain / lms_url at portal capture time.
  - Drive the dashboard sidebar label (Canvas vs Brightspace vs Webcourses).
  - Pass explicit endpoint hints into the LMS-crawl agent invocation.

Add new schools here when you onboard them.
"""

from __future__ import annotations

from typing import Literal, TypedDict


LmsType = Literal["canvas", "brightspace", "blackboard", "moodle", "d2l", "webcourses", "populi", "unknown"]


class LmsInfo(TypedDict):
    type: LmsType
    domain: str
    url: str
    label: str        # human-readable: "Canvas", "Brightspace", "SpartanLearn (Canvas)"
    api_base: str     # e.g. "https://utampa.instructure.com/api/v1"


# Source of truth — keyed by university OAuth/marketing domain.
# Webcourses is Canvas under the hood (UCF) so api_base uses the Canvas pattern.
LMS_BY_UNIVERSITY: dict[str, LmsInfo] = {
    "nyu.edu": {
        "type": "brightspace",
        "domain": "brightspace.nyu.edu",
        "url": "https://brightspace.nyu.edu",
        "label": "Brightspace",
        "api_base": "https://brightspace.nyu.edu/d2l/api/lp/1.45",
    },
    "ut.edu": {
        "type": "canvas",
        "domain": "utampa.instructure.com",
        "url": "https://utampa.instructure.com",
        "label": "SpartanLearn",
        "api_base": "https://utampa.instructure.com/api/v1",
    },
    "asu.edu": {
        "type": "canvas",
        "domain": "canvas.asu.edu",
        "url": "https://canvas.asu.edu",
        "label": "Canvas",
        "api_base": "https://canvas.asu.edu/api/v1",
    },
    "uw.edu": {
        "type": "canvas",
        "domain": "canvas.uw.edu",
        "url": "https://canvas.uw.edu",
        "label": "Canvas",
        "api_base": "https://canvas.uw.edu/api/v1",
    },
    "fiu.edu": {
        "type": "canvas",
        "domain": "canvas.fiu.edu",
        "url": "https://canvas.fiu.edu",
        "label": "Canvas",
        "api_base": "https://canvas.fiu.edu/api/v1",
    },
    "ucf.edu": {
        "type": "canvas",
        "domain": "webcourses.ucf.edu",
        "url": "https://webcourses.ucf.edu",
        "label": "Webcourses",
        "api_base": "https://webcourses.ucf.edu/api/v1",
    },
    "tamu.edu": {
        "type": "canvas",
        "domain": "canvas.tamu.edu",
        "url": "https://canvas.tamu.edu",
        "label": "Canvas",
        "api_base": "https://canvas.tamu.edu/api/v1",
    },
    "osu.edu": {
        "type": "canvas",
        "domain": "osu.instructure.com",
        "url": "https://osu.instructure.com",
        "label": "Carmen Canvas",
        "api_base": "https://osu.instructure.com/api/v1",
    },
    "psu.edu": {
        "type": "canvas",
        "domain": "canvas.psu.edu",
        "url": "https://canvas.psu.edu",
        "label": "Canvas",
        "api_base": "https://canvas.psu.edu/api/v1",
    },
    "wgu.edu": {
        "type": "unknown",
        "domain": "my.wgu.edu",
        "url": "https://my.wgu.edu",
        "label": "WGU Portal",
        "api_base": "",
    },
}


def lms_for_university(university_domain: str | None) -> LmsInfo:
    """Return the LMS info for a university, with a generic fallback."""
    if university_domain and university_domain in LMS_BY_UNIVERSITY:
        return LMS_BY_UNIVERSITY[university_domain]
    # Populi is multi-tenant: every school is <sub>.populiweb.com. Classify by
    # suffix so any Populi school is recognised without a per-school entry.
    if university_domain and university_domain.endswith("populiweb.com"):
        return {
            "type": "populi",
            "domain": university_domain,
            "url": f"https://{university_domain}",
            "label": "Populi",
            "api_base": "",
        }
    return {
        "type": "unknown",
        "domain": university_domain or "",
        "url": f"https://{university_domain}" if university_domain else "",
        "label": "Course Portal",
        "api_base": "",
    }


def lms_label_for_university(university_domain: str | None) -> str:
    return lms_for_university(university_domain)["label"]
