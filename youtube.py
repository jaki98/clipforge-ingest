"""Download YouTube per ClipForge Ingest.

Strategia:
- PO token automatici tramite il server HTTP bgutil su 127.0.0.1:4416
- pool di proxy (YTDLP_PROXY_LIST / YTDLP_PROXY), ordine mescolato, diretto per ultimo
- profili senza cookie prima; cookie solo se presenti e ancora validi
- tempo totale limitato, log senza password proxy né contenuto cookie
"""

from __future__ import annotations

import base64
import gc
import logging
import os
import random
import re
import shutil
import tempfile
import threading
import time
from typing import Any, Optional
from urllib.parse import quote, urlparse

import httpx
import yt_dlp
from yt_dlp.extractor.youtube.jsc._builtin.ejs import EJSBaseJCP

from errors import IngestError

# yt-dlp disabilita questa cache perché i player preprocessati sono grandi;
# su Render evita di riparsare base.js a ogni richiesta.
EJSBaseJCP._ENABLE_PREPROCESSED_PLAYER_CACHE = True

log = logging.getLogger("clipforge-ingest")

YOUTUBE_TOTAL_TIMEOUT_SEC = float(os.environ.get("YOUTUBE_TIMEOUT_SEC", "270"))
POT_BASE_URL = os.environ.get("BGUTIL_POT_BASE_URL", "http://127.0.0.1:4416").rstrip("/")
PROXY_COOLDOWN_SEC = float(os.environ.get("YTDLP_PROXY_COOLDOWN_SEC", "45"))
DENO_PATH = os.environ.get("DENO_PATH", "/usr/local/bin/deno")
QJS_PATH = os.environ.get("QJS_PATH", "/usr/bin/qjs")
YTDLP_CACHE_DIR = os.environ.get(
    "YTDLP_CACHE_DIR",
    os.path.join(os.path.expanduser("~"), ".cache", "yt-dlp"),
)
POT_PID_FILE = "/tmp/bgutil-pot.pid"
_pot_pause_lock = threading.Lock()


def _pot_pid() -> Optional[int]:
    try:
        return int(open(POT_PID_FILE, encoding="utf-8").read().strip())
    except Exception:
        return None


def pause_pot_for_solver() -> None:
    """Il solver Deno e il server POT insieme superano i 512 MB: ferma il POT solo durante il solve."""
    with _pot_pause_lock:
        try:
            open("/tmp/bgutil-pot.pause", "w", encoding="utf-8").close()
        except OSError:
            pass
        pid = _pot_pid()
        if pid:
            try:
                os.kill(pid, 15)
                log.info("POT server sospeso durante lo solve JS per restare entro 512 MB")
            except ProcessLookupError:
                pid = None
            if pid:
                for _ in range(40):
                    try:
                        os.kill(pid, 0)
                    except ProcessLookupError:
                        break
                    time.sleep(0.05)
                else:
                    try:
                        os.kill(pid, 9)
                    except ProcessLookupError:
                        pass


def ensure_pot_running(timeout: float = 8.0) -> bool:
    try:
        os.remove("/tmp/bgutil-pot.pause")
    except FileNotFoundError:
        pass
    except OSError:
        pass
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with httpx.Client(timeout=1.0) as client:
                if client.get(f"{POT_BASE_URL}/ping").status_code == 200:
                    return True
        except Exception:
            pass
        time.sleep(0.2)
    log.warning("POT server non di nuovo raggiungibile dopo lo solve JS")
    return False

_COOKIE_EXPIRED_MARKERS = (
    "cookies are no longer valid",
    "provided youtube account cookies are no longer valid",
    "the provided youtube account cookies",
)
_BOT_MARKERS = (
    "sign in to confirm",
    "confirm you're not a bot",
    "confirm you’re not a bot",
    "not a bot",
    "please sign in",
)
_UNAVAILABLE_MARKERS = (
    "private video",
    "video unavailable",
    "this video is unavailable",
    "this video is private",
    "has been removed",
    "account associated with this video has been terminated",
    "copyright",
)
_AGE_MARKERS = (
    "age-restricted",
    "confirm your age",
    "inappropriate for some users",
    "sign in to confirm your age",
)

