# The API. Build context is `api/` - also Railway's Root Directory.
# 3.11 matches api/.python-version, which is copied in; on a mismatch uv
# downloads its own 3.11 and this image's interpreter goes unused.
FROM python:3.11-slim

ENV YOUTUBE_ENABLED=false

# Install uv.
COPY --from=ghcr.io/astral-sh/uv:0.12.20 /uv /uvx /bin/

# Copy the application into the container.
COPY . /app

# Install the application dependencies.
WORKDIR /app
RUN uv sync --frozen --no-cache --no-dev

# Two malloc arenas, not up to 8 per core: image buffers freed on the draft
# worker threads stayed in per-thread arenas, and memory grew ~8 MB per draft
# until a redeploy (1.4 GB to 4.7 GB over 2026-11-12..24).
ENV MALLOC_ARENA_MAX=2

CMD ["/app/.venv/bin/fastapi", "run", "app/main.py", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
