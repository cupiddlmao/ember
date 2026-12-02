import io
import json
import os
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

# The bridge imports the checkout's local library modules and the tools
# package from the checkout root; the CSV-import tests stub those imports and
# must not depend on sibling test modules having already put the root on
# sys.path.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bridge import (
    MAX_LYRIC_LINES,
    MAX_LYRIC_TEXT_CHARS,
    MAX_OUTPUT_BYTES,
    DependencyError,
    RequestError,
    bounded_artwork_url,
    csv_import_action,
    emit,
    fail,
    lyrics_for,
    normalize_lyrics_payload,
    request_track,
    store_action,
    suggestion_covers,
    track_from_row,
)

TRACK = {
    "id": "0123456789abcdef",
    "name": "Awake",
    "artists": ["Tycho"],
    "album": "Awake",
    "duration_ms": 284000,
}


class FakeService:
    def __init__(self, payload):
        self.payload = payload
        self.arguments = None

    def lookup(self, *arguments):
        self.arguments = arguments
        return self.payload


class LyricBridgeTests(unittest.TestCase):
    def test_synced_state_uses_integer_provider_timestamps_and_filters_bad_ones(self):
        payload = {
            "source": "lrclib",
            "kind": "synced",
            "lines": [
                {"text": "One", "startMs": 0, "endMs": 900},
                {"text": "float", "startMs": 10.5, "endMs": 20},
                {"text": "bool", "startMs": True, "endMs": 20},
                {"text": "negative", "startMs": -1, "endMs": 20},
                {"text": "reversed", "startMs": 2000, "endMs": 1000},
                {"text": "Two", "startMs": 1500, "endMs": None},
            ],
        }
        result = normalize_lyrics_payload(payload, TRACK["id"])
        self.assertEqual(result["kind"], "synced")
        self.assertEqual([line["text"] for line in result["lines"]], ["One", "Two"])
        self.assertTrue(all(line["start_ms"] is not None for line in result["lines"]))
        self.assertIsNone(result["lines"][1]["end_ms"])

    def test_word_timings_are_normalized_and_checked_against_the_line(self):
        payload = {
            "source": "lrclib",
            "kind": "synced",
            "lines": [
                {
                    "text": "I been tryna call",
                    "startMs": 27395,
                    "endMs": 28960,
                    "words": [
                        {"text": "I ", "startMs": 27395, "endMs": 27549},
                        {"text": "been ", "startMs": 27549, "endMs": 27740},
                        {"text": "tryna ", "startMs": 27740, "endMs": 28077},
                        {"text": "call ", "startMs": 28077, "endMs": 28960},
                    ],
                },
                {"text": "No words here", "startMs": 30000, "endMs": 31000},
                {
                    "text": "mismatched words",
                    "startMs": 32000,
                    "endMs": 33000,
                    "words": [
                        {"text": "mismatched", "startMs": 32000, "endMs": 32100},
                        {"text": "lyrics", "startMs": 32100, "endMs": 33000},
                    ],
                },
                {
                    "text": "bad timings",
                    "startMs": 34000,
                    "endMs": 35000,
                    "words": [
                        {"text": "bad", "startMs": 34000, "endMs": 34100},
                        {"text": "timings", "startMs": 35000, "endMs": 34000},
                    ],
                },
            ],
        }
        result = normalize_lyrics_payload(payload, TRACK["id"])
        first = result["lines"][0]
        self.assertEqual(
            [word["text"] for word in first["words"]],
            ["I ", "been ", "tryna ", "call"],
        )
        self.assertEqual(first["words"][0]["start_ms"], 27395)
        self.assertEqual(first["words"][3]["end_ms"], 28960)
        # A line with no provider words and a line whose words do not rebuild
        # it both keep line-level painting. A reversed word interval is
        # dropped rather than shown.
        self.assertEqual(result["lines"][1]["words"], [])
        self.assertEqual(result["lines"][2]["words"], [])
        self.assertEqual(result["lines"][3]["words"], [])

    def test_plain_instrumental_and_missing_states_are_explicit(self):
        plain = normalize_lyrics_payload(
            {
                "source": "lrclib",
                "kind": "plain",
                "lines": [{"text": "Words", "startMs": 0, "endMs": 5}],
            },
            TRACK["id"],
        )
        self.assertEqual(plain["kind"], "plain")
        self.assertIsNone(plain["lines"][0]["start_ms"])

        instrumental = normalize_lyrics_payload(
            {"source": "lrclib", "kind": "instrumental", "lines": []},
            TRACK["id"],
        )
        self.assertEqual(instrumental["kind"], "instrumental")
        self.assertEqual(instrumental["lines"], [])

        missing = normalize_lyrics_payload(
            {"source": "lrclib", "kind": "none", "lines": []},
            TRACK["id"],
        )
        self.assertEqual(missing["kind"], "missing")
        self.assertEqual(missing["lines"], [])

    def test_fake_provider_integration_and_output_bounds(self):
        service = FakeService(
            {
                "source": "lrclib",
                "kind": "synced",
                "lines": [
                    {"text": "x" * (MAX_LYRIC_TEXT_CHARS + 100), "startMs": index, "endMs": index + 1}
                    for index in range(MAX_LYRIC_LINES + 50)
                ],
            }
        )
        result = lyrics_for(service, TRACK)
        self.assertEqual(service.arguments[0], TRACK["id"])
        self.assertEqual(service.arguments[1], "Awake")
        self.assertEqual(service.arguments[2], "Tycho")
        self.assertEqual(service.arguments[3], "Awake")
        self.assertEqual(service.arguments[4], 284000)
        self.assertEqual(len(result["lines"]), MAX_LYRIC_LINES)
        self.assertTrue(all(len(line["text"]) <= MAX_LYRIC_TEXT_CHARS for line in result["lines"]))

        output = io.StringIO()
        emit(output, {"ok": True, "data": {"text": "x" * (MAX_OUTPUT_BYTES + 1)}})
        encoded = output.getvalue()
        self.assertLessEqual(len(encoded.encode("utf-8")), MAX_OUTPUT_BYTES)
        envelope = json.loads(encoded)
        self.assertFalse(envelope["ok"])
        self.assertEqual(envelope["error"]["code"], "bridge")

    def test_invalid_provider_state_is_rejected(self):
        with self.assertRaises(RuntimeError):
            normalize_lyrics_payload({"kind": "unexpected", "lines": []}, TRACK["id"])
        with self.assertRaises(RuntimeError):
            normalize_lyrics_payload({"kind": "synced", "lines": "nope"}, TRACK["id"])


