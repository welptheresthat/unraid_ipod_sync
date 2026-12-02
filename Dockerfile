# Stage 1: Compile the native libgpod helper (ipod-db-sync)
FROM debian:bookworm-slim AS builder

RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    pkg-config \
    libgpod-dev \
    libgdk-pixbuf-2.0-dev \
    libjansson-dev \
    libglib2.0-dev \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /build
COPY src/ipod_db_sync.c .

RUN gcc -O2 -Wall -Wextra -o /build/ipod-db-sync ipod_db_sync.c \
    $(pkg-config --cflags --libs libgpod-1.0 gdk-pixbuf-2.0 jansson glib-2.0)

# Stage 2: Minimal runtime image
FROM debian:bookworm-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    python3 \
    python3-mutagen \
    ffmpeg \
    libgpod4 \
    libgdk-pixbuf-2.0-0 \
    libjansson4 \
    shared-mime-info \
    && rm -rf /var/lib/apt/lists/*

COPY --from=builder /build/ipod-db-sync /usr/local/bin/ipod-db-sync
COPY src/sync.py /usr/local/bin/ipod-sync
RUN chmod +x /usr/local/bin/ipod-db-sync /usr/local/bin/ipod-sync

ENTRYPOINT ["python3", "/usr/local/bin/ipod-sync"]
