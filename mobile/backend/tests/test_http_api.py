"""Focused tests for the Ember mobile HTTP API (no network access)."""
from __future__ import annotations

import dataclasses
import http.client
import json
import os
import sqlite3
import tempfile
import threading
import unittest
import urllib.parse
import uuid
from pathlib import Path
from unittest.mock import patch

from mobile.backend.config import Settings
from mobile.backend.http_api import (
    RateLimiter,
    create_server,
    playlist_recommendation_candidates,
    playlist_seeds,
)
from mobile.backend.library_catalog import TrackEntry
from mobile.backend.library_store import LibraryError

TOKEN = "test-token-that-is-long-enough-1234"
TRACK = {
    "id": "0123456789abcdef",
    "title": "Test Song",
    "artist": "Test Artist",
    "album": "Test Album",
    "durationMs": 213000,
    "artworkUrl": "https://example.com/art.jpg",
}


class FakeCatalog:
    """The local catalog: one canned entry for search, echo rows for matches."""

    def __init__(self, directory: Path):
        self.directory = directory
        self.searches = []
        self.matched = []
        self.error = None
        self.entries = [
            TrackEntry(
                id="0123456789abcdef",
                title="Test Song",
                artist="Test Artist",
                album="Test Album",
                track_no=1,
                duration_ms=213000,
                size=1234,
                format="flac",
                has_art=True,
                path="Test Artist/Test Album/01 - Test Song.flac",
            )
        ]

    def all(self):
        return list(self.entries)

    def get(self, track_id):
        return next(
            (entry for entry in self.entries if entry.id == track_id), None
        )

    def search(self, query, limit=50):
        self.searches.append((query, limit))
        if self.error:
            raise self.error
        return list(self.entries)[:limit]

    def match(self, row):
        self.matched.append(dict(row))
        if self.error:
            raise self.error
        index = len(self.matched) - 1
        return TrackEntry(
            id=f"{index:016x}",
            title=str(row.get("title") or ""),
            artist=str(row.get("artist") or ""),
            album="",
            track_no=None,
            duration_ms=180000 + index,
            size=1,
            format="flac",
            has_art=False,
            path=f"{index:016x}.flac",
        )


