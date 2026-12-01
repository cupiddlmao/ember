"""One-account Last.fm authorization and a durable, bounded scrobble outbox."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import hashlib
import json
import os
import re
import sqlite3
import threading
import time
import uuid
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from .library_store import LibraryError

# Last.fm "invalid parameters" and "invalid resource": the same event can never
# succeed, so it must leave the queue instead of blocking every later scrobble.
PERMANENT_ERRORS = {6, 7}
# Last.fm requires a Pro subscription on the API key owner's account for read
# methods starting 2026-12-01.
PRO_REQUIRED_ERROR = 33
PRO_COOLDOWN_SECONDS = 900
DEEZER_API = "https://api.deezer.com"
MAX_CATALOG_BYTES = 1024 * 1024


class LastFMRejected(LibraryError):
    """Last.fm refused this specific request and will refuse it again."""


class LastFMProRequired(LibraryError):
    """Last.fm refused a read call because the API key lacks Pro access."""


def _norm_artist(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", value.casefold()).strip()


def _artist_matches(wanted: str, candidate: str) -> bool:
    left, right = _norm_artist(wanted), _norm_artist(candidate)
    if not left or not right:
        return False
    return left == right or (len(left) >= 4 and left in right) or (len(right) >= 4 and right in left)


class LastFM:
    def __init__(self, settings, call=None, catalog_get=None):
        self.key, self.secret = settings.lastfm_api_key, settings.lastfm_api_secret
        root = settings.library_dir
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = root / "lastfm.sqlite3"
        self.lock = threading.RLock()
        self.call = call or self._call
        self.catalog_get = catalog_get or self._deezer_get
        self._pro_required_until = 0.0
        with self.db() as db:
            db.execute("CREATE TABLE IF NOT EXISTS account (id INTEGER PRIMARY KEY, session TEXT, name TEXT, token TEXT, created REAL)")
            db.execute("INSERT OR IGNORE INTO account(id) VALUES(1)")
            db.execute("CREATE TABLE IF NOT EXISTS outbox (id TEXT PRIMARY KEY, body TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'pending')")
        os.chmod(self.path, 0o600)
        self.wake = threading.Event()
        self.closed = threading.Event()
        self.worker = threading.Thread(target=self._work, daemon=True, name="ember-lastfm")
        self.worker.start()

    @contextmanager
    def db(self):
        connection = sqlite3.connect(self.path, timeout=5)
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def close(self):
        self.closed.set()
        self.wake.set()
        self.worker.join(timeout=12)

    def _call(self, method, **params):
        params.update(method=method, api_key=self.key)
        signature = "".join(k + str(params[k]) for k in sorted(params)) + self.secret
        params["api_sig"] = hashlib.md5(signature.encode()).hexdigest()
        params["format"] = "json"
        request = Request("https://ws.audioscrobbler.com/2.0/", data=urlencode(params).encode(), method="POST")
        try:
            try:
                with urlopen(request, timeout=10) as response:
                    raw = response.read(65537)
            except HTTPError as error:
                try:
                    raw = error.read(65537)
                finally:
                    error.close()
            if len(raw) > 65536:
                raise ValueError()
            data = json.loads(raw)
            if "error" in data:
                # Do not expose the upstream response, signatures or session keys.
                if data["error"] == 9:
                    with self.db() as db:
                        db.execute("UPDATE account SET session=NULL WHERE id=1")
                if data["error"] in PERMANENT_ERRORS:
                    raise LastFMRejected(502, "lastfm_rejected", "Last.fm did not accept the scrobble.")
                if data["error"] == PRO_REQUIRED_ERROR:
                    raise LastFMProRequired(502, "lastfm_pro_required", "This Last.fm API key requires Last.fm Pro for read requests.")
                raise ValueError()
            return data
        except (LastFMRejected, LastFMProRequired):
            raise
        except Exception:
            raise LibraryError(502, "lastfm_unavailable", "Last.fm could not complete this request. Retry shortly.") from None

    def _deezer_get(self, path, params=None):
        url = f"{DEEZER_API}{path}"
        if params:
            url = f"{url}?{urlencode(params)}"
        request = Request(url, headers={"Accept": "application/json"})
        try:
            with urlopen(request, timeout=5) as response:
                raw = response.read(MAX_CATALOG_BYTES + 1)
            if len(raw) > MAX_CATALOG_BYTES:
                raise ValueError()
            data = json.loads(raw)
            if not isinstance(data, dict) or "error" in data:
                raise ValueError()
            return data
        except Exception:
            raise LibraryError(502, "lastfm_unavailable", "Recommendations are temporarily unavailable. Retry shortly.") from None

    def _catalog_artist_id(self, title: str, artist: str) -> int | None:
        rows = self.catalog_get("/search", {"q": f"{artist} {title}", "limit": 8}).get("data") or []
        if isinstance(rows, list):
            for row in rows:
                if not isinstance(row, dict):
                    continue
                artist_info = row.get("artist")
                if not isinstance(artist_info, dict):
                    continue
                artist_id = artist_info.get("id")
                artist_name = artist_info.get("name")
                if isinstance(artist_id, int) and isinstance(artist_name, str) and _artist_matches(artist, artist_name):
                    return artist_id
        artists = self.catalog_get("/search/artist", {"q": artist, "limit": 5}).get("data") or []
        if isinstance(artists, list):
            for item in artists:
                if not isinstance(item, dict):
                    continue
                artist_id = item.get("id")
                artist_name = item.get("name")
                if isinstance(artist_id, int) and isinstance(artist_name, str) and artist_name.casefold() == artist.casefold():
                    return artist_id
            for item in artists:
                if not isinstance(item, dict):
                    continue
                artist_id = item.get("id")
                artist_name = item.get("name")
                if isinstance(artist_id, int) and isinstance(artist_name, str) and _artist_matches(artist, artist_name):
                    return artist_id
        return None

    def _collect_track_rows(self, rows, title: str, artist: str, title_key: str) -> list[dict]:
        result = []
        seen = {(title.casefold(), artist.casefold())}
        for row in rows:
            if not isinstance(row, dict):
                continue
            name = row.get(title_key)
            artist_info = row.get("artist")
            artist_name = artist_info.get("name") if isinstance(artist_info, dict) else None
            if any(not isinstance(v, str) or not v.strip() or len(v) > 300 or any(ord(c) < 32 for c in v) for v in (name, artist_name)):
                continue
            identity = (name.casefold(), artist_name.casefold())
            if identity not in seen:
                result.append({"title": name, "artist": artist_name})
                seen.add(identity)
            if len(result) >= 12:
                break
        return result

    def _deezer_recommendations(self, title: str, artist: str) -> list[dict]:
        artist_id = self._catalog_artist_id(title, artist)
        if artist_id is None:
            return []
        radio = self.catalog_get(f"/artist/{artist_id}/radio", {"limit": 12}).get("data")
        if isinstance(radio, list):
            collected = self._collect_track_rows(radio, title, artist, "title")
            if collected:
                return collected
        related = self.catalog_get(f"/artist/{artist_id}/related", {"limit": 3}).get("data")
        if not isinstance(related, list):
            return []
        related_ids = []
        for item in related[:3]:
            artist_ref = item.get("id") if isinstance(item, dict) else None
            if isinstance(artist_ref, int) and artist_ref not in related_ids:
                related_ids.append(artist_ref)

        def top_tracks(related_id: int) -> list:
            try:
                tracks = self.catalog_get(f"/artist/{related_id}/top", {"limit": 4}).get("data")
            except LibraryError:
                return []
            return tracks[:4] if isinstance(tracks, list) else []

        with ThreadPoolExecutor(max_workers=3) as pool:
            rows = [row for tracks in pool.map(top_tracks, related_ids) for row in tracks]
        return self._collect_track_rows(rows, title, artist, "title")

    def _lastfm_recommendations(self, title: str, artist: str) -> list[dict]:
        # Public recommendations do not need the listener's session or the scrobble lock.
        data = self.call("track.getSimilar", track=title, artist=artist, autocorrect=1, limit=12)
        similar = data.get("similartracks") if isinstance(data, dict) else None
        if not isinstance(similar, dict):
            raise LibraryError(502, "lastfm_unavailable", "Last.fm returned invalid recommendations.")
        rows = similar.get("track") or []
        if not isinstance(rows, list):
            raise LibraryError(502, "lastfm_unavailable", "Last.fm returned invalid recommendations.")
        if not rows:
            data = self.call("artist.getSimilar", artist=artist, autocorrect=1, limit=3)
            similar = data.get("similarartists") if isinstance(data, dict) else None
            artists = similar.get("artist") if isinstance(similar, dict) else None
            if not isinstance(artists, list):
                raise LibraryError(502, "lastfm_unavailable", "Last.fm returned invalid similar artists.")
            names = []
            for item in artists[:3]:
                name = item.get("name") if isinstance(item, dict) else None
                if (isinstance(name, str) and name.strip() and len(name) <= 300
                        and not any(ord(c) < 32 for c in name)
                        and name.casefold() not in {n.casefold() for n in names}):
                    names.append(name)

            def top_tracks(name):
                try:
                    data = self.call("artist.getTopTracks", artist=name, autocorrect=1, limit=4)
                except LibraryError:
                    return []
                top = data.get("toptracks") if isinstance(data, dict) else None
                tracks = top.get("track") if isinstance(top, dict) else None
                return tracks[:4] if isinstance(tracks, list) else []

            # Fetch at most three artists concurrently within the clients' radio timeout.
            with ThreadPoolExecutor(max_workers=3) as pool:
                rows = [row for tracks in pool.map(top_tracks, names) for row in tracks]
        return self._collect_track_rows(rows[:12], title, artist, "name")

    def recommendations(self, body):
        title, artist = body.get("title"), body.get("artist")
        if any(not isinstance(v, str) or not v.strip() or len(v) > 300 or any(ord(c) < 32 for c in v) for v in (title, artist)):
            raise LibraryError(400, "invalid_track", "A track title and artist are required.")
        if not self.key:
            raise LibraryError(503, "lastfm_not_configured", "Configure Last.fm API credentials on the Ember server for Song radio.")
        clean_title, clean_artist = title.strip(), artist.strip()
        if time.monotonic() < self._pro_required_until:
            return self._deezer_recommendations(clean_title, clean_artist)
        try:
            return self._lastfm_recommendations(clean_title, clean_artist)
        except LastFMProRequired:
            self._pro_required_until = time.monotonic() + PRO_COOLDOWN_SECONDS
            return self._deezer_recommendations(clean_title, clean_artist)

    def _status(self):
        with self.lock, self.db() as db:
            session, name = db.execute("SELECT session,name FROM account WHERE id=1").fetchone()
        connected = bool(session)
        if connected:
            # A stored session can be revoked upstream. Verify it on status so
            # clients cannot display Connected while reporting is already dead.
            # The network call runs without the lock so a slow Last.fm cannot
            # stall scrobbles.
            try:
                self.call("user.getInfo", sk=session)
            except Exception:
                # Any validation failure is transient unless error 9 already
                # cleared the session; keep working on a temporary outage.
                pass
        with self.lock, self.db() as db:
            session, name = db.execute("SELECT session,name FROM account WHERE id=1").fetchone()
            pending = db.execute("SELECT count(*) FROM outbox WHERE state='pending'").fetchone()[0]
        return {"configured": bool(self.key and self.secret), "connected": bool(session), "username": name or "", "pending": pending}

    def handle(self, body):
        if not isinstance(body, dict):
            raise LibraryError(400, "invalid_body", "Expected a JSON object.")
        action = body.get("action")
        if action == "status":
            return self._status()
        with self.lock:
            with self.db() as db:
                session, name, token, created = db.execute("SELECT session,name,token,created FROM account WHERE id=1").fetchone()
            if action == "disconnect":
                with self.db() as db:
                    db.execute("UPDATE account SET session=NULL,name=NULL,token=NULL,created=NULL WHERE id=1")
                    db.execute("DELETE FROM outbox")
                return {"ok": True}
            if not self.key or not self.secret:
                raise LibraryError(503, "lastfm_not_configured", "Set LASTFM_API_KEY and LASTFM_API_SECRET on the Ember server first.")
            if action == "connect":
                token = self.call("auth.getToken")["token"]
                with self.db() as db:
                    db.execute("UPDATE account SET token=?,created=? WHERE id=1", (token, time.time()))
                return {"url": "https://www.last.fm/api/auth/?" + urlencode({"api_key": self.key, "token": token})}
            if action == "finish":
                if not token or not created or time.time() - created > 3600:
                    raise LibraryError(400, "authorization_expired", "Start Connect again, approve in the browser, then finish.")
                account = self.call("auth.getSession", token=token)["session"]
                # A different account must not inherit old listening history.
                with self.db() as db:
                    if name and name != account["name"]:
                        db.execute("DELETE FROM outbox")
                    db.execute("UPDATE account SET session=?,name=?,token=NULL,created=NULL WHERE id=1", (account["key"], account["name"]))
                self.wake.set()
                return {"ok": True, "username": account["name"]}
            if not session:
                raise LibraryError(409, "lastfm_disconnected", "Connect Last.fm in Settings first.")
            if action not in ("now", "scrobble"):
                raise LibraryError(400, "invalid_action", "Unknown Last.fm action.")
            title, artist = body.get("title"), body.get("artist")
            if any(not isinstance(v, str) or not v.strip() or len(v) > 500 or any(ord(c) < 32 for c in v) for v in (title, artist)):
                raise LibraryError(400, "invalid_track", "A track title and artist are required.")
            album = body.get("album", "")
            if not isinstance(album, str) or len(album) > 500 or any(ord(c) < 32 for c in album):
                raise LibraryError(400, "invalid_album", "Album metadata must be text of at most 500 characters.")
            metadata = {"track": title, "artist": artist}
            if album.strip():
                metadata["album"] = album.strip()
            if action == "now":
                self.call("track.updateNowPlaying", sk=session, **metadata)
                return {"ok": True}
            duration, listened, started = (body.get(k) for k in ("duration", "listened", "started"))
            if any(type(v) is not int for v in (duration, listened, started)) or not 30 < duration <= 86400 or not min(duration / 2, 240) <= listened <= 86400 or not time.time() - 14 * 86400 <= started <= time.time() + 60:
                raise LibraryError(400, "invalid_listen", "The track has not met Last.fm listening requirements, or its timestamp is invalid.")
            try:
                event_id = str(uuid.UUID(body.get("id", "")))
            except (ValueError, TypeError, AttributeError):
                raise LibraryError(400, "invalid_id", "A playback UUID is required.") from None
            payload = json.dumps({**metadata, "timestamp": started, "duration": duration}, sort_keys=True)
            with self.db() as db:
                old = db.execute("SELECT body FROM outbox WHERE id=?", (event_id,)).fetchone()
                if old and old[0] != payload:
                    raise LibraryError(409, "event_conflict", "This playback ID already has different metadata.")
                if not old:
                    # Keep receipts for 14 days so app retries cannot enqueue duplicates.
                    db.execute("DELETE FROM outbox WHERE json_extract(body,'$.timestamp') < ?", (time.time() - 14 * 86400,))
                    if db.execute("SELECT count(*) FROM outbox").fetchone()[0] >= 20000:
                        raise LibraryError(503, "outbox_full", "Last.fm queue is full. Retry later.")
                    db.execute("INSERT INTO outbox(id,body) VALUES(?,?)", (event_id, payload))
            self.wake.set()
            return {"ok": True}

    def flush(self):
        """Send the oldest pending scrobble.

        The lock is held only to read and to record the outcome, never across the
        Last.fm request, so a slow upstream cannot stall status or new listens.
        """
        with self.lock, self.db() as db:
            session = db.execute("SELECT session FROM account WHERE id=1").fetchone()[0]
            if not session:
                return
            row = db.execute("SELECT id,body FROM outbox WHERE state='pending' ORDER BY rowid LIMIT 1").fetchone()
            if row is None:
                return
            event_id, raw = row
            payload = json.loads(raw)
            if payload["timestamp"] < time.time() - 14 * 86400:
                db.execute("DELETE FROM outbox WHERE id=?", (event_id,))
                self.wake.set()
                return
        state = "rejected"
        try:
            result = self.call("track.scrobble", sk=session, **payload)
        except LastFMRejected:
            pass
        else:
            scrobbles = result.get("scrobbles", {})
            accepted = int(scrobbles.get("@attr", {}).get("accepted", 0)) == 1
            item = scrobbles.get("scrobble", {})
            if isinstance(item, list):
                item = item[0] if item else {}
            ignored = str(item.get("ignoredMessage", {}).get("code", ""))
            if not accepted and ignored not in ("1", "2", "3"):
                raise LibraryError(502, "lastfm_rejected", "Last.fm did not accept the scrobble.")
            state = "sent" if accepted else "rejected"
        with self.lock, self.db() as db:
            current = db.execute("SELECT session FROM account WHERE id=1").fetchone()[0]
            if current != session:
                return  # Disconnected or switched accounts mid-request; the queue was reset.
            db.execute("UPDATE outbox SET state=? WHERE id=? AND state='pending'", (state, event_id))
            if db.execute("SELECT 1 FROM outbox WHERE state='pending' LIMIT 1").fetchone():
                self.wake.set()

    def _work(self):
        while not self.closed.is_set():
            self.wake.wait(60)
            self.wake.clear()
            if self.closed.is_set():
                return
            try:
                self.flush()
            except Exception:
                pass  # Retain the durable outbox and retry on the next wake.
