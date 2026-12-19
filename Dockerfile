# syntax=docker/dockerfile:1
# AgentFoundry: one small image with the CLI, the web workbench and the bundled MCP server.
FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    AF_HOME=/data \
    AF_HOST=0.0.0.0 \
    AF_DEMO_HOME=/tmp/agentfoundry-demo
WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY agentfoundry ./agentfoundry
RUN pip install --no-cache-dir . \
 && useradd --create-home --uid 10001 foundry \
 && mkdir -p /data && chown foundry /data
COPY scripts/docker-entrypoint.sh /usr/local/bin/agentfoundry-entrypoint
USER foundry
VOLUME ["/data"]
EXPOSE 8765
HEALTHCHECK --interval=30s --timeout=3s --start-period=10s \
  CMD python -c "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/readyz' % os.environ.get('AF_PORT', '8765'))"
ENTRYPOINT ["agentfoundry-entrypoint"]