_state_lock = threading.Lock()
_cookies_expired = False
_cookies_warning_logged = False
_cookie_bytes: Optional[bytes] = None
_cookie_decode_error = False
_last_success_ts: Optional[float] = None
_last_failure_ts: Optional[float] = None
_last_failure_code: Optional[str] = None
_last_success_video: Optional[str] = None

_proxy_lock = threading.Lock()
_proxy_cooldown_until: dict[str, float] = {}


def _redact(text: str) -> str:
    if not text:
        return text
    redacted = re.sub(r"(https?://)([^:/@\s]+):([^@/\s]+)@", r"\1\2:***@", text, flags=re.I)
    redacted = re.sub(r"(socks5h?://)([^:/@\s]+):([^@/\s]+)@", r"\1\2:***@", redacted, flags=re.I)
    cookies_b64 = os.environ.get("YTDLP_COOKIES_B64", "").strip()
    if cookies_b64 and cookies_b64 in redacted:
        redacted = redacted.replace(cookies_b64, "[cookies]")
    return redacted


def _redact_secrets(text: str) -> str:
    redacted = _redact(text)
    redacted = re.sub(r"(Generated POT:\s*)\S+", r"\1[redacted]", redacted, flags=re.I)
    redacted = re.sub(r'("poToken"\s*:\s*")[^"]+"', r'\1[redacted]"', redacted)
    return redacted


class _RedactingLogger:
    def __init__(self) -> None:
        self.messages: list[str] = []

    def _keep(self, msg: str) -> str:
        text = _redact_secrets(str(msg))
        self.messages.append(text)
        return text

    def debug(self, msg: str) -> None:
        log.info("%s", self._keep(msg))

    def info(self, msg: str) -> None:
        text = self._keep(msg)
        log.info("%s", text)
        if "Solving JS challenges" in text:
            pause_pot_for_solver()

    def warning(self, msg: str) -> None:
        log.warning("%s", self._keep(msg))

    def error(self, msg: str) -> None:
        log.error("%s", self._keep(msg))

    def trace(self, msg: str) -> None:
        self.debug(msg)


def _split_proxy_tokens(raw: str) -> list[str]:
    if not raw:
        return []
    return [part.strip() for part in re.split(r"[\s,]+", raw) if part.strip()]


def normalize_proxy(value: str) -> Optional[str]:
    """Converte URL proxy o riga Webshare ip:port:user:pass in URL http."""
    item = (value or "").strip()
    if not item or item.startswith("#"):
        return None
    if "://" in item:
        parsed = urlparse(item)
        if parsed.scheme not in ("http", "https", "socks5", "socks5h") or not parsed.hostname:
            log.warning("Proxy ignorato: schema o host non validi.")
            return None
        return item
    parts = item.split(":")
    if len(parts) == 2 and parts[1].isdigit():
        host, port = parts
        return f"http://{host}:{port}"
    if len(parts) >= 4 and parts[1].isdigit():
        host, port, user = parts[0], parts[1], parts[2]
        password = ":".join(parts[3:])
        user_q = quote(user, safe="")
        pass_q = quote(password, safe="")
        return f"http://{user_q}:{pass_q}@{host}:{port}"
    log.warning("Proxy ignorato: formato non riconosciuto.")
    return None


def load_proxy_list() -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    tokens = _split_proxy_tokens(os.environ.get("YTDLP_PROXY_LIST", ""))
    single = os.environ.get("YTDLP_PROXY", "").strip()
    if single:
        tokens.append(single)
    for token in tokens:
        proxy = normalize_proxy(token)
        if proxy and proxy not in seen:
            seen.add(proxy)
            ordered.append(proxy)
    return ordered


def proxy_label(proxy: Optional[str]) -> str:
    if not proxy:
        return "direct"
    parsed = urlparse(proxy)
    host = parsed.hostname or "?"
    port = f":{parsed.port}" if parsed.port else ""
    return f"{parsed.scheme}://{host}{port}"