class FakeLyrics:
    def __init__(self):
        self.calls = []
        self.error = None

    def lookup(self, track_id, title, artist, album, duration_ms):
        self.calls.append((track_id, title, artist, album, duration_ms))
        if self.error:
            raise self.error
        return {
            "trackId": track_id,
            "source": "lrclib",
            "kind": "plain",
            "lines": [{"text": "Hello", "startMs": None, "endMs": None, "words": []}],
        }


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        self.catalog = FakeCatalog(root)
        self.lyrics = FakeLyrics()
        settings = Settings(
            token=TOKEN,
            library_dir=root / "library",
            rate_limit_per_minute=1000,
        )
        self.server = create_server(
            settings,
            address=("127.0.0.1", 0),
            lyrics=self.lyrics,
            local_library=self.catalog,
        )
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop)
        self.port = self.server.server_address[1]

    def _stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)

    def request(self, path, token=TOKEN, method="GET", body=None, extra_headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        headers = {}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        if body is not None:
            body = json.dumps(body)
            headers["Content-Type"] = "application/json"
        headers.update(extra_headers or {})
        try:
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            return response.status, response.getheader("Content-Type"), response.read()
        finally:
            connection.close()

    def error_body(self, body):
        payload = json.loads(body)
        return payload["error"]["code"], payload["error"]["message"]

    def test_health_requires_a_valid_key(self):
        status, content_type, body = self.request("/v1/health")
        self.assertEqual(status, 200)
        self.assertIn("application/json", content_type)
        self.assertEqual(json.loads(body)["status"], "ok")

        for token in (None, "wrong-key", TOKEN + "x"):
            status, content_type, body = self.request("/v1/health", token=token)
            self.assertEqual(status, 401)
            self.assertEqual(self.error_body(body)[0], "unauthorized")

    def test_failed_sign_ins_cannot_spend_the_owners_rate_budget(self):
        self.server.limiter = RateLimiter(3, window=60)
        for _ in range(10):
            self.assertEqual(self.request("/v1/health", token="wrong-key")[0], 401)
        status, _, body = self.request("/v1/health", token="wrong-key")
        self.assertEqual(status, 429)
        self.assertEqual(self.error_body(body)[0], "rate_limited")
        for _ in range(3):
            self.assertEqual(self.request("/v1/health")[0], 200)
        self.assertEqual(self.request("/v1/health")[0], 429)

    def test_playback_sync_keeps_its_own_rate_budget(self):
        # A device heartbeats every 1.5 s and asks for the roster on the
        # side. That traffic must not spend the budget the owner spends on
        # library reads, Last.fm calls and uploads.
        self.server.limiter = RateLimiter(2, window=60)
        self.server.playback_limiter = RateLimiter(1, window=60)
        body = {
            "device": {"id": "a" * 32, "name": "Desk", "kind": "desktop"},
            "playing": False,
            "volume": 0.5,
            "positionMs": 0,
            "claim": False,
        }
        # The first heartbeat spends the playback budget...
        self.assertEqual(self.request("/v1/playback/heartbeat", method="POST", body=body)[0], 200)
        # ...and the owner's own budget is untouched, so a library read still
        # gets through.
        self.assertEqual(self.request("/v1/health")[0], 200)
        # A second heartbeat is over the playback budget and is refused, but
        # the owner's budget is still untouched: the refusal did not spend it.
        self.assertEqual(self.request("/v1/playback/heartbeat", method="POST", body=body)[0], 429)
        self.assertEqual(self.request("/v1/health")[0], 200)

    def test_the_revision_poll_keeps_its_own_rate_budget(self):
        # Clients poll the revision token while the library is open. That
        # tiny read must not spend the budget the owner spends on library
        # reads, audio and uploads -- and the owner's traffic must not
        # starve the poll either.
        self.server.limiter = RateLimiter(2, window=60)
        self.server.revision_limiter = RateLimiter(2, window=60)
        self.assertEqual(self.request("/v1/library/revision")[0], 200)
        # The owner's budget is untouched by the poll.
        self.assertEqual(self.request("/v1/health")[0], 200)
        self.assertEqual(self.request("/v1/health")[0], 200)
        # ...and is now spent, while the poll still has its own allowance.
        self.assertEqual(self.request("/v1/health")[0], 429)
        self.assertEqual(self.request("/v1/library/revision")[0], 200)
        self.assertEqual(self.request("/v1/library/revision")[0], 429)

    def test_forwarded_for_is_trusted_only_from_a_trusted_proxy(self):
        self.server.limiter = RateLimiter(1, window=60)
        headers = {"X-Forwarded-For": "203.0.113.7, 198.51.100.1"}
        self.assertEqual(self.request("/v1/health", extra_headers=headers)[0], 200)
        self.assertEqual(self.request("/v1/health", extra_headers=headers)[0], 429)
        self.assertEqual(self.request("/v1/health", extra_headers={"X-Forwarded-For": "192.0.2.9"})[0], 429)

        trusted = dataclasses.replace(self.server.settings, trusted_proxies=frozenset({"127.0.0.1"}))
        self.server.settings = trusted
        self.server.limiter = RateLimiter(1, window=60)
        self.assertEqual(self.request("/v1/health", extra_headers=headers)[0], 200)
        self.assertEqual(self.request("/v1/health", extra_headers=headers)[0], 429)
        other = {"X-Forwarded-For": "203.0.113.8, 198.51.100.2"}
        self.assertEqual(self.request("/v1/health", extra_headers=other)[0], 200)

    def test_forwarded_for_must_parse_as_an_address_to_be_believed(self):
        trusted = dataclasses.replace(self.server.settings, trusted_proxies=frozenset({"127.0.0.1"}))
        self.server.settings = trusted

        # A proxy that appends a port must not give each connection its own bucket.
        self.server.limiter = RateLimiter(1, window=60)
        self.assertEqual(self.request("/v1/health", extra_headers={"X-Forwarded-For": "203.0.113.7:51234"})[0], 200)
        self.assertEqual(self.request("/v1/health", extra_headers={"X-Forwarded-For": "203.0.113.7:51235"})[0], 429)

        # A bracketed IPv6 literal with a port is the same caller as the bare address.
        self.server.limiter = RateLimiter(1, window=60)
        self.assertEqual(self.request("/v1/health", extra_headers={"X-Forwarded-For": "[2001:db8::1]:443"})[0], 200)
        self.assertEqual(self.request("/v1/health", extra_headers={"X-Forwarded-For": "2001:db8::1"})[0], 429)

        # Junk falls back to the socket peer, so it cannot mint a fresh bucket, and a
        # valid address to its left must not be believed either.
        self.server.limiter = RateLimiter(1, window=60)
        self.assertEqual(self.request("/v1/health", extra_headers={"X-Forwarded-For": "198.51.100.9, not-an-address"})[0], 200)
        self.assertEqual(self.request("/v1/health", extra_headers={"X-Forwarded-For": "192.0.2.4, also-junk"})[0], 429)

    def test_a_get_with_a_body_closes_the_connection(self):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            connection.request("GET", "/v1/health", body=b"GET /v1/health HTTP/1.1\r\n\r\n",
                               headers={"Authorization": f"Bearer {TOKEN}"})
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            self.assertEqual(response.getheader("Connection"), "close")
            response.read()
        finally:
            connection.close()

    def test_health_reports_the_library_size(self):
        status, _, body = self.request("/v1/health")
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["version"], "0.7.0")
        self.assertEqual(payload["library_tracks"], 1)

    def test_health_reports_the_build_commit(self):
        with patch.dict(os.environ, {"EMBER_GIT_COMMIT": "bc01946"}):
            status, _, body = self.request("/v1/health")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["commit"], "bc01946")

        # An image built without the argument must still answer, and say so.
        unstamped = {k: v for k, v in os.environ.items() if k != "EMBER_GIT_COMMIT"}
        with patch.dict(os.environ, unstamped, clear=True):
            status, _, body = self.request("/v1/health")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["commit"], "unknown")

    def test_malformed_authorization_is_rejected(self):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            connection.request("GET", "/v1/health", headers={"Authorization": TOKEN})
            response = connection.getresponse()
            self.assertEqual(response.status, 401)
            response.read()
        finally:
            connection.close()

    def test_search_returns_bounded_tracks(self):
        status, _, body = self.request("/v1/search?q=tycho+awake")
        self.assertEqual(status, 200)
        payload = json.loads(body)
        (row,) = payload["tracks"]
        self.assertEqual(
            set(row), {"id", "title", "artist", "album", "durationMs", "artworkUrl",
                 "gainDb", "peak", "albumGainDb", "albumPeak"}
        )
        self.assertEqual(row["id"], "0123456789abcdef")
        self.assertEqual(row["title"], "Test Song")
        self.assertTrue(
            row["artworkUrl"].endswith("/v1/tracks/0123456789abcdef/artwork")
        )
        self.assertEqual(self.catalog.searches, [("tycho awake", 20)])

    def test_search_limit_is_clamped(self):
        status, _, _ = self.request("/v1/search?q=music&limit=999")
        self.assertEqual(status, 200)
        status, _, _ = self.request("/v1/search?q=music&limit=-4")
        self.assertEqual(status, 200)
        self.assertEqual(self.catalog.searches, [("music", 25), ("music", 1)])

    def test_search_rejects_bad_parameters_without_touching_the_catalog(self):
        for path, code in (
            ("/v1/search", "invalid_query"),
            ("/v1/search?q=", "invalid_query"),
            ("/v1/search?q=" + "a" * 201, "invalid_query"),
            ("/v1/search?q=music&limit=abc", "invalid_limit"),
        ):
            status, _, body = self.request(path)
            self.assertEqual(status, 400, path)
            self.assertEqual(self.error_body(body)[0], code)
        self.assertEqual(self.catalog.searches, [])

    def test_oversized_raw_query_is_rejected(self):
        status, _, body = self.request("/v1/search?q=" + "a" * 600)
        self.assertEqual(status, 400)
        self.assertEqual(self.error_body(body)[0], "invalid_query")

    def test_internal_errors_do_not_leak_details(self):
        self.catalog.error = RuntimeError(f"secret {TOKEN} at /private/server/path")
        status, _, body = self.request("/v1/search?q=music")
        self.assertEqual(status, 500)
        code, message = self.error_body(body)
        self.assertEqual(code, "internal_error")
        self.assertNotIn(TOKEN, message)
        self.assertNotIn("private", message)
        self.assertNotIn("RuntimeError", message)

    def test_public_ember_prefix_is_accepted(self):
        status, _, body = self.request("/ember/v1/health")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["version"], "0.7.0")

    def test_lyrics_route_is_authenticated_and_bounded(self):
        path = "/v1/tracks/0123456789abcdef/lyrics?title=Song&artist=Artist&album=Album&durationMs=213000"
        status, _, body = self.request(path)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["kind"], "plain")
        self.assertEqual(self.lyrics.calls[-1], ("0123456789abcdef", "Song", "Artist", "Album", 213000))

        status, _, _ = self.request(path, token=None)
        self.assertEqual(status, 401)
        status, _, body = self.request("/v1/tracks/0123456789abcdef/lyrics?title=Song")
        self.assertEqual(status, 400)
        self.assertEqual(self.error_body(body)[0], "invalid_lyrics")

    def test_unknown_routes_and_methods(self):
        status, _, body = self.request("/v1/nope")
        self.assertEqual(status, 404)
        self.assertEqual(self.error_body(body)[0], "not_found")

        status, _, body = self.request("/v1/search?q=music", method="POST")
        self.assertEqual(status, 405)
        self.assertEqual(self.error_body(body)[0], "method_not_allowed")

    def library_create_body(self):
        return {"id": str(uuid.uuid4()), "requestId": str(uuid.uuid4()),
                "name": "GG", "entries": []}

    def test_library_lifecycle_through_prefixed_and_direct_routes(self):
        body = self.library_create_body()
        base = "/v1/library/playlists"
        path = base + "/" + body["id"]
        status, _, raw = self.request("/ember" + base, method="POST", body=body)
        self.assertEqual(status, 201)
        self.assertEqual(json.loads(raw)["revision"], 1)
        self.assertEqual(self.request(base, method="POST", body=body)[0], 201)
        track = {**TRACK, "artworkUrl": "https://music.example/v1/tracks/0123456789abcdef/artwork"}
        entries = [{"id": str(uuid.uuid4()), "track": track} for _ in range(2)]
        edit = {"requestId": str(uuid.uuid4()), "expectedRevision": 1,
                "name": "GG renamed", "entries": entries}
        self.assertEqual(self.request(path, method="PUT", body=edit)[0], 200)
        self.assertEqual(self.request(path, method="PUT", body=edit)[0], 200)
        stale = {**edit, "requestId": str(uuid.uuid4()), "entries": []}
        self.assertEqual(self.request(path, method="PUT", body=stale)[0], 409)
        saved = json.loads(self.request("/ember" + path)[2])
        self.assertEqual(saved["revision"], 2)
        self.assertEqual([item["id"] for item in saved["entries"]], [item["id"] for item in entries])
        listing = json.loads(self.request(base)[2])
        self.assertEqual(listing["playlists"][0]["trackCount"], 2)
        delete = {"requestId": str(uuid.uuid4()), "expectedRevision": 2}
        self.assertEqual(self.request(path, method="DELETE", body=delete)[0], 200)
        self.assertEqual(self.request(path, method="DELETE", body=delete)[0], 200)
        self.assertEqual(self.request(path)[0], 404)
        self.assertEqual(json.loads(self.request(base)[2]), {"playlists": []})
        self.assertEqual(self.catalog.searches, [])

    def test_legacy_playlist_route_maps_old_ids_and_marks_unmatched_rows(self):
        body = self.library_create_body()
        playlist_id = body["id"]
        self.assertEqual(
            self.request("/v1/library/playlists", method="POST", body=body)[0], 201
        )
        entry_id, missing_id = str(uuid.uuid4()), str(uuid.uuid4())
        legacy_track = {
            "id": "dQw4w9WgXcQ", "source": "youtube", "title": "Old Song",
            "artist": "Old Artist", "album": "Old Album", "durationMs": 200000,
            "artworkUrl": "https://i.ytimg.com/vi/dQw4w9WgXcQ/hqdefault.jpg",
        }
        missing_track = {**legacy_track, "id": "aaaaaaaaaaa", "title": "Missing Song",
                         "artist": "Missing Artist"}
        original_match = self.catalog.match
        self.catalog.match = lambda row: (
            None if row.get("title") == "Missing Song" else original_match(row)
        )
        with sqlite3.connect(self.server.library.path) as db:
            db.executemany(
                "INSERT INTO entries (playlist_id, id, position, track) VALUES (?, ?, ?, ?)",
                [(playlist_id, entry_id, 0, json.dumps(legacy_track)),
                 (playlist_id, missing_id, 1, json.dumps(missing_track))],
            )
        status, _, raw = self.request(f"/v1/library/playlists/{playlist_id}")
        self.assertEqual(status, 200)
        saved = json.loads(raw)
        self.assertEqual(saved["revision"], 1)
        self.assertEqual(saved["entries"][0]["id"], entry_id)
        matched_id = saved["entries"][0]["track"]["id"]
        self.assertRegex(matched_id, r"^[0-9a-f]{16}$")
        # The fake catalog has no embedded art, so no provider artwork leaks through.
        self.assertIsNone(saved["entries"][0]["track"]["artworkUrl"])
        self.assertNotIn("unavailable", saved["entries"][0])
        self.assertEqual(saved["entries"][1]["id"], missing_id)
        self.assertTrue(saved["entries"][1]["unavailable"])
        self.assertEqual(saved["entries"][1]["track"]["id"], "aaaaaaaaaaa")
        self.assertIsNone(saved["entries"][1]["track"]["artworkUrl"])

    def test_library_revision_tracks_playlist_and_catalog_changes(self):
        path = "/v1/library/revision"
        self.assertEqual(self.request(path, token=None)[0], 401)
        status, _, raw = self.request("/ember" + path)
        self.assertEqual(status, 200)
        first = json.loads(raw)["revision"]
        self.assertTrue(first)
        # Polling the same state returns the same opaque token.
        self.assertEqual(json.loads(self.request(path)[2])["revision"], first)
        created = self.create_library_playlist(1)
        second = json.loads(self.request(path)[2])["revision"]
        self.assertNotEqual(second, first)
        edit = {
            "requestId": str(uuid.uuid4()),
            "expectedRevision": 1,
            "name": "Renamed",
            "entries": [],
        }
        self.assertEqual(self.request("/v1/library/playlists/" + created["id"],
                                      method="PUT", body=edit)[0], 200)
        self.assertNotEqual(json.loads(self.request(path)[2])["revision"], second)

    def test_all_library_routes_require_auth_before_reading_body(self):
        body = self.library_create_body()
        base = "/v1/library/playlists"
        path = base + "/" + body["id"]
        for method, route in [("GET", base), ("GET", path), ("POST", base), ("PUT", path), ("DELETE", path)]:
            self.assertEqual(self.request(route, token=None, method=method)[0], 401)
        self.assertEqual(self.server.library.list(), {"playlists": []})

    def test_library_rejects_invalid_bodies_and_methods(self):
        base = "/v1/library/playlists"
        self.assertEqual(self.request(base, method="PATCH")[0], 405)
        self.assertEqual(self.request(base, method="POST", body={})[0], 400)
        self.assertEqual(self.request(base, method="POST", body=self.library_create_body(),
                                      extra_headers={"Content-Type": "text/plain"})[0], 415)
        self.assertEqual(self.request(base, method="POST", extra_headers={
            "Content-Length": str(8 * 1024 * 1024 + 1), "Content-Type": "application/json"})[0], 413)
        self.assertEqual(self.request(base, method="POST", extra_headers={"Transfer-Encoding": "chunked"})[0], 400)
        self.assertEqual(self.request(base, method="POST", body=[])[0], 400)
        self.assertEqual(self.request(base, method="POST", body=float("nan"))[0], 400)

    def playlist_tracks(self, count):
        return [
            {
                "id": f"{index:016x}",
                "title": f"Seed {index}",
                "artist": f"Artist {index}",
                "album": "",
                "durationMs": 1000,
                "artworkUrl": None,
            }
            for index in range(count)
        ]

    def create_library_playlist(self, count):
        entries = [
            {"id": str(uuid.uuid4()), "track": track}
            for track in self.playlist_tracks(count)
        ]
        body = {
            "id": str(uuid.uuid4()),
            "requestId": str(uuid.uuid4()),
            "name": "Seeds",
            "entries": entries,
        }
        status, _, raw = self.request("/v1/library/playlists", method="POST", body=body)
        self.assertEqual(status, 201)
        return json.loads(raw)

    def test_playlist_recommendations_sample_the_playlist_and_resolve_through_radio(self):
        playlist = self.create_library_playlist(10)
        seeds = []

        def call(method, **params):
            seeds.append((method, params["track"], params["artist"], params["limit"]))
            return {
                "similartracks": {
                    "track": [
                        {"name": params["track"], "artist": {"name": params["artist"]}},
                        {"name": "Suggested " + params["track"], "artist": {"name": "Someone"}},
                    ]
                }
            }

        self.server.lastfm.key = "test-key"
        self.server.lastfm.call = call
        status, _, raw = self.request(
            f"/v1/library/playlists/{playlist['id']}/recommendations", method="POST"
        )
        self.assertEqual(status, 200)
        self.assertEqual(
            # Sorted: the seed queries run concurrently, so their capture
            # order is a thread race; the spread positions are the point.
            sorted(seed[1] for seed in seeds),
            ["Seed 0", "Seed 2", "Seed 4", "Seed 6", "Seed 8"],
        )
        self.assertTrue(all(seed[0] == "track.getSimilar" and seed[3] == 12 for seed in seeds))
        tracks = json.loads(raw)["tracks"]
        self.assertEqual(
            [track["title"] for track in tracks],
            [f"Suggested Seed {index}" for index in (0, 2, 4, 6, 8)],
        )
        self.assertEqual(
            set(tracks[0]), {"id", "title", "artist", "album", "durationMs", "artworkUrl",
                 "gainDb", "peak", "albumGainDb", "albumPeak"}
        )
        self.assertEqual(
            [row["title"] for row in self.catalog.matched],
            [f"Suggested Seed {index}" for index in (0, 2, 4, 6, 8)],
        )

    def test_playlist_recommendations_keep_suggestions_the_library_does_not_hold(self):
        playlist = self.create_library_playlist(2)
        self.server.lastfm.key = "test-key"
        self.server.lastfm.call = lambda method, **params: {
            "similartracks": {
                "track": [
                    {"name": "Held " + params["track"], "artist": {"name": params["artist"]}},
                    {"name": "Missing " + params["track"], "artist": {"name": "Nobody"}},
                ]
            }
        }
        original_match = self.server.local.match

        def decline_missing(row):
            if str(row.get("title") or "").startswith("Missing"):
                self.catalog.matched.append(dict(row))
                return None
            return original_match(row)

        self.server.local.match = decline_missing
        status, _, raw = self.request(
            f"/v1/library/playlists/{playlist['id']}/recommendations", method="POST"
        )
        self.assertEqual(status, 200)
        tracks = json.loads(raw)["tracks"]
        self.assertEqual(len(tracks), 4)
        # Suggestions the library holds keep the full library shape; the rest
        # travel as remote rows the desktop can fetch on demand.
        held = [track for track in tracks if track.get("source") != "remote"]
        self.assertEqual(
            [track["title"] for track in held], ["Held Seed 0", "Held Seed 1"]
        )
        remote = [track for track in tracks if track.get("source") == "remote"]
        self.assertEqual(
            [track["title"] for track in remote], ["Missing Seed 0", "Missing Seed 1"]
        )
        for row in remote:
            self.assertEqual(
                set(row),
                {"id", "title", "artist", "album", "durationMs", "artworkUrl", "source"},
            )
            # No recording id, so no playlist can ever store the row before
            # the desktop has downloaded it.
            self.assertEqual(row["id"], "")
            self.assertEqual(row["artist"], "Nobody")
            self.assertEqual(row["durationMs"], 0)

    def test_playlist_recommendations_require_auth_and_post(self):
        playlist = self.create_library_playlist(1)
        path = f"/v1/library/playlists/{playlist['id']}/recommendations"
        self.assertEqual(self.request(path, token=None, method="POST")[0], 401)
        self.assertEqual(self.request(path, method="GET")[0], 405)
        missing = str(uuid.uuid4())
        self.assertEqual(
            self.request(f"/v1/library/playlists/{missing}/recommendations", method="POST")[0], 404
        )

    def test_playlist_recommendations_need_seeds_before_spending_a_job(self):
        playlist = self.create_library_playlist(0)
        calls = []
        self.server.lastfm.call = lambda method, **params: calls.append(method) or {}
        status, _, raw = self.request(
            f"/v1/library/playlists/{playlist['id']}/recommendations", method="POST"
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw), {"tracks": []})
        self.assertEqual(calls, [])
        self.assertEqual(self.catalog.matched, [])

    def test_playlist_recommendations_report_lastfm_errors_and_release_the_job(self):
        playlist = self.create_library_playlist(2)

        def unavailable(method, **params):
            raise LibraryError(
                502, "lastfm_unavailable", "Last.fm could not complete this request. Retry shortly."
            )

        self.server.lastfm.key = "test-key"
        self.server.lastfm.call = unavailable
        status, _, raw = self.request(
            f"/v1/library/playlists/{playlist['id']}/recommendations", method="POST"
        )
        self.assertEqual(status, 502)
        self.assertEqual(self.error_body(raw)[0], "lastfm_unavailable")
        slots = [
            self.server.jobs.acquire(blocking=False)
            for _ in range(max(1, self.server.settings.max_concurrent_jobs))
        ]
        self.assertTrue(all(slots), "a failed request must release its job slot")
        for _ in slots:
            self.server.jobs.release()
        self.assertEqual(self.catalog.matched, [])

    def test_library_responses_are_not_cacheable(self):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            connection.request("GET", "/v1/library/playlists", headers={"Authorization": "Bearer " + TOKEN})
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            self.assertEqual(response.getheader("Cache-Control"), "no-store")
            response.read()
        finally:
            connection.close()


