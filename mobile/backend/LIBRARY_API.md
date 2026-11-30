# Ember-owned playlist library — API introduced in backend 0.3.0, unchanged in 0.4.0

Deployed and serving 0.4.0 at the existing `/ember` address: `GET /v1/health` returns
`{"status": "ok", "version": "0.4.0", "commit": "4f78dd0e4de568bc42cb0986fc3d8e353b541cd3"}`,
where `commit` is the revision the image was built from (it reads `unknown` if
the build ran without `EMBER_GIT_COMMIT`), and the library and Last.fm routes answer with the
existing access key. SwiftUI integration is implemented in source (macOS build/device checks
pending); Rust integration is implemented and works against the live server (native
interaction checks pending).
This is one private library shared by devices holding the existing Ember bearer key.
There are no user accounts, provider logins, provider writes or network calls in the
library store. This stores references to tracks in the server's local catalog, not audio,
queue or position. Playback availability depends on the local file still being present.

## Routes

All routes require `Authorization: Bearer <existing Ember key>`, including reads. The key is
checked before routing, so an unauthenticated request gets `401 unauthorized` on every path,
existent or not: a 401 proves the server is up and protected, never that a route exists.
Confirm a route by calling it with the key.
Both `/v1/library/...` and `/ember/v1/library/...` work. JSON replies are `no-store`.
Writes require `Content-Type: application/json` and a single `Content-Length` (no
chunked transfer). Maximum body is 8 MiB and reading it has a 10-second deadline.
Native clients should send a known-length JSON body. Existing request-rate limits apply.

| Method and path | Result |
| --- | --- |
| GET `/v1/library/playlists` | `{ "playlists": [summary, ...] }`, newest update first |
| POST `/v1/library/playlists` | Create using client-chosen UUID; HTTP 201 receipt |
| GET `/v1/library/playlists/{id}` | Summary plus ordered `entries` |
| PUT `/v1/library/playlists/{id}` | Atomic replacement of name and ordered entries; HTTP 200 receipt |
| DELETE `/v1/library/playlists/{id}` | Delete with JSON revision/request body; HTTP 200 receipt |

Summary fields: `id`, `name`, `revision`, `createdAt`, `updatedAt`, `trackCount`.
Timestamps are UTC ISO 8601. IDs are canonical lowercase hyphenated UUID strings.
Unknown fields are rejected rather than accidentally storing credentials or stream URLs.

Create body (generate fresh real UUIDs, not these example IDs):

```json
{
  "id": "f992c077-99de-48b9-94a3-ec00458fbfe3",
  "requestId": "c267cd61-8024-4120-9f55-11be9138e6be",
  "name": "GG",
  "entries": [
    {
      "id": "9e12c19b-bb12-4aa3-b9be-9fbd50c70fba",
      "track": {
        "source": "local",
        "id": "0123456789abcdef",
        "title": "Recording title",
        "artist": "Artist",
        "album": "Album",
        "durationMs": 213000,
        "artworkUrl": null
      }
    }
  ]
}
```

`entries: []` creates an empty playlist. Each occurrence has its own UUID, so two
copies of the same song are separate entries. Keep occurrence UUIDs when reordering.
Track fields match the local catalog search (`title`, `artist`, `durationMs`, etc.);
`source` defaults to `local`, and album/duration/artwork may be omitted. Rust clients
must map `name`/`artists`/`duration_ms`/`artwork_url` to these API fields. Track IDs are
16-character lowercase hex local-catalog IDs, duration 0–86400000ms. Artwork is null or
the server's own HTTPS `/v1/tracks/<id>/artwork` route for the same track. No URI or
temporary audio URL is stored.
Names are 1–120 characters; title/artist/album max 300 each. At most 200 live
playlists and 5000 entries per playlist. All deleted IDs are retained as tombstones;
at most 10000 total playlist IDs can be allocated. This prevents deleted IDs being
recreated by a delayed create retry. Track metadata is supplied by clients, not
verified against the provider; clients must use actual search results and render as text.

Edit body: same `name` and full `entries` array, replace create `id` with
`expectedRevision` and use a fresh `requestId`:

```json
{"requestId":"33a16edf-92b3-4c0e-aa02-3336a9b410d0","expectedRevision":1,"name":"GG renamed","entries":[]}
```

This example clears the playlist. To add/remove/reorder, GET the current snapshot,
make that change in memory, then PUT the complete resulting snapshot. Rename must
also preserve its current entries. The full snapshot approach keeps this first API
small and transactional; it is intended for a single person's bounded playlists.

Delete body:

```json
{"requestId":"7b475a4a-f74b-4adb-bd1f-9f3291a29296","expectedRevision":2}
```

Successful mutations return `{ "id": "...", "revision": 2, "deleted": false }`.
Create starts at revision 1; every edit/delete increments it. Receipts contain no
track snapshots; follow with GET (or list after delete) for the authoritative state.

## Conflicts and retries

- Revisions are checked inside SQLite `BEGIN IMMEDIATE` transactions. If another
  device saved first, return HTTP 409 `revision_conflict`, not a silent overwrite.
  Refresh and ask the user to reapply their edit. Never automatically overwrite with
  stale local contents.
