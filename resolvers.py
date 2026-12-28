"""Resolver collegabili per ClipForge Ingest.

Ogni resolver gestisce un provider di contenuti *autorizzato*: riceve l'URL
incollato dall'utente e restituisce un URL HTTP(S) che serve direttamente i byte
del file video (MP4, MOV o WebM), senza aggirare controlli di accesso.

Per aggiungere un provider:

1. Crea una sottoclasse di `Resolver` con `name` e `matches(url)`.
2. Implementa `resolve(url)` che restituisce un `ResolvedSource` con
   l'URL diretto del file (solo se il provider lo consente ufficialmente,
   es. link di condivisione pubblici o API ufficiali con credenziali).
3. Registralo con `register_resolver(MioResolver())`.

Non aggiungere resolver che scaricano da piattaforme che non lo consentono
(es. YouTube): il servizio li rifiuta esplicitamente.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional
from urllib.parse import parse_qs, quote, urlencode, urlparse, urlunparse


@dataclass
class ResolvedSource:
    """Sorgente risolta: URL diretto del file e metadati noti."""

    download_url: str
    provider: str
    title: Optional[str] = None


class Resolver:
    name = "base"

    def matches(self, url: str) -> bool:  # pragma: no cover - interfaccia
        raise NotImplementedError

    def resolve(self, url: str) -> ResolvedSource:  # pragma: no cover
        raise NotImplementedError


VIDEO_EXTENSIONS = (".mp4", ".mov", ".webm")

_DRIVE_HOSTS = {"drive.google.com", "docs.google.com", "drive.usercontent.google.com"}
_DROPBOX_HOSTS = {"dropbox.com", "www.dropbox.com", "dl.dropbox.com", "dl.dropboxusercontent.com"}

YOUTUBE_HOSTS = {
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "music.youtube.com",
    "youtu.be",
    "www.youtu.be",
    "youtube-nocookie.com",
    "www.youtube-nocookie.com",
}


def host_of(url: str) -> str:
    return (urlparse(url).hostname or "").lower().rstrip(".")


def is_youtube(url: str) -> bool:
    host = host_of(url)
    return host in YOUTUBE_HOSTS or host.endswith(".youtube.com")


class GoogleDriveResolver(Resolver):
    """Link di condivisione pubblici di Google Drive -> download diretto."""

    name = "google-drive"

    _PATH_ID = re.compile(r"/(?:file/d|d|uc|open)/([A-Za-z0-9_-]{10,})")

    def matches(self, url: str) -> bool:
        return host_of(url) in _DRIVE_HOSTS

    def file_id(self, url: str) -> Optional[str]:
        parsed = urlparse(url)
        qs = parse_qs(parsed.query)
        if qs.get("id"):
            candidate = qs["id"][0]
            if re.fullmatch(r"[A-Za-z0-9_-]{10,}", candidate):
                return candidate
        m = self._PATH_ID.search(parsed.path)
        return m.group(1) if m else None

    def resolve(self, url: str) -> ResolvedSource:
        file_id = self.file_id(url)
        if not file_id:
            raise ValueError("Link Google Drive non riconosciuto: manca l'ID del file.")
        direct = "https://drive.usercontent.google.com/download?" + urlencode(
            {"id": file_id, "export": "download", "confirm": "t"}
        )
        return ResolvedSource(download_url=direct, provider=self.name)


class DropboxResolver(Resolver):
    """Link condivisi Dropbox -> download diretto (dl=1)."""

    name = "dropbox"

    def matches(self, url: str) -> bool:
        host = host_of(url)
        return host in _DROPBOX_HOSTS or host.endswith(".dropbox.com")

    def resolve(self, url: str) -> ResolvedSource:
        parsed = urlparse(url)
        qs = parse_qs(parsed.query, keep_blank_values=True)
        qs.pop("dl", None)
        qs["dl"] = ["1"]
        host = "www.dropbox.com" if parsed.hostname != "dl.dropboxusercontent.com" else parsed.hostname
        direct = urlunparse(("https", host, parsed.path, "", urlencode(qs, doseq=True, quote_via=quote), ""))
        name = parsed.path.rstrip("/").rsplit("/", 1)[-1] or None
        title = name if name and name.lower().endswith(VIDEO_EXTENSIONS) else None
        return ResolvedSource(download_url=direct, provider=self.name, title=title)


class DirectFileResolver(Resolver):
    """URL HTTP(S) diretti che puntano a un file .mp4, .mov o .webm."""

    name = "direct"

    def matches(self, url: str) -> bool:
        path = urlparse(url).path.lower()
        return path.endswith(VIDEO_EXTENSIONS)

    def resolve(self, url: str) -> ResolvedSource:
        name = urlparse(url).path.rstrip("/").rsplit("/", 1)[-1] or None
        return ResolvedSource(download_url=url, provider=self.name, title=name)


_RESOLVERS: list[Resolver] = []


def register_resolver(resolver: Resolver, *, first: bool = True) -> None:
    """Registra un resolver. Per impostazione predefinita ha priorità sui predefiniti."""
    if first:
        _RESOLVERS.insert(0, resolver)
    else:
        _RESOLVERS.append(resolver)


def find_resolver(url: str) -> Optional[Resolver]:
    for resolver in _RESOLVERS:
        if resolver.matches(url):
            return resolver
    return None


# L'ordine conta: il resolver diretto (per estensione) va controllato per ultimo,
# perché anche i link Dropbox possono terminare con .mp4/.mov/.webm.
register_resolver(DropboxResolver(), first=False)
register_resolver(GoogleDriveResolver(), first=False)
register_resolver(DirectFileResolver(), first=False)
