FROM python:3.13-slim AS builder

WORKDIR /app

# Install system dependencies for building
RUN apt-get update && apt-get install -y \
    build-essential cmake ninja-build \
    && rm -rf /var/lib/apt/lists/*

# For the sntrup761x25519-sha512 key exchange of the SFTP server
COPY scripts/build_liboqs.sh ./
RUN ./build_liboqs.sh

# Install poetry
RUN pip install poetry

# Copy poetry files
COPY pyproject.toml poetry.lock ./

# Configure poetry to install in system
RUN poetry config virtualenvs.create false

# Install dependencies
RUN poetry install --only=main --no-root

# Final stage
FROM python:3.13-slim

WORKDIR /app

# Install only runtime dependencies
RUN apt-get update && apt-get install -y \
    --no-install-recommends \
    && rm -rf /var/lib/apt/lists/*

# Copy installed packages from builder stage
COPY --from=builder /usr/local/lib/python3.13/site-packages /usr/local/lib/python3.13/site-packages
COPY --from=builder /usr/local/bin /usr/local/bin
COPY --from=builder /usr/local/lib/liboqs.so* /usr/local/lib/
RUN ldconfig

# Copy application code
COPY vulquantafs/ ./vulquantafs/
COPY asgidav/ ./asgidav/
COPY main.py pyproject.toml ./

# Shown in the startup report; docker-publish.yml passes them. Without them
# the version still comes from pyproject.toml and the commit reads "unknown".
ARG VULQUANTAFS_COMMIT=""
ARG VULQUANTAFS_BUILD=""
ENV VULQUANTAFS_COMMIT=${VULQUANTAFS_COMMIT}
ENV VULQUANTAFS_BUILD=${VULQUANTAFS_BUILD}

# Create non-root user
RUN useradd --create-home --shell /bin/bash vulquantafs
USER vulquantafs

# HTTP (WebDAV + manager API)
EXPOSE 1900
# SFTP, when vulquantafs.sftp.enabled is set in the config
EXPOSE 2222

# The application reads VULQUANTAFS_DATA_DIR. Pin it so the data directory does not
# depend on HOME or on the passwd entry of whatever user the container runs as
# -- without it, `--user <uid with no passwd entry>` makes Python's expanduser
# return "~/.vulquantafs" literally and the config is looked for under /app/~/.vulquantafs.
ENV VULQUANTAFS_DATA_DIR=/home/vulquantafs/.vulquantafs
# Lets the proxy check explain that 127.0.0.1 is the container, not the host.
ENV VULQUANTAFS_IN_CONTAINER=1
# glibc gives every thread its own malloc arena; with a dozen bot and writer
# threads the freed memory stays scattered across them and the resident size
# climbs without a leak. Two arenas keep it compact.
ENV MALLOC_ARENA_MAX=2

# Run the application
CMD ["python", "main.py"]