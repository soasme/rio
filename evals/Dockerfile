FROM node:22-bookworm-slim AS node

FROM python:3.12.12-slim-bookworm
RUN pip install --no-cache-dir uv==0.9.5 && apt-get update && apt-get install -y --no-install-recommends git ca-certificates && rm -rf /var/lib/apt/lists/*
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && npm install -g @anthropic-ai/claude-code @openai/codex @google/gemini-cli \
    && npm cache clean --force
ENV UV_PYTHON_INSTALL_DIR=/opt/pythons
COPY . /opt/rio-source
RUN cd /opt/rio-source && UV_PROJECT_ENVIRONMENT=/opt/rio uv sync --frozen --no-dev
ENV PATH=/opt/rio/bin:/usr/local/bin:/usr/bin:/bin
WORKDIR /workspace
