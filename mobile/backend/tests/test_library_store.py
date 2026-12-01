"""Persistent, two-client playlist edits without provider/network access."""
import concurrent.futures
import json
import sqlite3
import tempfile
import threading
import time
from contextlib import closing
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from mobile.backend.library_catalog import TrackEntry
from mobile.backend.library_store import (
    DERIVED_FIELDS,
    LibraryError,
    LibraryStore,
    _MIGRATIONS,
    backup_sqlite_databases,
    track_metadata,
)


def uid():
    return str(uuid.uuid4())


def entry():
    return {"id": uid(), "track": {"id": "0123456789abcdef", "title": "Song", "artist": "Artist",
                                  "album": "Album", "durationMs": 1000,
                                  "artworkUrl": "https://music.example/v1/tracks/0123456789abcdef/artwork"}}


class LibraryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = LibraryStore(self.root / "library")
        self.id = uid()

    def create(self, entries=None):
        self.create_body = {"id": self.id, "requestId": uid(), "name": "GG", "entries": entries or []}
        return self.store.mutate("POST", None, self.create_body)

    def edit(self, entries, revision=1, name="GG"):
        return {"requestId": uid(), "expectedRevision": revision, "name": name, "entries": entries}

    def test_served_rows_carry_the_catalog_cover(self):
        # Artwork is derived from the file, not frozen into the stored row:
        # a row saved without art picks it up from the catalog, and minted
        # URLs carry the address the client actually reached us on.
        row = entry()
        row["track"]["artworkUrl"] = None
        self.assertEqual(self.create([row])[0], 201)
        catalog = MappingCatalog([TrackEntry(
            id="0123456789abcdef", title="Song", artist="Artist", album="Album",
            track_no=1, duration_ms=1000, size=1, format="flac", has_art=True,
            path="Artist/01 Song.flac",
        )])
        saved = self.store.get(self.id, catalog, "http://100.64.0.7:18080")
        self.assertEqual(
            saved["entries"][0]["track"]["artworkUrl"],
            "http://100.64.0.7:18080/v1/tracks/0123456789abcdef/artwork",
        )
        # Without a base to mint with, the stored row is served as is.
        self.assertIsNone(self.store.get(self.id)["entries"][0]["track"]["artworkUrl"])

    def test_rows_may_echo_the_catalogs_loudness_fields(self):
        # Clients echo the rows they were served, loudness fields and all;
        # rejecting those keys made every later add or edit fail. The
        # served gains come from the catalog, never from what a row carried.
        row = entry()
        row["track"].update({"gainDb": -7.2, "peak": 0.91,
                             "albumGainDb": -6.5, "albumPeak": 1.2})
        self.assertEqual(self.create([row])[0], 201)
        catalog = MappingCatalog([TrackEntry(
            id=row["track"]["id"], title="Song", artist="Artist", album="Album",
            track_no=1, duration_ms=1000, size=1, format="flac", has_art=False,
            path="Artist/01 Song.flac",
            gain_db=-7.2, peak=0.91, album_gain_db=-6.5, album_peak=1.2,
        )])
        saved = self.store.get(self.id, catalog)
        track = saved["entries"][0]["track"]
        self.assertEqual(track["id"], row["track"]["id"])
        self.assertEqual(track["title"], "Song")
        # The served row carries the catalog's loudness, like a catalog
        # row does, so a playlist plays at its recorded level.
        self.assertEqual((track["gainDb"], track["peak"]), (-7.2, 0.91))
        self.assertEqual((track["albumGainDb"], track["albumPeak"]), (-6.5, 1.2))
        # Echoing a served row back is exactly what every later edit does.
        self.assertEqual(
            self.store.mutate("PUT", self.id, self.edit(saved["entries"]))[0], 200)
        # A row echoed without the loudness fields is still accepted.
        plain = {k: v for k, v in row["track"].items() if k not in DERIVED_FIELDS}
        self.assertEqual(
            self.store.mutate("PUT", self.id, self.edit([{**row, "track": plain}], 2))[0], 200)

    def test_duplicates_reorder_remove_and_restart(self):
        a, b = entry(), entry()
        self.assertEqual(self.create([a, b])[0], 201)
        saved = self.store.get(self.id)
        self.assertEqual([x["id"] for x in saved["entries"]], [a["id"], b["id"]])
        self.store.mutate("PUT", self.id, self.edit([b, a], name="Renamed"))
        other = LibraryStore(self.root / "library")
        self.assertEqual([x["id"] for x in other.get(self.id)["entries"]], [b["id"], a["id"]])
        other.mutate("PUT", self.id, self.edit([a], 2, "Renamed"))
        self.assertEqual(self.store.get(self.id)["trackCount"], 1)
        self.assertEqual(self.store.list()["playlists"][0]["revision"], 3)

    def test_retries_do_not_duplicate_or_revert_later_changes(self):
        a = entry()
        result = self.create([a])
        self.assertEqual(self.store.mutate("POST", None, self.create_body), result)
        body = self.edit([a, entry()])
        result = self.store.mutate("PUT", self.id, body)
        self.assertEqual(self.store.mutate("PUT", self.id, body), result)
        self.store.mutate("PUT", self.id, self.edit([], 2))
        self.assertEqual(self.store.mutate("PUT", self.id, body), result)
        self.assertEqual(self.store.get(self.id)["revision"], 3)
        self.assertEqual(self.store.get(self.id)["entries"], [])
        with self.assertRaises(LibraryError) as conflict:
            self.store.mutate("PUT", self.id, {**body, "name": "Different"})
        self.assertEqual(conflict.exception.code, "request_conflict")

    def test_two_clients_can_not_overwrite_each_other(self):
        self.create()
        other = LibraryStore(self.root / "library")
        bodies = [self.edit([entry()], name=name) for name in ("PC", "Phone")]
        def save(pair):
            store, body = pair
            try:
                return store.mutate("PUT", self.id, body)[0]
            except LibraryError as error:
                return error.status
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            statuses = list(pool.map(save, zip((self.store, other), bodies)))
        self.assertEqual(sorted(statuses), [200, 409])
        self.assertEqual(self.store.get(self.id)["revision"], 2)

    def test_delete_retries_and_never_reuses_deleted_id(self):
        self.create([entry()])
        body = {"requestId": uid(), "expectedRevision": 1}
        result = self.store.mutate("DELETE", self.id, body)
        self.assertEqual(self.store.mutate("DELETE", self.id, body), result)
        self.assertEqual(self.store.list(), {"playlists": []})
        with self.assertRaises(LibraryError):
            self.store.get(self.id)
        self.create_body["requestId"] = uid()
        with self.assertRaises(LibraryError) as conflict:
            self.store.mutate("POST", None, self.create_body)
        self.assertEqual(conflict.exception.status, 409)

    def test_validation_leaves_previous_snapshot_unchanged(self):
        a = entry()
        self.create([a])
        for entries in ([a, a], [{**a, "track": {**a["track"], "stream_url": "secret"}}],
                        [{**a, "track": {**a["track"], "artworkUrl": "https://evil.test/a"}}],
                        [{**a, "track": {**a["track"], "durationMs": True}}]):
            with self.assertRaises(LibraryError):
                self.store.mutate("PUT", self.id, self.edit(entries))
        self.assertEqual(self.store.get(self.id)["revision"], 1)
        self.assertEqual(self.store.get(self.id)["trackCount"], 1)

    def test_quota_and_expired_retry_are_safe(self):
        self.create()
        with patch("mobile.backend.library_store.MAX_PLAYLISTS", 1):
            with self.assertRaises(LibraryError):
                self.store.mutate("POST", None, {**self.create_body, "id": uid(), "requestId": uid()})
        old = self.edit([])
        with patch("mobile.backend.library_store.MAX_RECEIPTS", 1):
            self.store.mutate("PUT", self.id, old)
            self.store.mutate("PUT", self.id, self.edit([], 2))
        with self.assertRaises(LibraryError) as conflict:
            self.store.mutate("PUT", self.id, old)
        self.assertEqual(conflict.exception.status, 409)
        self.assertEqual(self.store.get(self.id)["revision"], 3)

    def test_consistent_backup_and_schema_guard(self):
        self.create([entry()])
        backup_dir = self.root / "restored"
        backup_dir.mkdir()
        destination = backup_dir / "playlists.sqlite3"
        self.store.backup(destination)
        restored = LibraryStore(backup_dir)
        self.assertEqual(restored.get(self.id), self.store.get(self.id))
        with self.assertRaises(FileExistsError):
            self.store.backup(destination)
        import sqlite3
        # ``with sqlite3.connect(...)`` only wraps a transaction; the handle
        # itself is left open, and on Windows that keeps the file locked.
        with closing(sqlite3.connect(destination)) as db, db:
            db.execute("PRAGMA user_version=99")
        with self.assertRaises(RuntimeError):
            LibraryStore(backup_dir)


