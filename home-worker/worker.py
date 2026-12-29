"""Worker domestico ClipForge.

Il PC di casa fa long-poll su /worker/next, scarica YouTube con yt-dlp
e ricarica il file sul server. Nessuna porta in ingresso.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote, urljoin

import requests

ROOT = Path(__file__).resolve().parent
LOG_PATH = Path(os.environ.get("WORKER_LOG", str(ROOT / "worker.log")))


def load_env(path: Path) -> None:
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


load_env(ROOT / ".env")

SERVER_URL = os.environ.get("SERVER_URL", "https://clipforge-ingest.onrender.com").rstrip("/")
WORKER_TOKEN = os.environ.get("WORKER_TOKEN", "").strip()
POLL_TIMEOUT = float(os.environ.get("WORKER_HTTP_TIMEOUT", "40"))
MOCK_FILE = os.environ.get("WORKER_MOCK_FILE", "").strip()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[
        logging.FileHandler(LOG_PATH, encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)
log = logging.getLogger("clipforge-worker")


def _winget_links() -> Path:
    local = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(local) / "Microsoft" / "WinGet" / "Links"


def resolve_tool(env_key: str, exe_name: str) -> Optional[str]:
    configured = os.environ.get(env_key, "").strip().strip('"')
    if configured and Path(configured).is_file():
        return str(Path(configured))
    found = shutil.which(exe_name)
    if found:
        return found
    candidate = _winget_links() / exe_name
    if candidate.is_file():
        return str(candidate)
    if os.name == "nt" and not exe_name.lower().endswith(".exe"):
        candidate_exe = _winget_links() / f"{exe_name}.exe"
        if candidate_exe.is_file():
            return str(candidate_exe)
    return None


def tool_env() -> dict[str, str]:
    env = os.environ.copy()
    extras = []
    for key, name in (("FFMPEG_PATH", "ffmpeg"), ("DENO_PATH", "deno"), ("FFPROBE_PATH", "ffprobe")):
        path = resolve_tool(key, name)
        if path:
            extras.append(str(Path(path).parent))
    winget = _winget_links()
    if winget.is_dir():
        extras.append(str(winget))
    if extras:
        env["PATH"] = os.pathsep.join(extras + [env.get("PATH", "")])
    return env


def auth_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {WORKER_TOKEN}"}


def next_job() -> Optional[dict]:
    url = urljoin(SERVER_URL + "/", "worker/next")
    resp = requests.get(url, headers=auth_headers(), timeout=POLL_TIMEOUT)
    if resp.status_code == 204:
        return None
    if resp.status_code == 401:
        raise RuntimeError("WORKER_TOKEN rifiutato dal server")
    resp.raise_for_status()
    data = resp.json()
    if not data.get("id") or not data.get("url"):
        raise RuntimeError("Risposta /worker/next non valida")
    return data


def _pick_downloaded_file(dest_dir: str) -> str:
    candidates = [
        os.path.join(dest_dir, name)
        for name in os.listdir(dest_dir)
        if name.startswith("video.") and not name.endswith(".part") and not name.endswith(".ytdl")
    ]
    if not candidates:
        raise RuntimeError("yt-dlp non ha prodotto un file")
    return max(candidates, key=os.path.getsize)


def download_youtube(url: str, dest_dir: str) -> tuple[str, str, Optional[float]]:
    if MOCK_FILE:
        src = Path(MOCK_FILE)
        if not src.is_file():
            raise RuntimeError(f"WORKER_MOCK_FILE non trovato: {src}")
        dest = os.path.join(dest_dir, "video.mp4")
        shutil.copyfile(src, dest)
        return dest, "Mock Title", 2.0

    import yt_dlp

    ffmpeg = resolve_tool("FFMPEG_PATH", "ffmpeg.exe" if os.name == "nt" else "ffmpeg")
    deno = resolve_tool("DENO_PATH", "deno.exe" if os.name == "nt" else "deno")
    if not ffmpeg:
        raise RuntimeError("ffmpeg non trovato. Riesegui update.ps1 oppure install.ps1.")
    if not deno:
        raise RuntimeError("deno non trovato. Serve per risolvere le challenge JS di YouTube.")

    ffmpeg_dir = str(Path(ffmpeg).parent)
    out_tmpl = os.path.join(dest_dir, "video.%(ext)s")
    extractor_args: dict[str, Any] = {"youtube": {}}
    try:
        ping = requests.get("http://127.0.0.1:4416/ping", timeout=1)
        if ping.status_code == 200:
            extractor_args["youtubepot-bgutilhttp"] = {"base_url": ["http://127.0.0.1:4416"]}
            log.info("PO token provider locale raggiungibile")
        else:
            log.info("PO token provider locale non attivo")
    except Exception:
        log.info("PO token provider locale non attivo; si usano i client predefiniti di yt-dlp")
    ydl_opts: dict[str, Any] = {
        "format": (
            "bestvideo[height<=720][vcodec^=avc1]+bestaudio[acodec^=mp4a]/"
            "bestvideo[height<=720]+bestaudio/"
            "best[height<=720][ext=mp4]/"
            "best[height<=720]/"
            "best"
        ),
        "merge_output_format": "mp4",
        "outtmpl": out_tmpl,
        "noplaylist": True,
        "quiet": True,
        "no_warnings": False,
        "ffmpeg_location": ffmpeg_dir,
        "concurrent_fragment_downloads": 6,
        "retries": 3,
        "fragment_retries": 8,
        "socket_timeout": 20,
        "js_runtimes": {"deno": {"path": deno}},
        "extractor_args": extractor_args,
    }
    log.info("Download yt-dlp ffmpeg=%s deno=%s url=%s", ffmpeg, deno, url)
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)
    except Exception as exc:
        log.warning("Estrazione con i client predefiniti fallita (%s); riprovo con web/tv/web_safari", exc)
        fallback_args = dict(extractor_args)
        fallback_args["youtube"] = {"player_client": ["web", "tv", "web_safari"]}
        ydl_opts["extractor_args"] = fallback_args
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)
    if not info:
        raise RuntimeError("yt-dlp non ha restituito metadati")

    path = _pick_downloaded_file(dest_dir)
    title = str(info.get("title") or Path(path).stem)
    duration = float(info["duration"]) if info.get("duration") else None
    requested = info.get("requested_formats") or [info]
    parts = []
    for fmt in requested:
        parts.append(
            "{id} {w}x{h} {vcodec}/{acodec}".format(
                id=fmt.get("format_id"),
                w=fmt.get("width") or "?",
                h=fmt.get("height") or info.get("height") or "?",
                vcodec=fmt.get("vcodec"),
                acodec=fmt.get("acodec"),
            )
        )
    log.info(
        "Formato scelto: %s | file=%sx%s | titolo=%s | durata=%s",
        " + ".join(parts),
        info.get("width") or "?",
        info.get("height") or "?",
        title,
        duration,
    )
    return path, title, duration


def probe_duration(path: str) -> Optional[float]:
    ffprobe = resolve_tool("FFPROBE_PATH", "ffprobe.exe" if os.name == "nt" else "ffprobe")
    if not ffprobe:
        ffmpeg = resolve_tool("FFMPEG_PATH", "ffmpeg.exe" if os.name == "nt" else "ffmpeg")
        if ffmpeg:
            sibling = Path(ffmpeg).with_name("ffprobe.exe" if os.name == "nt" else "ffprobe")
            if sibling.is_file():
                ffprobe = str(sibling)
    if not ffprobe:
        return None
    try:
        proc = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", path],
            capture_output=True,
            text=True,
            timeout=30,
            env=tool_env(),
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return float(proc.stdout.strip())
    except Exception:
        return None
    return None


def upload(job_id: str, path: str, title: str, duration: Optional[float]) -> None:
    url = urljoin(SERVER_URL + "/", f"worker/upload/{job_id}")
    headers = auth_headers()
    headers["X-Video-Title"] = quote(title[:180], safe="")
    headers["X-Video-Title-Encoding"] = "percent"
    if duration is not None:
        headers["X-Video-Duration"] = str(duration)
    headers["Content-Type"] = "application/octet-stream"
    with open(path, "rb") as fh:
        resp = requests.post(url, headers=headers, data=fh, timeout=180)
    if resp.status_code >= 400:
        raise RuntimeError(f"Upload fallito HTTP {resp.status_code}: {resp.text[:200]}")


def fail_job(job_id: str, code: str, message: str) -> None:
    url = urljoin(SERVER_URL + "/", f"worker/fail/{job_id}")
    try:
        requests.post(
            url,
            headers={**auth_headers(), "Content-Type": "application/json"},
            json={"code": code, "error": message[:300]},
            timeout=30,
        )
    except Exception as exc:
        log.warning("Impossibile segnalare il fallimento del job %s: %s", job_id, exc)


def handle_job(job: dict) -> None:
    job_id = job["id"]
    url = job["url"]
    tmpdir = tempfile.mkdtemp(prefix="clipforge-home-")
    try:
        path, title, duration = download_youtube(url, tmpdir)
        if duration is None:
            duration = probe_duration(path)
        if not title:
            raise RuntimeError("Titolo YouTube mancante")
        upload(job_id, path, title, duration)
        log.info("Job %s completato (%s byte) titolo=%s durata=%s", job_id, os.path.getsize(path), title, duration)
    except Exception as exc:
        log.exception("Job %s fallito: %s", job_id, exc)
        fail_job(job_id, "worker_failed", str(exc))
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def main() -> int:
    if not WORKER_TOKEN:
        log.error("WORKER_TOKEN mancante. Impostalo in .env")
        return 2
    os.environ.update({k: v for k, v in tool_env().items() if k == "PATH"})
    log.info(
        "Worker avviato verso %s ffmpeg=%s deno=%s",
        SERVER_URL,
        resolve_tool("FFMPEG_PATH", "ffmpeg.exe" if os.name == "nt" else "ffmpeg"),
        resolve_tool("DENO_PATH", "deno.exe" if os.name == "nt" else "deno"),
    )
    backoff = 2.0
    while True:
        try:
            job = next_job()
            backoff = 2.0
            if job is None:
                continue
            log.info("Job ricevuto %s", job["id"])
            handle_job(job)
        except Exception as exc:
            log.warning("Loop worker: %s", exc)
            time.sleep(backoff)
            backoff = min(backoff * 2, 30)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
