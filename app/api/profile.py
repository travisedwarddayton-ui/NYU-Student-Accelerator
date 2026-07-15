"""Student Profile API — structured personal info stored on the Student node in Neo4j."""

import json
import logging
from datetime import datetime, timezone

from fastapi import APIRouter, Request
from pydantic import BaseModel

from app.neo4j_driver import get_student_graph


from app.auth_utils import get_session_email  # noqa: F401,E402 — single auth choke point


logger = logging.getLogger(__name__)
router = APIRouter()


class StudentProfile(BaseModel):
    full_name: str | None = None
    preferred_name: str | None = None
    student_id: str | None = None
    date_of_birth: str | None = None
    pronouns: str | None = None
    phone: str | None = None
    secondary_email: str | None = None
    address_line1: str | None = None
    address_line2: str | None = None
    city: str | None = None
    state: str | None = None
    postal_code: str | None = None
    country: str | None = None
    emergency_contact_name: str | None = None
    emergency_contact_phone: str | None = None
    emergency_contact_relationship: str | None = None
    program: str | None = None
    major: str | None = None
    expected_graduation: str | None = None
    enrollment_status: str | None = None
    advisor_name: str | None = None
    advisor_email: str | None = None
    mentor_name: str | None = None
    mentor_email: str | None = None
    fafsa_id: str | None = None
    timezone: str | None = "UTC"


def _profile_from_node(node_props: dict) -> dict:
    """Extract profile fields from Student node properties (profile_* prefix)."""
    fields = [
        "full_name", "preferred_name", "student_id", "date_of_birth", "pronouns",
        "phone", "secondary_email", "address_line1", "address_line2", "city",
        "state", "postal_code", "country", "emergency_contact_name",
        "emergency_contact_phone", "emergency_contact_relationship",
        "program", "major", "expected_graduation", "enrollment_status",
        "advisor_name", "advisor_email", "mentor_name", "mentor_email",
        "fafsa_id", "timezone",
    ]
    return {f: node_props.get(f"profile_{f}") for f in fields if node_props.get(f"profile_{f}") is not None}


@router.get("/profile")
async def get_profile(request: Request):
    email = get_session_email(request)
    graph = get_student_graph(email)
    result = graph.query("MATCH (st:Student {email: $email}) RETURN st", {"email": email})
    if not result.result_set:
        return {"email": email, "profile": {}}
    props = dict(result.result_set[0][0])
    return {
        "email": email,
        "profile": _profile_from_node(props),
        "updated_at": props.get("updated_at"),
    }


@router.post("/profile")
async def update_profile(request: Request, profile: StudentProfile):
    email = get_session_email(request)
    profile_dict = {k: v for k, v in profile.model_dump().items() if v is not None}
    if not profile_dict:
        return {"ok": False, "error": "No fields provided"}

    now = datetime.now(timezone.utc).isoformat()
    graph = get_student_graph(email)
    # Build SET clauses for profile_ prefixed properties
    set_parts = ", ".join(f"st.profile_{k} = ${k}" for k in profile_dict)
    params = {**profile_dict, "email": email, "now": now}
    graph.query(
        f"MERGE (st:Student {{email: $email}}) SET {set_parts}, st.updated_at = $now",
        params,
    )

    return {"ok": True, "fields_updated": list(profile_dict.keys())}


@router.post("/profile/autofill")
async def autofill_form(request: Request, body: dict):
    email = get_session_email(request)
    graph = get_student_graph(email)
    result = graph.query("MATCH (st:Student {email: $email}) RETURN st", {"email": email})

    if not result.result_set:
        return {"filled": {}, "missing": body.get("fields", [])}

    props = dict(result.result_set[0][0])
    profile = _profile_from_node(props)
    requested = body.get("fields", [])

    aliases = {
        "name": "full_name", "first_name": "full_name", "last_name": "full_name",
        "email": "email", "phone_number": "phone", "telephone": "phone",
        "street": "address_line1", "address": "address_line1",
        "zip": "postal_code", "zipcode": "postal_code", "zip_code": "postal_code",
    }

    filled: dict = {}
    missing: list = []
    for field in requested:
        normalized = field.lower().replace(" ", "_").replace("-", "_")
        if normalized in profile and profile[normalized]:
            filled[field] = profile[normalized]
            continue
        if normalized in aliases:
            target = aliases[normalized]
            if target == "email":
                filled[field] = email
                continue
            if target in profile and profile[target]:
                if normalized == "first_name":
                    filled[field] = profile[target].split()[0]
                elif normalized == "last_name":
                    parts = profile[target].split()
                    filled[field] = parts[-1] if len(parts) > 1 else ""
                else:
                    filled[field] = profile[target]
                continue
        missing.append(field)

    return {"filled": filled, "missing": missing}