class PlaylistRecommendationTests(unittest.TestCase):
    def test_seeds_are_spread_deduplicated_and_bounded(self):
        entries = [
            {"id": str(index), "track": {"title": f"Song {index}", "artist": f"Artist {index}"}}
            for index in range(9)
        ]
        entries.append({"id": "duplicate", "track": {"title": " song 0 ", "artist": "ARTIST 0"}})
        entries.append({"id": "broken", "track": {"title": "", "artist": 5}})
        self.assertEqual(
            [seed["title"] for seed in playlist_seeds(entries)],
            ["Song 0", "Song 1", "Song 3", "Song 5", "Song 7"],
        )
        self.assertEqual(playlist_seeds([]), [])
        self.assertEqual(playlist_seeds(None), [])

    def test_merge_interleaves_and_drops_playlist_tracks(self):
        merged = playlist_recommendation_candidates(
            [
                [
                    {"title": "Taken", "artist": "Existing"},
                    {"title": "One", "artist": "A"},
                ],
                [
                    {"title": "Two", "artist": "B"},
                    {"title": "one", "artist": "a"},
                ],
            ],
            [{"id": "x", "track": {"title": "taken", "artist": "  existing "}}],
        )
        self.assertEqual(
            merged,
            [{"title": "Two", "artist": "B"}, {"title": "One", "artist": "A"}],
        )
        many = [[{"title": f"Song {index}", "artist": "Artist"} for index in range(20)]]
        self.assertEqual(len(playlist_recommendation_candidates(many, [])), 15)

