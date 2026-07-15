# Minimal OpenClaw gateway image for the pac-student-platform stack.
# Recovers `openclaw:local` after the FalkorDB migration pruned it.
#
# pac-compose runs:
#   node dist/index.js gateway --bind lan --port 18789 --allow-unconfigured
# which is the same as `openclaw gateway …` once the npm package is installed.

FROM node:24-bookworm-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates curl tini \
    && rm -rf /var/lib/apt/lists/* \
    && npm install -g openclaw@latest \
    && openclaw --version \
    # pac compose runs `node dist/index.js gateway …` from /app — expose the
    # globally-installed package contents there.
    && mkdir -p /app \
    && ln -s /usr/local/lib/node_modules/openclaw/dist /app/dist \
    && ln -s /usr/local/lib/node_modules/openclaw/node_modules /app/node_modules

# node:24-bookworm-slim already provides a `node` user (uid 1000).
USER node
WORKDIR /app
EXPOSE 18789
ENTRYPOINT ["/usr/bin/tini", "--"]