class TrackRowValidation(unittest.TestCase):
    def test_own_artwork_urls_are_accepted_over_plain_http(self):
        row = {"id": "0123456789abcdef", "title": "Song", "artist": "Artist",
               "album": "", "durationMs": 1000,
               "artworkUrl": "http://100.64.0.7:18080/v1/tracks/0123456789abcdef/artwork"}
        self.assertEqual(track_metadata(row)["artworkUrl"], row["artworkUrl"])
        for artwork in (
            "http://100.64.0.7:18080/v1/tracks/ffffffffffffffff/artwork",
            "https://music.example/v1/tracks/0123456789abcdef/audio",
            "https://music.example/v1/tracks/0123456789abcdef/artwork?x=1",
            "file:///etc/passwd",
        ):
            with self.subTest(artwork=artwork):
                with self.assertRaises(LibraryError):
                    track_metadata({**row, "artworkUrl": artwork})
        # The proxy deployment serves the API under /ember; its minted
        # URLs carry that prefix and must validate like any other.
        prefixed = "https://music.example/ember/v1/tracks/0123456789abcdef/artwork"
        self.assertEqual(track_metadata({**row, "artworkUrl": prefixed})["artworkUrl"], prefixed)


class LegacyPlaylistCompatibilityTests(unittest.TestCase):
    """Old provider-shaped rows must become local tracks or visible unavailable entries."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "library"
        self.store = LibraryStore(self.root)
        self.catalog = MappingCatalog([
            TrackEntry(
                id="0123456789abcdef", title="Matched", artist="Local Artist",
                album="Local Album", track_no=1, duration_ms=180000, size=1,
                format="flac", has_art=True, path="Local Artist/Local Album/01.flac",
            ),
        ])

    def create_empty(self):
        playlist_id = uid()
        self.store.mutate("POST", None, {
            "id": playlist_id, "requestId": uid(), "name": "Old playlist", "entries": [],
        })
        return playlist_id

    def test_compatibility_backup_failure_leaves_the_old_playlist_untouched(self):
        playlist_id = self.create_empty()
        entry_id = uid()
        old = legacy("dQw4w9WgXcQ", "Matched")
        self.insert_raw(playlist_id, [(entry_id, old)])

        def fail_backup(destination):
            raise OSError("read-only library")

        self.store.backup = fail_backup
        with self.assertRaises(RuntimeError) as error:
            self.store.get(playlist_id, self.catalog, "")
        self.assertIn("left unchanged", str(error.exception))
        with closing(sqlite3.connect(self.store.path)) as db:
            raw, unavailable = db.execute(
                "SELECT track, unavailable FROM entries WHERE playlist_id=?", (playlist_id,)
            ).fetchone()
        self.assertEqual(json.loads(raw), old)
        self.assertFalse(unavailable)

    def test_a_matcher_error_marks_only_that_entry_unavailable(self):
        playlist_id = self.create_empty()
        first, broken = uid(), uid()
        self.insert_raw(playlist_id, [
            (first, legacy("dQw4w9WgXcQ", "Matched")),
            (broken, legacy("aaaaaaaaaaa", "Boom")),
        ])

        class ExplodingCatalog(MappingCatalog):
            def match(self, row):
                if row.get("title") == "Boom":
                    raise TypeError("bad stored metadata")
                return super().match(row)

        saved = self.store.get(playlist_id, ExplodingCatalog(self.catalog.entries.values()), "")
        self.assertEqual(saved["entries"][0]["track"]["id"], "0123456789abcdef")
        self.assertFalse(saved["entries"][0].get("unavailable", False))
        self.assertTrue(saved["entries"][1]["unavailable"])

    def insert_raw(self, playlist_id, rows):
        with closing(sqlite3.connect(self.store.path)) as db, db:
            db.executemany(
                "INSERT INTO entries (playlist_id, id, position, track) VALUES (?, ?, ?, ?)",
                [(playlist_id, entry_id, position, json.dumps(track))
                 for position, (entry_id, track) in enumerate(rows)],
            )

    def test_old_ids_map_in_place_and_duplicate_occurrences_keep_their_order(self):
        playlist_id = self.create_empty()
        first, unmatched, duplicate = uid(), uid(), uid()
        matched = legacy("dQw4w9WgXcQ", "Matched")
        missing = legacy("aaaaaaaaaaa", "Missing")
        self.insert_raw(playlist_id, [
            (first, matched), (unmatched, missing), (duplicate, matched),
        ])

        saved = self.store.get(playlist_id, self.catalog, "https://music.example")
        self.assertEqual(saved["revision"], 1)
        self.assertEqual(saved["name"], "Old playlist")
        self.assertEqual([item["id"] for item in saved["entries"]], [first, unmatched, duplicate])
        self.assertEqual(saved["entries"][0]["track"]["id"], "0123456789abcdef")
        self.assertEqual(saved["entries"][2]["track"]["id"], "0123456789abcdef")
        self.assertEqual(saved["entries"][0]["track"]["source"], "local")
        self.assertEqual(saved["entries"][0]["track"]["artworkUrl"],
                         "https://music.example/v1/tracks/0123456789abcdef/artwork")
        self.assertEqual(saved["entries"][1]["track"]["id"], "aaaaaaaaaaa")
        self.assertTrue(saved["entries"][1]["unavailable"])
        self.assertIsNone(saved["entries"][1]["track"]["artworkUrl"])

        # The mapped rows are committed transactionally, without changing the
        # playlist revision or collapsing duplicate occurrences.
        with closing(sqlite3.connect(self.store.path)) as db:
            rows = db.execute(
                "SELECT id, track, unavailable FROM entries WHERE playlist_id=? ORDER BY position",
                (playlist_id,),
            ).fetchall()
        self.assertEqual([row[0] for row in rows], [first, unmatched, duplicate])
        self.assertEqual(json.loads(rows[0][1])["id"], "0123456789abcdef")
        self.assertEqual(json.loads(rows[2][1])["id"], "0123456789abcdef")
        self.assertFalse(rows[0][2])
        self.assertTrue(rows[1][2])
        self.assertEqual(json.loads(rows[1][1]), missing)

        backups = list(self.root.glob("playlists.compat.*.backup"))
        self.assertEqual(len(backups), 1)
        with closing(sqlite3.connect(backups[0])) as db:
            raw = db.execute(
                "SELECT track FROM entries WHERE playlist_id=? ORDER BY position", (playlist_id,)
            ).fetchall()
        self.assertEqual([json.loads(row[0]) for row in raw], [matched, missing, matched])

        # A second read is stable and does not take another backup.
        again = self.store.get(playlist_id, self.catalog, "https://music.example")
        self.assertEqual(again["entries"], saved["entries"])
        self.assertEqual(len(list(self.root.glob("playlists.compat.*.backup"))), 1)

    def test_unmatched_entry_survives_edits_and_is_never_silently_dropped(self):
        playlist_id = self.create_empty()
        matched_id, missing_id = uid(), uid()
        missing = legacy("aaaaaaaaaaa", "Missing")
        self.insert_raw(playlist_id, [
            (matched_id, legacy("dQw4w9WgXcQ", "Matched")), (missing_id, missing),
        ])
        saved = self.store.get(playlist_id, self.catalog, "https://music.example")

        # An edit from a client that has seen the playlist keeps the unavailable
        # occurrence and its original stored JSON.
        status, _ = self.store.mutate("PUT", playlist_id, {
            "requestId": uid(), "expectedRevision": 1, "name": "Renamed",
            "entries": saved["entries"],
        })
        self.assertEqual(status, 200)
        edited = self.store.get(playlist_id, self.catalog, "https://music.example")
        self.assertEqual(edited["name"], "Renamed")
        self.assertEqual([item["id"] for item in edited["entries"]], [matched_id, missing_id])
        self.assertTrue(edited["entries"][1]["unavailable"])
        with closing(sqlite3.connect(self.store.path)) as db:
            raw = db.execute(
                "SELECT track FROM entries WHERE playlist_id=? AND id=?",
                (playlist_id, missing_id),
            ).fetchone()[0]
        self.assertEqual(json.loads(raw), missing)

        # A stale editor that has not seen the legacy playlist cannot omit the
        # entry and erase it; it must reload first.
        other_id = self.create_empty()
        self.insert_raw(other_id, [(uid(), legacy("bbbbbbbbbbb", "Unknown"))])
        with self.assertRaises(LibraryError) as conflict:
            self.store.mutate("PUT", other_id, {
                "requestId": uid(), "expectedRevision": 1, "name": "Stale", "entries": [],
            })
        self.assertEqual(conflict.exception.code, "playlist_needs_migration")
        self.assertEqual(self.store.get(other_id)["trackCount"], 1)
        with closing(sqlite3.connect(self.store.path)) as db:
            raw = db.execute("SELECT track FROM entries WHERE playlist_id=?", (other_id,)).fetchone()[0]
        self.assertEqual(json.loads(raw)["id"], "bbbbbbbbbbb")

    def test_read_without_a_catalog_and_malformed_rows_stay_readable(self):
        playlist_id = self.create_empty()
        good_id, broken_id = uid(), uid()
        good = legacy("dQw4w9WgXcQ", "Matched")
        self.insert_raw(playlist_id, [(good_id, good), (broken_id, None)])
        with closing(sqlite3.connect(self.store.path)) as db, db:
            db.execute("UPDATE entries SET track='{' WHERE playlist_id=? AND id=?",
                       (playlist_id, broken_id))

        # No catalog means no rewrite, but the playlist still renders with the
        # old IDs marked unavailable rather than becoming unreadable.
        saved = self.store.get(playlist_id)
        self.assertEqual([item["id"] for item in saved["entries"]], [good_id, broken_id])
        self.assertTrue(all(item.get("unavailable") for item in saved["entries"]))
        self.assertEqual(saved["entries"][0]["track"]["id"], "dQw4w9WgXcQ")
        self.assertEqual(len(saved["entries"][1]["track"]["id"]), 16)
        self.assertEqual(list(self.root.glob("playlists.compat.*.backup")), [])

        saved = self.store.get(playlist_id, self.catalog, "https://music.example")
        self.assertFalse(saved["entries"][0].get("unavailable", False))
        self.assertEqual(saved["entries"][0]["track"]["id"], "0123456789abcdef")
        self.assertTrue(saved["entries"][1]["unavailable"])


class MappingCatalog:
    def __init__(self, entries):
        self.entries = {entry.title: entry for entry in entries}

    def match(self, row):
        if not isinstance(row, dict):
            return None
        return self.entries.get(row.get("title"))

    def get(self, track_id):
        return next(
            (entry for entry in self.entries.values() if entry.id == track_id), None
        )


def legacy(track_id, title):
    return {
        "id": track_id,
        "source": "youtube",
        "title": title,
        "artist": "Old Artist",
        "album": "Old Album",
        "durationMs": 200000,
        "artworkUrl": f"https://i.ytimg.com/vi/{track_id}/hqdefault.jpg",
    }


class SchemaUpgradeTests(unittest.TestCase):
    """A schema bump must upgrade existing data instead of refusing to start."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "library"
        self.store = LibraryStore(self.root)
        self.id = uid()
        self.store.mutate("POST", None, {"id": self.id, "requestId": uid(),
                                          "name": "GG", "entries": [entry()]})

    def version(self, path=None):
        with closing(sqlite3.connect(path or self.root / "playlists.sqlite3")) as db:
            return db.execute("PRAGMA user_version").fetchone()[0]

    def test_upgrade_applies_ordered_steps_and_keeps_a_pre_upgrade_backup(self):
        def add_notes(db):
            db.execute("ALTER TABLE playlists ADD COLUMN notes TEXT NOT NULL DEFAULT ''")
        steps = {2: (add_notes,), 3: ("CREATE TABLE radio_seeds (id TEXT PRIMARY KEY)",)}
        with patch("mobile.backend.library_store.SCHEMA_VERSION", 4), \
                patch("mobile.backend.library_store._MIGRATIONS", steps):
            upgraded = LibraryStore(self.root)
            self.assertEqual(self.version(), 4)
            self.assertEqual(upgraded.get(self.id)["trackCount"], 1)
            backups = list(self.root.glob("playlists.v2.*.backup"))
            self.assertEqual(len(backups), 1)
            self.assertEqual(self.version(backups[0]), 2)
            LibraryStore(self.root)
            self.assertEqual(len(list(self.root.glob("playlists.v*.backup"))), 1)
        with closing(sqlite3.connect(self.root / "playlists.sqlite3")) as db:
            self.assertIn("notes", [row[1] for row in db.execute("PRAGMA table_info(playlists)")])
            self.assertIn("radio_seeds", [row[0] for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")])

    def test_failed_step_rolls_back_and_a_fixed_retry_resumes(self):
        broken = {2: ("CREATE TABLE good (id TEXT)",), 3: ("CREATE TABLE bad (",)}
        with patch("mobile.backend.library_store.SCHEMA_VERSION", 4), \
                patch("mobile.backend.library_store._MIGRATIONS", broken):
            with self.assertRaises(RuntimeError) as error:
                LibraryStore(self.root)
        self.assertIn("version 3 to version 4", str(error.exception))
        self.assertEqual(self.version(), 3)
        self.assertEqual(self.store.get(self.id)["trackCount"], 1)
        with closing(sqlite3.connect(self.root / "playlists.sqlite3")) as db:
            tables = [row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        self.assertIn("good", tables)
        self.assertNotIn("bad", tables)
        with patch("mobile.backend.library_store.SCHEMA_VERSION", 4), \
                patch("mobile.backend.library_store._MIGRATIONS",
                      {3: ("CREATE TABLE bad (id TEXT)",)}):
            LibraryStore(self.root)
        self.assertEqual(self.version(), 4)

    def test_corrupt_database_is_refused_without_being_replaced(self):
        """An unreadable file must refuse the same way a newer schema does, not guess."""
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        directory = Path(temporary.name)
        payload = b"this is not a database\n" * 16
        (directory / "playlists.sqlite3").write_bytes(payload)
        with self.assertRaises(RuntimeError) as error:
            LibraryStore(directory)
        self.assertIn("backup", str(error.exception))
        self.assertEqual((directory / "playlists.sqlite3").read_bytes(), payload)

    def test_two_starts_at_once_both_open_the_library(self):
        """A worker booting during another's first startup must not fail on its DDL."""
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name) / "library"
        inside, release = threading.Event(), threading.Event()

        def hold_lock(db):
            # Hold the upgrade's write lock while the second start reads version 0.
            inside.set()
            release.wait(10)

        def boot(outcomes):
            try:
                outcomes.append(LibraryStore(root))
            except Exception as error:  # the failure itself is what this asserts on
                outcomes.append(error)

        outcomes = []
        with patch("mobile.backend.library_store._MIGRATIONS",
                   {0: _MIGRATIONS[0] + (hold_lock,), 1: _MIGRATIONS[1]}):
            first = threading.Thread(target=boot, args=(outcomes,))
            first.start()
            self.assertTrue(inside.wait(10))
            second = threading.Thread(target=boot, args=(outcomes,))
            second.start()
            time.sleep(0.5)  # the second start has read version 0 and is queued for the lock
            release.set()
            first.join(20)
            second.join(20)
        self.assertEqual([str(item) for item in outcomes if isinstance(item, Exception)], [])
        self.assertEqual(len(outcomes), 2)
        self.assertEqual(outcomes[0].list(), {"playlists": []})

    def test_missing_step_newer_and_unversioned_databases_are_refused(self):
        with patch("mobile.backend.library_store.SCHEMA_VERSION", 3), \
                patch("mobile.backend.library_store._MIGRATIONS", {}):
            with self.assertRaises(RuntimeError):
                LibraryStore(self.root)
        self.assertEqual(self.version(), 2)
        self.assertEqual(self.store.get(self.id)["trackCount"], 1)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        stranger = Path(temporary.name)
        with closing(sqlite3.connect(stranger / "playlists.sqlite3")) as db, db:
            db.execute("CREATE TABLE mystery (x)")
        with self.assertRaises(RuntimeError):
            LibraryStore(stranger)


class LibraryBackupTests(unittest.TestCase):
    def test_failed_backup_set_leaves_no_partial_restore(self):
        """A half-copied set restores as complete and silently drops the Last.fm session."""
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name) / "library"
        LibraryStore(root)
        with closing(sqlite3.connect(root / "lastfm.sqlite3")) as db, db:
            db.execute("CREATE TABLE account (id INTEGER PRIMARY KEY, session TEXT)")
        # The playlist database fails to copy after lastfm.sqlite3 was already written.
        (root / "playlists.sqlite3").write_bytes(b"not a database\n" * 64)
        destination = root / "backups" / "2026-11-26"
        with self.assertRaises(sqlite3.DatabaseError):
            backup_sqlite_databases(root, destination)
        self.assertEqual(list(destination.iterdir()), [])

    def test_failed_backup_leaves_no_partial_file_and_can_be_retried(self):
        """A copy that fails must not leave an empty file that reads as a valid library."""
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name) / "library"
        store = LibraryStore(root)
        # A torn or corrupt source fails the copy after the destination already exists.
        (root / "playlists.sqlite3").write_bytes(b"not a database\n" * 64)
        destination = root / "backups" / "playlists.sqlite3"
        destination.parent.mkdir()
        with self.assertRaises(sqlite3.DatabaseError):
            store.backup(destination)
        self.assertFalse(destination.exists())
        # The retry must fail for the source's reason, not because of our own debris.
        with self.assertRaises(sqlite3.DatabaseError):
            store.backup(destination)
        self.assertFalse(destination.exists())

    def test_backup_covers_every_database_in_the_library(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name) / "library"
        store = LibraryStore(root)
        playlist_id = uid()
        store.mutate("POST", None, {"id": playlist_id, "requestId": uid(),
                                     "name": "GG", "entries": [entry()]})
        with closing(sqlite3.connect(root / "lastfm.sqlite3")) as db, db:
            db.execute("CREATE TABLE account (id INTEGER PRIMARY KEY, session TEXT)")
            db.execute("INSERT INTO account VALUES (1, 'session-key')")
        (root / "playlists.v0.example.backup").write_text("not a database")
        destination = root / "backups" / "2026-11-23"
        written = backup_sqlite_databases(root, destination)
        self.assertEqual(sorted(path.name for path in written),
                         ["lastfm.sqlite3", "playlists.sqlite3"])
        with closing(sqlite3.connect(destination / "lastfm.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT session FROM account").fetchone()[0], "session-key")
        self.assertEqual(LibraryStore(destination).get(playlist_id)["trackCount"], 1)
        with self.assertRaises(FileExistsError):
            backup_sqlite_databases(root, destination)



