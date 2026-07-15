# Chat persistence verification

Headless-Chromium round-trip test for the localStorage chat history
feature in `app/templates/dashboard.html`.  Uses puppeteer-core from
the agents container to drive the existing `pac-chromium` headless
shell.

To run from the host:

    docker cp scripts/verify/test_chat_harness.html  pac-student-platform-agents-1:/tmp/test.html
    docker cp scripts/verify/serve_harness.cjs       pac-student-platform-agents-1:/tmp/serve.cjs
    docker cp scripts/verify/test_chat_persistence.cjs pac-student-platform-agents-1:/app/test_chat_persistence.cjs
    docker exec -d pac-student-platform-agents-1 node /tmp/serve.cjs
    docker exec pac-student-platform-agents-1 node /app/test_chat_persistence.cjs
    docker exec pac-student-platform-agents-1 pkill -f serve.cjs

Asserts: round-trip · TTL eviction · 60-turn cap · rehydration ·
idempotency · scroll-bug closure · ID→threadKey mapping.

15/15 green confirms the persistence layer works as designed.

## End-to-end browser test (live dashboard)

`test_chat_e2e.cjs` drives the actual running dashboard at
`http://web:8000/dashboard` with a signed session cookie minted from
the web container, types a real question into the today chat, waits
for the live Qwen reply, then reloads the page and verifies the prior
turns rehydrate.

To run:

    SESSION_COOKIE=$(docker exec pac-student-platform-web-1 python3 -c "
    import itsdangerous, json
    from base64 import b64encode
    from app.config import settings
    s = itsdangerous.TimestampSigner(str(settings.secret_key))
    d = b64encode(json.dumps({'student_email':'ksm6079@nyu.edu'}).encode())
    print(s.sign(d).decode())")
    docker cp scripts/verify/test_chat_e2e.cjs pac-student-platform-agents-1:/app/test_chat_e2e.cjs
    docker exec -e SESSION_COOKIE="$SESSION_COOKIE" pac-student-platform-agents-1 \
        node /app/test_chat_e2e.cjs

Assertions (8 total): session accepted · message produces bubbles ·
localStorage populated · REHYDRATION renders prior bubbles after
reload · user + agent both rehydrated · window.dio.chatHistory
mirrored · CSS overflow-y still scroll.

The "scroll bug" the user reported is closed when these pass: prior
turns are in DOM after refresh, so scrollHeight will exceed
clientHeight as soon as the conversation grows past one screenful.
