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
import base64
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
import yt_dlp
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, ValidationError
from starlette.background import BackgroundTask

from resolvers import ResolvedSource, find_resolver, is_youtube

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("clipforge-ingest")

app = FastAPI(title="ClipForge Ingest", version="1.1.0", docs_url=None, redoc_url=None)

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
        "endpoints": {"health": "GET /healthz", "ingest": "POST /ingest"},
    }


# --------------------------------------------------------------------------- #
# Autenticazione
# --------------------------------------------------------------------------- #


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
    if not hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8")):
        return error(401, "Token non valido.", "unauthorized")
    return None


# --------------------------------------------------------------------------- #
# Protezione SSRF
# --------------------------------------------------------------------------- #


class IngestError(Exception):
    def __init__(self, status: int, message: str, code: str):
        super().__init__(message)
        self.status = status
        self.message = message
        self.code = code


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
    tmpdir = tempfile.mkdtemp(prefix="clipforge-ytdlp-")
    limit = max_video_bytes()
    max_dur = max_duration_sec()

    cookie_path: Optional[str] = None
    cookies_b64 = os.environ.get("YTDLP_COOKIES_B64", "").strip()
    if cookies_b64:
        try:
            raw_cookies = base64.b64decode(cookies_b64)
            if raw_cookies.startswith((b"\xff\xfe", b"\xfe\xff")):
                raw_cookies = raw_cookies.decode("utf-16").encode("utf-8")
            cookie_path = os.path.join(tmpdir, "cookies.txt")
            with open(cookie_path, "wb") as cf:
                cf.write(raw_cookies)
            log.info("Loaded YTDLP_COOKIES_B64 (%d bytes)", len(raw_cookies))
        except Exception as exc:
            log.warning("Failed to decode YTDLP_COOKIES_B64: %s", exc)
            cookie_path = None

    proxy = os.environ.get("YTDLP_PROXY", "").strip() or None
    # (extractor_args, use_cookies)
    # web_embedded senza cookie bypassa i blocchi datacenter/SABR su video pubblici via HLS;
    # seguono profili con cookie per video con limiti di età o accesso richiesto.
    client_profiles = [
        ({"youtube": {"player_client": ["web_embedded"]}}, False),
        ({"youtube": {"player_client": ["web_embedded"]}}, True),
        ({"youtube": {"player_client": ["web", "mweb"]}}, True),
        (None, True),
    ]

    last_err = ""
    info = None
    out_template = os.path.join(tmpdir, "video.%(ext)s")

    try:
        for extractor_args, use_cookies in client_profiles:
            if use_cookies and not cookie_path:
                continue
            ydl_opts = {
                "format": "bestvideo[ext=mp4][height<=1080]+bestaudio[ext=m4a]/best[ext=mp4][height<=1080]/best[height<=1080]/best",
                "merge_output_format": "mp4",
                "outtmpl": out_template,
                "noplaylist": True,
                "quiet": False,
                "no_warnings": False,
                "max_filesize": limit,
                "socket_timeout": 30,
                "source_address": "0.0.0.0",
                "retries": 2,
                "js_runtimes": {"deno": {"path": "/usr/local/bin/deno"}},
                "remote_components": {"ejs:github"},
            }
            if use_cookies and cookie_path:
                ydl_opts["cookiefile"] = cookie_path
            if proxy:
                ydl_opts["proxy"] = proxy
            if extractor_args:
                ydl_opts["extractor_args"] = extractor_args

            try:
                with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                    meta = ydl.extract_info(url, download=False)
                    if not meta:
                        raise IngestError(422, "Impossibile leggere i metadati del video.", "ytdlp_metadata_error")
                    dur = meta.get("duration")
                    if dur and float(dur) > max_dur:
                        raise IngestError(
                            413,
                            f"Il video dura più del limite consentito ({max_dur // 60} minuti).",
                            "too_long",
                        )
                    info = ydl.extract_info(url, download=True)
                break
            except IngestError:
                raise
            except Exception as exc:
                last_err = str(exc)
                log.warning("yt-dlp attempt failed (profile=%s cookies=%s): %s", extractor_args, use_cookies, last_err[:240])
                continue

        if info is None:
            low = last_err.lower()
            if "sign in to confirm" in low or "bot" in low or "429" in low or "too many requests" in low:
                raise IngestError(
                    429,
                    "YouTube ha limitato temporaneamente l'IP del server Render. "
                    "Aggiungi YTDLP_COOKIES_B64 o YTDLP_PROXY nelle Environment di Render per sbloccarlo.",
                    "youtube_rate_limited",
                )
            if "private video" in low or "unavailable" in low:
                raise IngestError(422, "Video privato o non disponibile su YouTube.", "video_unavailable")
            raise IngestError(422, f"Impossibile scaricare il video dal link: {last_err[:180]}", "ytdlp_failed")

        candidates = [
            os.path.join(tmpdir, f)
            for f in os.listdir(tmpdir)
            if f.startswith("video.") and not f.endswith(".part")
        ]
        if not candidates:
            raise IngestError(502, "Download completato ma file video non trovato.", "missing_output")
        path = sorted(candidates, key=lambda p: os.path.getsize(p), reverse=True)[0]
        if os.path.getsize(path) > limit:
            raise IngestError(413, f"Il video supera la dimensione massima di {limit // (1024 * 1024)} MB.", "too_large")

        with open(path, "rb") as fh:
            head = fh.read(64)
        container = detect_container(head)
        if container is None:
            raise IngestError(415, "Il file scaricato non è in formato MP4, MOV o WebM valido.", "unsupported_media")

        title = info.get("title") or f"video.{container}"
        duration = float(info["duration"]) if info.get("duration") else None
        return tmpdir, path, container, title, round(duration, 2) if duration else None
    except Exception:
        cleanup(tmpdir)
        raise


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
