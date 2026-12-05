# Style Agent for hosts with no Docker engine (Render): the linters run in process
# (SANDBOX_MODE=process). Build from the repo root: docker build -f services/style-agent/Dockerfile .
FROM node:22-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    NODE_ENV=production \
    SANDBOX_MODE=process \
    LINT_ROOT=/opt/lint \
    NPM_CONFIG_UPDATE_NOTIFIER=false

WORKDIR /repo
COPY requirements.txt ./
RUN apt-get update \
 && apt-get install -y --no-install-recommends python3 python3-pip \
 && pip3 install --no-cache-dir --break-system-packages -r requirements.txt ruff==0.16.9 black==26.5.1 \
 && apt-get purge -y python3-pip && apt-get autoremove -y && rm -rf /var/lib/apt/lists/*

# Pinned JS/TS/Python lint sandbox tools
WORKDIR /opt/lint
COPY services/style-agent/sandbox/package.json ./
RUN npm install --omit=dev --no-audit --no-fund && npm cache clean --force
COPY services/style-agent/sandbox/eslint.config.mjs services/style-agent/sandbox/ruff.toml services/style-agent/sandbox/run.mjs ./
# Per-request folders go in /opt/lint/work, inside ESLint's base path.
RUN mkdir work && chown node:node work

WORKDIR /repo
COPY python/packages ./python/packages
COPY services/style-agent ./services/style-agent
RUN chown -R node:node /repo

USER node
WORKDIR /repo/services/style-agent
ENV PYTHONPATH=/repo/python/packages:/repo/services/style-agent
CMD ["sh", "-c", "exec python3 -m uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8082}"]
