"""Ember-owned playlists. No provider credentials or network calls."""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import unicodedata
import uuid
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

MAX_PLAYLISTS = 200
MAX_PLAYLIST_IDS = 10000  # Includes deleted IDs, which must never be reused.
MAX_ENTRIES = 5000
MAX_RECEIPTS = 1000
COVERS_DIR = "covers"
TRACK_FIELDS = {"id", "title", "artist", "album", "durationMs", "artworkUrl", "source"}
# Rows also travel with the catalog's loudness fields. Clients echo the
# rows they were served, so those keys must be accepted on the way back
# in; they are recomputed from the catalog on every read and never stored
# from a row.
DERIVED_FIELDS = {"gainDb", "peak", "albumGainDb", "albumPeak"}

SCHEMA_VERSION = 2

# Each entry upgrades a database from its key to the next version. A step is either
# a SQL statement or a callable taking the connection. Raise SCHEMA_VERSION and append
# a step when the schema changes; never edit a step that has already shipped.
_MIGRATIONS: dict[int, tuple] = {
    0: (
        """CREATE TABLE playlists (
            id TEXT PRIMARY KEY, name TEXT NOT NULL, revision INTEGER NOT NULL,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            deleted INTEGER NOT NULL DEFAULT 0)""",
        """CREATE TABLE entries (
            playlist_id TEXT NOT NULL REFERENCES playlists(id),
            id TEXT NOT NULL, position INTEGER NOT NULL, track TEXT NOT NULL,
            PRIMARY KEY(playlist_id, id), UNIQUE(playlist_id, position))""",
        """CREATE TABLE receipts (
            sequence INTEGER PRIMARY KEY AUTOINCREMENT,
            request_id TEXT UNIQUE NOT NULL, fingerprint TEXT NOT NULL,
            status INTEGER NOT NULL, result TEXT NOT NULL)""",
    ),
    # Earlier builds stored provider-shaped track JSON. Version 2 only records
    # whether an entry is known to be unavailable; its original JSON stays in
    # `track` until it can be matched to the local catalog.
    1: (
        "ALTER TABLE entries ADD COLUMN unavailable INTEGER NOT NULL DEFAULT 0",
    ),
}


class LibraryError(ValueError):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code = status, code


def invalid(message="Invalid playlist request."):
    return LibraryError(400, "invalid_library", message)


def newer_schema_error():
    """A database written by a newer Ember must be left exactly as it is."""
    return RuntimeError(
        "This playlist database was created by a newer Ember; upgrade the server instead.")


def identifier(value):
    try:
        if not isinstance(value, str) or str(uuid.UUID(value)) != value:
            raise ValueError
    except (ValueError, AttributeError):
        raise invalid("IDs must be canonical UUID strings.") from None
    return value


def text(value, limit, empty=False):
    if not isinstance(value, str):
        raise invalid("Playlist names and track metadata must be text.")
    value = value.strip()
    if (not value and not empty) or len(value) > limit or any(
        unicodedata.category(ch) in ("Cc", "Cs") for ch in value
    ):
        raise invalid("Playlist name or track metadata is empty, too long, or contains control characters.")
    return value


def track_metadata(value):
    if not isinstance(value, dict) or set(value) - TRACK_FIELDS - DERIVED_FIELDS:
        raise invalid("Only canonical track metadata may be stored.")
    track_id = value.get("id")
    if not isinstance(track_id, str) or not re.fullmatch(r"[0-9a-f]{16}", track_id):
        raise invalid("A local library track ID is required.")
    loudness = {}
    for key in ("gainDb", "peak", "albumGainDb", "albumPeak"):
        if key not in value:
            continue
        number = value[key]
        if number is None:
            loudness[key] = None
            continue
        if isinstance(number, bool) or not isinstance(number, (int, float)):
            raise invalid("Invalid loudness value.")
        if not -60 <= float(number) <= 60:
            raise invalid("Invalid loudness value.")
        loudness[key] = float(number)
    if value.get("source", "local") != "local":
        raise invalid("Only local library recordings are supported.")
    duration = value.get("durationMs", 0)
    if type(duration) is not int or not 0 <= duration <= 86400000:
        raise invalid("Invalid recording duration.")
    artwork = value.get("artworkUrl")
    if artwork is not None:
        artwork = text(artwork, 2048)
        try:
            url = urlsplit(artwork)
            valid = (url.scheme in ("http", "https")
                     and url.username is None and url.password is None
                     and url.query == "" and url.fragment == ""
                     and url.path in (f"/v1/tracks/{track_id}/artwork",
                                      f"/ember/v1/tracks/{track_id}/artwork")
                     and not any(ch.isspace() for ch in artwork))
        except ValueError:
            valid = False
        if not valid:
            raise invalid("Artwork must be this track's own artwork URL.")
    canonical = {"id": track_id, "source": "local", "title": text(value.get("title"), 300),
                 "artist": text(value.get("artist"), 300), "album": text(value.get("album", ""), 300, True),
                 "durationMs": duration, "artworkUrl": artwork}
    # Loudness is catalog state that travels with the row so a client can
    # play it at the right loudness; it is never authoritative.
    canonical.update(loudness)
    return canonical


