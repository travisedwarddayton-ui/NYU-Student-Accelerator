"""Chart API — agent sends Cypher + chart config, Python renders Plotly HTML."""

import hashlib
import json
import logging
from pathlib import Path

import plotly.graph_objects as go
import plotly.express as px
import pandas as pd
from fastapi import APIRouter, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from app.neo4j_driver import get_student_graph

logger = logging.getLogger(__name__)
router = APIRouter()

CHART_DIR = Path("/tmp/dio-charts")
CHART_DIR.mkdir(exist_ok=True)


class ChartRequest(BaseModel):
    cypher: str
    student_email: str  # which student's graph to query (agent fills this in)
    params: dict | None = None
    chart_type: str  # bar, pie, line, hbar, treemap, scatter, table
    title: str = ""
    x_field: str = ""
    y_field: str = ""
    color_field: str | None = None
    layout: dict | None = None



def _run_cypher(cypher: str, params: dict | None, student_email: str) -> list[dict]:
    upper = cypher.upper()
    if any(kw in upper for kw in ["DELETE", "DETACH", "CREATE", "MERGE", "SET ", "REMOVE "]):
        raise HTTPException(400, "Only read-only queries allowed")
    if not student_email:
        raise HTTPException(400, "student_email is required")
    graph = get_student_graph(student_email)
    result = graph.query(cypher, params or {})
    # Convert result_set to list of dicts
    rows = []
    if result.result_set:
        # Assuming first row has headers in result.header
        headers = [h[1] for h in result.header]
        for row in result.result_set:
            rows.append(dict(zip(headers, row)))
    return rows



def _to_native(val):
    """Convert neo4j types to Python native."""
    if hasattr(val, "iso_format"):
        return val.iso_format()
    if isinstance(val, (int, float, str, bool, type(None))):
        return val
    return str(val)


@router.post("/charts/create")
async def create_chart(body: ChartRequest):
    """Run Cypher against the student's own graph, build Plotly chart,
    return chart ID + HTML URL.  The agent passes student_email (same
    pattern as the board / calendar / session tools)."""
    rows = _run_cypher(body.cypher, body.params, body.student_email)
    if not rows:
        return {"chart_id": None, "error": "Query returned no data."}

    # Convert to plain dicts with native types
    clean_rows = [{k: _to_native(v) for k, v in row.items()} for row in rows]
    df = pd.DataFrame(clean_rows)

    x = body.x_field or df.columns[0]
    y = body.y_field or (df.columns[1] if len(df.columns) > 1 else df.columns[0])

    colors = px.colors.qualitative.Set2
    template = "plotly_dark"

    try:
        if body.chart_type == "bar":
            fig = px.bar(df, x=x, y=y, color=body.color_field, title=body.title,
                         color_discrete_sequence=colors, template=template)
        elif body.chart_type == "hbar":
            fig = px.bar(df, x=y, y=x, color=body.color_field, title=body.title,
                         orientation="h", color_discrete_sequence=colors, template=template)
        elif body.chart_type == "pie":
            fig = px.pie(df, names=x, values=y, title=body.title,
                         color_discrete_sequence=colors, template=template)
        elif body.chart_type == "line":
            fig = px.line(df, x=x, y=y, color=body.color_field, title=body.title,
                          color_discrete_sequence=colors, template=template)
        elif body.chart_type == "treemap":
            fig = px.treemap(df, path=[x], values=y, title=body.title,
                             color_discrete_sequence=colors, template=template)
        elif body.chart_type == "scatter":
            fig = px.scatter(df, x=x, y=y, color=body.color_field, title=body.title,
                             color_discrete_sequence=colors, template=template)
        elif body.chart_type == "table":
            fig = go.Figure(data=[go.Table(
                header=dict(values=list(df.columns), fill_color="#2a2a3d",
                            font=dict(color="white", size=13), align="left"),
                cells=dict(values=[df[c] for c in df.columns], fill_color="#1e1e2e",
                           font=dict(color="#e0e0e0", size=12), align="left"),
            )])
            fig.update_layout(title=body.title, template=template)
        else:
            return {"chart_id": None, "error": f"Unknown chart_type: {body.chart_type}"}
    except Exception as e:
        logger.exception("Chart creation failed")
        return {"chart_id": None, "error": str(e)}

    # Style
    fig.update_layout(
        paper_bgcolor="#1e1e2e",
        plot_bgcolor="#2a2a3d",
        font=dict(family="Inter, sans-serif", color="#e0e0e0"),
        margin=dict(l=40, r=40, t=60, b=40),
        **(body.layout or {}),
    )

    # Save as self-contained HTML
    chart_id = hashlib.md5(json.dumps(body.model_dump(), sort_keys=True, default=str).encode()).hexdigest()[:12]
    html = fig.to_html(include_plotlyjs="cdn", full_html=True, config={"displayModeBar": False})
    path = CHART_DIR / f"{chart_id}.html"
    path.write_text(html)

    return {
        "chart_id": chart_id,
        "url": f"/api/charts/{chart_id}",
        "rows": len(df),
    }


@router.get("/charts/{chart_id}")
async def get_chart(chart_id: str):
    """Serve a rendered chart as full-page HTML."""
    path = CHART_DIR / f"{chart_id}.html"
    if not path.exists():
        raise HTTPException(404, "Chart not found")
    return HTMLResponse(path.read_text())


# ─── Contextual mini-charts (rendered inline above chat strips) ────────────
# These endpoints return SMALL JSON specs (no Plotly, no HTML pages) that
# the dashboard's inline SVG renderer paints in ~80px of header space.
# Deterministic — each scope (course / concept / today) maps to 1-2
# charts that frame whatever the student is asking about.

from fastapi import Request as _Request

def _student_email_from_request(request: _Request) -> str | None:
    from app.auth_utils import get_session_email
    return get_session_email(request)


@router.get("/charts/context/course/{lms_id}")
async def chart_context_course(lms_id: str, request: _Request):
    email = _student_email_from_request(request)
    if not email:
        raise HTTPException(401, "Not authenticated")
    from app.charts.contextual import course_charts
    return {"charts": course_charts(student_email=email, course_lms_id=lms_id)}


@router.get("/charts/context/concept/{concept_key}")
async def chart_context_concept(concept_key: str, request: _Request):
    email = _student_email_from_request(request)
    if not email:
        raise HTTPException(401, "Not authenticated")
    from app.charts.contextual import concept_charts
    return {"charts": concept_charts(student_email=email, concept_key=concept_key)}


@router.get("/charts/context/today")
async def chart_context_today(request: _Request):
    email = _student_email_from_request(request)
    if not email:
        raise HTTPException(401, "Not authenticated")
    from app.charts.contextual import today_charts
    return {"charts": today_charts(student_email=email)}