def _load_cookies_from_env() -> None:
    global _cookie_bytes, _cookie_decode_error
    raw_b64 = os.environ.get("YTDLP_COOKIES_B64", "").strip()
    if not raw_b64:
        _cookie_bytes = None
        _cookie_decode_error = False
        return
    try:
        raw = base64.b64decode(raw_b64, validate=False)
        if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
            raw = raw.decode("utf-16").encode("utf-8")
        if b"youtube.com" not in raw.lower() and b"# netscape" not in raw.lower() and b"\t" not in raw:
            log.warning("YTDLP_COOKIES_B64 decodificato ma non sembra un file cookie Netscape.")
        _cookie_bytes = raw
        _cookie_decode_error = False
        log.info("Cookie YouTube caricati (%d byte).", len(raw))
    except Exception:
        _cookie_bytes = None
        _cookie_decode_error = True
        log.warning("YTDLP_COOKIES_B64 non decodificabile: i cookie verranno ignorati.")


_load_cookies_from_env()


def cookie_state() -> str:
    if _cookie_decode_error or not os.environ.get("YTDLP_COOKIES_B64", "").strip():
        if _cookies_expired:
            return "expired-detected"
        return "missing"
    if _cookies_expired:
        return "expired-detected"
    if _cookie_bytes:
        return "valid"
    return "missing"


def cookies_usable() -> bool:
    return bool(_cookie_bytes) and not _cookies_expired


def mark_cookies_expired() -> None:
    global _cookies_expired, _cookies_warning_logged
    with _state_lock:
        _cookies_expired = True
        if not _cookies_warning_logged:
            log.warning(
                "I cookie YouTube non sono più validi: questo processo salta i profili con cookie. "
                "I download pubblici continuano senza cookie, con PO token e proxy."
            )
            _cookies_warning_logged = True


def record_youtube_success(video_hint: str = "") -> None:
    global _last_success_ts, _last_success_video
    with _state_lock:
        _last_success_ts = time.time()
        _last_success_video = video_hint or None


def record_youtube_failure(code: str) -> None:
    global _last_failure_ts, _last_failure_code
    with _state_lock:
        _last_failure_ts = time.time()
        _last_failure_code = code


def _iso(ts: Optional[float]) -> Optional[str]:
    if ts is None:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def pot_provider_status() -> dict[str, Any]:
    try:
        with httpx.Client(timeout=2.0) as client:
            resp = client.get(f"{POT_BASE_URL}/ping")
        if resp.status_code == 200:
            data = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
            return {
                "reachable": True,
                "baseUrl": POT_BASE_URL,
                "version": data.get("version"),
                "uptimeSec": data.get("server_uptime"),
            }
        return {"reachable": False, "baseUrl": POT_BASE_URL, "httpStatus": resp.status_code}
    except Exception as exc:
        return {"reachable": False, "baseUrl": POT_BASE_URL, "error": type(exc).__name__}


def youtube_status_payload() -> dict[str, Any]:
    proxies = load_proxy_list()
    pot = pot_provider_status()
    with _state_lock:
        last_success = _iso(_last_success_ts)
        last_failure = _iso(_last_failure_ts)
        last_code = _last_failure_code
        last_video = _last_success_video
    return {
        "ytDlpVersion": getattr(yt_dlp.version, "__version__", None),
        "potProvider": pot,
        "proxyCount": len(proxies),
        "cookieState": cookie_state(),
        "lastYoutubeSuccessAt": last_success,
        "lastYoutubeFailureAt": last_failure,
        "lastYoutubeErrorCode": last_code,
        "lastYoutubeSuccessVideo": last_video,
        "youtubeTimeoutSec": YOUTUBE_TOTAL_TIMEOUT_SEC,
    }


def _classify(message: str) -> str:
    low = (message or "").lower()
    if any(marker in low for marker in _COOKIE_EXPIRED_MARKERS):
        return "cookies_expired"
    if any(marker in low for marker in _AGE_MARKERS):
        return "age_restricted"
    if any(marker in low for marker in _UNAVAILABLE_MARKERS):
        return "video_unavailable"
    if any(marker in low for marker in _BOT_MARKERS) or "http error 403" in low or "403 forbidden" in low:
        return "youtube_bot_check"
    if "429" in low or "too many requests" in low or "http error 429" in low:
        return "youtube_bot_check"
    if "failed to extract any player response" in low or "login_required" in low:
        return "youtube_bot_check"
    if "google.com/sorry" in low:
        return "youtube_bot_check"
    if "max-filesize" in low or "larger than max" in low or "file is larger" in low:
        return "too_large"
    if "timed out" in low or "timeout" in low:
        return "timeout"
    return "ytdlp_failed"