class PlaylistCoverTests(ApiTests):
    """A playlist cover is set by its owner and fetched like a picture."""

    JPEG = b"\xff\xd8\xff\xe0fake-jpeg-bytes\xff\xd9"

    def raw_request(self, path, method, body=None, token=TOKEN):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        headers = {"Content-Type": "application/octet-stream"}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        try:
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            return response.status, response.getheader("Content-Type"), response.read()
        finally:
            connection.close()

    def make_playlist(self):
        body = self.library_create_body()
        self.assertEqual(self.request("/v1/library/playlists", method="POST", body=body)[0], 201)
        return body["id"]

    def test_covers_round_trip_publicly_and_replace_cleanly(self):
        playlist_id = self.make_playlist()
        path = f"/v1/library/playlists/{playlist_id}/cover"
        with unittest.mock.patch("mobile.backend.http_api.normalize_cover", lambda data: self.JPEG):
            status, _, raw = self.raw_request(path, "PUT", b"anything-image-like")
        self.assertEqual(status, 200)
        cover_url = json.loads(raw)["coverUrl"]
        self.assertIn(f"/v1/library/playlists/{playlist_id}/cover?v=", cover_url)
        # The list carries the minted URL, and fetching it needs no key.
        listed = json.loads(self.request("/v1/library/playlists")[2])["playlists"]
        self.assertIn(cover_url, [row.get("coverUrl") for row in listed])
        status, content_type, raw = self.raw_request(path, "GET", token=None)
        self.assertEqual(status, 200)
        self.assertEqual(content_type, "image/jpeg")
        self.assertEqual(raw, self.JPEG)
        # Replacing bumps the version so no client caches the old picture.
        with unittest.mock.patch("mobile.backend.http_api.normalize_cover", lambda data: self.JPEG + b"-new"):
            _, _, raw = self.raw_request(path, "PUT", b"another-image")
        replaced = json.loads(raw)["coverUrl"]
        self.assertNotEqual(cover_url, replaced)
        self.assertEqual(self.raw_request(path, "GET")[2], self.JPEG + b"-new")
        # Removal takes the row back to no cover and the file with it.
        self.assertEqual(self.raw_request(path, "DELETE")[0], 200)
        self.assertIsNone(json.loads(self.request(f"/v1/library/playlists/{playlist_id}")[2])["coverUrl"])
        self.assertEqual(self.raw_request(path, "GET")[0], 404)

    def test_cover_routes_stay_owner_only_and_bounded(self):
        playlist_id = self.make_playlist()
        path = f"/v1/library/playlists/{playlist_id}/cover"
        for method in ("PUT", "DELETE"):
            self.assertEqual(self.raw_request(path, method, b"x", token=None)[0], 401)
            self.assertEqual(self.raw_request(path, method, b"x", token="wrong")[0], 401)
        self.assertEqual(self.raw_request(path, "POST", b"x")[0], 405)
        # An upload that does not decode as an image is refused.
        with unittest.mock.patch("mobile.backend.http_api.normalize_cover", lambda data: None):
            status, _, raw = self.raw_request(path, "PUT", b"not-an-image")
        self.assertEqual(status, 400)
        self.assertEqual(self.error_body(raw)[0], "invalid_image")
        self.assertIsNone(json.loads(self.request(f"/v1/library/playlists/{playlist_id}")[2])["coverUrl"])