class LocalTrackTests(unittest.TestCase):
    def test_catalog_rows_map_to_the_desktop_shape(self):
        track = track_from_row(
            {
                "id": TRACK["id"],
                "title": "Awake",
                "artist": "Tycho",
                "album": "Awake",
                "durationMs": 284000,
                "artworkUrl": f"https://music.example/v1/tracks/{TRACK['id']}/artwork",
                "size": 123,
                "format": "flac",
                "path": "Tycho/Awake/01 Awake.flac",
            }
        )
        self.assertEqual(
            set(track),
            {"id", "name", "artists", "album", "duration_ms", "artwork_url"},
        )
        self.assertEqual(track["artists"], ["Tycho"])
        self.assertEqual(track["name"], "Awake")
        self.assertEqual(request_track(track)["artwork_url"], track["artwork_url"])

    def test_gain_measurements_ride_through_the_desktop_shape(self):
        track = track_from_row(
            {
                "id": TRACK["id"],
                "title": "Awake",
                "artist": "Tycho",
                "durationMs": 284000,
                "gainDb": -6.5,
                "peak": 0.82,
            }
        )
        self.assertEqual(track["gain_db"], -6.5)
        self.assertEqual(track["peak"], 0.82)
        # Garbage measurements are dropped rather than forwarded to Rust.
        for bad in (float("nan"), float("inf"), 90.0, "loud", True):
            with self.subTest(bad=bad):
                cleaned = track_from_row(
                    {
                        "id": TRACK["id"],
                        "title": "T",
                        "artist": "A",
                        "durationMs": 1,
                        "gainDb": bad,
                    }
                )
                self.assertNotIn("gain_db", cleaned)
        for bad in (float("nan"), -1.0, 12.0):
            with self.subTest(bad=bad):
                cleaned = track_from_row(
                    {
                        "id": TRACK["id"],
                        "title": "T",
                        "artist": "A",
                        "durationMs": 1,
                        "peak": bad,
                    }
                )
                self.assertNotIn("peak", cleaned)

    def test_non_local_ids_and_foreign_artwork_are_refused(self):
        for track_id in ("dm4tkSNKfFI", "0123456789ABCDEF", "", None):
            with self.subTest(track_id=track_id):
                with self.assertRaises(ValueError):
                    request_track({**TRACK, "id": track_id})
        for url in (
            "https://i.ytimg.com/vi/dm4tkSNKfFI/default.jpg",
            f"https://music.example/v1/tracks/{TRACK['id']}/audio",
            f"https://music.example/elsewhere/v1/tracks/{TRACK['id']}/artwork",
            f"https://music.example/v1/tracks/{TRACK['id']}/artwork/",
            f"ftp://music.example/v1/tracks/{TRACK['id']}/artwork",
        ):
            with self.subTest(url=url):
                self.assertIsNone(bounded_artwork_url(url, TRACK["id"]))
        for url in (
            f"https://music.example/v1/tracks/{TRACK['id']}/artwork",
            f"https://music.example/ember/v1/tracks/{TRACK['id']}/artwork",
            f"http://127.0.0.1:18080/v1/tracks/{TRACK['id']}/artwork",
            # The tailnet deployment: plain HTTP on a private address.
            f"http://100.64.0.7:18080/v1/tracks/{TRACK['id']}/artwork",
        ):
            with self.subTest(url=url):
                self.assertEqual(bounded_artwork_url(url, TRACK["id"]), url)

    def test_artwork_for_another_track_is_refused(self):
        self.assertNotIn(
            "artwork_url",
            track_from_row(
                {
                    "id": TRACK["id"],
                    "title": "Awake",
                    "artist": "Tycho",
                    "artworkUrl": "https://music.example/v1/tracks/aaaaaaaaaaaaaaaa/artwork",
                }
            ),
        )


