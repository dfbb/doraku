# Stage 1: Build React + TypeScript + Vite SPA
FROM node:22-bookworm-slim AS web-builder
WORKDIR /web
COPY web/package.json web/package-lock.json* ./
RUN npm ci --no-audit --no-fund || npm install --no-audit --no-fund
COPY web/ ./
RUN npm run typecheck && npx vite build --outDir /web-dist --emptyOutDir

# Stage 2: Linux Doraku Daemon (Python 3.12 + Node 22 + Pi Agent + Agent-Reach + Noto CJK)
FROM python:3.12-slim-bookworm

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    DORAKU_HOST=0.0.0.0 \
    DORAKU_PORT=7788 \
    DORAKU_VAULT_DIR=/data/vault \
    DORAKU_RUNTIME_DIR=/data/runtime \
    DORAKU_PI_BIN=/opt/doraku-runtime/pi/node_modules/.bin/pi \
    DORAKU_PI_CONFIG_DIR=/data/runtime/pi-config \
    DORAKU_AGENT_REACH_HOME=/data/runtime/agent-reach-home \
    DORAKU_BUILTIN_SKILLS_DIR=/app/builtin_skills

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    git \
    fonts-noto-cjk \
    && rm -rf /var/lib/apt/lists/*

# Reuse Node 22 runtime from stage 1 for Pi Agent
COPY --from=web-builder /usr/local/bin/node /usr/local/bin/node
COPY --from=web-builder /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -sf /usr/local/lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -sf /usr/local/lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx

# Install uv for fast deterministic Python installation
RUN pip install --no-cache-dir uv

WORKDIR /app
COPY pyproject.toml ./
COPY src/ ./src/
COPY builtin_skills/ ./builtin_skills/
COPY scripts/ ./scripts/
COPY --from=web-builder /web-dist/ ./src/doraku/api/static/

# Install Doraku Python package
RUN uv pip install --system --no-cache .

# Install Agent-Reach STRICTLY from GitHub source (NEVER PyPI)
RUN git clone --depth 1 https://github.com/Panniantong/Agent-Reach.git /opt/doraku-runtime/Agent-Reach \
    && uv pip install --system --no-cache /opt/doraku-runtime/Agent-Reach

# Install Pi Agent with --ignore-scripts
RUN mkdir -p /opt/doraku-runtime/pi \
    && npm install --prefix /opt/doraku-runtime/pi --ignore-scripts --no-audit --no-fund @earendil-works/pi-coding-agent

RUN mkdir -p /data/vault /data/runtime/agent-reach-home /data/runtime/pi-config \
    && chmod 0700 /data/runtime /data/runtime/agent-reach-home /data/runtime/pi-config

EXPOSE 7788
VOLUME ["/data/vault", "/data/runtime"]

CMD ["doraku", "serve"]