def _rotate_proxy(kind: str) -> bool:
    return kind in {"youtube_bot_check", "cookies_expired", "timeout"}


def _mark_proxy_failed(proxy: Optional[str]) -> None:
    if not proxy:
        return
    with _proxy_lock:
        _proxy_cooldown_until[proxy] = time.time() + PROXY_COOLDOWN_SEC
    log.info("Proxy in cooldown dopo errore YouTube: %s", proxy_label(proxy))


def _ordered_proxies() -> list[Optional[str]]:
    proxies = load_proxy_list()
    now = time.time()
    with _proxy_lock:
        ready = [p for p in proxies if _proxy_cooldown_until.get(p, 0) <= now]
        cooling = [p for p in proxies if _proxy_cooldown_until.get(p, 0) > now]
    random.shuffle(ready)
    random.shuffle(cooling)
    # Diretto sempre per ultimo, come richiesto.
    return [*ready, *cooling, None]


def _primary_profiles() -> list[tuple[str, Optional[dict], bool]]:
    profiles = [("web_embedded", {"youtube": {"player_client": ["web_embedded"]}}, False)]
    if cookies_usable():
        profiles.append(("web_embedded+cookies", {"youtube": {"player_client": ["web_embedded"]}}, True))
    return profiles


def _fallback_profiles() -> list[tuple[str, Optional[dict], bool]]:
    cookieless = [
        ("tv", {"youtube": {"player_client": ["tv"]}}, False),
        ("mweb", {"youtube": {"player_client": ["mweb"]}}, False),
        ("web_safari", {"youtube": {"player_client": ["web_safari"]}}, False),
        ("android_vr", {"youtube": {"player_client": ["android_vr"]}}, False),
        ("default", None, False),
    ]
    if not cookies_usable():
        return cookieless
    return cookieless + [
        ("tv+cookies", {"youtube": {"player_client": ["tv"]}}, True),
        ("mweb+cookies", {"youtube": {"player_client": ["mweb"]}}, True),
        ("web_safari+cookies", {"youtube": {"player_client": ["web_safari"]}}, True),
        ("android_vr+cookies", {"youtube": {"player_client": ["android_vr"]}}, True),
        ("default+cookies", None, True),
    ]


def _remaining(deadline: float) -> float:
    return deadline - time.monotonic()


def _ensure_time(deadline: float) -> None:
    if _remaining(deadline) <= 1:
        raise IngestError(
            504,
            f"Timeout: il download da YouTube ha superato il tempo massimo di {int(YOUTUBE_TOTAL_TIMEOUT_SEC)} secondi.",
            "timeout",
        )


def _progress_hook(deadline: float):
    def hook(status: dict) -> None:
        if time.monotonic() >= deadline:
            raise IngestError(
                504,
                f"Timeout: il download da YouTube ha superato il tempo massimo di {int(YOUTUBE_TOTAL_TIMEOUT_SEC)} secondi.",
                "timeout",
            )

    return hook