def legacy_track_metadata(value):
    """Validate an old provider-shaped row without pretending it is local.

    These rows are only kept so a user can see and remove an unmatched entry.
    They are never served as playable local tracks and their artwork is never
    fetched from the old provider.
    """
    if not isinstance(value, dict) or set(value) - TRACK_FIELDS - DERIVED_FIELDS:
        raise invalid("Only canonical track metadata may be stored.")
    track_id = value.get("id")
    if not isinstance(track_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", track_id):
        raise invalid("An unavailable entry needs its original track ID.")
    duration = value.get("durationMs", 0)
    if type(duration) is not int or not 0 <= duration <= 86400000:
        raise invalid("Invalid recording duration.")
    return {
        "id": track_id,
        "title": text(value.get("title") or "Unavailable track", 300),
        "artist": text(value.get("artist") or "Unknown artist", 300),
        "album": text(value.get("album", ""), 300, True),
        "durationMs": duration,
        "artworkUrl": None,
    }


def entries_metadata(value, allow_unavailable=False):
    if not isinstance(value, list) or len(value) > MAX_ENTRIES:
        raise invalid(f"A playlist can contain at most {MAX_ENTRIES} entries.")
    allowed = {"id", "track"} | ({"unavailable"} if allow_unavailable else set())
    entries, seen = [], set()
    for entry in value:
        if not isinstance(entry, dict) or set(entry) not in (allowed, {"id", "track"}):
            raise invalid("Each entry needs its own UUID and track metadata.")
        entry_id = identifier(entry["id"])
        if entry_id in seen:
            raise invalid("Entry IDs must be unique; duplicate songs need different entry IDs.")
        seen.add(entry_id)
        unavailable = entry.get("unavailable", False)
        if not isinstance(unavailable, bool):
            raise invalid("The unavailable flag must be true or false.")
        track = (legacy_track_metadata(entry["track"])
                 if unavailable else track_metadata(entry["track"]))
        entries.append({"id": entry_id, "track": track, "unavailable": unavailable})
    return entries


def local_track(value):
    """Return canonical local metadata, or None for a legacy/invalid row."""
    try:
        return track_metadata(value)
    except LibraryError:
        return None


def unavailable_track(entry_id, value):
    """A safe display row for an entry the local catalog cannot resolve."""
    row = value if isinstance(value, dict) else {}
    track_id = row.get("id")
    if not isinstance(track_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", track_id):
        track_id = hashlib.sha256(entry_id.encode()).hexdigest()[:16]

    def safe(key, fallback, limit=300):
        candidate = row.get(key)
        if not isinstance(candidate, str):
            return fallback
        candidate = candidate.strip()
        if not candidate or len(candidate) > limit or any(
            unicodedata.category(ch) in ("Cc", "Cs") for ch in candidate
        ):
            return fallback
        return candidate

    duration = row.get("durationMs", 0)
    if type(duration) is not int or not 0 <= duration <= 86400000:
        duration = 0
    return {
        "id": track_id,
        "source": "legacy",
        "title": safe("title", "Unavailable track"),
        "artist": safe("artist", "Unknown artist"),
        "album": safe("album", ""),
        "durationMs": duration,
        # Never keep a provider artwork host. A missing local match has no cover.
        "artworkUrl": None,
    }


def catalog_track(entry, artwork_base=""):
    base = artwork_base.rstrip("/")
    artwork = f"{base}/v1/tracks/{entry.id}/artwork" if entry.has_art and base else None
    value = {
        "id": entry.id,
        "source": "local",
        "title": entry.title,
        "artist": entry.artist,
        "album": entry.album,
        "durationMs": entry.duration_ms,
        "artworkUrl": artwork,
        # Playlist rows carry the catalog's loudness like catalog rows do,
        # so a playlist plays at the same level as the album it came from.
        "gainDb": entry.gain_db,
        "peak": entry.peak,
        "albumGainDb": entry.album_gain_db,
        "albumPeak": entry.album_peak,
    }
    try:
        return track_metadata(value)
    except LibraryError:
        # Catalog metadata is trusted for playback but may contain a value the
        # playlist schema does not allow (for example a blank artist). Keep the
        # entry usable rather than failing the whole playlist.
        value.update(title=entry.title or "Unavailable track",
                     artist=entry.artist or "Unknown artist", artworkUrl=None)
        return track_metadata(value)


def backup_sqlite_databases(directory: Path, destination: Path) -> list[Path]:
    """Consistently back up every SQLite database in a directory.

    The playlist library and the Last.fm account share one volume, so a backup that
    copies only `playlists.sqlite3` silently drops the Last.fm session and its
    pending outbox. SQLite's backup API includes committed WAL data, and an existing
    file is never overwritten.
    """
    directory, destination = Path(directory), Path(destination)
    destination.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(destination, 0o700)
    written = []
    for source_path in sorted(directory.glob("*.sqlite3")):
        if not source_path.is_file():
            continue
        target_path = destination / source_path.name
        handle = os.open(target_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(handle)
        os.chmod(target_path, 0o600)
        try:
            with closing(sqlite3.connect(source_path)) as source, \
                    closing(sqlite3.connect(target_path)) as target:
                source.backup(target)
        except Exception:
            target_path.unlink(missing_ok=True)
            # A partial set looks complete to whoever restores it: the Last.fm session and
            # its outbox would be missing with nothing to show the copy was incomplete.
            for path in written:
                path.unlink(missing_ok=True)
            raise
        written.append(target_path)
    return written


class LibraryStore:
    def __init__(self, directory: Path):
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(directory, 0o700)
        self.path = directory / "playlists.sqlite3"
        self._compatibility_backup = None
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(fd)
        os.chmod(self.path, 0o600)
        with closing(self._connect()) as db:
            self._upgrade(db)
            db.execute("PRAGMA journal_mode=WAL")
        os.chmod(self.path, 0o600)

    def _upgrade(self, db):
        """Bring the database to SCHEMA_VERSION, committing one step at a time.

        A failing step rolls back on its own, so the database stays at the version it
        already reached and the next start resumes from there. A database written by a
        newer Ember, an unversioned database that already holds tables, or a version
        with no declared step is refused rather than altered. The first upgrade takes a
        consistent backup next to the database before it changes anything.
        """
        try:
            version = db.execute("PRAGMA user_version").fetchone()[0]
        except sqlite3.OperationalError:
            # Busy or locked says nothing about the file itself; let the caller retry.
            raise
        except sqlite3.DatabaseError as error:
            # A file that is not SQLite used to surface as a bare sqlite3 error with no
            # recovery path, while every other damaged database is refused with guidance.
            raise RuntimeError(
                "The playlist database cannot be read as SQLite, so it is corrupt or was only "
                "partly copied. Restore a backup, or delete playlists.sqlite3 to start an empty "
                "library.") from error
        if version > SCHEMA_VERSION:
            raise newer_schema_error()
        if version == 0 and db.execute("SELECT 1 FROM sqlite_master WHERE type='table'").fetchone():
            raise RuntimeError("Unrecognized playlist database; refusing to alter it.")
        # A brand-new database has nothing to preserve. Once an existing schema is
        # being upgraded, take one backup at its original version and reuse it for
        # every later step.
        backed_up = version == 0
        backup = None
        while version < SCHEMA_VERSION:
            steps = _MIGRATIONS.get(version)
            if not steps:
                raise RuntimeError(
                    f"No playlist schema migration from version {version} to {version + 1}; "
                    "restore a compatible backup or upgrade Ember.")
            if not backed_up:
                backup = self._pre_upgrade_backup(version)
                backed_up = True
            db.execute("BEGIN IMMEDIATE")
            try:
                # Another process may have applied this step while we waited for the write
                # lock; replaying its CREATE TABLE would abort a perfectly healthy startup.
                # Adopt the version it committed instead of redoing the work.
                adopted = db.execute("PRAGMA user_version").fetchone()[0]
                if adopted != version:
                    db.execute("ROLLBACK")
                    version = adopted
                    continue
                for step in steps:
                    if callable(step):
                        step(db)
                    else:
                        db.execute(step)
                db.execute(f"PRAGMA user_version={version + 1}")
                db.execute("COMMIT")
            except Exception as error:
                try:
                    db.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                kept = f"; {backup.name} keeps the pre-upgrade copy" if backup else ""
                raise RuntimeError(
                    f"Playlist schema upgrade from version {version} to version {version + 1} "
                    f"failed and was rolled back{kept}."
                ) from error
            version += 1
        if version > SCHEMA_VERSION:
            # A newer Ember finished upgrading while this process waited for the lock.
            raise newer_schema_error()

    def _pre_upgrade_backup(self, version):
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%f")
        destination = self.path.parent / f"playlists.v{version}.{stamp}.backup"
        self.backup(destination)
        return destination

    def _connect(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        return db

    def cover_path(self, playlist_id):
        """The one canonical cover file for a playlist.

        Covers live beside the playlist database so they are backed up and
        restored with it, and a missing file is the only "no cover" state.
        """
        key = identifier(playlist_id)
        return self.path.parent / COVERS_DIR / f"{key}.jpg"

    def cover_url(self, playlist_id, base):
        """The minted fetch URL for a playlist's cover, when it has one.

        The file's mtime versions the URL: replacing a cover must not be
        hidden by any client's image cache.
        """
        if not base or not self.has_cover(playlist_id):
            return None
        stamp = self.cover_path(playlist_id).stat().st_mtime_ns
        return f"{base}/v1/library/playlists/{playlist_id}/cover?v={stamp}"

    def has_cover(self, playlist_id):
        return self.cover_path(playlist_id).is_file()

    def set_cover(self, playlist_id, jpeg: bytes):
        """Store one normalized cover JPEG, replacing any previous one."""
        path = self.cover_path(playlist_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_name(f"{path.name}.part")
        with open(temp, "wb") as handle:
            handle.write(jpeg)
        os.replace(temp, path)

    def remove_cover(self, playlist_id):
        try:
            self.cover_path(playlist_id).unlink()
        except FileNotFoundError:
            return False
        return True

    def list(self, artwork_base=""):
        with closing(self._connect()) as db:
            rows = db.execute("""SELECT p.*, COUNT(e.id) AS track_count FROM playlists p
                LEFT JOIN entries e ON e.playlist_id=p.id WHERE p.deleted=0
                GROUP BY p.id ORDER BY p.updated_at DESC, p.id""").fetchall()
        return {"playlists": [self._summary(row, artwork_base) for row in rows]}

    def revision(self) -> str:
        """A cheap stamp for everything a client renders from this store.

        Playlist mutations already carry revisions. Cover files do not, so
        their size and mtime are part of the stamp too. The digest is only an
        equality token; clients never interpret it.
        """
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT id, revision, deleted FROM playlists ORDER BY id"
            ).fetchall()
        digest = hashlib.sha256()
        for row in rows:
            cover = self.cover_path(row["id"])
            try:
                stat = cover.stat()
                cover_state = (stat.st_size, stat.st_mtime_ns)
            except OSError:
                cover_state = (0, 0)
            digest.update(
                json.dumps(
                    [row["id"], row["revision"], row["deleted"], cover_state],
                    separators=(",", ":"),
                ).encode()
            )
        return digest.hexdigest()[:32]

    def _summary(self, row, artwork_base=""):
        return {"id": row["id"], "name": row["name"], "revision": row["revision"],
                "createdAt": row["created_at"], "updatedAt": row["updated_at"],
                "trackCount": row["track_count"],
                "coverUrl": self.cover_url(row["id"], artwork_base)}

    def _compatibility_backup_once(self, playlist_id):
        """Keep a copy before the first compatibility rewrite in this process."""
        if self._compatibility_backup is not None:
            return
        # Only take a backup when this playlist actually has a row that cannot be
        # served as a local track. New or fully migrated libraries stay untouched.
        with closing(self._connect()) as db:
            rows = db.execute("SELECT track FROM entries WHERE playlist_id=?", (playlist_id,)).fetchall()
        for item in rows:
            try:
                value = json.loads(item["track"])
            except (TypeError, ValueError):
                value = None
            if local_track(value) is None:
                break
        else:
            return
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%f")
        destination = self.path.parent / f"playlists.compat.{stamp}.backup"
        try:
            self.backup(destination)
        except Exception as error:
            raise RuntimeError(
                "The playlist database could not be backed up before upgrading its old "
                f"entries, so it was left unchanged. Check write access to {self.path.parent} "
                "and try again.") from error
        self._compatibility_backup = destination

    def get(self, playlist_id, catalog=None, artwork_base=""):
        """Read a playlist, mapping old provider rows onto the local catalog.

        Mapping is lazy so a large library is not rewritten at startup. Matched
        entries are committed transactionally in place; an unmatched entry keeps
        its original stored JSON and is returned with `unavailable: true`, which
        keeps the playlist readable without pretending the track can play.
        """
        identifier(playlist_id)
        if catalog is not None:
            self._compatibility_backup_once(playlist_id)
        with closing(self._connect()) as db, db:
            # One transaction keeps metadata and membership on the same revision,
            # and makes a batch of compatibility rewrites all-or-nothing.
            db.execute("BEGIN IMMEDIATE" if catalog is not None else "BEGIN")
            row = db.execute("SELECT * FROM playlists WHERE id=? AND deleted=0", (playlist_id,)).fetchone()
            if row is None:
                raise LibraryError(404, "not_found", "Playlist not found.")
            entries = []
            for item in db.execute(
                "SELECT id, track, unavailable FROM entries WHERE playlist_id=? ORDER BY position",
                (playlist_id,),
            ):
                try:
                    stored = json.loads(item["track"])
                except (TypeError, ValueError):
                    stored = None
                current = local_track(stored)
                if current is not None:
                    if catalog is not None and artwork_base:
                        # Covers are derived from the file, never frozen into
                        # the stored row: the row may predate an artwork fix
                        # or a re-rip, and minted URLs carry today's address.
                        entry = catalog.get(current["id"])
                        if entry is not None:
                            current["artworkUrl"] = catalog_track(
                                entry, artwork_base
                            )["artworkUrl"]
                    entries.append({"id": item["id"], "track": current})
                    continue
                matched = None
                if catalog is not None and isinstance(stored, dict):
                    try:
                        matched = catalog.match(stored)
                    except Exception:
                        # A malformed stored row or an unavailable catalog must
                        # not make every other entry in the playlist unreadable.
                        matched = None
                if matched is not None:
                    try:
                        mapped = catalog_track(matched, artwork_base)
                    except Exception:
                        mapped = None
                    if mapped is not None:
                        if catalog is not None:
                            db.execute(
                                "UPDATE entries SET track=?, unavailable=0 WHERE playlist_id=? AND id=?",
                                (json.dumps(mapped), playlist_id, item["id"]),
                            )
                        entries.append({"id": item["id"], "track": mapped})
                        continue
                if catalog is not None and not item["unavailable"]:
                    # Keep `track` byte-for-byte; only record that it is known to
                    # be unmatched. The next read can try matching it again.
                    db.execute(
                        "UPDATE entries SET unavailable=1 WHERE playlist_id=? AND id=?",
                        (playlist_id, item["id"]),
                    )
                entries.append({
                    "id": item["id"],
                    "track": unavailable_track(item["id"], stored),
                    "unavailable": True,
                })
            data = self._summary({**dict(row), "track_count": len(entries)}, artwork_base)
            data["entries"] = entries
            return data

    def mutate(self, method, playlist_id, payload):
        if not isinstance(payload, dict):
            raise invalid()
        fields = {"requestId", "expectedRevision"} if method == "DELETE" else {
            "requestId", "expectedRevision", "name", "entries"}
        if method == "POST":
            fields = {"requestId", "id", "name", "entries"}
        if set(payload) != fields:
            raise invalid("Unexpected or missing playlist fields.")
        request_id = identifier(payload["requestId"])
        playlist_id = identifier(payload["id"] if method == "POST" else playlist_id)
        if method == "POST":
            expected = 0
        else:
            expected = payload["expectedRevision"]
            if type(expected) is not int or not 1 <= expected <= 2**53 - 1:
                raise invalid("A positive expectedRevision is required.")
        name, entries = "", []
        if method != "DELETE":
            name = text(payload["name"], 120)
            entries = entries_metadata(payload["entries"], allow_unavailable=method == "PUT")
        canonical = [method, playlist_id, expected, name, entries]
        fingerprint = hashlib.sha256(json.dumps(canonical, sort_keys=True).encode()).hexdigest()
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            receipt = db.execute("SELECT * FROM receipts WHERE request_id=?", (request_id,)).fetchone()
            if receipt is not None:
                if receipt["fingerprint"] != fingerprint:
                    raise LibraryError(409, "request_conflict", "Request ID already used for a different edit.")
                return receipt["status"], json.loads(receipt["result"])
            row = db.execute("SELECT revision, deleted FROM playlists WHERE id=?", (playlist_id,)).fetchone()
            if method == "POST":
                if row is not None:
                    raise LibraryError(409, "revision_conflict", "Playlist ID already exists or was deleted.")
                total, active = db.execute("SELECT COUNT(*), SUM(deleted=0) FROM playlists").fetchone()
                if total >= MAX_PLAYLIST_IDS or (active or 0) >= MAX_PLAYLISTS:
                    raise LibraryError(409, "library_full", "The playlist library has reached its limit.")
            elif row is None or row["deleted"]:
                raise LibraryError(404, "not_found", "Playlist not found.")
            elif row["revision"] != expected:
                raise LibraryError(409, "revision_conflict", "Playlist changed on another device. Reload before editing.")
            stored = {}
            if method == "PUT":
                stored = {
                    item["id"]: (item["track"], bool(item["unavailable"]))
                    for item in db.execute(
                        "SELECT id, track, unavailable FROM entries WHERE playlist_id=?",
                        (playlist_id,),
                    )
                }
                incoming = {item["id"]: item for item in entries}
                for entry_id, (raw, known_unavailable) in stored.items():
                    try:
                        is_local = local_track(json.loads(raw)) is not None
                    except (TypeError, ValueError):
                        is_local = False
                    if not is_local and not known_unavailable and entry_id not in incoming:
                        raise LibraryError(
                            409,
                            "playlist_needs_migration",
                            "This playlist has older entries that have not been checked against "
                            "the local catalog. Reload the playlist before editing; unmatched "
                            "songs stay available as unavailable entries.",
                        )
                for item in entries:
                    if not item["unavailable"]:
                        continue
                    if item["id"] not in stored:
                        raise invalid("Only an existing unmatched entry can be marked unavailable.")
                    raw, known_unavailable = stored[item["id"]]
                    try:
                        already_local = local_track(json.loads(raw)) is not None
                    except (TypeError, ValueError):
                        already_local = False
                    if already_local and not known_unavailable:
                        raise invalid("A local library track cannot be marked unavailable.")
            now = datetime.now(timezone.utc).isoformat()
            revision = expected + 1
            if method == "POST":
                db.execute("INSERT INTO playlists VALUES (?, ?, ?, ?, ?, 0)",
                           (playlist_id, name, revision, now, now))
            else:
                db.execute("UPDATE playlists SET name=?, revision=?, updated_at=?, deleted=? WHERE id=?",
                           (name if method != "DELETE" else "", revision, now, int(method == "DELETE"), playlist_id))
                db.execute("DELETE FROM entries WHERE playlist_id=?", (playlist_id,))
            rows = []
            for index, item in enumerate(entries):
                if method == "PUT" and item["unavailable"]:
                    # Preserve the original row untouched; the client only saw a
                    # sanitized display copy.
                    raw = stored[item["id"]][0]
                else:
                    raw = json.dumps(item["track"])
                rows.append((playlist_id, item["id"], index, raw, int(item.get("unavailable", False))))
            db.executemany("INSERT INTO entries VALUES (?, ?, ?, ?, ?)", rows)
            result = {"id": playlist_id, "revision": revision, "deleted": method == "DELETE"}
            if method == "DELETE":
                # The cover is the playlist's own; keep no orphan file behind.
                self.remove_cover(playlist_id)
            status = 201 if method == "POST" else 200
            db.execute("INSERT INTO receipts(request_id,fingerprint,status,result) VALUES (?,?,?,?)",
                       (request_id, fingerprint, status, json.dumps(result)))
            db.execute("DELETE FROM receipts WHERE sequence NOT IN (SELECT sequence FROM receipts ORDER BY sequence DESC LIMIT ?)",
                       (MAX_RECEIPTS,))
            return status, result

    def backup(self, destination: Path):
        """Consistent SQLite backup, including committed WAL data; never overwrite."""
        destination = Path(destination)
        fd = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
        try:
            with closing(self._connect()) as source, \
                    closing(sqlite3.connect(destination)) as target:
                source.backup(target)
        except Exception:
            # The file we just created is empty or half written. Keeping it would make a
            # later restore look like an empty library, and O_EXCL would refuse the retry.
            destination.unlink(missing_ok=True)
            raise
