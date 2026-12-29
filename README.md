# ClipForge Ingest

Microservizio HTTP che implementa il contratto `VIDEO_INGEST_ENDPOINT` di **ClipForge AI**.
Riceve un link, scarica il video da una sorgente **autorizzata**, lo valida e lo restituisce a ClipForge AI, che poi genera le clip.

## Cosa supporta

| Tipo di link | Supportato |
| --- | --- |
| URL diretto che termina con `.mp4`, `.mov` o `.webm` | Sì |
| Link condiviso pubblico di Google Drive | Sì |
| Link condiviso di Dropbox | Sì |
| Link YouTube | Sì, tramite yt-dlp, con conferma diritti e `VIDEO_INGEST_TOKEN` |

I download YouTube **non dipendono da un export cookie del browser**. Il container avvia il provider PO token [bgutil-ytdlp-pot-provider](https://github.com/Brainicism/bgutil-ytdlp-pot-provider) su `127.0.0.1:4416` e yt-dlp ottiene i token in automatico. I challenge JS sono risolti con Deno (più veloce di QuickJS); durante lo solve il server POT viene fermato e riavviato per restare nei 512 MB. Il player preprocessato viene messo in cache su disco. I cookie restano opzionali, per video con limiti di età o accesso da account.

## Contratto

### `GET /healthz`

Risponde `200` con `{"status": "ok"}`. Usato da Render come health check.

### `GET /status`

Protetto da `Authorization: Bearer <VIDEO_INGEST_TOKEN>`. Restituisce versione yt-dlp, raggiungibilità del provider PO token, numero di proxy, stato cookie (`missing` / `valid` / `expired-detected`), timestamp e codice dell'ultimo successo o fallimento YouTube, e lo stato del worker domestico (`online`, `lastSeenAt`, job completati/falliti).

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

Per YouTube e per gli URL risolti con yt-dlp, `downloadUrl` punta a `GET /cached/...` (file temporaneo firmato). Per Drive, Dropbox e URL diretti resta `GET /files?...`.

**Errori** (JSON `{"error": "messaggio in italiano", "code": "..."}`)

| Codice HTTP | `code` | Quando |
| --- | --- | --- |
| 400 | `invalid_body`, `invalid_url`, `ssrf_blocked`, `authorization_required` | JSON non valido, conferma diritti mancante, URL non HTTP(S) o verso indirizzi interni |
| 401 | `unauthorized` | Header `Authorization` mancante o token errato |
| 413 | `too_large`, `too_long` | Video oltre `MAX_VIDEO_MB` o `MAX_DURATION_SEC` |
| 415 | `unsupported_media` | Il contenuto non è MP4, MOV o WebM |
| 422 | `video_unavailable`, `age_restricted`, `not_public`, `not_found`, `ytdlp_failed` | Video YouTube non disponibile, file non pubblico, download fallito |
| 429 | `youtube_bot_check` | YouTube chiede di confermare che non sei un bot, oppure 403/429 dopo tutti i proxy |
| 502 / 504 | `upstream_error`, `timeout` | Errore remoto o timeout (YouTube: massimo `YOUTUBE_TIMEOUT_SEC`, default 270) |
| 503 | `token_not_configured` | `VIDEO_INGEST_TOKEN` non impostato |

## Download YouTube

Ordine per ogni richiesta:

1. Su ogni proxy si prova prima solo `web_embedded` (e `web_embedded` con cookie se i cookie sono validi).
2. Se un profilo riceve bot-check, 403 o 429, gli altri profili su quel proxy vengono saltati: il blocco è a livello IP. Il proxy va in cooldown breve e si passa al successivo. Il collegamento **diretto** è sempre l'ultimo.
3. Solo se nessun proxy riesce con `web_embedded`, si ritentano gli altri client come ultima risorsa.
4. Il formato è limitato a 720p: prima HTTPS/progressivo, poi HLS. I frammenti HLS si scaricano in parallelo.
4. Le estrazioni YouTube sono serializzate (1, massimo 2 in parallelo). Drive, Dropbox e URL diretti non usano questo limite.

Se yt-dlp segnala che i cookie non sono più validi, il servizio scrive un solo WARNING, espone `cookieState: expired-detected` su `/status` e salta i profili con cookie per tutta la vita del processo.

Password dei proxy e contenuto dei cookie non vengono scritti nei log.

Il provider PO token **aiuta** i client YouTube, ma non garantisce da solo il superamento dei blocchi sugli IP datacenter. Su Render Free l'IP del servizio può ricevere 403/429. Per traffico pubblico intenso l'opzione affidabile è un **proxy residenziale a rotazione**, impostato in `YTDLP_PROXY_LIST` (o `YTDLP_PROXY`).

## Sicurezza

- Autenticazione obbligatoria con `Authorization: Bearer <VIDEO_INGEST_TOKEN>`, confronto a tempo costante (`hmac.compare_digest`). Se `VIDEO_INGEST_ADMIN_TOKEN` è impostato e non vuoto, anche quel Bearer è accettato per i test operatore. Le firme di `/cached` e `/files` restano basate solo su `VIDEO_INGEST_TOKEN`.
- Protezione SSRF: solo `http`/`https`, solo porte 80 e 443, rifiuto di indirizzi loopback, privati, link-local, multicast, riservati e CGNAT; ogni redirect viene ricontrollato.
- Validazione del contenuto tramite magic bytes (box `ftyp` per MP4/MOV, header EBML per WebM) e limite di dimensione applicato anche durante lo streaming.
- Il server PO token ascolta solo su `127.0.0.1` dentro il container.
- Nessun segreto nel repository: token, proxy e cookie si impostano solo nelle Environment di Render.

## Variabili d'ambiente

| Variabile | Obbligatoria | Descrizione |
| --- | --- | --- |
| `VIDEO_INGEST_TOKEN` | Sì | Token segreto condiviso con ClipForge AI; usato anche per firmare i link `/cached` e `/files` |
| `VIDEO_INGEST_ADMIN_TOKEN` | No | Secondo Bearer opzionale per test operatore. Non firma i link. |
| `WORKER_TOKEN` | No | Bearer del worker domestico. Separato da `VIDEO_INGEST_TOKEN`. |
| `WORKER_JOB_TIMEOUT_SEC` | No | Attesa massima del worker prima del fallback yt-dlp su Render (default 200) |
| `MAX_VIDEO_MB` | No | Dimensione massima del video in MB (default 250) |
| `MAX_DURATION_SEC` | No | Durata massima in secondi (default 3600) |
| `DOWNLOAD_TIMEOUT_SEC` | No | Timeout download HTTP non-YouTube (default 240) |
| `YOUTUBE_TIMEOUT_SEC` | No | Tempo massimo metadata+download YouTube (default 270) |
| `YTDLP_MAX_CONCURRENT` | No | Ignorato: le estrazioni YouTube restano serializzate a 1 per non superare 512 MB |
| `YTDLP_PROXY` | No | Un solo proxy, compatibilità con la configurazione precedente |
| `YTDLP_PROXY_LIST` | No | Pool di proxy: URL oppure righe Webshare `ip:port:user:pass`, separati da newline, virgola o spazio |
| `YTDLP_COOKIES_B64` | No | Cookie Netscape YouTube in base64, solo se servono video con account/età |
| `PORT` | No | Porta HTTP (impostata da Render) |

## Deploy su Render

Il repository contiene `Dockerfile` e `render.yaml` (Web Service gratuito, runtime Docker, regione Frankfurt, health check `/healthz`). L'immagine include Deno, ffmpeg, yt-dlp, il plugin `bgutil-ytdlp-pot-provider` 2.0.2 e il server POT nella stessa istanza. Piano Free = 1 container, 512 MB RAM.

1. Crea su Render un **Web Service** collegato a questo repository, runtime **Docker**, piano **Free**, regione **Frankfurt**.
2. In **Environment** aggiungi `VIDEO_INGEST_TOKEN` con un valore casuale lungo (es. `openssl rand -hex 32`). Per i test operatore puoi aggiungere anche `VIDEO_INGEST_ADMIN_TOKEN`. Per il PC di casa aggiungi `WORKER_TOKEN`.
3. Se hai proxy, imposta `YTDLP_PROXY_LIST` (preferito) oppure `YTDLP_PROXY`. Per traffico pubblico intenso usa proxy residenziali a rotazione nella stessa variabile.
4. Lascia `YTDLP_COOKIES_B64` vuoto per i video pubblici. Aggiungilo solo se servono video con limiti di età.
5. Attendi che il deploy sia **Live**, verifica `GET /healthz` e `GET /status` con il Bearer token. In `/status` deve comparire `potProvider.reachable: true`.

Nota: sul piano gratuito il servizio va in sospensione dopo circa 15 minuti di inattività; la prima richiesta successiva può richiedere 30–60 secondi. L'auto-deploy può restare spento: dopo un push su `main` lancia il deploy a mano.

## Worker domestico (PC di casa)

Il PC Windows di casa può scaricare i video YouTube dal proprio IP residenziale e ricaricarli sul server. Non serve tunnel né porta aperta: il worker fa long-poll HTTPS verso Render.

1. Su Render imposta `WORKER_TOKEN` con un valore casuale lungo, diverso da `VIDEO_INGEST_TOKEN`.
2. Sul PC di casa, dalla cartella `home-worker` del repository:

```powershell
powershell -ExecutionPolicy Bypass -File .\install.ps1 -ServerUrl "https://clipforge-ingest.onrender.com" -WorkerToken "<WORKER_TOKEN>"
```

Lo script installa Python 3.12, FFmpeg e Deno se mancano, crea `%LOCALAPPDATA%\ClipForgeWorker`, registra l'attività pianificata `ClipForgeHomeWorker` all'accesso e avvia il worker. Per rimuoverlo:

```powershell
powershell -ExecutionPolicy Bypass -File .\uninstall.ps1
```

Quando il worker è online (`GET /status` → `worker.online: true`), `POST /ingest` su un link YouTube affida il job al PC di casa e attende il file. Se il worker non risponde, fallisce o scade `WORKER_JOB_TIMEOUT_SEC`, il server riprova con yt-dlp su Render entro `YOUTUBE_TIMEOUT_SEC`. La risposta all'app resta `{downloadUrl, title, durationSec}` con link firmato da `VIDEO_INGEST_TOKEN`.

Il worker scarica al massimo 720p (video+audio uniti in MP4), un job alla volta, e scrive il log in `%LOCALAPPDATA%\ClipForgeWorker\worker.log`. Dopo un aggiornamento del codice, senza reinserire il token:

```powershell
powershell -ExecutionPolicy Bypass -File .\update.ps1
```

`update.ps1` sostituisce `worker.py`, riscrive i percorsi assoluti di ffmpeg e Deno in `.env` e riavvia l'attività pianificata.

## Collegamento con ClipForge AI

Nei Secrets di ClipForge AI imposta:

- `VIDEO_INGEST_ENDPOINT` = `https://<servizio>.onrender.com/ingest`
- `VIDEO_INGEST_TOKEN` = **lo stesso valore** impostato nelle Environment di Render

Da quel momento, in **Nuovo progetto → Incolla link**, i link diretti MP4/MOV/WebM, i link condivisi di Google Drive e Dropbox e i link YouTube vengono passati a questo servizio.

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

In locale, senza Docker, i download YouTube funzionano solo se Deno, ffmpeg e il server bgutil sono disponibili. Il Dockerfile li include tutti.

Per la durata (`durationSec`) serve `ffprobe` (incluso nel Dockerfile tramite `ffmpeg`).
