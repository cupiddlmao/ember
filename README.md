# Ember

Ember is a native Linux desktop music player written in Rust with GTK4 and GStreamer, plus a private Python bridge and a native SwiftUI iPhone client that shares playlists through a small authenticated backend. Playback comes from a self-hosted local music library; Ember does not use a streaming provider.

## Desktop

From this checkout:

```bash
bash run.sh
```

`run.sh` creates `.venv` with uv, installs the Python bridge dependencies, builds `desktop-rust` in release mode and launches it. Re-running it rebuilds incrementally and launches the current source. See [desktop-rust/README.md](desktop-rust/README.md) for requirements, layout and limitations.

The desktop client searches the Ember server's local catalog, shows artwork, keeps a persistent queue with independent duplicate occurrences, follows synchronized LRCLIB lyrics, caches audio locally and syncs Ember-owned playlists through the backend. The bridge talks to the same authenticated local-library API as the phone. No provider account, cookies or sign-in are involved; the only credential is the existing Ember access key.

**Get music** (in the Library sidebar) searches Deezer's public catalog and downloads songs or albums into the shared collection with [streamrip](https://github.com/nathom/streamrip), so they appear on every device. It needs streamrip on this machine (`uv tool install streamrip`, then `rip config` once to sign in); the server keeps the collection read-only except for the `downloads/` folder where new recordings land.

## Layout

- `desktop-rust/` — GTK4/Rust desktop client, embedded stylesheet, music bridge and shared-library client.
- `core/` — shared storage helpers: the private file-backed audio cache (`core/audio_cache.py`), private JSON storage (`core/services.py`) and local playlist filtering (`core/playlist_search.py`). The local catalog itself lives in `mobile/backend/library_catalog.py`.
- `tools/` — CSV import and match-report scripts.
- `tests/` — shared-core test suite.
- `mobile/` — SwiftUI iPhone app and the authenticated backend for search, prepared M4A audio, lyrics and shared playlists.
- `tools/import_local_playlists.py` — import a Spotify CSV into the shared Ember library by matching each row against the local catalog, preserving order and duplicates.
- [Playlist sync plan](docs/playlist-sync-plan.md) — shared-playlist architecture and rollout status.

The GTK Python desktop UI and the abandoned librespot engine prototype have been removed. Rust is the desktop application; the remaining Python modules are the bridge's local storage helpers and the backend.

## iPhone

See [mobile/README.md](mobile/README.md). The backend is a standard-library HTTP service with bearer authentication; the phone stores its access key in the Keychain. Shared playlists are documented in [mobile/backend/LIBRARY_API.md](mobile/backend/LIBRARY_API.md).

## Verification

CI runs the Linux suites from [`.github/workflows/ci.yml`](.github/workflows/ci.yml):

```bash
python -m unittest discover -q
cd desktop-rust && python -m unittest -q test_bridge.py test_cache.py test_library.py
cd desktop-rust && cargo test --locked
```

The iOS app is built by the manual [`ios-unsigned.yml`](.github/workflows/ios-unsigned.yml) workflow on macOS; it cannot be compiled on Linux.

## Limits

Playback depends on the Ember backend and the music files it indexes. Keep the server reachable for uncached tracks; the desktop cache holds only evictable copies. Library matching is metadata-based and can mis-match unusual releases, so review an import before saving it.

The Rust desktop client publishes MPRIS media controls but does not implement Google account sync. Shared playlists are stored by the self-hosted backend, not by a provider account. The iPhone app has its own cache and playback limitations documented in [mobile/README.md](mobile/README.md).

Last.fm scrobbling is available through the shared backend; see [Last.fm setup](mobile/backend/LASTFM.md).
