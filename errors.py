"""Errori applicativi condivisi da ClipForge Ingest."""

from __future__ import annotations


class IngestError(Exception):
    def __init__(self, status: int, message: str, code: str):
        super().__init__(message)
        self.status = status
        self.message = message
        self.code = code
