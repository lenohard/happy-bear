# PolarBear Library Server

Read-only HTTP access to the iOS `library.sqlite` plus a responsive web client.
Runs standalone — no PostgreSQL, no remote-jobs service required.

## Run

```bash
cd server
POLARBEAR_LIBRARY_DB="$HOME/Library/Mobile Documents/iCloud~com~senaca~audiobookplayer/Documents/library.sqlite" \
.venv/bin/python -m uvicorn app.library_app:app --host 127.0.0.1 --port 8082
```

- **No token.** The API is unauthenticated, so it must stay reachable only from
  your own devices: bind it to `127.0.0.1` and expose it through
  `tailscale serve` (tailnet-only). Never bind it to `0.0.0.0`.
- `HAPPYBEAR_DATA_ROOT` (default `/Volumes/Mote/happy-bear-data`): root for runtime
  data (library snapshot, cover cache, media manifest). The service refuses to start
  when it is unavailable rather than writing inside the checkout.
- `POLARBEAR_LIBRARY_DB` (default): path to the iOS database. Queries read a copy
  (database plus `-wal`/`-shm`) opened read-only; only `POST
  /v1/library/collections/{id}/refresh` writes, appending new tracks so iOS and the
  web client keep one library.
- `POLARBEAR_LIBRARY_SNAPSHOT_DIR` (default `$HAPPYBEAR_DATA_ROOT/data/library`): snapshot location.
- `POLARBEAR_MEDIA_ROOT` (recommended `/Volumes/PolarBearMedia`): local audio
  mirror root. The server owns `audio/` below this path.
- `POLARBEAR_MEDIA_MANIFEST` (default `$HAPPYBEAR_DATA_ROOT/data/media/manifest.sqlite`):
  download manifest. Keep this SQLite file on a local filesystem, not a network
  mounted external volume.
- `POLARBEAR_BAIDU_TOKEN_FILE` (default `~/Library/Application Support/PolarBear/credentials/baidu-token.json`): existing Baidu OAuth token file.
  `BAIDU_CLIENT_ID` and `BAIDU_CLIENT_SECRET` are only needed when the access token must be refreshed.

The web client is served from the same process at `/` (files in `server/web`).

Local media management:

- `GET /v1/library/mirror/files` lists downloaded and in-progress local media.
- `DELETE /v1/library/mirror/files/{trackId}` removes one downloaded audio file and
  marks it available for download again. The web client exposes these controls under
  **本地资源**.

## Transcription, AI summary and model settings

The web client runs transcription and summaries itself (no remote-jobs
service, no PostgreSQL). Sidebar **AI 任务** lists jobs; **模型设置** holds the
gateway and Soniox settings; each track page has an **AI** section, and
collection multi-select adds **转录并摘要**.

- Jobs persist in `ai-jobs.sqlite` (default `$HAPPYBEAR_DATA_ROOT/data/library/`, override
  `POLARBEAR_AI_JOBS_DB`); a single worker thread runs them, and jobs that were
  running at restart are re-queued.
- Settings live in `ai-config.json` (mode `0600`, override `POLARBEAR_AI_CONFIG`).
  `GET /config` never returns keys, only `hasApiKey` / `hasSonioxApiKey`; an empty
  key on `PUT` keeps the stored one. Soniox falls back to `SONIOX_API_KEY`.
- Default model: DashScope `qwen3.7-plus` over Chat Completions. Responses and
  Anthropic Messages are also supported.
- Unsynced audio is fetched through the media mirror first. Soniox runs in a
  child process so its proxy cleanup cannot affect the server.
- Before reading the source library, the server checks whether macOS evicted
  its contents (the `dataless` flag). It requests an iCloud download of the database
  and any evicted WAL/SHM files and waits up to 60 seconds. A failed download stops
  the job before paid API calls with a specific iCloud error; snapshot refresh uses
  the same check. It never replaces the source library with an older snapshot.
- Results are written to the shared iCloud `library.sqlite` inside one
  transaction, guarded by `updated_at`: if iOS changed the transcript or summary
  meanwhile, the write aborts and the old result stays. Existing transcripts are
  only replaced when the job is created with `force: true`.

All under `/v1/library/ai`:

| Endpoint | Purpose |
|---|---|
| `GET /config` · `PUT /config` | model + Soniox settings (keys write-only) |
| `GET /models` | model list proxied from `{baseUrl}/models` (`400` without a key) |
| `GET /jobs?trackId=` | recent jobs, optionally for one track |
| `POST /jobs` | `{"trackIds":[…],"type":"transcribe"\|"summary"\|"transcribe_summary","force":false}` |
| `GET /jobs/{id}` | one job |
| `POST /jobs/{id}/cancel` · `POST /jobs/{id}/retry` | cancel / re-queue |
| `DELETE /jobs/{id}` | remove one failed job record |
| `DELETE /jobs` | `{"ids":[…]}` removes up to 200 failed records in one transaction. Missing or non-failed jobs cancel the whole request. |

The React islands are built from `server/web/src` into `server/web/ai.js`
(committed, served same-origin, no CDN):

```bash
cd server/web
npm install        # or symlink an existing node_modules with react + esbuild
npm run build      # writes ai.js
```


All under `/v1/library`:

