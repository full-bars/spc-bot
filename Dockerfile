# Build stage
# The digest is the multi-arch INDEX digest (works for amd64 + arm64).
# Pinning a platform-specific sub-manifest digest breaks the other arch
# with "exec format error" (verified 2026-08-14, PR #667 CI).
FROM python:3.13-slim-trixie@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7 AS builder

# Install build dependencies
RUN apt-get update && apt-get upgrade -y --no-install-recommends && apt-get install -y --no-install-recommends \
    build-essential \
    cmake \
    libgeos-dev \
    libproj-dev \
    proj-bin \
    libgdal-dev \
    libfreetype6-dev \
    libpng-dev \
    libjpeg-dev \
    zlib1g-dev \
    libopenblas-dev \
    liblapack-dev \
    libffi-dev \
    libhdf5-dev \
    libnetcdf-dev \
    curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /build

# Upgrade pip and install build-time requirements
# setuptools pinned >=78.1.1: CVE-2025-47273 (Path Traversal in
# PackageIndex) fixed in 78.1.1. Trivy flagged 70.3.0.
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install --upgrade pip "setuptools>=78.1.1" wheel

COPY requirements.txt .

# Build wheels for all dependencies
RUN --mount=type=cache,target=/root/.cache/pip \
    pip wheel --wheel-dir /build/wheels -r requirements.txt

# Runtime stage
FROM python:3.13-slim-trixie@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7

# Install runtime dependencies before copying wheels so this layer is only
# invalidated by apt changes, not by code or dependency updates.
RUN apt-get update && apt-get upgrade -y --no-install-recommends && apt-get install -y --no-install-recommends \
    libgeos3.13.1 \
    libproj25 \
    proj-data \
    libgdal36 \
    libfreetype6 \
    libpng16-16 \
    libjpeg62-turbo \
    zlib1g \
    libopenblas0 \
    liblapack3 \
    libstdc++6 \
    libgfortran5 \
    ca-certificates \
    curl \
    libhdf5-310 \
    libnetcdf22 \
    && rm -rf /var/lib/apt/lists/*

# Set environment variables
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    CACHE_DIR=/app/cache \
    LOG_FILE=/app/cache/spc_bot.log

WORKDIR /app

# Install dependencies from wheels built in builder stage
COPY --from=builder /build/wheels /wheels
# Upgrade pip first: its vendored msgpack 1.1.2 triggers CVE-2026-114613 (fixed in 1.2.3).
RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir /wheels/* \
    && rm -rf /wheels

# Copy application code
COPY . .

# Create cache directory
RUN mkdir -p /app/cache

# Define the command to run the bot
CMD ["python", "main.py"]