class CsvImportTests(unittest.TestCase):
    def setUp(self):
        self.out = io.StringIO()
        # Validation must not depend on the real import module being importable.
        self.previous_module = sys.modules.get("tools.import_local_playlists")
        self.fake = types.ModuleType("tools.import_local_playlists")
        sys.modules["tools.import_local_playlists"] = self.fake
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.music_root = temporary.name
        patcher = patch.dict(os.environ, {"EMBER_MUSIC_ROOT": self.music_root})
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        if self.previous_module is not None:
            sys.modules["tools.import_local_playlists"] = self.previous_module
        else:
            sys.modules.pop("tools.import_local_playlists", None)
        import tools
        tools.__dict__.pop("import_local_playlists", None)

    def install_calls(self):
        calls = []

        def run(source, title, mode, root, apply):
            calls.append((mode, str(source), title, apply))
            return [f"{title}: 2 matched rows."], {"id": "pid", "revision": 1} if apply else None

        self.fake.run = run
        return calls

    def envelope(self):
        return json.loads(self.out.getvalue())

    def run_action(self, command):
        # Mirror the bridge entry point: request-shape errors become envelopes.
        self.out = io.StringIO()
        try:
            csv_import_action(command, self.out)
        except RequestError as error:
            fail(self.out, "input", str(error))
        except DependencyError as error:
            fail(self.out, "dependencies", str(error))
        return self.envelope()

    def test_relative_and_missing_paths_are_refused(self):
        for value in (None, 5, "", "relative.csv", "/nonexistent/ember-rows.csv"):
            with self.subTest(value=value):
                envelope = self.run_action(
                    {"source": value, "title": "T", "mode": "import"}
                )
                self.assertFalse(envelope["ok"])
                self.assertIn(envelope["error"]["code"], {"input", "invalid_input"})

    def test_bad_title_and_mode_are_refused(self):
        with tempfile.NamedTemporaryFile() as handle:
            path = handle.name
            for title in ("", "x" * 121, "bad\x01title"):
                envelope = self.run_action(
                    {"source": path, "title": title, "mode": "import"}
                )
                self.assertFalse(envelope["ok"])
            for mode in ("upload", None, 3):
                envelope = self.run_action(
                    {"source": path, "title": "T", "mode": mode}
                )
                self.assertFalse(envelope["ok"])
                self.assertEqual(envelope["error"]["code"], "input")

    def test_action_routes_by_mode_and_captures_messages(self):
        calls = self.install_calls()
        with tempfile.NamedTemporaryFile() as handle:
            path = handle.name
            envelope = self.run_action(
                {"source": path, "title": "GG", "mode": "import"}
            )
            self.assertTrue(envelope["ok"])
            self.assertEqual(envelope["data"]["messages"], ["GG: 2 matched rows."])
            self.assertIsNone(envelope["data"]["playlist"])
            self.assertEqual(calls[-1], ("import", path, "GG", False))

            envelope = self.run_action(
                {
                    "source": path,
                    "title": "GG",
                    "mode": "add",
                    "apply": True,
                }
            )
            self.assertTrue(envelope["ok"])
            self.assertEqual(envelope["data"]["playlist"], {"id": "pid", "revision": 1})
            self.assertEqual(calls[-1], ("add", path, "GG", True))

            envelope = self.run_action(
                {
                    "source": path,
                    "title": "GG",
                    "mode": "repair",
                    "apply": True,
                }
            )
            self.assertTrue(envelope["ok"])
            self.assertEqual(calls[-1][0], "repair")

    def test_value_error_from_script_reaches_the_user_sanitized(self):
        def run(source, title, mode, root, apply):
            raise ValueError("A playlist with this name already exists. https://leak.example")

        self.fake.run = run
        with tempfile.NamedTemporaryFile() as handle:
            path = handle.name
            envelope = self.run_action(
                {"source": path, "title": "GG", "mode": "import"}
            )
        self.assertFalse(envelope["ok"])
        self.assertEqual(envelope["error"]["code"], "invalid_input")
        self.assertNotIn("https://", envelope["error"]["message"])


