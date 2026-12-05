FROM python:3.11-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

RUN apt-get update && apt-get install -y --no-install-recommends \
    aria2 ffmpeg mediainfo p7zip-full gcc ca-certificates curl xz-utils \
    && rm -rf /var/lib/apt/lists/*

# Official 7-Zip (7zz): extracts every RAR / RAR5 archive (the Debian p7zip cannot). Optional: build continues without it.
RUN ARCH=$(dpkg --print-architecture) && \
    case "$ARCH" in amd64) A=x64;; arm64) A=arm64;; *) A="";; esac && \
    if [ -n "$A" ]; then \
      curl -fsSL "https://www.7-zip.org/a/7z2409-linux-$A.tar.xz" -o /tmp/7z.tar.xz \
      && tar -xJf /tmp/7z.tar.xz -C /usr/local/bin 7zz && chmod +x /usr/local/bin/7zz; \
    fi; rm -f /tmp/7z.tar.xz; /usr/local/bin/7zz i >/dev/null 2>&1 || echo "7zz not installed - using p7zip"

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .

CMD ["python", "bot.py"]