| Endpoint | Purpose |
|---|---|
| `GET /status` | snapshot state, track/collection counts |
| `GET /folders` | collection folders |
| `GET /collections?folderId=&includeArchived=` | collections |
| `GET /collections/{id}/tracks?page=&pageSize=&archivedOnly=&order=` | tracks of a collection; `order=desc` (default, newest first) or `asc`, `archivedOnly=1` for archived tracks only |
| `POST /collections/{id}/refresh` | append newly published `baiduNetdisk` / `rss` tracks to the shared library |
| `GET /tracks/continue?limit=` | continue listening |
| `GET /tracks/favorites?limit=` | favorites |
| `GET /search?q=&limit=` | collections + tracks |
| `GET /tracks/{id}` | track detail (metadata, summary, transcript info) |
| `GET /tracks/{id}/transcript?fullText=1` | transcript segments |
| `GET /tracks/{id}/text` | text track content |
| `GET /tracks/{id}/playback` | playable source (`baidu` path or `external` URL); `localUrl` when a server copy exists |
| `POST /tracks/{id}/playback` | store web playback progress in the shared library (`{"position":…, "duration":…, "at":<epoch ms>}`); returns `{"applied":bool,"playback":{…}}` — `applied:false` means a newer position (e.g. from the phone) is already there |
| `GET /tracks/{id}/download` | audio download for the browser (`attachment`); local copy, or the podcast URL proxied when unsynced |
| `GET /mirror/status` | local mirror counts, bytes, disk space, and readiness |
| `POST /mirror/start` | enqueue all not-yet-downloaded Baidu tracks |
| `POST /mirror/tracks/{id}/start` | enqueue one track (`baidu` or `external`) |
| `POST /mirror/sync` | enqueue `{"trackIds":[…]}`; returns started/complete/skipped/failed counts |
| `POST /collections/{id}/sync?archivedOnly=` | enqueue every playable track of a collection |
| `GET /collections/{id}/track-ids?archivedOnly=` | all playable track ids (for select-all) |
| `GET /collections/{id}/download.zip?archivedOnly=` | single zip of the collection; `409` while tracks are unsynced |
| `GET /mirror/statuses?ids=` or `?collectionId=&archivedOnly=` | batched download state for row badges |
| `GET /mirror/tracks/{id}/status` | one track's download progress |
| `GET /tracks/{id}/audio` | local audio with HTTP Range support |
| `GET /covers/{collectionId}` | cover image bytes from `$HAPPYBEAR_DATA_ROOT/data/covers` (week-long `Cache-Control`) |
| `GET /cover?path=CollectionCovers/…` | cover image bytes by relative path |

Errors are JSON: `{"error":{"code":"…","message":"…"}}`.

## Web client

`server/web` is a dependency-free, responsive client (phone + desktop). It talks
to the API on the same origin — no token, no login screen.

Covers are copied once out of iCloud into `$HAPPYBEAR_DATA_ROOT/data/covers` (dataless
`CollectionCovers` files raise `Errno 11` on read), then served with a long
browser cache; the URL carries the source timestamp so replaced covers refresh.

Playback publishes to the Media Session API (lock-screen/headphone title,
artist, cover, ±15/30 s, seek, next/previous within the loaded list), asks for
persistent storage at boot, and shows an "add to Home Screen" hint on iOS
Safari that keeps background audio and cached audio stable.

Collection pages expose per-track `同步` (fetch the audio into the server media
root) and `下载` (save it to the current device), plus `选择` for multi-select
batches, `同步合集` for a whole collection, and `打包下载` for a single zip.

Playback progress is two-way with the iOS app: the client keeps its own
`localStorage` record (with the time it was recorded) and posts it to
`POST /tracks/{id}/playback` every 10 s while playing, on pause, on end and on
unload. The server writes the newer of the two into the shared
`playback_states` row (last write wins on the recorded time), so a stale tab
cannot overwrite a position the phone played later; iCloud then carries the
file to the phone. On resume the client starts from whichever record is newer
(local or server) instead of always preferring the local one.

## Smoke test

```bash
cd server
.venv/bin/python -m uvicorn app.library_app:app --port 8082 &
.venv/bin/python scripts/smoke_library_api.py
.venv/bin/python scripts/check_api_contract.py
```

## Desktop client in server mode

The Electron app reads the same API when configured; otherwise it keeps using
the local iCloud snapshot. Configuration file `userData/server.json`:

```json
{ "enabled": true, "baseUrl": "http://mac-mini.local:8082" }
```

Environment override: `POLARBEAR_SERVER_URL`.

## Deployment (WonderTree)

```bash
launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/com.happybear.library-server.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.happybear.library-server.plist
tailscale serve --bg --https=8444 http://127.0.0.1:8082
```

## Limits

- Library reads come from a read-only snapshot. The only writes to the iOS
  database are `POST /collections/{id}/refresh` (new episodes only),
  `POST /tracks/{id}/playback` (playback progress, `app/library_playback.py`)
  and the AI jobs above (transcripts and summaries). Progress rows use the
  exact `yyyy-MM-dd HH:mm:ss.SSS` UTC format the iOS app parses back.
- Two writers now share the iCloud `library.sqlite` (this server and the phone):
  a write is rejected when the row already holds a newer `updated_at`, but
  iCloud can still produce conflict copies if both sides write while offline.
- Baidu and external (RSS) audio both mirror into `POLARBEAR_MEDIA_ROOT`;
  external files are fetched with `curl` when a CDN rejects Python's TLS.
- Baidu files download asynchronously to `POLARBEAR_MEDIA_ROOT`; the web client
  plays them only after the local copy is complete. Bulk start is blocked when
  the target volume lacks enough free space.
