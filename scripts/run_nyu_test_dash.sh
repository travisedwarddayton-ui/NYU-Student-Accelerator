#!/usr/bin/env bash
# Bring up the NYU web app pointed at the NYU data plane (nyu_accelerator +
# nyu_student_/nyu_corpus_ graphs) and verify the seeded test user's dashboard
# lists all 7 courses. Reuses the existing fork web image; env overrides make it
# read NYU data. Non-destructive; removes its own throwaway container at the end
# unless KEEP=1 (then it stays on :8090 for browser viewing).
set -euo pipefail

IMAGE="${IMAGE:-apostles-web:latest}"
NETWORK="${NETWORK:-apostles_default}"
NAME="${NAME:-nyu-web-test}"
PORT="${PORT:-8090}"
EMAIL="${EMAIL:-test@nyu.edu}"
SECRET="${SECRET_KEY:-change-me-in-production}"

sudo docker rm -f "$NAME" >/dev/null 2>&1 || true
sudo docker run -d --name "$NAME" --network "$NETWORK" \
  -e MONGO_URI="mongodb://mongodb:27017" -e MONGO_DB="nyu_accelerator" \
  -e MONGO_STUDENTS_COLLECTION="students" \
  -e FALKOR_HOST="falkordb" -e FALKOR_PORT="6379" \
  -e FALKOR_DB_PREFIX="nyu_student_" -e FALKOR_CORPUS_PREFIX="nyu_corpus_" \
  -e SECRET_KEY="$SECRET" \
  -e QWEN_URL="http://host.docker.internal:8000/v1" -e QWEN_MODEL="qwen3-30b" \
  -p "${PORT}:8000" "$IMAGE" >/dev/null

for i in $(seq 1 30); do
  [ "$(curl -s -o /dev/null -w '%{http_code}' "http://localhost:${PORT}/health" 2>/dev/null)" = "200" ] && break
  sleep 1
done

# Mint a valid Starlette session cookie for the test user (login is agentic and
# can't run for a synthetic user; we own the app + secret, so mint directly).
COOKIE=$(sudo docker exec "$NAME" python -c "
import itsdangerous, json, base64
s=itsdangerous.TimestampSigner('$SECRET')
print(s.sign(base64.b64encode(json.dumps({'student_email':'$EMAIL','university_domain':'nyu.edu'}).encode())).decode())")

echo ">> GET /dashboard as $EMAIL"
curl -s --cookie "session=$COOKIE" "http://localhost:${PORT}/dashboard" -o /tmp/nyu_dash.html \
  -w "   HTTP %{http_code}, %{size_download} bytes\n"
echo ">> Courses on the dashboard:"
for t in "A Thousand and One Nights" "Colonialism and Postcolonialism" "Migration" \
         "Indigeneity" "The Cosmopolitan Imagination" "Global Works and Society: Modernity" \
         "Approaches to Global Studies"; do
  grep -qF "$t" /tmp/nyu_dash.html && echo "   [ok] $t" || echo "   [MISSING] $t"
done

if [ "${KEEP:-0}" = "1" ]; then
  echo ">> Left running at http://localhost:${PORT} (KEEP=1)."
else
  sudo docker rm -f "$NAME" >/dev/null 2>&1 || true
  echo ">> Removed $NAME (set KEEP=1 to leave it up for browser viewing)."
fi
