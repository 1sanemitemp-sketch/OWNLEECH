FROM python:3.11-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

RUN apt-get update && apt-get install -y --no-install-recommends \
    aria2 ffmpeg mediainfo p7zip-full libarchive-tools gcc git ca-certificates curl xz-utils \
    && rm -rf /var/lib/apt/lists/*

# 7-Zip 22+ (7zz): extracts RAR / RAR5 archives (p7zip 16.02 cannot). Installed from Debian, no download needed.
RUN apt-get update && apt-get install -y --no-install-recommends 7zip \
    && rm -rf /var/lib/apt/lists/* \
    && (7zz i >/dev/null 2>&1 && echo "7zz OK" || echo "WARNING: 7zz missing - RAR5 extraction will fail")

# unrar: the engine that opens every RAR/RAR5 variant. Debian non-free first, then the official RARLAB build.
RUN (echo "deb http://deb.debian.org/debian bookworm non-free" > /etc/apt/sources.list.d/nonfree.list \
      && apt-get update && apt-get install -y --no-install-recommends unrar) >/dev/null 2>&1 || true; \
    if ! command -v unrar >/dev/null 2>&1 && [ "$(dpkg --print-architecture)" = "amd64" ]; then \
      for V in 713 712 711 710 701 700; do \
        curl -fsSL "https://www.rarlab.com/rar/rarlinux-x64-$V.tar.gz" -o /tmp/rar.tgz \
          && tar -xzf /tmp/rar.tgz -C /tmp rar/unrar && install -m755 /tmp/rar/unrar /usr/local/bin/unrar && break; \
      done; rm -rf /tmp/rar /tmp/rar.tgz; \
    fi; \
    rm -rf /var/lib/apt/lists/*; \
    (command -v unrar >/dev/null 2>&1 && echo "unrar OK") || echo "WARNING: unrar not installed (bsdtar/7z only)"

# The unrar step above leaves a non-free apt source that breaks every later "apt-get update": remove it first.
RUN rm -f /etc/apt/sources.list.d/nonfree.list

# megatools: mega.nz links.
RUN (apt-get update && apt-get install -y --no-install-recommends megatools) >/dev/null 2>&1 || true; \
    rm -rf /var/lib/apt/lists/*; \
    (command -v megadl >/dev/null 2>&1 && echo "megatools OK") || echo "WARNING: megatools not installed (the bot tries again at start-up)"

# rclone: download from / upload to your own cloud remotes (GDrive, OneDrive ...). Official build, Debian package as fallback.
RUN (apt-get update && apt-get install -y --no-install-recommends unzip) >/dev/null 2>&1 || true; \
    (curl -fsSL https://rclone.org/install.sh | bash >/dev/null 2>&1 \
        || (apt-get update && apt-get install -y --no-install-recommends rclone) >/dev/null 2>&1 || true); \
    rm -rf /var/lib/apt/lists/*; \
    (command -v rclone >/dev/null 2>&1 && rclone version | head -1) || echo "WARNING: rclone not installed (the bot tries again at start-up)"

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .

CMD ["bash", "start.sh"]
