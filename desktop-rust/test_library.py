import copy
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import library_client as client
from mobile.backend.config import Settings
from mobile.backend.http_api import create_server
from mobile.backend.tests.test_http_api import FakeCatalog, FakeLyrics, TOKEN

TRACK = {"id": "0123456789abcdef", "title": "Awake", "artist": "Tycho", "album": "Awake", "durationMs": 284000, "artworkUrl": None, "source": "local"}

class LibraryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.env = patch.dict(os.environ, {"XDG_DATA_HOME": str(root / "desktop")})
        self.env.start(); self.addCleanup(self.env.stop)
        settings = Settings(token=TOKEN, library_dir=root / "library", rate_limit_per_minute=1000)
        self.server = create_server(settings, local_library=FakeCatalog(root), address=("127.0.0.1", 0), lyrics=FakeLyrics())
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start(); self.addCleanup(self.stop)
        self.address = "http://127.0.0.1:" + str(self.server.server_address[1]) + "/ember"
        client.private_save(client.root() / "connection.json", {"server": self.address, "key": TOKEN})
    def stop(self):
        self.server.shutdown(); self.server.server_close(); self.thread.join(3)
    def call(self, operation, **arguments):
        return client.execute({"operation": operation, **arguments})
    def create(self, name="GG"):
        state = self.call("create", name=name)
        self.assertTrue(state["acknowledged"], state)
        return state["detail"]
    def test_lastfm_keeps_backend_conflict_codes(self):
        with patch.object(client, "request_json", return_value=(200, {"connected": True, "configured": True, "username": "listener"})):
            self.assertTrue(client.lastfm({"operation": "status"})["connected"])
        for code in ("event_conflict", "lastfm_disconnected", "invalid_listen"):
            with self.subTest(code=code), patch.object(client, "request_json", side_effect=client.Rejected(409, code, "message")):
                with self.assertRaises(client.LastFMError) as error:
                    client.lastfm({"operation": "scrobble"})
                self.assertEqual(error.exception.code, code)

    # A 1x1 RGBA PNG: enough for ffmpeg to decode and normalize.
    PNG = bytes.fromhex(
        "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
        "0000000a49444154789c63000100000500010d0a2db40000000049454e44ae426082"
    )

    @unittest.skipUnless(shutil.which("ffmpeg"), "needs ffmpeg")
    def test_cover_operations_upload_and_remove_a_playlist_picture(self):
        playlist = self.create("Covers")
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as handle:
            handle.write(self.PNG)
        self.addCleanup(os.unlink, handle.name)
        state = self.call("cover", id=playlist["id"], file=handle.name)
        row = next(p for p in state["playlists"] if p["id"] == playlist["id"])
        self.assertIn(
            f"/v1/library/playlists/{playlist['id']}/cover?v=", row["coverUrl"]
        )
        self.assertIsNotNone(state["detail"]["coverUrl"])
        state = self.call("remove-cover", id=playlist["id"])
        row = next(p for p in state["playlists"] if p["id"] == playlist["id"])
        self.assertIsNone(row["coverUrl"])
        self.assertIsNone(state["detail"]["coverUrl"])
        broken = self.call("cover", id=playlist["id"], file="")
        self.assertIn("Choose a cover image", broken["error"])

    def test_add_accepts_rows_that_echo_the_loudness_fields(self):
        # Rows the server served carry the catalog's loudness fields, and
        # an add sends its row back unchanged. Rejecting those keys made
        # every add and edit fail with "the server rejected this save".
        playlist = self.create("Loudness")
        track = {**TRACK, "gainDb": -7.2, "peak": 0.91,
                 "albumGainDb": -6.5, "albumPeak": 1.2}
        state = self.call("add", id=playlist["id"], track=track)
        self.assertTrue(state["acknowledged"], state)
        saved = state["detail"]["entries"][0]["track"]
        self.assertEqual(saved["id"], track["id"])
        # The row echoed its loudness fields and the save went through.
        # An edit echoing the served row works the same way.
        state = self.call("rename", id=playlist["id"],
                          revision=state["detail"]["revision"],
                          name="Loudness")
        self.assertTrue(state["acknowledged"], state)

    def test_recommendation_rows_keep_their_minted_artwork(self):
        # The server mints its own route, possibly behind an /ember prefix;
        # a row must keep it or the section shows placeholders forever.
        minted = "https://homelab.example/ember/v1/tracks/0123456789abcdef/artwork"
        row = client.recommendation_track({
            "id": "0123456789abcdef", "title": "Song", "artist": "Band",
            "durationMs": 2000, "artworkUrl": minted,
        })
        self.assertEqual(row["artworkUrl"], minted)
        # The plain route and a loopback development server pass too.
        direct = "http://127.0.0.1:8080/v1/tracks/0123456789abcdef/artwork"
        self.assertEqual(client.valid_artwork(direct, "0123456789abcdef"), direct)
        # Only this track's own route: other ids, queries and other
        # schemes are stripped.
        for bad in (
            "https://homelab.example/ember/v1/tracks/fedcba9876543210/artwork",
            "https://homelab.example/ember/v1/tracks/0123456789abcdef/artwork?v=1",
            "https://homelab.example/ember/v1/tracks/0123456789abcdef/audio",
            "javascript:alert(1)",
        ):
            with self.subTest(bad=bad):
                self.assertIsNone(client.valid_artwork(bad, "0123456789abcdef"))

    def test_recommendation_rows_accept_suggestions_the_library_does_not_hold(self):
        # A suggestion no recording backs yet travels as a remote row the
        # desktop fetches on demand: no recording id, and a source no
        # playlist accepts, so it can never be stored before it is downloaded.
        row = client.recommendation_track(
            {"title": "Sunset", "artist": "Lucki", "source": "remote"}
        )
        self.assertEqual(
            row,
            {
                "id": "",
                "title": "Sunset",
                "artist": "Lucki",
                "album": "",
                "durationMs": 0,
                "artworkUrl": None,
                "source": "remote",
            },
        )
        # A remote row never claims a recording id, and an empty id is only
        # ever legal on one.
        for bad in (
            {
                "id": "0123456789abcdef",
                "title": "Sunset",
                "artist": "Lucki",
                "source": "remote",
            },
            {"id": "", "title": "Sunset", "artist": "Lucki"},
            {"title": " ", "artist": "Lucki", "source": "remote"},
            {"title": "Sunset", "artist": "bad\x01name", "source": "remote"},
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    client.recommendation_track(bad)

    def test_multiple_playlists_duplicate_occurrences_edit_and_delete(self):
        first = self.create(); self.create("Second")
        state = self.call("add", id=first["id"], track=TRACK)
        self.assertTrue(state["acknowledged"])
        state = self.call("add", id=first["id"], track=TRACK)
        detail = state["detail"]; entries = detail["entries"]
        self.assertEqual(len(state["playlists"]), 2)
        self.assertNotEqual(entries[0]["id"], entries[1]["id"])
        state = self.call("move", id=detail["id"], revision=detail["revision"], entry=entries[1]["id"], delta=-1)
        detail = state["detail"]
        self.assertEqual([e["id"] for e in detail["entries"]], [entries[1]["id"], entries[0]["id"]])
        state = self.call("rename", id=detail["id"], revision=detail["revision"], name="Renamed")
        detail = state["detail"]; self.assertEqual(detail["name"], "Renamed"); self.assertEqual(len(detail["entries"]), 2)
        state = self.call("remove", id=detail["id"], revision=detail["revision"], entry=entries[0]["id"])
        detail = state["detail"]; self.assertEqual(detail["entries"][0]["id"], entries[1]["id"])
        state = self.call("delete", id=detail["id"], revision=detail["revision"])
        self.assertTrue(state["acknowledged"]); self.assertEqual(len(state["playlists"]), 1); self.assertIsNone(state["detail"])
    def test_conflict_does_not_overwrite_other_device(self):
        detail = self.create()
        state = self.call("rename", id=detail["id"], revision=detail["revision"], name="Phone edit")
        state = self.call("rename", id=detail["id"], revision=detail["revision"], name="Stale PC edit")
        self.assertFalse(state["acknowledged"]); self.assertFalse(state["pending"])
        self.assertEqual(state["detail"]["name"], "Phone edit")
        self.assertIn("another device", state["error"])
    def test_committed_timeout_retries_identical_body_after_relaunch(self):
        detail = self.create()
        original = client.request; sent = []
        def ambiguous(server, key, method, suffix="", body=None):
            result = original(server, key, method, suffix, body)
            if method == "PUT":
                sent.append(copy.deepcopy(body)); raise TimeoutError()
            return result
        with patch.object(client, "request", side_effect=ambiguous):
            state = self.call("add", id=detail["id"], track=TRACK)
        self.assertTrue(state["pending"]); self.assertFalse(state["acknowledged"])
        # A new execute reads pending state from disk, not an in-memory object.
        def retry(server, key, method, suffix="", body=None):
            if method == "PUT": self.assertEqual(body, sent[0])
            return original(server, key, method, suffix, body)
        with patch.object(client, "request", side_effect=retry): state = self.call("retry")
        self.assertTrue(state["acknowledged"]); self.assertFalse(state["pending"])
        self.assertEqual(len(state["detail"]["entries"]), 1)
        self.assertNotIn(TOKEN, json.dumps(state))
    def test_offline_cache_and_unreadable_pending_guard(self):
        detail = self.create()
        with patch.object(client, "request", side_effect=OSError()):
            state = self.call("refresh")
            self.assertFalse(state["online"]); self.assertEqual(state["detail"]["id"], detail["id"])
            state = self.call("create", name="Offline")
            self.assertFalse(state["acknowledged"]); self.assertFalse(state["pending"])
        path = next(p for p in client.root().glob("*.json") if p.name != "connection.json")
        path.write_text("{broken")
        with patch.object(client, "request") as request:
            state = self.call("create", name="Blocked")
            request.assert_not_called()
        self.assertIn("cannot be read", state["error"])
        self.assertEqual(path.read_text(), "{broken")

    def test_old_server_revision_route_is_a_quiet_no_op(self):
        self.create()
        original = client.request_json
        def missing(server, key, method, path, body=None, timeout=15):
            if path == "/v1/library/revision":
                raise client.Rejected(404)
            return original(server, key, method, path, body, timeout)
        with patch.object(client, "request_json", side_effect=missing):
            state = self.call("revision")
        self.assertEqual(state, {"revision": ""})
        self.assertNotIn("error", state)

    def test_refresh_on_an_old_server_does_not_blame_a_pending_save(self):
        # The revision probe is only a polling optimization. A server without
        # the route must not turn every refresh into "Playlist missing, or
        # update the laptop backend to 0.3.0..." just because it 404s.
        detail = self.create()
        original = client.request_json
        def missing(server, key, method, path, body=None, timeout=15):
            if path == "/v1/library/revision":
                raise client.Rejected(404)
            return original(server, key, method, path, body, timeout)
        with patch.object(client, "request_json", side_effect=missing):
            state = self.call("refresh")
        self.assertTrue(state["online"], state)
        self.assertEqual(state["error"], "")
        self.assertEqual(state["revision"], "")
        self.assertEqual(state["detail"]["id"], detail["id"])
        self.assertFalse(state["pending"])
        # Opening a playlist on that same server stays quiet too.
        with patch.object(client, "request_json", side_effect=missing):
            state = self.call("load", id=detail["id"])
        self.assertTrue(state["online"], state)
        self.assertEqual(state["error"], "")
        self.assertEqual(state["revision"], "")

    def test_unreadable_connection_file_is_preserved(self):
        connection = client.root() / "connection.json"
        connection.write_text("{broken")
        with patch.object(client, "request") as request:
            state = self.call("refresh")
            request.assert_not_called()
        self.assertIn("connection file cannot be read", state["error"])
        self.assertEqual(connection.read_text(), "{broken")

    def test_a_busy_server_does_not_tell_the_user_to_discard_a_save(self):
        # A read that hits the rate limit is not a rejected save. Telling
        # the user to discard their pending edit would lose work.
        self.create()
        original = client.request
        def busy(server, key, method, suffix="", body=None):
            if method == "GET":
                raise client.Rejected(429)
            return original(server, key, method, suffix, body)
        with patch.object(client, "request", side_effect=busy):
            state = self.call("refresh")
        self.assertIn("busy", state["error"].lower())
        self.assertNotIn("discard", state["error"].lower())

    def test_rejected_save_stays_pending_until_explicit_discard(self):
        detail = self.create()
        original = client.request
        def reject(server, key, method, suffix="", body=None):
            if method == "PUT":
                raise client.Rejected(409)
            return original(server, key, method, suffix, body)
        with patch.object(client, "request", side_effect=reject):
            state = self.call("rename", id=detail["id"], revision=detail["revision"], name="Rejected")
        self.assertFalse(state["acknowledged"])
        self.assertTrue(state["pending"])
        self.assertIn("Discard pending save", state["error"])
        path = next(p for p in client.root().glob("*.json") if p.name != "connection.json")
        self.assertIsNotNone(json.loads(path.read_text())["pending"])
        with patch.object(client, "request") as request:
            blocked = self.call("create", name="Blocked")
            request.assert_not_called()
        self.assertTrue(blocked["pending"])
        state = self.call("discard")
        self.assertFalse(state["pending"])
        self.assertFalse(json.loads(path.read_text()).get("pending"))
        self.assertTrue(state["online"])

    def test_loading_a_playlist_recommends_and_add_appends_the_suggestion(self):
        detail = self.create()
        state = self.call("add", id=detail["id"], track=TRACK)
        self.assertTrue(state["acknowledged"], state)
        detail = state["detail"]
        self.server.lastfm.key = "test-key"
        self.server.lastfm.call = lambda method, **params: {"similartracks": {"track": [
            {"name": "Suggested Song", "artist": {"name": "Suggested Artist"}}]}}
        # Opening a playlist is a plain read. The Last.fm lookup lives in the
        # separate recommendations action and never delays the load.
        state = self.call("load", id=detail["id"])
        self.assertEqual(state["recommendations"], [])
        self.assertEqual(state["recommendationError"], "")
        state = self.call("recommendations", id=detail["id"])
        self.assertEqual(state["recommendationError"], "")
        [suggestion] = state["recommendations"]
        self.assertEqual(
            (suggestion["title"], suggestion["artist"], suggestion["source"]),
            ("Suggested Song", "Suggested Artist", "local"),
        )
        self.assertEqual(set(suggestion), {"id", "title", "artist", "album", "durationMs", "artworkUrl", "source"})
        state = self.call("add", id=detail["id"], track=suggestion)
        self.assertTrue(state["acknowledged"], state)
        self.assertEqual(
            [entry["track"]["title"] for entry in state["detail"]["entries"]],
            ["Awake", "Suggested Song"],
        )
        # A recording already in the playlist is never suggested again.
        state = self.call("recommendations", id=detail["id"])
        self.assertEqual(state["recommendations"], [])

    def test_a_suggestion_the_library_lacks_takes_the_catalogs_cover(self):
        detail = self.create()
        # The playlist needs a song: Last.fm suggests from what it holds.
        self.call("add", id=detail["id"], track=TRACK)
        self.server.lastfm.key = "test-key"
        self.server.lastfm.call = lambda method, **params: {"similartracks": {"track": [
            {"name": "Sunset", "artist": {"name": "Lucki"}}]}}
        cover = "https://cdn-images.dzcdn.net/images/cover/abc/250x250-000000-80-0-0.jpg"
        seen = {}

        def lookup(rows):
            seen["rows"] = list(rows)
            for row in rows:
                if not row.get("id"):
                    row["artworkUrl"] = cover

        # The library does not hold the suggestion, so it travels as a
        # remote row with no artwork of its own.
        catalog_match = self.server.local.match

        def decline(row):
            if row.get("title") == "Sunset":
                return None
            return catalog_match(row)

        self.server.local.match = decline
        original = client.cover_lookup
        client.cover_lookup = lookup
        try:
            state = self.call("recommendations", id=detail["id"])
        finally:
            client.cover_lookup = original
        [suggestion] = state["recommendations"]
        # The suggestion the library does not hold shows the catalog's cover,
        # and the row is cached with it.
        self.assertEqual(suggestion["artworkUrl"], cover)
        self.assertEqual(seen["rows"][0]["title"], "Sunset")
        cached_path = next(
            path for path in client.root().glob("*.json") if path.name != "connection.json"
        )
        cached = json.loads(cached_path.read_text())
        self.assertEqual(
            cached["recommendations"][0]["artworkUrl"], cover
        )

    def test_recommendation_failures_stay_inside_the_section(self):
        detail = self.create()
        original = client.request_json

        def refuse(server, key, method, path, body=None, timeout=15):
            if path.endswith("/recommendations"):
                raise client.Rejected(
                    503,
                    "lastfm_not_configured",
                    "Configure Last.fm API credentials on the Ember server for Song radio.",
                )
            return original(server, key, method, path, body)

        with patch.object(client, "request_json", side_effect=refuse):
            state = self.call("recommendations", id=detail["id"])
        self.assertTrue(state["online"])
        self.assertEqual(state["error"], "")
        self.assertEqual(state["recommendations"], [])
        self.assertIn("Last.fm", state["recommendationError"])
        self.assertEqual(state["detail"]["id"], detail["id"])

        def offline(server, key, method, path, body=None, timeout=15):
            if path.endswith("/recommendations"):
                raise TimeoutError()
            return original(server, key, method, path, body)

        with patch.object(client, "request_json", side_effect=offline):
            state = self.call("recommendations", id=detail["id"])
        self.assertTrue(state["online"])
        self.assertIn("Refresh", state["recommendationError"])

    def test_revision_polls_are_independent_and_match_library_snapshots(self):
        detail = self.create()
        first = self.call("revision")["revision"]
        self.assertTrue(first)
        self.assertEqual(self.call("revision")["revision"], first)
        refreshed = self.call("refresh")
        self.assertEqual(refreshed["revision"], first)
        self.call("rename", id=detail["id"], revision=detail["revision"], name="Renamed")
        self.assertNotEqual(self.call("revision")["revision"], first)
        self.assertFalse(self.call("revision").get("error"))
        # The snapshot's token already includes our own write, so the next
        # poll does not come back as an extra refresh.
        renamed = self.call("refresh")
        self.assertEqual(renamed["revision"], self.call("revision")["revision"])

    def test_refresh_and_load_never_request_recommendations(self):
        detail = self.create()
        paths = []
        original = client.request_json

        def record(server, key, method, path, body=None, timeout=15):
            paths.append(path)
            return original(server, key, method, path, body, timeout)

        with patch.object(client, "request_json", side_effect=record):
            loaded = self.call("load", id=detail["id"])
            refreshed = self.call("refresh")
        self.assertTrue(loaded["online"], loaded)
        self.assertTrue(refreshed["online"], refreshed)
        self.assertFalse(any(path.endswith("/recommendations") for path in paths))

    def test_recommendations_run_beside_a_load_without_holding_the_lock(self):
        detail = self.create()
        entered = threading.Event()
        release = threading.Event()
        original = client.request_json

        def slow(server, key, method, path, body=None, timeout=15):
            if path.endswith("/recommendations"):
                entered.set()
                release.wait(10)
            return original(server, key, method, path, body, timeout)

        result = {}

        def fetch():
            try:
                result["state"] = client.execute(
                    {"operation": "recommendations", "id": detail["id"]}
                )
            except BaseException as error:  # noqa: BLE001 - surfaced below
                result["error"] = error

        with patch.object(client, "request_json", side_effect=slow):
            worker = threading.Thread(target=fetch)
            worker.start()
            self.assertTrue(entered.wait(3), "recommendations fetch did not start")
            started = time.monotonic()
            loaded = self.call("load", id=detail["id"])
            elapsed = time.monotonic() - started
            release.set()
            worker.join(10)
        self.assertNotIn("error", result)
        self.assertTrue(loaded["online"], loaded)
        self.assertLess(elapsed, 2.0, "load waited behind the recommendations fetch")
        self.assertTrue(result["state"]["online"])
        # The merge ran under the lock and left a whole, valid cache behind.
        path = next(p for p in client.root().glob("*.json") if p.name != "connection.json")
        cached = json.loads(path.read_text())
        self.assertTrue(cached["online"])
        self.assertEqual(cached["detail"]["id"], detail["id"])

    def test_discard_requires_a_pending_save(self):
        self.create()
        state = self.call("discard")
        self.assertFalse(state["pending"])
        self.assertTrue(state["error"])
    def test_connection_rules_and_server_cache_isolation(self):
        self.create()
        client.private_save(client.root() / "connection.json", {"server": "http://example.com", "key": TOKEN})
        with self.assertRaises(ValueError): client.connection()
        client.private_save(client.root() / "connection.json", {"server": "https://elsewhere.invalid/ember", "key": TOKEN})
        with patch.object(client, "request", side_effect=OSError()): state = self.call("refresh")
        self.assertEqual(state["playlists"], []); self.assertIsNone(state["detail"])
    def test_private_cache_failure_prevents_writes(self):
        self.create()
        original = client.request; writes = []
        def request(server, key, method, suffix="", body=None):
            if method != "GET": writes.append(method)
            return original(server, key, method, suffix, body)
        with patch.object(client, "private_save", side_effect=OSError()), patch.object(client, "request", side_effect=request):
            state = self.call("create", name="Not sent")
        self.assertEqual(writes, []); self.assertFalse(state["pending"])

if __name__ == "__main__": unittest.main()
