"""Institution → faith-profile mapping.

Mirrors the `app/lms_config.py` pattern: per-institution variation is config,
never code branches (redesign spec §4, CLAUDE.md persona principles). Used to:
  - Tune Barnabas's emphasis per school (tradition, chapel language, honor code)
    without touching agent prompts.
  - Set the default faith-framing depth for new students at that institution.
  - Carry chapel/formation program facts the scheduler and Today brief reference.

The baseline is creedal (Nicene) orthodoxy with denominational neutrality.
A profile narrows *emphasis and vocabulary*, never doctrine — Barnabas takes no
position on intramural disputes regardless of what is configured here.

Students always control their own faith-framing depth; the institutional value
is only the default for new accounts (spec §4 "opt-in depth").

Add new schools here when you onboard them.
"""

from __future__ import annotations

from typing import Literal, TypedDict


# How present faith framing is in Barnabas's voice for a student.
#   ambient    — stewardship/vocation framing woven through normal coaching
#   on_request — neutral coaching by default; faith framing when the student asks
#   off        — no faith framing at all
FaithFraming = Literal["ambient", "on_request", "off"]


class FaithProfile(TypedDict):
    label: str              # human-readable institution name
    tradition: str          # e.g. "baptist", "reformed", "wesleyan", "non-denominational",
                            # "interdenominational" — vocabulary/emphasis hint only
    default_framing: FaithFraming
    chapel_required: bool   # institution has a chapel-credit requirement
    chapel_label: str       # what the school calls it: "Chapel", "Convocation", ...
    honor_code: bool        # honor-code institution: writing coach surfaces process visibility
    notes: str              # free-form emphasis notes injected into agent context (short!)


# Source of truth — keyed by institution email/OAuth domain.
FAITH_BY_INSTITUTION: dict[str, FaithProfile] = {
    # Pilot candidates — fill in as schools onboard. Example shape:
    # "cedarville.edu": {
    #     "label": "Cedarville University",
    #     "tradition": "baptist",
    #     "default_framing": "ambient",
    #     "chapel_required": True,
    #     "chapel_label": "Chapel",
    #     "honor_code": True,
    #     "notes": "Daily chapel; emphasis on vocation and service.",
    # },
}


DEFAULT_PROFILE: FaithProfile = {
    "label": "",
    "tradition": "interdenominational",
    "default_framing": "on_request",
    "chapel_required": False,
    "chapel_label": "Chapel",
    "honor_code": False,
    "notes": "",
}


def faith_profile_for_institution(domain: str | None) -> FaithProfile:
    """Return the institution's faith profile, or the neutral default.

    The default is deliberately conservative (`on_request`): at an unknown
    institution Barnabas coaches neutrally until the student opts in.
    """
    if not domain:
        return DEFAULT_PROFILE
    return FAITH_BY_INSTITUTION.get(domain.lower().strip(), DEFAULT_PROFILE)


def resolve_framing(student_preference: str | None, domain: str | None) -> FaithFraming:
    """Student preference always wins; institutional default fills the gap."""
    if student_preference in ("ambient", "on_request", "off"):
        return student_preference  # type: ignore[return-value]
    return faith_profile_for_institution(domain)["default_framing"]
