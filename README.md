# ClipForge Ingest

Microservizio HTTP che implementa il contratto `VIDEO_INGEST_ENDPOINT` di **ClipForge AI**.
Riceve un link, scarica il video da una sorgente **autorizzata**, lo valida e lo restituisce a ClipForge AI, che poi genera le clip.

## Cosa supporta

| Tipo di link | Supportato |
| --- | --- |
| URL diretto che termina con `.mp4`, `.mov` o `.webm` | Sì |
| Link condiviso pubblico di Google Drive | Sì |
| Link condiviso di Dropbox | Sì |
| Link YouTube | **No** — YouTube non offre un accesso autorizzato al download del file; il servizio risponde con un errore chiaro in italiano |

Il servizio **non** usa `yt-dlp` né altri strumenti che aggirano i controlli di accesso delle piattaforme.

## Contratto

### `GET /healthz`

Risponde `200` con `{"status": "ok"}`. Usato da Render come health check.

### `POST /ingest`

**Header**

```
Authorization: Bearer <VIDEO_INGEST_TOKEN>
Content-Type: application/json
```

**Body**

```json
{ "url": "https://esempio.com/video.mp4", "authorizationConfirmed": true }
```

**Risposta predefinita**: il file video nel body, con `Content-Type` `video/mp4`, `video/quicktime` o `video/webm`.
Gli header `X-Video-Title` e `X-Video-Duration` riportano nome e durata.

**Risposta JSON**: se la richiesta contiene `?response=json` oppure l'header `Accept: application/json`:

```json
{ "downloadUrl": "https://<servizio>.onrender.com/files?u=...&exp=...&sig=...", "title": "video.mp4", "durationSec": 12.34 }
```

`downloadUrl` è un link firmato temporaneo (valido 1 ora) servito da questo stesso servizio su `GET /files`: funziona anche per Google Drive e Dropbox, perché il file viene riscaricato e rivalidato al momento del download. Non contiene il token.

**Errori** (JSON `{"error": "messaggio in italiano", "code": "..."}`)

| Codice HTTP | Quando |
| --- | --- |
| 400 | JSON non valido, `authorizationConfirmed` diverso da `true`, URL non HTTP(S), URL verso indirizzi interni/privati (protezione SSRF) |
| 401 | Header `Authorization` mancante o token errato |
| 413 | Video oltre `MAX_VIDEO_MB` (default 250) |
| 415 | Il contenuto scaricato non è un MP4, MOV o WebM (controllo dei magic bytes) |
| 422 | Link YouTube, link non supportato, file non pubblico o non trovato |
| 502 / 504 | Errore o timeout del server remoto |
| 503 | `VIDEO_INGEST_TOKEN` non impostato sul servizio (l'endpoint non resta mai senza autenticazione) |

## Sicurezza

- Autenticazione obbligatoria con `Authorization: Bearer <VIDEO_INGEST_TOKEN>`, confronto a tempo costante (`hmac.compare_digest`).
- Protezione SSRF: solo `http`/`https`, solo porte 80 e 443, rifiuto di indirizzi loopback, privati, link-local, multicast, riservati e CGNAT; ogni redirect viene ricontrollato.
- Validazione del contenuto tramite magic bytes (box `ftyp` per MP4/MOV, header EBML per WebM) e limite di dimensione applicato anche durante lo streaming.
- Nessun segreto nel repository: il token si imposta solo nelle Environment di Render e nei Secrets di ClipForge AI.

## Variabili d'ambiente

| Variabile | Obbligatoria | Descrizione |
| --- | --- | --- |
| `VIDEO_INGEST_TOKEN` | Sì | Token segreto condiviso con ClipForge AI |
| `MAX_VIDEO_MB` | No | Dimensione massima del video in MB (default 250) |
| `DOWNLOAD_TIMEOUT_SEC` | No | Timeout del download in secondi (default 240) |
| `PORT` | No | Porta HTTP (impostata da Render) |

## Deploy su Render

Il repository contiene `Dockerfile` e `render.yaml` (Web Service gratuito, runtime Docker, regione Frankfurt, health check `/healthz`).

1. Crea su Render un **Web Service** collegato a questo repository, runtime **Docker**, piano **Free**, regione **Frankfurt**.
2. In **Environment** aggiungi `VIDEO_INGEST_TOKEN` con un valore casuale lungo (es. `openssl rand -hex 32`).
3. Attendi che il deploy sia **Live** e verifica `https://<servizio>.onrender.com/healthz`.

Nota: sul piano gratuito il servizio va in sospensione dopo circa 15 minuti di inattività; la prima richiesta successiva può richiedere 30–60 secondi.

## Collegamento con ClipForge AI

Nei Secrets di ClipForge AI imposta:

- `VIDEO_INGEST_ENDPOINT` = `https://<servizio>.onrender.com/ingest`
- `VIDEO_INGEST_TOKEN` = **lo stesso valore** impostato nelle Environment di Render

Da quel momento, in **Nuovo progetto → Incolla link**, i link diretti MP4/MOV/WebM e i link condivisi di Google Drive e Dropbox vengono passati a questo servizio. I link YouTube restano non supportati.

## Aggiungere un provider autorizzato (`resolvers.py`)

Un *resolver* trasforma il link incollato in un URL HTTP(S) che serve direttamente i byte del video, usando solo modalità consentite dal provider (link pubblici o API ufficiali).

```python
# resolvers.py
from resolvers import Resolver, ResolvedSource, register_resolver, host_of

class MioProviderResolver(Resolver):
    name = "mio-provider"

    def matches(self, url: str) -> bool:
        return host_of(url) == "media.mio-provider.example"

    def resolve(self, url: str) -> ResolvedSource:
        # Restituisci l'URL diretto del file, ottenuto in modo autorizzato.
        return ResolvedSource(download_url=url, provider=self.name, title=None)

register_resolver(MioProviderResolver())
```

Il download, i controlli SSRF, la verifica dei magic bytes e il limite di dimensione vengono applicati automaticamente all'URL restituito.

## Esecuzione locale

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
export VIDEO_INGEST_TOKEN="$(openssl rand -hex 32)"
uvicorn main:app --host 0.0.0.0 --port 8000

curl http://localhost:8000/healthz
curl -X POST http://localhost:8000/ingest \
  -H "Authorization: Bearer $VIDEO_INGEST_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"url":"https://esempio.com/video.mp4","authorizationConfirmed":true}' \
  --output clip.mp4
```

Per la durata (`durationSec`) serve `ffprobe` (incluso nel Dockerfile tramite `ffmpeg`).
