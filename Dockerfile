FROM docker.io/library/node:22-alpine AS ui
WORKDIR /build
COPY ui/package.json ui/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY ui/ ./
RUN VITE_OUT_DIR=/build-out npm run build

# Match the Python ABI and Debian release of the distroless runtime.
FROM docker.io/library/python:3.13-slim-trixie AS builder
WORKDIR /build
COPY pyproject.toml README.md ./
COPY src/ src/
COPY --from=ui /build-out/ src/mcp_gateway/static/ui/
# pip generates console scripts for the builder's /usr/local Python.
RUN python -m pip install --no-cache-dir --no-compile --target=/app . \
    && sed -i '1c#!/usr/bin/python3' /app/bin/mcp-gateway \
    && mkdir /data

FROM gcr.io/distroless/python3-debian13:nonroot AS runtime
WORKDIR /app
COPY --from=builder /app/ /app/
COPY --from=builder --chown=10001:10001 /data/ /data/
ENV PYTHONPATH=/app \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH="/app/bin:${PATH}" \
    MCP_GATEWAY_CONFIG=/config/config.yaml
USER 10001:10001
VOLUME /data
EXPOSE 8000

# Clear the base Python entrypoint so Compose can override the full command.
ENTRYPOINT []
CMD ["mcp-gateway", "run"]