def _base_ydl_opts(
    *,
    out_template: str,
    limit: int,
    cookie_path: Optional[str],
    proxy: Optional[str],
    extractor_args: Optional[dict],
    deadline: float,
    use_cookies: bool,
) -> dict:
    remaining = max(5.0, _remaining(deadline))
    logger = _RedactingLogger()
    opts: dict[str, Any] = {
        "format": (
            "best[height<=720][protocol=https]/"
            "best[height<=720][protocol^=http]/"
            "bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]/"
            "bestvideo[height<=720]+bestaudio/"
            "best[height<=720]/"
            "best"
        ),
        "merge_output_format": "mp4",
        "outtmpl": out_template,
        "noplaylist": True,
        "quiet": False,
        "no_warnings": False,
        "verbose": True,
        "max_filesize": limit,
        "socket_timeout": min(20, remaining),
        "source_address": "0.0.0.0",
        "retries": 3,
        "fragment_retries": 8,
        "concurrent_fragment_downloads": 6,
        "js_runtimes": {"deno": {"path": DENO_PATH}},
        "cachedir": YTDLP_CACHE_DIR,
        "remote_components": {"ejs:github"},
        "logger": logger,
        "progress_hooks": [_progress_hook(deadline)],
        "extractor_args": {
            "youtubepot-bgutilhttp": {"base_url": [POT_BASE_URL]},
        },
    }
    if extractor_args:
        merged = dict(opts["extractor_args"])
        merged.update(extractor_args)
        opts["extractor_args"] = merged
    if use_cookies and cookie_path:
        opts["cookiefile"] = cookie_path
    if proxy:
        opts["proxy"] = proxy
    try:
        from yt_dlp.networking.impersonate import ImpersonateTarget

        opts["impersonate"] = ImpersonateTarget.from_str("chrome")
    except Exception:
        pass
    opts["_clipforge_logger"] = logger
    return opts


def _write_cookie_file(tmpdir: str) -> Optional[str]:
    if not cookies_usable() or not _cookie_bytes:
        return None
    path = os.path.join(tmpdir, "cookies.txt")
    with open(path, "wb") as fh:
        fh.write(_cookie_bytes)
    os.chmod(path, 0o600)
    return path


def _raise_final(last_kind: str, last_err: str) -> None:
    if last_kind == "timeout":
        raise IngestError(
            504,
            f"Timeout: il download da YouTube ha superato il tempo massimo di {int(YOUTUBE_TOTAL_TIMEOUT_SEC)} secondi.",
            "timeout",
        )
    if last_kind == "video_unavailable":
        raise IngestError(422, "Video privato, rimosso o non disponibile su YouTube.", "video_unavailable")
    if last_kind == "too_large":
        raise IngestError(
            413,
            "Il video supera la dimensione massima consentita.",
            "too_large",
        )
    if last_kind == "age_restricted":
        raise IngestError(
            422,
            "Il video YouTube ha limiti di età o richiede un account. I cookie attuali non bastano.",
            "age_restricted",
        )
    if last_kind == "youtube_bot_check":
        raise IngestError(
            429,
            "YouTube ha bloccato il download chiedendo di confermare che non sei un bot. "
            "Riprova tra qualche minuto. Per traffico pubblico intenso imposta YTDLP_PROXY_LIST "
            "con proxy residenziali a rotazione.",
            "youtube_bot_check",
        )
    raise IngestError(
        422,
        f"Impossibile scaricare il video da YouTube: {_redact(last_err)[:180]}",
        "ytdlp_failed",
    )


