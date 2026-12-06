FROM python:3.11-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

RUN apt-get update && apt-get install -y --no-install-recommends \
    aria2 ffmpeg mediainfo p7zip-full gcc ca-certificates curl xz-utils \
    && rm -rf /var/lib/apt/lists/*

# 7-Zip 22+ (7zz): extracts RAR / RAR5 archives (p7zip 16.02 cannot). Installed from Debian, no download needed.
RUN apt-get update && apt-get install -y --no-install-recommends 7zip \
    && rm -rf /var/lib/apt/lists/* \
    && (7zz i >/dev/null 2>&1 && echo "7zz OK" || echo "WARNING: 7zz missing - RAR5 extraction will fail")

# unrar (non-free): second engine for RAR archives 7-Zip cannot open. Optional: the build continues without it.
RUN (echo "deb http://deb.debian.org/debian bookworm non-free" > /etc/apt/sources.list.d/nonfree.list \
    && apt-get update && apt-get install -y --no-install-recommends unrar \
    && echo "unrar OK") || echo "WARNING: unrar not installed"; \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .

CMD ["python", "bot.py"]
