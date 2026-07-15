#!/usr/bin/env bash
# accelerator-embed-window — nightly batch: swap the 4090 to the embedder, drain
# every student's pending embeds + retry transcript-less videos, swap back.
#
# Interactive coach traffic owns the GPU all day (chat model resident); embeds
# fail closed to 'pending' by design. This window (04:30, before the 05:00
# falkordb snapshot so fresh vectors get persisted) is when they drain.
# The swap service (:8098) serializes card ownership — never call model.sh
# directly while it is up.
set -uo pipefail

SWAP=http://localhost:8098
WEB=nyu-student-accelerator-web-1

fail() { echo "ABORT: $*"; exit 1; }

curl -sf -m 5 "$SWAP/status" >/dev/null || fail "gpu swap service :8098 not up"
docker inspect -f '{{.State.Running}}' "$WEB" 2>/dev/null | grep -q true || fail "$WEB not running"

# Always return the card to chat, even on failure mid-drain.
restore_chat() {
    curl -sf -m 570 -X POST "$SWAP/ensure" -H 'Content-Type: application/json' \
         -d '{"mode":"chat"}' >/dev/null \
        && echo "card returned to chat" \
        || echo "WARNING: chat restore failed — check :8098 (coach will 503)"
}
trap restore_chat EXIT

# Phase 1 — while the CHAT model is still resident: retry transcript-less
# videos. The ingest's eager key-points warm needs the chat LLM, so this must
# run BEFORE the card swaps to the embedder.
docker exec -i "$WEB" python - <<'EOF'
import asyncio, json
from app.mongo_driver import get_db
from app.populi.video_ingest import ingest_student_videos

async def main():
    emails = [d["email"] async for d in
              get_db()["students"].find({}, {"email": 1}) if d.get("email")]
    total = 0
    for email in emails:
        try:
            v = await ingest_student_videos(email, retry=True)
            total += v.get("ingested", 0)
            if v.get("candidates"):
                print(f"{email}: videos={v}")
        except Exception as e:
            print(f"{email}: video retry FAILED {e}")
    print("VIDEO_TOTAL:", total)

asyncio.run(main())
EOF

# Phase 2 — swap to the embedder and drain pending embeds for every student.
# model.sh can hang past the swap service's 600s subprocess timeout (seen
# live 2026-07-13: embed model loaded but readiness wait never returned), so
# outlast that timeout per attempt and retry; if the card still won't settle,
# DEFER — pending embeds are fail-closed and simply drain the next night.
swapped=""
for attempt in 1 2 3; do
    if curl -sf -m 650 -X POST "$SWAP/ensure" -H 'Content-Type: application/json' \
            -d '{"mode":"embed"}' >/dev/null; then
        swapped=yes; break
    fi
    echo "embed swap attempt $attempt failed; retrying"
    sleep 20
done
if [ -z "$swapped" ]; then
    echo "DEFERRED: embed swap unavailable after 3 attempts — pending embeds wait for the next window"
    exit 0   # trap still restores chat; not a red unit, the drain is idempotent
fi
echo "embedder resident; draining students"

docker exec -i "$WEB" python - <<'EOF'
import asyncio, json
from app.mongo_driver import get_db
from app.populi.embed_materials import embed_materials

async def main():
    emails = [d["email"] async for d in
              get_db()["students"].find({}, {"email": 1}) if d.get("email")]
    totals = {"students": 0, "embedded": 0, "failed": 0}
    for email in emails:
        totals["students"] += 1
        try:
            r = await embed_materials(email)
            totals["embedded"] += r.get("embedded", 0)
            totals["failed"] += r.get("failed", 0)
            if r.get("embedded") or r.get("failed"):
                print(f"{email}: {r}")
        except Exception as e:
            print(f"{email}: FAILED {e}")
            totals["failed"] += 1
    print("TOTALS:", json.dumps(totals))

asyncio.run(main())
EOF
rc=$?
echo "drain exit=$rc"
exit $rc