def download_youtube_sync(
    url: str,
    *,
    max_bytes: int,
    max_duration_sec: int,
    detect_container,
    timeout_sec: Optional[float] = None,
) -> tuple[str, str, str, Optional[str], Optional[float]]:
    tmpdir = tempfile.mkdtemp(prefix="clipforge-ytdlp-")
    budget = YOUTUBE_TOTAL_TIMEOUT_SEC if timeout_sec is None else max(5.0, float(timeout_sec))
    deadline = time.monotonic() + budget
    cookie_path = _write_cookie_file(tmpdir)
    last_err = ""
    last_kind = "ytdlp_failed"
    info = None
    out_template = os.path.join(tmpdir, "video.%(ext)s")

    try:
        def _attempt(proxy: Optional[str], profiles: list[tuple[str, Optional[dict], bool]]) -> bool:
            nonlocal info, last_err, last_kind
            saw_bot_check = False
            for profile_name, extractor_args, use_cookies in profiles:
                _ensure_time(deadline)
                if use_cookies and not cookies_usable():
                    continue
                log.info(
                    "YouTube tentativo profilo=%s proxy=%s cookie=%s rimanenti=%.0fs",
                    profile_name,
                    proxy_label(proxy),
                    use_cookies,
                    _remaining(deadline),
                )
                ydl_opts = _base_ydl_opts(
                    out_template=out_template,
                    limit=max_bytes,
                    cookie_path=cookie_path,
                    proxy=proxy,
                    extractor_args=extractor_args,
                    deadline=deadline,
                    use_cookies=use_cookies,
                )
                attempt_logger = ydl_opts.pop("_clipforge_logger")
                try:
                    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                        info = ydl.extract_info(url, download=True)
                        if not info:
                            raise IngestError(422, "Impossibile leggere i metadati del video.", "ytdlp_metadata_error")
                        dur = info.get("duration")
                        if dur and float(dur) > max_duration_sec:
                            raise IngestError(
                                413,
                                f"Il video dura più del limite consentito ({max_duration_sec // 60} minuti).",
                                "too_long",
                            )
                    ensure_pot_running()
                    gc.collect()
                    return True
                except IngestError:
                    ensure_pot_running()
                    gc.collect()
                    raise
                except Exception as exc:
                    ensure_pot_running()
                    gc.collect()
                    last_err = str(exc)
                    combined = last_err + "\n" + "\n".join(attempt_logger.messages[-40:])
                    last_kind = _classify(combined)
                    if last_kind == "cookies_expired" or (
                        use_cookies and "cookies" in combined.lower() and "no longer valid" in combined.lower()
                    ):
                        mark_cookies_expired()
                        if "bot" in combined.lower() or "sign in" in combined.lower() or "429" in combined or "403" in combined:
                            last_kind = "youtube_bot_check"
                    log.warning(
                        "yt-dlp tentativo fallito (profilo=%s proxy=%s cookie=%s codice=%s): %s",
                        profile_name,
                        proxy_label(proxy),
                        use_cookies,
                        last_kind,
                        _redact_secrets(last_err)[:240],
                    )
                    if last_kind == "video_unavailable":
                        _raise_final(last_kind, last_err)
                    if last_kind == "too_large":
                        raise IngestError(
                            413,
                            f"Il video supera la dimensione massima di {max_bytes // (1024 * 1024)} MB.",
                            "too_large",
                        )
                    if last_kind == "youtube_bot_check":
                        # Bot-check is IP-level: skip remaining profiles on this proxy.
                        saw_bot_check = True
                        break
                    if last_kind == "age_restricted" and not cookies_usable():
                        continue
                    continue
            if saw_bot_check:
                _mark_proxy_failed(proxy)
            return False

        proxies = _ordered_proxies()
        for proxy in proxies:
            _ensure_time(deadline)
            if _attempt(proxy, _primary_profiles()):
                break
        if info is None:
            now = time.time()
            with _proxy_lock:
                cooling = {p for p, until in _proxy_cooldown_until.items() if until > now}
            for proxy in proxies:
                if proxy in cooling:
                    continue
                _ensure_time(deadline)
                if _attempt(proxy, _fallback_profiles()):
                    break

        if info is None:
            _raise_final(last_kind, last_err)

        candidates = [
            os.path.join(tmpdir, f)
            for f in os.listdir(tmpdir)
            if f.startswith("video.") and not f.endswith(".part") and f != "cookies.txt"
        ]
        if not candidates:
            raise IngestError(502, "Download completato ma file video non trovato.", "missing_output")
        path = sorted(candidates, key=lambda p: os.path.getsize(p), reverse=True)[0]
        if os.path.getsize(path) > max_bytes:
            raise IngestError(
                413,
                f"Il video supera la dimensione massima di {max_bytes // (1024 * 1024)} MB.",
                "too_large",
            )

        with open(path, "rb") as fh:
            head = fh.read(64)
        container = detect_container(head)
        if container is None:
            raise IngestError(415, "Il file scaricato non è in formato MP4, MOV o WebM valido.", "unsupported_media")

        title = info.get("title") or f"video.{container}"
        duration = float(info["duration"]) if info.get("duration") else None
        video_id = str(info.get("id") or "")
        record_youtube_success(video_id)
        return tmpdir, path, container, title, round(duration, 2) if duration else None
    except IngestError as exc:
        record_youtube_failure(exc.code)
        ensure_pot_running()
        gc.collect()
        shutil.rmtree(tmpdir, ignore_errors=True)
        raise
    except Exception:
        record_youtube_failure("ytdlp_failed")
        ensure_pot_running()
        gc.collect()
        shutil.rmtree(tmpdir, ignore_errors=True)
        raise
