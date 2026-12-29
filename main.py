"""ClipForge Ingest — microservizio per VIDEO_INGEST_ENDPOINT di ClipForge AI.

Contratto:
  POST /ingest
  Authorization: Bearer <VIDEO_INGEST_TOKEN>
  Body JSON: {"url": "...", "authorizationConfirmed": true}
  Risposta: il file video (video/mp4 | video/quicktime | video/webm)
            oppure, con ?response=json o Accept: application/json,
            {"downloadUrl": "...", "title": "...", "durationSec": ...}

Supporta URL diretti MP4/MOV/WebM, link condivisi Google Drive e Dropbox,
e link YouTube tramite yt-dlp (protetti da VIDEO_INGEST_TOKEN e conferma diritti).
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import shutil
import socket
import tempfile
import time
import uuid
from typing import Optional
from urllib.parse import urljoin, urlparse

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, ValidationError
from starlette.background import BackgroundTask

from errors import IngestError
from resolvers import ResolvedSource, find_resolver, is_youtube
from youtube import download_youtube_sync, youtube_status_payload

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("clipforge-ingest")

app = FastAPI(title="ClipForge Ingest", version="1.2.0", docs_url=None, redoc_url=None)

_youtube_sem: Optional[asyncio.Semaphore] = None


def youtube_concurrency() -> int:
    try:
        value = int(os.environ.get("YTDLP_MAX_CONCURRENT", "1"))
    except ValueError:
        value = 1
    return 1 if value < 1 else min(value, 2)


def youtube_semaphore() -> asyncio.Semaphore:
    global _youtube_sem
    if _youtube_sem is None:
        _youtube_sem = asyncio.Semaphore(youtube_concurrency())
    return _youtube_sem

MAX_REDIRECTS = 6
ALLOWED_PORTS = {80, 443}
DOWNLOAD_TIMEOUT_SEC = float(os.environ.get("DOWNLOAD_TIMEOUT_SEC", "240"))
USER_AGENT = "ClipForgeIngest/1.1 (+https://github.com/jaki98/clipforge-ingest)"

CACHE_DIR = os.path.join(tempfile.gettempdir(), "clipforge-ingest-cache")
os.makedirs(CACHE_DIR, exist_ok=True)

CONTENT_TYPES = {
    "mp4": "video/mp4",
    "mov": "video/quicktime",
    "webm": "video/webm",
}


def max_video_bytes() -> int:
    try:
        mb = float(os.environ.get("MAX_VIDEO_MB", "250"))
    except ValueError:
        mb = 250.0
    return int(max(1.0, mb) * 1024 * 1024)


def max_duration_sec() -> int:
    try:
        sec = int(float(os.environ.get("MAX_DURATION_SEC", "3600")))
    except ValueError:
        sec = 3600
    return max(30, sec)


def error(status: int, message: str, code: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": message, "code": code})


class IngestRequest(BaseModel):
    url: str
    authorizationConfirmed: bool = False


# --------------------------------------------------------------------------- #
# Health
# --------------------------------------------------------------------------- #


@app.get("/healthz")
async def healthz() -> dict:
    return {"status": "ok"}


@app.get("/")
async def root() -> dict:
    return {
        "service": "clipforge-ingest",
        "status": "ok",
        "endpoints": {"health": "GET /healthz", "status": "GET /status", "ingest": "POST /ingest"},
    }


@app.get("/status")
async def status(request: Request):
    auth_error = check_auth(request)
    if auth_error is not None:
        return auth_error
    payload = await asyncio.to_thread(youtube_status_payload)
    payload["status"] = "ok"
    payload["youtubeConcurrency"] = youtube_concurrency()
    return payload


# --------------------------------------------------------------------------- #
# Autenticazione
# --------------------------------------------------------------------------- #


def _token_matches(provided: str, expected: str) -> bool:
    if not expected:
        return False
    provided_b = provided.encode("utf-8")
    expected_b = expected.encode("utf-8")
    if len(provided_b) != len(expected_b):
        hmac.compare_digest(expected_b, expected_b)
        return False
    return hmac.compare_digest(provided_b, expected_b)


def check_auth(request: Request) -> Optional[JSONResponse]:
    expected = os.environ.get("VIDEO_INGEST_TOKEN", "").strip()
    if not expected:
        return error(
            503,
            "Servizio non configurato: imposta la variabile VIDEO_INGEST_TOKEN "
            "nelle Environment del servizio su Render e usa lo stesso valore in ClipForge AI.",
            "token_not_configured",
        )
    header = request.headers.get("authorization", "")
    scheme, _, provided = header.partition(" ")
    provided = provided.strip()
    if scheme.lower() != "bearer" or not provided:
        return error(401, "Autenticazione mancante: serve l'header Authorization: Bearer <token>.", "unauthorized")
    admin = os.environ.get("VIDEO_INGEST_ADMIN_TOKEN", "").strip()
    user_ok = _token_matches(provided, expected)
    admin_ok = _token_matches(provided, admin) if admin else False
    if not (user_ok or admin_ok):
        return error(401, "Token non valido.", "unauthorized")
    return None


# --------------------------------------------------------------------------- #
# Protezione SSRF
# --------------------------------------------------------------------------- #


def _ip_is_public(ip: str) -> bool:
    addr = ipaddress.ip_address(ip)
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    if (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    ):
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.is_site_local:
        return False
    if isinstance(addr, ipaddress.IPv4Address) and addr in ipaddress.ip_network("100.64.0.0/10"):
        return False
    return addr.is_global


async def validate_public_url(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise IngestError(400, "URL non valido: sono ammessi solo link http:// o https://.", "invalid_url")
    host = parsed.hostname
    if not host:
        raise IngestError(400, "URL non valido: host mancante.", "invalid_url")
    if parsed.username or parsed.password:
        raise IngestError(400, "URL non valido: non sono ammesse credenziali nell'URL.", "invalid_url")
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        raise IngestError(400, "URL non valido: porta non valida.", "invalid_url")
    if port not in ALLOWED_PORTS:
        raise IngestError(400, "URL non consentito: sono ammesse solo le porte 80 e 443.", "ssrf_blocked")
    lowered = host.lower().rstrip(".")
    if lowered == "localhost" or lowered.endswith(".localhost") or lowered.endswith(".local") or lowered.endswith(".internal"):
        raise IngestError(400, "URL non consentito: indirizzo interno o privato.", "ssrf_blocked")
    try:
        literal = ipaddress.ip_address(lowered)
        addresses = [str(literal)]
    except ValueError:
        try:
            infos = await asyncio.get_running_loop().getaddrinfo(lowered, port, type=socket.SOCK_STREAM)
        except socket.gaierror:
            raise IngestError(400, "Impossibile risolvere il dominio dell'URL.", "dns_error")
        addresses = sorted({info[4][0] for info in infos})
    if not addresses or not all(_ip_is_public(a) for a in addresses):
        raise IngestError(400, "URL non consentito: punta a un indirizzo interno, privato o riservato.", "ssrf_blocked")


# --------------------------------------------------------------------------- #
# Download e validazione del file
# --------------------------------------------------------------------------- #


def detect_container(head: bytes) -> Optional[str]:
    if len(head) >= 12 and head[4:8] == b"ftyp":
        brand = head[8:12]
        return "mov" if brand == b"qt  " else "mp4"
    if head[:4] == b"\x1a\x45\xdf\xa3":
        return "webm"
    return None


def filename_from_disposition(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    m = re.search(r"filename\*\s*=\s*(?:UTF-8'')?\"([^\"]+)\"|filename\*\s*=\s*(?:UTF-8'')?([^;]+)", value, re.I)
    if not m:
        m = re.search(r'filename\s*=\s*"([^"]+)"|filename\s*=\s*([^;]+)', value, re.I)
    if not m:
        return None
    name = (m.group(1) or m.group(2) or "").strip().strip('"')
    try:
        from urllib.parse import unquote

        name = unquote(name)
    except Exception:
        pass
    return os.path.basename(name) or None


async def fetch_to_file(client: httpx.AsyncClient, url: str, dest: str) -> tuple[str, Optional[str], Optional[str]]:
    limit = max_video_bytes()
    current = url
    for _ in range(MAX_REDIRECTS + 1):
        await validate_public_url(current)
        async with client.stream("GET", current, headers={"User-Agent": USER_AGENT}) as resp:
            if resp.status_code in (301, 302, 303, 307, 308):
                location = resp.headers.get("location")
                if not location:
                    raise IngestError(502, "Il server remoto ha risposto con un redirect senza destinazione.", "upstream_error")
                current = urljoin(current, location)
                continue
            if resp.status_code in (401, 403):
                raise IngestError(
                    422,
                    "Il file non è accessibile pubblicamente. Condividilo con 'Chiunque abbia il link' oppure usa un URL diretto.",
                    "not_public",
                )
            if resp.status_code == 404:
                raise IngestError(422, "File non trovato all'URL indicato.", "not_found")
            if resp.status_code >= 400:
                raise IngestError(502, f"Il server remoto ha risposto con errore HTTP {resp.status_code}.", "upstream_error")

            length = resp.headers.get("content-length")
            if length and length.isdigit() and int(length) > limit:
                raise IngestError(413, f"Il video supera la dimensione massima di {limit // (1024 * 1024)} MB.", "too_large")

            total = 0
            with open(dest, "wb") as fh:
                async for chunk in resp.aiter_bytes(1024 * 256):
                    total += len(chunk)
                    if total > limit:
                        raise IngestError(413, f"Il video supera la dimensione massima di {limit // (1024 * 1024)} MB.", "too_large")
                    fh.write(chunk)
            return current, resp.headers.get("content-type"), filename_from_disposition(resp.headers.get("content-disposition"))
    raise IngestError(502, "Troppi redirect durante il download del video.", "too_many_redirects")


async def probe_duration(path: str) -> Optional[float]:
    if not shutil.which("ffprobe"):
        return None
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", path,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=30)
        data = json.loads(out.decode() or "{}")
        dur = float(data.get("format", {}).get("duration"))
        return round(dur, 2) if dur > 0 else None
    except Exception:
        return None


def cleanup(path: str) -> None:
    shutil.rmtree(path, ignore_errors=True)


def _prune_cache(max_age_sec: int = 1800) -> None:
    now = time.time()
    try:
        for name in os.listdir(CACHE_DIR):
            full = os.path.join(CACHE_DIR, name)
            try:
                if now - os.path.getmtime(full) > max_age_sec:
                    os.remove(full)
            except OSError:
                pass
    except OSError:
        pass


# --------------------------------------------------------------------------- #
# Download YouTube / Media via yt-dlp
# --------------------------------------------------------------------------- #


def _download_with_ytdlp_sync(url: str) -> tuple[str, str, str, Optional[str], Optional[float]]:
    return download_youtube_sync(
        url,
        max_bytes=max_video_bytes(),
        max_duration_sec=max_duration_sec(),
        detect_container=detect_container,
    )


# --------------------------------------------------------------------------- #
# Link firmati per la risposta JSON
# --------------------------------------------------------------------------- #


def _sign(payload: str, token: str) -> str:
    return hmac.new(token.encode(), payload.encode(), hashlib.sha256).hexdigest()


def _base_url(request: Request) -> str:
    base = str(request.base_url).rstrip("/")
    forwarded_proto = request.headers.get("x-forwarded-proto")
    if forwarded_proto == "https" and base.startswith("http://"):
        base = "https://" + base[len("http://"):]
    return base


def make_signed_link(request: Request, source_url: str, token: str) -> str:
    exp = int(time.time()) + 3600
    sig = _sign(f"{exp}:{source_url}", token)
    return f"{_base_url(request)}/files?{httpx.QueryParams({'u': source_url, 'exp': str(exp), 'sig': sig})}"


def make_signed_cached_link(request: Request, file_id: str, container: str, token: str) -> str:
    exp = int(time.time()) + 1800
    sig = _sign(f"cache:{exp}:{file_id}.{container}", token)
    return f"{_base_url(request)}/cached/{file_id}.{container}?{httpx.QueryParams({'exp': str(exp), 'sig': sig})}"


# --------------------------------------------------------------------------- #
# Endpoint principale
# --------------------------------------------------------------------------- #


async def download_validated(source: ResolvedSource) -> tuple[str, str, str, Optional[str], Optional[float]]:
    tmpdir = tempfile.mkdtemp(prefix="clipforge-ingest-")
    path = os.path.join(tmpdir, "video.bin")
    timeout = httpx.Timeout(DOWNLOAD_TIMEOUT_SEC, connect=15.0)
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
            final_url, ctype, filename = await fetch_to_file(client, source.download_url, path)
    except IngestError:
        cleanup(tmpdir)
        raise
    except httpx.TimeoutException:
        cleanup(tmpdir)
        raise IngestError(504, "Timeout durante il download del video.", "timeout")
    except httpx.HTTPError:
        cleanup(tmpdir)
        raise IngestError(502, "Errore di rete durante il download del video.", "upstream_error")
    except Exception:
        cleanup(tmpdir)
        raise

    with open(path, "rb") as fh:
        head = fh.read(64)
    container = detect_container(head)
    if container is None:
        cleanup(tmpdir)
        hint = ""
        if (ctype or "").lower().startswith("text/html"):
            hint = " Il link restituisce una pagina web invece di un file video: verifica che sia pubblico e punti direttamente al video."
        raise IngestError(415, "Il contenuto scaricato non è un video MP4, MOV o WebM valido." + hint, "unsupported_media")
    duration = await probe_duration(path)
    return tmpdir, path, container, filename, duration


def wants_json(request: Request) -> bool:
    if request.query_params.get("response", "").lower() == "json":
        return True
    accept = request.headers.get("accept", "").lower()
    return "application/json" in accept and "video/" not in accept and "*/*" not in accept


@app.post("/ingest")
async def ingest(request: Request):
    auth_error = check_auth(request)
    if auth_error is not None:
        return auth_error

    try:
        raw = await request.json()
    except Exception:
        return error(400, "Corpo della richiesta non valido: serve un JSON.", "invalid_body")
    try:
        body = IngestRequest.model_validate(raw)
    except ValidationError:
        return error(400, "Corpo della richiesta non valido: servono i campi 'url' (testo) e 'authorizationConfirmed'.", "invalid_body")

    if body.authorizationConfirmed is not True:
        return error(400, "Devi confermare di avere i diritti o l'autorizzazione per elaborare questo video.", "authorization_required")

    url = body.url.strip()
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return error(400, "URL non valido: sono ammessi solo link http:// o https://.", "invalid_url")

    resolver = find_resolver(url)
    used_ytdlp = False
    source: Optional[ResolvedSource] = None

    try:
        if resolver is not None and not is_youtube(url):
            source = resolver.resolve(url)
            await validate_public_url(source.download_url)
            tmpdir, path, container, filename, duration = await download_validated(source)
        else:
            await validate_public_url(url)
            used_ytdlp = True
            if is_youtube(url):
                async with youtube_semaphore():
                    tmpdir, path, container, filename, duration = await asyncio.to_thread(_download_with_ytdlp_sync, url)
            else:
                tmpdir, path, container, filename, duration = await asyncio.to_thread(_download_with_ytdlp_sync, url)
            if duration is None:
                duration = await probe_duration(path)
    except ValueError as exc:
        return error(400, str(exc), "invalid_url")
    except IngestError as exc:
        return error(exc.status, exc.message, exc.code)

    title = filename or (source.title if source else None) or f"video.{container}"
    media_type = CONTENT_TYPES[container]
    ext = "." + container
    if not title.lower().endswith((".mp4", ".mov", ".webm")):
        title = f"{title}{ext}"

    if wants_json(request):
        token = os.environ.get("VIDEO_INGEST_TOKEN", "").strip()
        if used_ytdlp or source is None:
            _prune_cache()
            file_id = uuid.uuid4().hex
            cached_path = os.path.join(CACHE_DIR, f"{file_id}.{container}")
            shutil.move(path, cached_path)
            cleanup(tmpdir)
            dl_url = make_signed_cached_link(request, file_id, container, token)
        else:
            cleanup(tmpdir)
            dl_url = make_signed_link(request, source.download_url, token)
        return JSONResponse(
            content={
                "downloadUrl": dl_url,
                "title": title,
                "durationSec": duration,
            }
        )

    safe_name = re.sub(r'[^A-Za-z0-9._-]+', "_", title) or f"video{ext}"
    return FileResponse(
        path,
        media_type=media_type,
        filename=safe_name,
        headers={"X-Video-Title": safe_name, "X-Video-Duration": "" if duration is None else str(duration)},
        background=BackgroundTask(cleanup, tmpdir),
    )


@app.get("/cached/{filename}")
async def cached_file(filename: str, exp: str = "", sig: str = ""):
    token = os.environ.get("VIDEO_INGEST_TOKEN", "").strip()
    if not token:
        return error(503, "Servizio non configurato: imposta VIDEO_INGEST_TOKEN nelle Environment di Render.", "token_not_configured")
    if not re.fullmatch(r"[0-9a-f]{32}\.(mp4|mov|webm)", filename):
        return error(400, "Nome file non valido.", "invalid_filename")
    if not exp.isdigit() or int(exp) < int(time.time()):
        return error(403, "Link scaduto o non valido.", "link_expired")
    if not hmac.compare_digest(sig, _sign(f"cache:{exp}:{filename}", token)):
        return error(403, "Firma del link non valida.", "invalid_signature")
    full = os.path.join(CACHE_DIR, filename)
    if not os.path.isfile(full):
        return error(404, "File scaduto o non più disponibile.", "not_found")
    ext = filename.rsplit(".", 1)[-1]
    return FileResponse(full, media_type=CONTENT_TYPES[ext], filename=filename)


@app.get("/files")
async def files(request: Request, u: str = "", exp: str = "", sig: str = ""):
    token = os.environ.get("VIDEO_INGEST_TOKEN", "").strip()
    if not token:
        return error(503, "Servizio non configurato: imposta VIDEO_INGEST_TOKEN nelle Environment di Render.", "token_not_configured")
    if not exp.isdigit() or int(exp) < int(time.time()):
        return error(403, "Link scaduto o non valido.", "link_expired")
    if not hmac.compare_digest(sig, _sign(f"{exp}:{u}", token)):
        return error(403, "Firma del link non valida.", "invalid_signature")

    source = ResolvedSource(download_url=u, provider="signed")
    try:
        tmpdir, path, container, filename, duration = await download_validated(source)
    except IngestError as exc:
        return error(exc.status, exc.message, exc.code)
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", filename or f"video.{container}")
    return FileResponse(
        path,
        media_type=CONTENT_TYPES[container],
        filename=name,
        background=BackgroundTask(cleanup, tmpdir),
    )
