# One back-end image, deployed as skycheck-api, skycheck-worker and the skycheck-recorder job.
# Build from the REPO ROOT so the app can see data/corridor and data/fixtures:
#   docker build -f services/api/Dockerfile -t skycheck .
# Layout inside the image mirrors the repo (config.py derives REPO_ROOT = /app):
#   /app/services/api/skycheck/...   /app/data/corridor   /app/data/fixtures (incl. demo-day)
#   /app/models/artifacts/{weather,trajectory}-v1* (only these pass the .dockerignore)
# python:3.12-slim (multi-arch index digest, resolved 2026-11-26; bump deliberately)
FROM python:3.12-slim@sha256:191083cdf6c7bda8c76158983163ead5d5cf7b77cf3033e805bb0f5296f51b4b

COPY --from=ghcr.io/astral-sh/uv:0.9.27 /uv /uvx /usr/local/bin/

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

RUN useradd --create-home --uid 10001 skycheck
WORKDIR /app/services/api

# Dependencies first (cached unless the lockfile changes).
COPY services/api/pyproject.toml services/api/uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

# Application code and the read-only data the app reads at runtime.
COPY services/api/skycheck ./skycheck
COPY data/corridor /app/data/corridor
COPY data/fixtures /app/data/fixtures
# Committed eval results behind GET /api/accuracy (config.evals_dir = /app/evals/results).
COPY evals/results /app/evals/results
# The committed models: weather-v1* (ml/weather_model.py) and trajectory-v1* (ingest/traffic.py).
COPY models/artifacts /app/models/artifacts
RUN uv sync --frozen --no-dev

ENV PATH="/app/services/api/.venv/bin:${PATH}" \
    DATA_DIR=/app/data \
    SKYCHECK_ROLE=api

USER skycheck
EXPOSE 8080

# Cloud Run sets PORT. The recorder job overrides this command:
#   python -m skycheck.ingest.recorder --duration 600 --traffic-interval 60 \
#     --weather-interval 300 --out gs://$BUCKET/recordings
CMD ["sh", "-c", "exec uvicorn skycheck.api.main:app --host 0.0.0.0 --port ${PORT:-8080}"]