class RateLimiterTests(unittest.TestCase):
    def test_limits_each_client_independently(self):
        limiter = RateLimiter(2, window=60)
        self.assertTrue(limiter.allow("one"))
        self.assertTrue(limiter.allow("one"))
        self.assertFalse(limiter.allow("one"))
        self.assertTrue(limiter.allow("two"))


class CorsTests(unittest.TestCase):
    """The Discord client reads the playback roster from a web origin."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        settings = Settings(
            token=TOKEN,
            library_dir=Path(self.temporary.name) / "library",
            cors_origins=frozenset({"https://discord.com"}),
        )
        self.server = create_server(settings, address=("127.0.0.1", 0))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop)
        self.port = self.server.server_address[1]

    def _stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)

    def call(self, path, method="GET", origin=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        sent = {"Authorization": f"Bearer {TOKEN}"}
        if origin:
            sent["Origin"] = origin
        sent.update(headers or {})
        try:
            connection.request(method, path, headers=sent)
            response = connection.getresponse()
            return response.status, response, response.read()
        finally:
            connection.close()

    def test_an_allowed_origin_reads_the_playback_roster(self):
        status, response, body = self.call("/v1/playback/devices", origin="https://discord.com")
        self.assertEqual(status, 200)
        self.assertEqual(response.getheader("Access-Control-Allow-Origin"), "https://discord.com")
        self.assertEqual(response.getheader("Vary"), "Origin")
        self.assertIn("devices", json.loads(body))

    def test_the_preflight_answers_an_allowed_origin(self):
        status, response, _ = self.call(
            "/v1/playback/devices",
            method="OPTIONS",
            origin="https://discord.com",
            headers={
                "Origin": "https://discord.com",
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "authorization",
            },
        )
        self.assertEqual(status, 204)
        self.assertEqual(response.getheader("Access-Control-Allow-Origin"), "https://discord.com")
        self.assertIn("Authorization", response.getheader("Access-Control-Allow-Headers"))

    def test_an_unknown_origin_gets_no_permission_to_read(self):
        status, response, _ = self.call("/v1/playback/devices", origin="https://evil.example")
        self.assertEqual(status, 200)
        self.assertIsNone(response.getheader("Access-Control-Allow-Origin"))
        status, response, _ = self.call("/v1/playback/devices", method="OPTIONS", origin="https://evil.example")
        self.assertEqual(status, 403)
        self.assertIsNone(response.getheader("Access-Control-Allow-Origin"))

    def test_a_request_without_an_origin_is_answered_as_before(self):
        status, response, _ = self.call("/v1/playback/devices")
        self.assertEqual(status, 200)
        self.assertIsNone(response.getheader("Access-Control-Allow-Origin"))

    def test_the_default_origins_cover_the_discord_client(self):
        settings = Settings(token=TOKEN, library_dir=Path(self.temporary.name) / "library")
        self.assertIn("https://discord.com", settings.cors_origins)


if __name__ == "__main__":
    unittest.main()
