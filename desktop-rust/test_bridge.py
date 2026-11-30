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

    def test_non_local_ids_and_foreign_artwork_are_refused(self):
        for track_id in ("dm4tkSNKfFI", "0123456789ABCDEF", "", None):
            with self.subTest(track_id=track_id):
                with self.assertRaises(ValueError):
                    request_track({**TRACK, "id": track_id})
        for url in (
            f"http://music.example/v1/tracks/{TRACK['id']}/artwork",
            "https://i.ytimg.com/vi/dm4tkSNKfFI/default.jpg",
            f"https://music.example/v1/tracks/{TRACK['id']}/audio",
            f"https://music.example/elsewhere/v1/tracks/{TRACK['id']}/artwork",
            f"https://music.example/v1/tracks/{TRACK['id']}/artwork/",
        ):
            with self.subTest(url=url):
                self.assertIsNone(bounded_artwork_url(url, TRACK["id"]))
        for url in (
            f"https://music.example/v1/tracks/{TRACK['id']}/artwork",
            f"https://music.example/ember/v1/tracks/{TRACK['id']}/artwork",
            f"http://127.0.0.1:18080/v1/tracks/{TRACK['id']}/artwork",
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


if __name__ == "__main__":
    unittest.main()
