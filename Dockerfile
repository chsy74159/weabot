# Stage 1: Build TypeScript + React + Vite console
FROM node:22-alpine AS web-builder
WORKDIR /build/web
COPY web/package.json web/package-lock.json ./
RUN npm ci
COPY web/ ./
RUN npm run build

# Stage 2: Production Python runtime
FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOST=0.0.0.0 \
    PORT=8001 \
    WEABOT_DATA_DIR=/app/data \
    WEABOT_LOG_DIR=/app/logs

WORKDIR /app
RUN addgroup --system --gid 10001 weabot && adduser --system --uid 10001 --ingroup weabot weabot

COPY pyproject.toml README.md ./
COPY src/ ./src/
RUN pip install --no-cache-dir .

COPY --from=web-builder /build/web/dist ./web/dist
RUN mkdir -p /app/data /app/logs && chown -R weabot:weabot /app/data /app/logs

USER weabot
EXPOSE 8001
STOPSIGNAL SIGTERM

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8001/api/health', timeout=3)" || exit 1

CMD ["weabot"]
