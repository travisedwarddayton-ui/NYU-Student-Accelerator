FROM node:20-slim

# Headless Chromium — used for server-side browser automation (university portal login,
# Brightspace session capture).  No client-side browser required.
RUN apt-get update && apt-get install -y \
    chromium \
    ca-certificates \
    fonts-liberation \
    --no-install-recommends \
    && rm -rf /var/lib/apt/lists/*

ENV CHROMIUM_PATH=/usr/bin/chromium

WORKDIR /app

# Copy package files + vendored dependency
COPY package.json open-multi-agent.tgz ./

# Install all dependencies
RUN npm install

# Copy and build TypeScript source
COPY tsconfig.json ./
COPY src/ ./src/

# Skills directory — pre-seeded with default patterns (Okta SSO, etc.) and writable
# so the agent can save new patterns it learns at runtime via skill_save.
COPY skills/ ./skills/
RUN mkdir -p skills/canvas skills/schoology skills/blackboard skills/university

RUN npm run build

EXPOSE 3100

CMD ["node", "dist/index.js"]
