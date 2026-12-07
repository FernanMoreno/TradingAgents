ARG HERMES_BASE_IMAGE
FROM ${HERMES_BASE_IMAGE}

USER root
ARG HERMES_BASE_IMAGE
RUN digest="${HERMES_BASE_IMAGE#*@sha256:}" && \
    test "$digest" != "$HERMES_BASE_IMAGE" && \
    test "${#digest}" -eq 64 && \
    case "$digest" in *[!0-9a-f]*) exit 1 ;; esac && \
    /opt/hermes/.venv/bin/python -c 'from mcp.server.fastmcp import FastMCP' && \
    install -d -o root -g root -m 0755 /opt/tai-supervisor

# Bundle only the fixed, standalone adapter. No checkout or TAI runtime state
# is copied into the Hermes image.
COPY --chown=0:0 --chmod=0444 tradingagents/supervisor/mcp_server.py /opt/tai-supervisor/mcp_server.py