class PlaylistCoverTests(LibraryTests):
    def test_covers_live_beside_the_database_and_leave_no_orphans(self):
        self.create([])
        path = self.store.cover_path(self.id)
        self.assertFalse(path.exists())
        self.assertIsNone(self.store.get(self.id, None, "https://example.test")["coverUrl"])
        self.store.set_cover(self.id, b"jpeg-bytes")
        self.assertTrue(path.is_file())
        self.assertTrue(self.store.has_cover(self.id))
        url = self.store.cover_url(self.id, "https://example.test/ember")
        self.assertIn(f"/v1/library/playlists/{self.id}/cover?v=", url)
        # A replaced cover changes the versioned URL.
        self.store.set_cover(self.id, b"newer-jpeg-bytes")
        self.assertNotEqual(url, self.store.cover_url(self.id, "https://example.test/ember"))
        self.assertEqual(
            self.store.get(self.id, None, "https://example.test/ember")["coverUrl"].split("?")[0],
            url.split("?")[0])
        self.store.remove_cover(self.id)
        self.assertFalse(self.store.has_cover(self.id))
        self.assertIsNone(self.store.get(self.id, None, "https://example.test/ember")["coverUrl"])
        # Deleting the playlist leaves no cover file behind.
        self.store.set_cover(self.id, b"jpeg-bytes")
        self.store.mutate("DELETE", self.id, {"requestId": uid(), "expectedRevision": 1})
        self.assertFalse(path.exists())