class CheckoutValidationTests(unittest.TestCase):
    """The real bridge script's checkout probe runs before any worker; the
    Rust suites fake the Python binary, so this executes bridge.py itself."""

    BRIDGE = Path(__file__).resolve().parent / "bridge.py"

    def run_bridge(self, root):
        return subprocess.run(
            [sys.executable, str(self.BRIDGE), "--root", str(root)],
            input="", capture_output=True, text=True, timeout=60,
        )

    def test_a_checkout_without_the_local_library_modules_is_refused(self):
        with tempfile.TemporaryDirectory() as d:
            result = self.run_bridge(d)
            self.assertEqual(result.returncode, 2)
            self.assertIn("local-library modules", result.stderr)

    def test_a_structured_checkout_passes_validation(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "mobile/backend").mkdir(parents=True)
            (root / "mobile/backend/lyrics_service.py").write_text("# stub\n")
            (root / "desktop-rust").mkdir()
            (root / "desktop-rust/library_client.py").write_text("# stub\n")
            result = self.run_bridge(d)
            # Past the checkout probe: the empty request fails as input, not setup.
            self.assertNotIn("does not contain", result.stderr)


class StoreStubServer:
    """Answers both the catalog search API and Ember's import route.

    One loopback stand-in for the two services the store action talks to:
    the public music catalog and the Ember server receiving uploads.
    """

    def __init__(self):
        import http.server
        import threading

        stub = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _json(self, payload):
                body = json.dumps(payload).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                from urllib.parse import parse_qs, urlsplit

                path = urlsplit(self.path).path
                if path == "/search":
                    self._json({"data": stub.search_rows})
                elif path == "/search/album":
                    self._json({"data": stub.album_rows})
                elif path == "/v1/local/sources/search":
                    stub.source_searches.append(self.path)
                    self._json({"source": "soulseek", "results": stub.source_hits})
                else:
                    self.send_error(404)

            def do_POST(self):
                from urllib.parse import parse_qs, urlsplit

                split = urlsplit(self.path)
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length)
                if split.path == "/v1/local/import":
                    name = (parse_qs(split.query).get("name") or [""])[0]
                    stub.imports.append((name, body))
                    self._json(
                        {
                            "track": {
                                "id": "abc1234567890abc",
                                "title": name.rsplit(".", 1)[0],
                                "artist": "Imported Artist",
                                "album": "",
                                "durationMs": 210000,
                                "artworkUrl": "",
                            },
                            "existing": stub.existing,
                        }
                    )
                elif split.path == "/v1/local/fetch":
                    stub.fetches.append(json.loads(body or b"{}"))
                    self._json(stub.fetch_reply)
                elif split.path == "/v1/local/sources/download":
                    stub.source_downloads.append(json.loads(body or b"{}"))
                    self._json(stub.source_download_reply)
                else:
                    self.send_error(404)

        self.search_rows = []
        self.album_rows = []
        self.imports = []
        self.existing = False
        self.fetches = []
        self.fetch_reply = {"matched": False, "reason": "no_match", "track": None}
        self.source_searches = []
        self.source_hits = []
        self.source_downloads = []
        self.source_download_reply = {
            "matched": False,
            "reason": "no_match",
            "source": "soulseek",
            "existing": False,
            "track": None,
        }
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.server.server_address[1]

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


