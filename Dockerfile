# syntax=docker/dockerfile:1

FROM python:3.12-slim-bookworm AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    SCHEDULED_PRINT_CONFIG=/config/config.yaml

WORKDIR /app

# Install WeasyPrint rendering libs, clean print fonts, and PWG Raster / JPEG converters
RUN apt-get update && apt-get install -y --no-install-recommends \
    libcairo2 \
    libpango-1.0-0 \
    libpangocairo-1.0-0 \
    libpangoft2-1.0-0 \
    libharfbuzz0b \
    libharfbuzz-subset0 \
    libgdk-pixbuf-2.0-0 \
    libffi8 \
    shared-mime-info \
    fonts-liberation \
    fonts-dejavu-core \
    ghostscript \
    poppler-utils \
    tzdata \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml README.md ./
COPY src ./src
COPY examples ./examples
COPY config.example.yaml ./

RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir . && \
    mkdir -p /config /data/output && \
    chmod -R a+rX /app

# Optional test stage: `docker build --target test .`
FROM base AS test
COPY tests ./tests
RUN pip install --no-cache-dir ".[dev]" && pytest -v

# Final lightweight runtime stage (default)
FROM base AS runtime
LABEL org.opencontainers.image.source="https://github.com/bryanch/scheduled-print" \
      org.opencontainers.image.description="Monthly NAS cronjob & Web UI that prints a dynamic colorful calendar digest over IPP to keep printer nozzles healthy."
EXPOSE 8080
VOLUME ["/config", "/data/output"]
CMD ["scheduled-print", "serve"]
