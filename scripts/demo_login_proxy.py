"""Demo auth-injecting reverse proxy.

The synthetic NYU test user can't do the real (agentic Populi) login, so this
tiny proxy sits in front of the web app and forces every request to carry a
valid signed session cookie for DEMO_EMAIL. A visitor who opens the proxy URL
lands straight on the authenticated dashboard. For demo/preview ONLY — it makes
the app single-user (always the test student).
"""
import base64
import json
import os

import httpx
import itsdangerous
from starlette.applications import Starlette
from starlette.responses import Response
from starlette.routing import Route

SECRET = os.environ.get("SECRET_KEY", "change-me-in-production")
EMAIL = os.environ.get("DEMO_EMAIL", "test@nyu.edu")
UPSTREAM = os.environ.get("UPSTREAM", "http://nyu-web-demo:8000")
_COOKIE = itsdangerous.TimestampSigner(SECRET).sign(
    base64.b64encode(json.dumps({"student_email": EMAIL,
                                 "university_domain": "nyu.edu"}).encode())).decode()
_HOP = {"content-encoding", "transfer-encoding", "connection", "content-length", "keep-alive"}


async def proxy(request):
    url = UPSTREAM + request.url.path + (("?" + request.url.query) if request.url.query else "")
    headers = {k: v for k, v in request.headers.items() if k.lower() != "host"}
    headers["cookie"] = f"session={_COOKIE}"  # force the test-user session
    body = await request.body()
    async with httpx.AsyncClient(timeout=120, follow_redirects=False) as c:
        r = await c.request(request.method, url, headers=headers, content=body)
    resp_headers = [(k, v) for k, v in r.headers.items() if k.lower() not in _HOP]
    return Response(r.content, status_code=r.status_code, headers=dict(resp_headers))


app = Starlette(routes=[Route("/{path:path}", proxy,
                              methods=["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"])])