- Generate a request UUID once per intended save; retry the exact same body and UUID
  after a timeout. A persistent ledger retains the latest 1000 successful mutations
  across the library, returning the original receipt/status even after later edits.
  GET after a replay; its receipt revision may be older than the current playlist.
- Reusing a retained request UUID with different contents returns 409 `request_conflict`.
  Beyond the receipt window, old updates conflict or deleted playlists return 404;
  old creates cannot reuse their playlist ID. Refresh before retrying old operations.
- 400 means invalid metadata/body; 401 invalid/missing Ember key; 404 missing/deleted
  playlist; 409 also covers quota/conflict; 413 oversized body; 415 wrong content type;
  429 rate limit; 503 storage busy/unavailable. Error envelope is the existing
  `{ "error": { "code": "...", "message": "..." } }`.

## Storage, backup and deployment

SQLite uses foreign keys and WAL, with per-operation connections and private file/
directory permissions. `EMBER_LIBRARY_DIR` defaults to `/var/lib/ember/library`.
Keep it OUTSIDE `EMBER_CACHE_DIR`; evicting audio must never erase playlists.
Compose mounts a separate `playlist-library` volume. The Docker image prepares the
mount directory for UID 10001. Restart/rebuild preserves data. `down -v` deletes it.

Keep project `ember-mobile`, the existing `.env` bearer key, audio-cache volume and
Tailscale `/ember` proxy. Compose 0.4.0 defaults to the user's loopback host port 18080;
`EMBER_HOST_PORT` can preserve another existing host mapping. Container port stays 8080.
No deployment or token rotation is required to develop/test this locally.

For a live consistent backup, use SQLite's backup API rather than copying the files.
The library volume holds two databases: `playlists.sqlite3` (shared playlists) and
`lastfm.sqlite3` (the Last.fm session and its scrobble outbox). Back up both, or a
restore silently loses the Last.fm connection and any queued listens:

```bash
docker compose -p ember-mobile exec -T api python - <<'PYBACKUP'
from pathlib import Path
from mobile.backend.library_store import backup_sqlite_databases
written = backup_sqlite_databases(Path('/var/lib/ember/library'),
                                  Path('/var/lib/ember/library/backups/2026-11-23'))
print('backed up:', *[path.name for path in written])
PYBACKUP
```

It copies every `*.sqlite3` file, includes committed WAL data and refuses to overwrite
an existing file, so use a fresh dated directory. Copy the backups off the volume too:
a same-volume copy cannot survive volume deletion. To restore, stop the API, preserve
the current files as a rollback copy, restore `playlists.sqlite3` (and `lastfm.sqlite3`
if you are recovering Last.fm) into the library volume with UID 10001 ownership and
0600 permissions, remove old WAL/SHM files from the restored location, then start the
API. Never restore over a running database.

The playlist schema is `PRAGMA user_version` 2. A database written by a newer Ember, an
unversioned database that already holds tables, or a version with no declared migration
stops startup without being altered. Upgrades apply one declared step at a time, each
in its own transaction: a step that fails is rolled back, the database stays at the
version it already reached, and the next start resumes from there. The first step that
changes an existing database also writes a `playlists.v<N>.<timestamp>.backup` copy
beside it. Any schema change must add a step to `_MIGRATIONS` in
`mobile/backend/library_store.py` and raise `SCHEMA_VERSION`.

Version 2 adds `entries.unavailable`. Playlists written before the local-catalog
switch can contain 11-character YouTube IDs. When such a playlist is first read,
`LibraryStore.get` matches each entry against the current catalog by the original
metadata. Matched rows are rewritten transactionally to the local 16-hex track
and keep their occurrence UUID, position, name and revision. Unmatched rows are
not deleted: they are marked `unavailable: true`, keep their original `track` JSON
in SQLite, and are returned with sanitized metadata and no artwork URL. One
unmatched entry never makes the playlist unreadable. Before the first such
rewrite the server writes `playlists.compat.<timestamp>.backup` beside the
database; if that backup fails, the read fails safely and the database is left
unchanged. A later edit may remove or reorder an unavailable entry, but omitting
an entry that the client has not seen marked unavailable returns HTTP 409
`playlist_needs_migration`.

## Client integration status

- Rust now has server/key settings (private owner-only file), native library management and local desktop audio resolution. Use the same existing server/key as the phone.
- SwiftUI list/detail/create/rename/delete/reorder and Add to playlist are implemented in source using this API. Build/device checks remain pending. Rust library integration is implemented and exercised against the live 0.3.0 server (shared playlists render in the desktop UI); installing the desktop app as a bundle remains pending.
- Map canonical local-track metadata and keep separate occurrence IDs. Only an
explicit import copies membership.
- Save success only after acknowledgment, refresh after mutations/foreground/library
  entry, and handle409 explicitly. No realtime service is necessary.
- Cache successful reads privately for read-only offline viewing. Do not allow offline
  edits or silently fork a local library in this first version.
- `tools/import_local_playlists.py` imports a Spotify CSV through the existing create route, matching each row against the local catalog first, with private retry receipts.

## Checks

```bash
.venv/bin/python -m unittest mobile.backend.tests.test_library_store mobile.backend.tests.test_http_api
```

Tests use temporary directories and local ephemeral HTTP servers with fake music
services. No provider login, external network, real token or live library is used.
