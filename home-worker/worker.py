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
from typing import Optional
from urllib.parse import urljoin

import requests

ROOT = Path(__file__).resolve().parent
LOG_PATH = Path(os.environ.get("WORKER_LOG", str(ROOT / "worker.log")))


def load_env(path: Path) -> None:
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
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


def auth_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {WORKER_TOKEN}"}


def request_with_retry(method: str, url: str, **kwargs) -> requests.Response:
    delay = 2.0
    last_exc: Optional[Exception] = None
    for attempt in range(6):
        try:
            resp = requests.request(method, url, timeout=kwargs.pop("timeout", POLL_TIMEOUT), **kwargs)
            if resp.status_code >= 500:
                raise requests.HTTPError(f"HTTP {resp.status_code}", response=resp)
            return resp
        except (requests.RequestException, OSError) as exc:
            last_exc = exc
            log.warning("Rete: %s %s tentativo %s fallito: %s", method, url, attempt + 1, exc)
            time.sleep(delay)
            delay = min(delay * 2, 30)
            kwargs.setdefault("headers", auth_headers())
    raise RuntimeError(f"Richiesta fallita dopo i retry: {last_exc}")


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


def download_youtube(url: str, dest_dir: str) -> tuple[str, str, Optional[float]]:
    if MOCK_FILE:
        src = Path(MOCK_FILE)
        if not src.is_file():
            raise RuntimeError(f"WORKER_MOCK_FILE non trovato: {src}")
        dest = os.path.join(dest_dir, "video.mp4")
        shutil.copyfile(src, dest)
        return dest, src.stem, None

    out_tmpl = os.path.join(dest_dir, "video.%(ext)s")
    cmd = [
        sys.executable,
        "-m",
        "yt_dlp",
        "--no-playlist",
        "--newline",
        "-f",
        "best[height<=720][ext=mp4]/best[height<=720]/bestvideo[height<=720]+bestaudio/best",
        "--merge-output-format",
        "mp4",
        "--concurrent-fragments",
        "6",
        "--retries",
        "3",
        "--fragment-retries",
        "8",
        "--socket-timeout",
        "20",
        "-o",
        out_tmpl,
        url,
    ]
    deno = shutil.which("deno")
    if deno:
        cmd[3:3] = ["--js-runtimes", f"deno:{deno}"]
    log.info("Download yt-dlp: %s", url)
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=240)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "yt-dlp failed")[-500:]
        raise RuntimeError(err)
    candidates = [
        os.path.join(dest_dir, name)
        for name in os.listdir(dest_dir)
        if name.startswith("video.") and not name.endswith(".part")
    ]
    if not candidates:
        raise RuntimeError("yt-dlp non ha prodotto un file")
    path = max(candidates, key=os.path.getsize)
    title = Path(path).stem
    duration = None
    return path, title, duration


def probe_title_duration(path: str) -> tuple[Optional[str], Optional[float]]:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return None, None
    try:
        proc = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", path],
            capture_output=True,
            text=True,
            timeout=30,
        )
        duration = float(proc.stdout.strip()) if proc.returncode == 0 and proc.stdout.strip() else None
    except Exception:
        duration = None
    return None, duration


def upload(job_id: str, path: str, title: str, duration: Optional[float]) -> None:
    url = urljoin(SERVER_URL + "/", f"worker/upload/{job_id}")
    headers = auth_headers()
    headers["X-Video-Title"] = title[:180]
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
        probed_title, probed_duration = probe_title_duration(path)
        upload(job_id, path, title or probed_title or "video", duration or probed_duration)
        log.info("Job %s completato (%s byte)", job_id, os.path.getsize(path))
    except Exception as exc:
        log.exception("Job %s fallito: %s", job_id, exc)
        fail_job(job_id, "worker_failed", str(exc))
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def main() -> int:
    if not WORKER_TOKEN:
        log.error("WORKER_TOKEN mancante. Impostalo in home-worker/.env")
        return 2
    log.info("Worker avviato verso %s", SERVER_URL)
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