class StoreBridgeTests(unittest.TestCase):
    def setUp(self):
        self.out = io.StringIO()
        self.stub = StoreStubServer()
        self.addCleanup(self.stub.close)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        config = self.home / "ember-player/rust-library"
        config.mkdir(parents=True)
        (config / "connection.json").write_text(
            json.dumps(
                {
                    "server": f"http://127.0.0.1:{self.stub.port}",
                    "key": "test-key-for-the-store-1234",
                }
            )
        )
        patcher = patch.dict(
            os.environ,
            {
                "XDG_DATA_HOME": str(self.home),
                "EMBER_DEEZER_API": f"http://127.0.0.1:{self.stub.port}",
            },
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def fake_rip(self, exit_code=0, files=None):
        """A stand-in for streamrip: writes the named files into --folder."""
        script = self.home / "fake-rip"
        script.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, pathlib, sys\n"
            "args = sys.argv[1:]\n"
            "folder = pathlib.Path(args[args.index('--folder') + 1])\n"
            "folder.mkdir(parents=True, exist_ok=True)\n"
            "for name, body in json.loads(os.environ.get('FAKE_RIP_FILES', '{}')).items():\n"
            "    (folder / name).write_text(body)\n"
            f"sys.exit({exit_code})\n"
        )
        script.chmod(0o755)
        self.stub.imports.clear()
        with patch.dict(
            os.environ,
            {
                "EMBER_RIP_BIN": str(script),
                "FAKE_RIP_FILES": json.dumps(files or {"01. Artist - Title.flac": "fake audio"}),
            },
        ):
            yield

    def envelope(self):
        return json.loads(self.out.getvalue())

    def run_action(self, command):
        self.out = io.StringIO()
        store_action(command, self.out)
        return self.envelope()

    def test_suggestions_borrow_the_catalogs_cover(self):
        # A suggestion the library does not hold has no artwork of its
        # own: the catalog names the picture the store shows for it.
        self.stub.search_rows = [
            {
                "id": 3135556,
                "title": "Awake",
                "artist": {"name": "Tycho"},
                "album": {
                    "name": "Awake",
                    "cover_medium": "https://e-cdns-images.dzcdn.net/images/cover/abc/250x250-000000-80-0-0.jpg",
                },
                "duration": 284,
            }
        ]
        state = {
            "recommendations": [
                {
                    "id": "",
                    "title": "Awake",
                    "artist": "Tycho",
                    "album": "",
                    "durationMs": 0,
                    "artworkUrl": None,
                    "source": "remote",
                },
                {
                    "id": "0123456789abcdef",
                    "title": "Held",
                    "artist": "Tycho",
                    "album": "",
                    "durationMs": 1000,
                    "artworkUrl": "https://homelab.example/v1/tracks/0123456789abcdef/artwork",
                    "source": "local",
                },
            ]
        }
        suggestion_covers(state["recommendations"])
        remote, held = state["recommendations"]
        self.assertEqual(
            remote["artworkUrl"],
            "https://e-cdns-images.dzcdn.net/images/cover/abc/250x250-000000-80-0-0.jpg",
        )
        # A row the library already holds keeps its own artwork.
        self.assertEqual(
            held["artworkUrl"],
            "https://homelab.example/v1/tracks/0123456789abcdef/artwork",
        )

    def test_suggestions_without_a_catalog_cover_keep_their_placeholder(self):
        self.stub.search_rows = []
        state = {
            "recommendations": [
                {
                    "id": "",
                    "title": "Nothing",
                    "artist": "Nobody",
                    "album": "",
                    "durationMs": 0,
                    "artworkUrl": None,
                    "source": "remote",
                }
            ]
        }
        suggestion_covers(state["recommendations"])
        self.assertIsNone(state["recommendations"][0]["artworkUrl"])

    def test_search_returns_shaped_hits(self):
        self.stub.search_rows = [
            {
                "id": 3135556,
                "title": "Awake",
                "artist": {"name": "Tycho"},
                "album": {"name": "Awake", "cover_medium": "https://e-cdns-images.dzcdn.net/images/cover/abc/250x250-000000-80-0-0.jpg"},
                "duration": 284,
            },
            # Hostile rows are dropped, never crash the search.
            {"id": "not-a-number", "title": "Bad"},
            {"id": 5, "title": "Also Bad", "artist": "a string, not an object"},
            {"id": 7, "title": 42, "artist": {"name": "Bad"}},
        ]
        self.stub.album_rows = [
            {
                "id": 99,
                "title": "Dive",
                "artist": {"name": "Tycho"},
                "cover_medium": "https://example.com/cover.jpg",
            }
        ]
        envelope = self.run_action({"op": "search", "query": "tycho"})
        self.assertTrue(envelope["ok"])
        hits = envelope["data"]["hits"]
        self.assertEqual(len(hits), 2)
        track = hits[0]
        self.assertEqual(track["id"], "3135556")
        self.assertEqual(track["kind"], "track")
        self.assertEqual(track["title"], "Awake")
        self.assertEqual(track["artist"], "Tycho")
        self.assertEqual(track["album"], "Awake")
        self.assertEqual(track["durationMs"], 284000)
        self.assertIn("e-cdns-images.dzcdn.net", track["artworkUrl"])
        album = hits[1]
        self.assertEqual(album["kind"], "album")
        # A cover on the wrong host is not a safe artwork URL.
        self.assertIsNone(album["artworkUrl"])

    def test_search_requires_a_query(self):
        for query in (None, 5, "", "   ", "x" * 201, "bad\x01query"):
            with self.subTest(query=query):
                with self.assertRaises(RequestError):
                    store_action({"op": "search", "query": query}, io.StringIO())

    def test_search_refuses_invalid_catalog_data(self):
        self.stub.search_rows = {"data": "a hostile string"}
        with self.assertRaises(RuntimeError):
            store_action({"op": "search", "query": "anything"}, io.StringIO())

    def test_download_adds_files_to_the_library(self):
        self.stub.existing = False
        files = {
            "01. Tycho - Awake.flac": "first bytes",
            "02. Tycho - Dive.flac": "second bytes",
        }
        for _ in self.fake_rip(files=files):
            envelope = self.run_action(
                {
                    "op": "download",
                    "items": [{"kind": "album", "id": "99", "title": "Dive", "artist": "Tycho"}],
                }
            )
        self.assertTrue(envelope["ok"])
        self.assertEqual(len(envelope["data"]["added"]), 2)
        self.assertEqual(envelope["data"]["existing"], [])
        self.assertEqual(envelope["data"]["failed"], [])
        sent = dict(self.stub.imports)
        self.assertEqual(set(sent), set(files))
        self.assertEqual(sent["01. Tycho - Awake.flac"], b"first bytes")
        self.assertEqual(sent["02. Tycho - Dive.flac"], b"second bytes")

    def test_download_reuploading_content_is_reported_as_existing(self):
        self.stub.existing = True
        for _ in self.fake_rip(files={"01. Tycho - Awake.flac": "same bytes"}):
            envelope = self.run_action(
                {"op": "download", "items": [{"kind": "track", "id": "3135556"}]}
            )
        self.assertEqual(envelope["data"]["added"], [])
        self.assertEqual(len(envelope["data"]["existing"]), 1)

    def test_download_reports_rip_failures_per_item(self):
        for _ in self.fake_rip(exit_code=1):
            envelope = self.run_action(
                {
                    "op": "download",
                    "items": [
                        {"kind": "track", "id": "1"},
                        {"kind": "track", "id": "2"},
                    ],
                }
            )
        self.assertEqual(envelope["data"]["added"], [])
        self.assertEqual(len(envelope["data"]["failed"]), 2)
        for failure in envelope["data"]["failed"]:
            self.assertIn("streamrip", failure["message"])

    def test_download_without_streamrip_fails_each_item(self):
        with patch.dict(os.environ, {"EMBER_RIP_BIN": "/no/such/rip"}):
            envelope = self.run_action(
                {"op": "download", "items": [{"kind": "track", "id": "1"}]}
            )
        self.assertEqual(envelope["data"]["failed"][0]["message"],
                         "streamrip is not available on this machine.")

    def test_download_validates_the_item_list(self):
        cases = [
            None,
            [],
            [{}],
            [{"kind": "podcast", "id": "1"}],
            [{"kind": "track", "id": "../etc"}],
            [{"kind": "track", "id": "12345678901234567890"}],
            [{"kind": "track"}],
        ]
        for items in cases:
            with self.subTest(items=items):
                with self.assertRaises(RequestError):
                    store_action({"op": "download", "items": items}, io.StringIO())
        with self.assertRaises(RequestError):
            store_action(
                {"op": "download", "items": [{"kind": "track", "id": "1"}] * 21},
                io.StringIO(),
            )

    def test_match_picks_the_artist_and_the_exact_title(self):
        self.stub.search_rows = [
            {"id": 1, "title": "Fall For You", "artist": {"name": "Wrong Artist"}, "duration": 200},
            {"id": 2, "title": "Fall For You (Acoustic)", "artist": {"name": "Secondhand Serenade"}, "duration": 210},
            {"id": 3, "title": "Fall For You", "artist": {"name": "Secondhand Serenade"}, "duration": 211},
        ]
        envelope = self.run_action(
            {"op": "match", "items": [{"title": "Fall For You", "artist": "Secondhand Serenade"}]}
        )
        matches = envelope["data"]["matches"]
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0]["item"]["title"], "Fall For You")
        # The wrong-artist row is never chosen; the exact title wins among
        # the artist matches.
        self.assertEqual(matches[0]["hit"]["id"], "3")

    def test_fetch_downloads_the_best_hit_for_a_suggestion(self):
        # Play and Add on a recommended song the library does not hold run
        # this: resolve the best catalog hit, then download and upload it.
        self.stub.existing = False
        self.stub.search_rows = [
            {"id": 3135556, "title": "Awake", "artist": {"name": "Tycho"}, "duration": 284},
        ]
        for _ in self.fake_rip(files={"01. Tycho - Awake.flac": "first bytes"}):
            envelope = self.run_action({"op": "fetch", "title": "Awake", "artist": "Tycho"})
        self.assertTrue(envelope["ok"])
        data = envelope["data"]
        self.assertTrue(data["matched"])
        self.assertEqual(len(data["added"]), 1)
        self.assertEqual(data["existing"], [])
        self.assertEqual(data["failed"], [])

    def test_fetch_reports_a_suggestion_the_catalog_does_not_have(self):
        self.stub.search_rows = []
        envelope = self.run_action({"op": "fetch", "title": "Sunset", "artist": "Lucki"})
        self.assertTrue(envelope["ok"])
        self.assertEqual(
            envelope["data"],
            {"matched": False, "added": [], "existing": [], "failed": []},
        )

    def test_fetch_asks_the_second_source_when_the_catalog_has_nothing(self):
        # The catalog carries the mainstream; a shared playlist also holds
        # recordings it does not. The server owns that second source.
        self.stub.search_rows = []
        self.stub.fetch_reply = {
            "matched": True,
            "reason": "",
            "source": "soulseek",
            "existing": False,
            "track": {
                "id": "0123456789abcdef",
                "title": "Sunset",
                "artist": "Lucki",
                "album": "",
                "durationMs": 180000,
                "artworkUrl": "",
            },
        }
        envelope = self.run_action({"op": "fetch", "title": "Sunset", "artist": "Lucki"})
        self.assertTrue(envelope["ok"])
        data = envelope["data"]
        self.assertTrue(data["matched"])
        self.assertEqual(len(data["added"]), 1)
        self.assertEqual(data["added"][0]["id"], "0123456789abcdef")
        self.assertEqual(data["existing"], [])
        self.assertEqual(self.stub.fetches, [{"title": "Sunset", "artist": "Lucki"}])

    def test_fetch_reports_a_recording_neither_source_has(self):
        self.stub.search_rows = []
        self.stub.fetch_reply = {
            "matched": False,
            "reason": "no_match",
            "source": "soulseek",
            "existing": False,
            "track": None,
        }
        envelope = self.run_action({"op": "fetch", "title": "Sunset", "artist": "Lucki"})
        self.assertTrue(envelope["ok"])
        self.assertFalse(envelope["data"]["matched"])

    def test_fetch_validates_its_inputs(self):
        for command in (
            {"op": "fetch", "title": None, "artist": "Band"},
            {"op": "fetch", "title": "Song", "artist": ""},
            {"op": "fetch", "title": "bad\x01title", "artist": "Band"},
        ):
            with self.subTest(command=command):
                with self.assertRaises(RequestError):
                    store_action(command, io.StringIO())

    def test_source_search_uses_the_second_source(self):
        self.stub.source_hits = [
            {
                "id": "{\"u\":\"peer\",\"f\":\"Secondhand Serenade - Fall For You.flac\",\"s\":123}",
                "title": "Fall For You",
                "artist": "Secondhand Serenade",
                "extension": "flac",
                "size": 123,
                "username": "peer",
                "filename": "Secondhand Serenade - Fall For You.flac",
                "free": True,
                "queue": 0,
            }
        ]
        envelope = self.run_action({"op": "source_search", "query": "fall for you"})
        self.assertTrue(envelope["ok"])
        self.assertEqual(len(envelope["data"]["hits"]), 1)
        self.assertIn("q=fall%20for%20you", self.stub.source_searches[0])

    def test_source_download_adds_the_chosen_file(self):
        self.stub.source_download_reply = {
            "matched": True,
            "reason": "",
            "source": "soulseek",
            "existing": False,
            "track": {
                "id": "0123456789abcdef",
                "title": "Fall For You",
                "artist": "Secondhand Serenade",
                "album": "",
                "durationMs": 184000,
                "artworkUrl": "",
            },
        }
        envelope = self.run_action(
            {"op": "source_download", "id": "{\"u\":\"peer\",\"f\":\"x\",\"s\":1}"}
        )
        self.assertTrue(envelope["ok"])
        self.assertEqual(envelope["data"]["added"][0]["title"], "Fall For You")
        self.assertEqual(
            self.stub.source_downloads,
            [{"id": "{\"u\":\"peer\",\"f\":\"x\",\"s\":1}"}],
        )

    def test_source_download_reports_a_failed_fetch(self):
        self.stub.source_download_reply = {
            "matched": False,
            "reason": "refused",
            "source": "soulseek",
            "existing": False,
            "track": None,
        }
        envelope = self.run_action(
            {"op": "source_download", "id": "{\"u\":\"peer\",\"f\":\"x\",\"s\":1}"}
        )
        self.assertTrue(envelope["ok"])
        self.assertEqual(envelope["data"]["failed"][0]["message"], "The file was not shared.")

    def test_source_ops_validate_their_input(self):
        for command in (
            {"op": "source_search", "query": ""},
            {"op": "source_search", "query": "bad\x01query"},
            {"op": "source_download", "id": ""},
            {"op": "source_download", "id": None},
        ):
            with self.subTest(command=command):
                with self.assertRaises(RequestError):
                    store_action(command, io.StringIO())

    def test_match_refuses_wrong_artists(self):
        # An ambiguous title with the wrong artist finds nothing rather than
        # downloading a stranger's song.
        self.stub.search_rows = [
            {"id": 1, "title": "Drown Me", "artist": {"name": "Someone Else Entirely"}, "duration": 100},
        ]
        envelope = self.run_action(
            {"op": "match", "items": [{"title": "Drown Me", "artist": "Misery"}]}
        )
        self.assertIsNone(envelope["data"]["matches"][0]["hit"])

    def test_match_accepts_collaborative_rows(self):
        self.stub.search_rows = [
            {"id": 9, "title": "r u kitten me right meow?", "artist": {"name": "Catalyst"}, "duration": 90},
        ]
        envelope = self.run_action(
            {"op": "match", "items": [{"title": "r u kitten me right meow?", "artist": "Catalyst..., Lucideadlimb"}]}
        )
        self.assertEqual(envelope["data"]["matches"][0]["hit"]["id"], "9")

    def test_match_rejects_lookalike_artists(self):
        # "Misery" is not "Misery and Company": a substring that doubles the
        # length is a different band, however well the title matches.
        self.stub.search_rows = [
            {"id": 4, "title": "Let Me Drown", "artist": {"name": "Misery and Company"}, "duration": 200},
        ]
        envelope = self.run_action(
            {"op": "match", "items": [{"title": "Drown Me", "artist": "Misery"}]}
        )
        self.assertIsNone(envelope["data"]["matches"][0]["hit"])

    def test_match_prefers_the_plain_recording_over_editions(self):
        self.stub.search_rows = [
            {"id": 8, "title": "Song (Live)", "artist": {"name": "Band"}, "duration": 200},
            {"id": 9, "title": "Song", "artist": {"name": "Band"}, "duration": 200},
        ]
        envelope = self.run_action(
            {"op": "match", "items": [{"title": "Song (Deluxe)", "artist": "Band"}]}
        )
        # The exact title fires first when it exists; edition markers are
        # stripped only to rescue rows like "Creep - 2017 Remaster".
        self.assertEqual(envelope["data"]["matches"][0]["hit"]["id"], "9")

    def test_match_validates_the_item_list(self):
        for items in (None, [], "text", [{"title": "Only"}], [{"title": 5, "artist": "x"}], "x" * 1):
            with self.subTest(items=items):
                with self.assertRaises(RequestError):
                    store_action({"op": "match", "items": items}, io.StringIO())
        with self.assertRaises(RequestError):
            store_action(
                {"op": "match", "items": [{"title": "A", "artist": "B"}] * 21},
                io.StringIO(),
            )

    def test_unknown_operations_are_refused(self):
        for command in (None, {}, {"op": "purchase"}):
            with self.subTest(command=command):
                with self.assertRaises(RequestError):
                    store_action(command, io.StringIO())


if __name__ == "__main__":
    unittest.main()
