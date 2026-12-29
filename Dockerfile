# Provider PO token bgutil 2.0.2 (Deno). Stessa versione del plugin pip.
FROM brainicism/bgutil-ytdlp-pot-provider:2.0.2-deno AS pot-provider

FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    BGUTIL_POT_HOST=127.0.0.1 \
    BGUTIL_POT_PORT=4416 \
    BGUTIL_POT_DIR=/opt/bgutil-pot \
    BGUTIL_POT_BASE_URL=http://127.0.0.1:4416 \
    DENO_PATH=/usr/local/bin/deno \
    DENO_DIR=/opt/bgutil-pot/.cache/deno \
    DENO_NO_PROMPT=1 \
    DENO_NO_UPDATE_CHECK=1 \
    MALLOC_ARENA_MAX=2 \
    XDG_CACHE_HOME=/home/appuser/.cache \
    YTDLP_CACHE_DIR=/home/appuser/.cache/yt-dlp \
    CLIPFORGE_CACHE_DIR=/home/appuser/.cache/clipforge-ingest \
    QJS_PATH=/usr/bin/qjs \
    BGUTIL_POT_V8_FLAGS=--max-old-space-size=80

# Deno: server POT bgutil e solver JS. QuickJS resta installato come fallback.
COPY --from=denoland/deno:bin /deno /usr/local/bin/deno
COPY --from=pot-provider /app /opt/bgutil-pot

# ffmpeg / ffprobe: unione audio+video e durata
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg ca-certificates quickjs \
    && rm -rf /var/lib/apt/lists/* \
    && chmod +x /usr/local/bin/deno

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade -r requirements.txt

COPY . .

RUN useradd --create-home --uid 10001 appuser \
    && mkdir -p /home/appuser/.cache/yt-dlp /home/appuser/.cache/clipforge-ingest \
    && chmod +x /app/entrypoint.sh \
    && chown -R appuser:appuser /app /opt/bgutil-pot /home/appuser/.cache

USER appuser

EXPOSE 8000

ENTRYPOINT ["/app/entrypoint.sh"]
