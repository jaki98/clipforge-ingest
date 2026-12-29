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
    DENO_NO_UPDATE_CHECK=1

# Deno: challenge JS di yt-dlp e server POT bgutil
COPY --from=denoland/deno:bin /deno /usr/local/bin/deno
COPY --from=pot-provider /app /opt/bgutil-pot

# ffmpeg / ffprobe: unione audio+video e durata
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && chmod +x /usr/local/bin/deno

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade -r requirements.txt

COPY . .

RUN useradd --create-home --uid 10001 appuser \
    && chmod +x /app/entrypoint.sh \
    && chown -R appuser:appuser /app /opt/bgutil-pot

USER appuser

EXPOSE 8000

ENTRYPOINT ["/app/entrypoint.sh"]
