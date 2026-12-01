import http.client
import json
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch, MagicMock

from mobile.backend.config import Settings
from mobile.backend.http_api import create_server
from mobile.backend.lastfm_service import LastFM
from mobile.backend.library_store import LibraryError


class LastFMTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.settings = Settings(token="test-only-token-long-enough", library_dir=Path(self.temp.name) / "library",
                                 lastfm_api_key="test-key", lastfm_api_secret="test-secret")
        self.calls = []
        def call(method, **params):
            self.calls.append((method, params))
            if method == "auth.getToken": return {"token": "test-token"}
            if method == "auth.getSession": return {"session": {"key": "test-session", "name": "test-user"}}
            if method == "track.scrobble": return {"scrobbles": {"@attr": {"accepted": "1"}}}
            return {}
        self.call = call
        # No racing background delivery; exercise flush deterministically.
        with patch.object(threading.Thread, "start"):
            self.service = LastFM(self.settings, call)

    def tearDown(self):
        self.temp.cleanup()

    def connect(self):
        url = self.service.handle({"action": "connect"})["url"]
        self.assertTrue(url.startswith("https://www.last.fm/api/auth/?"))
        self.service.handle({"action": "finish"})

    def event(self):
        return dict(action="scrobble", id=str(uuid.uuid4()), title="Song", artist="Artist", duration=180,
                    listened=90, started=int(time.time()))

    def test_auth_status_disconnect_keeps_session_private(self):
        self.connect()
        status = self.service.handle({"action": "status"})
        self.assertTrue(status["connected"])
        self.assertNotIn("test-session", json.dumps(status))
        self.service.handle({"action": "disconnect"})
        self.assertFalse(self.service.handle({"action": "status"})["connected"])

    def test_status_clears_a_revoked_session(self):
        from io import BytesIO
        from urllib.parse import parse_qs
        def upstream(request, timeout):
            method = parse_qs(request.data.decode())["method"][0]
            payloads = {
                "auth.getToken": {"token": "test-token"},
                "auth.getSession": {"session": {"key": "test-session", "name": "test-user"}},
                "user.getInfo": {"error": 9},
            }
            return BytesIO(json.dumps(payloads[method]).encode())
        with patch("mobile.backend.lastfm_service.urlopen", upstream), patch.object(threading.Thread, "start"):
            service = LastFM(self.settings)
            service.handle({"action": "connect"})
            service.handle({"action": "finish"})
            status = service.handle({"action": "status"})
        self.assertFalse(status["connected"])
        self.assertEqual(status["username"], "test-user")

    def test_status_keeps_a_session_when_validation_is_transient(self):
        from io import BytesIO
        from urllib.parse import parse_qs
        def upstream(request, timeout):
            method = parse_qs(request.data.decode())["method"][0]
            if method == "user.getInfo":
                raise OSError("offline")
            payloads = {
                "auth.getToken": {"token": "test-token"},
                "auth.getSession": {"session": {"key": "test-session", "name": "test-user"}},
            }
            return BytesIO(json.dumps(payloads[method]).encode())
        with patch("mobile.backend.lastfm_service.urlopen", upstream), patch.object(threading.Thread, "start"):
            service = LastFM(self.settings)
            service.handle({"action": "connect"})
            service.handle({"action": "finish"})
            status = service.handle({"action": "status"})
        self.assertTrue(status["connected"])

    def test_threshold_short_tracks_and_bad_metadata(self):
        self.connect()
        for changes in ({"listened":89}, {"duration":30}, {"listened":float("nan")}, {"started":0}, {"artist":""}, {"id":"invalid"}):
            with self.subTest(changes=changes), self.assertRaises(LibraryError):
                self.service.handle(self.event() | changes)
        self.assertEqual(self.service.handle({"action":"status"})["pending"], 0)
        self.service.handle(self.event() | {"duration":900, "listened":240})

    def test_retries_are_durable_and_event_ids_are_idempotent(self):
        self.connect()
        event = self.event()
        self.service.handle(event)
        self.service.handle(event)
        with self.assertRaises(LibraryError):
            self.service.handle(event | {"title":"Different"})
        self.service.call = lambda *a, **kw: (_ for _ in ()).throw(OSError("offline"))
        with self.assertRaises(OSError): self.service.flush()
        self.assertEqual(self.service.handle({"action":"status"})["pending"], 1)
        with patch.object(threading.Thread, "start"):
            restored = LastFM(self.settings, self.call)
        restored.flush()
        restored.handle(event)
        restored.flush()
        self.assertEqual(restored.handle({"action":"status"})["pending"], 0)
        self.assertEqual(sum(m == "track.scrobble" for m, _ in self.calls), 1)
        scrobble = next(params for method, params in reversed(self.calls) if method == "track.scrobble")
        self.assertEqual(scrobble["timestamp"], event["started"])

    def test_disconnected_rejects_listens_and_clears_queue(self):
        with self.assertRaises(LibraryError): self.service.handle(self.event())
        self.connect()
        self.service.handle(self.event())
        self.service.handle({"action":"disconnect"})
        self.assertEqual(self.service.handle({"action":"status"})["pending"], 0)

    def test_signed_requests_and_sanitized_errors(self):
        from io import BytesIO
        from urllib.parse import parse_qs
        import hashlib
        def upstream(request, timeout):
            params = {k: v[0] for k, v in parse_qs(request.data.decode()).items()}
            signature = params.pop("api_sig")
            self.assertEqual(params.pop("format"), "json")
            raw = "".join(k + params[k] for k in sorted(params)) + "test-secret"
            self.assertEqual(signature, hashlib.md5(raw.encode()).hexdigest())
            self.assertEqual(timeout, 10)
            return BytesIO(b'{"token":"safe-test-token"}')
        with patch("mobile.backend.lastfm_service.urlopen", upstream):
            self.assertEqual(self.service._call("auth.getToken"), {"token":"safe-test-token"})
        with patch("mobile.backend.lastfm_service.urlopen", side_effect=OSError("test-secret")):
            with self.assertRaises(LibraryError) as error:
                self.service._call("auth.getToken")
            self.assertNotIn("test-secret", str(error.exception))

    def test_permanent_upstream_rejection_does_not_block_queue(self):
        self.connect()
        self.service.handle(self.event())
        self.service.call = lambda *a, **kw: {"scrobbles": {"@attr":{"accepted":"0"}, "scrobble":{"ignoredMessage":{"code":"2"}}}}
        self.service.flush()
        self.assertEqual(self.service.handle({"action":"status"})["pending"], 0)

    def test_invalid_parameter_rejection_does_not_block_later_scrobbles(self):
        from mobile.backend.lastfm_service import LastFMRejected
        self.connect()
        first, second = self.event(), self.event()
        self.service.handle(first)
        self.service.handle(second)
        def call(method, **params):
            if params["track"] == "Bad":
                raise LastFMRejected(502, "lastfm_rejected", "no")
            return {"scrobbles": {"@attr": {"accepted": "1"}}}
        self.service.call = call
        with self.service.db() as db:
            db.execute("UPDATE outbox SET body=json_set(body,'$.track','Bad') WHERE id=?", (first["id"],))
        self.service.flush()
        self.service.flush()
        self.assertEqual(self.service.handle({"action": "status"})["pending"], 0)
        with self.service.db() as db:
            states = dict(db.execute("SELECT id,state FROM outbox").fetchall())
        self.assertEqual(states, {first["id"]: "rejected", second["id"]: "sent"})

    def test_permanent_api_errors_are_rejections_but_others_are_retried(self):
        from mobile.backend.lastfm_service import LastFMRejected
        from io import BytesIO
        for code, expected in ((6, LastFMRejected), (11, LibraryError)):
            body = ('{"error":%d}' % code).encode()
            with patch("mobile.backend.lastfm_service.urlopen", lambda *a, **k: BytesIO(body)):
                with self.assertRaises(LibraryError) as error:
                    self.service._call("track.scrobble")
            self.assertIs(type(error.exception), expected)

    def test_status_does_not_hold_the_lock_during_the_upstream_call(self):
        self.connect()
        def call(method, **params):
            self.assertTrue(self.service.lock.acquire(blocking=False))
            self.service.lock.release()
            return {}
        self.service.call = call
        self.assertTrue(self.service.handle({"action": "status"})["connected"])

    def test_album_forwarding_survives_restart_and_old_events_still_work(self):
        self.connect()
        self.service.handle(dict(action="now", title="Song", artist="Artist", album=" Album "))
        self.assertEqual(self.calls[-1][1]["album"], "Album")
        event = self.event() | {"album":"Album"}
        self.service.handle(event)
        self.service.handle(event)
        with self.assertRaises(LibraryError):
            self.service.handle(event | {"album":"Different"})
        with patch.object(threading.Thread, "start"):
            restored = LastFM(self.settings, self.call)
        restored.flush()
        self.assertEqual(self.calls[-1][1]["album"], "Album")
        old = self.event()
        restored.handle(old)
        restored.flush()
        self.assertNotIn("album", self.calls[-1][1])
        restored.handle(old)
        self.assertEqual(restored.handle({"action":"status"})["pending"], 0)

    def test_invalid_album_is_rejected_and_blank_album_is_omitted(self):
        self.connect()
        for album in (None, 123, "x" * 501, "bad\nname"):
            with self.subTest(album=album), self.assertRaises(LibraryError):
                self.service.handle(self.event() | {"album":album})
        self.service.handle(dict(action="now", title="Song", artist="Artist", album=" "))
        self.assertNotIn("album", self.calls[-1][1])

    def test_radio_recommendations_need_no_connected_account(self):
        self.service.call = lambda method, **params: {"similartracks": {"track": [
            {"name": "Song", "artist": {"name": "Artist"}},
            {"name": "Song", "artist": {"name": "Artist"}},
            {"name": "Bad", "artist": "invalid"},
        ]}}
        self.assertEqual(self.service.recommendations({"title": "Seed", "artist": "Artist"}), [{"title": "Song", "artist": "Artist"}])
        self.assertFalse(self.service.handle({"action": "status"})["connected"])
        with self.assertRaises(LibraryError):
            self.service.recommendations({"title": "", "artist": "Artist"})
        self.service.key = ""
        with self.assertRaises(LibraryError) as error:
            self.service.recommendations({"title": "Seed", "artist": "Artist"})
        self.assertEqual(error.exception.status, 503)

    def test_radio_empty_track_uses_bounded_similar_artist_fallback(self):
        calls = []
        def call(method, **params):
            calls.append((method, params))
            if method == "track.getSimilar":
                return {"similartracks": {"track": []}}
            if method == "artist.getSimilar":
                return {"similarartists": {"artist": [
                    {"name": "Related"}, {"name": "Related"}, {"name": "Unavailable"},
                    {"name": "Outside bound"},
                ]}}
            if params["artist"] == "Unavailable":
                raise LibraryError(502, "lastfm_unavailable", "Unavailable")
            return {"toptracks": {"track": [
                {"name": "Seed", "artist": {"name": "Artist"}},
                {"name": "Song", "artist": {"name": "Related"}},
                {"name": "Song", "artist": {"name": "Related"}},
                {"name": "Bad", "artist": "invalid"},
                {"name": "Outside bound", "artist": {"name": "Related"}},
            ]}}
        self.service.call = call
        self.assertEqual(self.service.recommendations({"title": "Seed", "artist": "Artist"}),
                         [{"title": "Song", "artist": "Related"}])
        top_calls = [params for method, params in calls if method == "artist.getTopTracks"]
        self.assertEqual({p["artist"] for p in top_calls}, {"Related", "Unavailable"})
        self.assertTrue(all(p["limit"] == 4 for p in top_calls))
        self.assertFalse(self.service.handle({"action": "status"})["connected"])

    def test_radio_empty_similar_artists_returns_empty_and_malformed_rejected(self):
        def call(method, **params):
            return {"similartracks": {"track": []}} if method == "track.getSimilar" else {"similarartists": {"artist": []}}
        self.service.call = call
        self.assertEqual(self.service.recommendations({"title": "Seed", "artist": "Artist"}), [])
        self.service.call = lambda method, **params: {"similartracks": {"track": []}}
        with self.assertRaises(LibraryError):
            self.service.recommendations({"title": "Seed", "artist": "Artist"})

    def test_radio_http_uses_lastfm_and_keeps_credentials_private(self):
        catalog = MagicMock()
        catalog.match.return_value = None
        server = create_server(self.settings, local_library=catalog, address=("127.0.0.1", 0))
        server.lastfm.call = lambda method, **params: {"similartracks": {"track": [{"name": "Song", "artist": {"name": "Artist"}}]}}
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            for token, body, expected in [("", {"action":"radio"}, 401),
                    (self.settings.token, {"action":"radio", "title":"Seed", "artist":"Artist"}, 200),
                    (self.settings.token, [], 400)]:
                conn = http.client.HTTPConnection(*server.server_address, timeout=5)
                conn.request("POST", "/ember/v1/lastfm", json.dumps(body), {"Authorization":"Bearer "+token, "Content-Type":"application/json"})
                response = conn.getresponse()
                self.assertEqual(response.status, expected)
                raw = response.read().decode()
                self.assertNotIn("test-secret", raw)
                conn.close()
            catalog.match.assert_called_once_with({"title": "Song", "artist": "Artist"})
        finally:
            server.shutdown(); server.server_close(); thread.join()

    def test_http_auth_and_bounded_body(self):
        server = create_server(self.settings, address=("127.0.0.1", 0))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            for token, data, expected in (("", {"action":"status"},401), (self.settings.token, {"action":"status"},200),
                                          (self.settings.token, {"padding":"x"*5000},413)):
                conn = http.client.HTTPConnection(*server.server_address, timeout=5)
                conn.request("POST", "/ember/v1/lastfm", json.dumps(data), {"Authorization":"Bearer "+token, "Content-Type":"application/json"})
                response = conn.getresponse()
                self.assertEqual(response.status, expected)
                response.read()
                conn.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_http_403_revoked_session_and_pro_required_are_parsed(self):
        from io import BytesIO
        from urllib.error import HTTPError
        from urllib.parse import parse_qs

        def upstream(request, timeout):
            method = parse_qs(request.data.decode())["method"][0]
            if method == "auth.getToken":
                return BytesIO(json.dumps({"token": "test-token"}).encode())
            if method == "auth.getSession":
                return BytesIO(json.dumps({"session": {"key": "test-session", "name": "test-user"}}).encode())
            if method == "user.getInfo":
                raise HTTPError(request.full_url, 403, "Forbidden", {}, BytesIO(json.dumps({"error": 9}).encode()))
            if method == "track.getSimilar":
                raise HTTPError(
                    request.full_url,
                    403,
                    "Forbidden",
                    {},
                    BytesIO(json.dumps({"error": 33, "message": "Pro Required"}).encode()),
                )
            return BytesIO(b"{}")

        with patch.object(threading.Thread, "start"):
            service = LastFM(self.settings)
        with patch("mobile.backend.lastfm_service.urlopen", upstream):
            service.handle({"action": "connect"})
            service.handle({"action": "finish"})
            status = service.handle({"action": "status"})
            self.assertFalse(status["connected"])
            with self.assertRaises(LibraryError) as err:
                service._call("track.getSimilar", track="Song", artist="Artist")
            self.assertEqual(err.exception.code, "lastfm_pro_required")

    def test_pro_required_falls_back_to_deezer_radio_and_related_artists(self):
        from io import BytesIO
        from urllib.error import HTTPError

        lastfm_calls = []
        catalog_calls = []

        def upstream(request, timeout):
            if request.full_url.startswith("https://ws.audioscrobbler.com/"):
                lastfm_calls.append(request.full_url)
                raise HTTPError(
                    request.full_url,
                    403,
                    "Forbidden",
                    {},
                    BytesIO(json.dumps({"error": 33, "message": "Pro Required"}).encode()),
                )
            catalog_calls.append(request.full_url)
            if "/search?" in request.full_url:
                return BytesIO(
                    json.dumps({
                        "data": [
                            {"title": "Seed", "artist": {"id": 42, "name": "Artist"}},
                        ]
                    }).encode()
                )
            if "/artist/42/radio" in request.full_url:
                return BytesIO(
                    json.dumps({
                        "data": [
                            {"title": "Seed", "artist": {"name": "Artist"}},
                            {"title": "Next Song", "artist": {"name": "Related"}},
                            {"title": "Next Song", "artist": {"name": "Related"}},
                        ]
                    }).encode()
                )
            return BytesIO(json.dumps({"data": []}).encode())

        with patch.object(threading.Thread, "start"):
            service = LastFM(self.settings)
        with patch("mobile.backend.lastfm_service.urlopen", upstream):
            first = service.recommendations({"title": "Seed", "artist": "Artist"})
            second = service.recommendations({"title": "Another", "artist": "Artist"})

        self.assertEqual(first, [{"title": "Next Song", "artist": "Related"}])
        self.assertEqual(
            second,
            [{"title": "Seed", "artist": "Artist"}, {"title": "Next Song", "artist": "Related"}],
        )
        # Second call stays within the Pro-required cooldown instead of repeating doomed Last.fm calls.
        self.assertEqual(len(lastfm_calls), 1)
        self.assertTrue(any("/artist/42/radio" in url for url in catalog_calls))

    def test_deezer_fallback_uses_related_artists_and_handles_missing_artist(self):
        from io import BytesIO
        from urllib.error import HTTPError

        def upstream(request, timeout):
            if request.full_url.startswith("https://ws.audioscrobbler.com/"):
                raise HTTPError(request.full_url, 403, "Forbidden", {}, BytesIO(b'{"error": 33}'))
            if "/search?" in request.full_url:
                return BytesIO(b'{"data": []}')
            if "/search/artist?" in request.full_url:
                if "Unknown" in request.full_url:
                    return BytesIO(b'{"data": []}')
                return BytesIO(json.dumps({"data": [{"id": 7, "name": "Artist"}]}).encode())
            if "/artist/7/radio" in request.full_url:
                return BytesIO(b'{"data": []}')
            if "/artist/7/related" in request.full_url:
                return BytesIO(json.dumps({"data": [{"id": 99, "name": "Peer"}]}).encode())
            if "/artist/99/top" in request.full_url:
                return BytesIO(json.dumps({"data": [{"title": "Peer Hit", "artist": {"name": "Peer"}}]}).encode())
            return BytesIO(b'{"data": []}')

        with patch.object(threading.Thread, "start"):
            service = LastFM(self.settings)
        with patch("mobile.backend.lastfm_service.urlopen", upstream):
            self.assertEqual(
                service.recommendations({"title": "Seed", "artist": "Artist"}),
                [{"title": "Peer Hit", "artist": "Peer"}],
            )
            self.assertEqual(service.recommendations({"title": "Seed", "artist": "Unknown"}), [])


if __name__ == "__main__": unittest.main()
