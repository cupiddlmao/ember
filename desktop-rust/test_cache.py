import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import bridge

TRACK = {
    "id": "0123456789abcdef",
    "name": "Awake",
    "artists": ["Tycho"],
    "album": "Awake",
    "duration_ms": 284000,
}
STREAM = f"https://music.example/v1/tracks/{TRACK['id']}/audio"


class CacheTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, {"XDG_CACHE_HOME": self.temp.name})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.temp.cleanup()

    def download(self, track, directory):
        path = Path(directory) / "audio.flac"
        path.write_bytes(b"fake audio")
        return track, path

    def test_cold_cache_repeat_hit_and_clear(self):
        self.assertIsNone(bridge.cached_audio(TRACK))
        with patch.object(bridge, "fetch_audio", side_effect=self.download) as download:
            bridge.cache_action("download", TRACK)
            uri = bridge.cached_audio(TRACK)
            self.assertTrue(uri.startswith("file:///"))
            bridge.cache_action("download", TRACK)
            self.assertEqual(download.call_count, 1)
            bridge.cache_action("clear_cache")
            self.assertIsNone(bridge.cached_audio(TRACK))

    def test_a_refused_download_does_not_leave_a_cached_entry(self):
        with patch.object(bridge, "fetch_audio", side_effect=RuntimeError("refused")):
            with self.assertRaises(RuntimeError):
                bridge.cache_action("download", TRACK)
        self.assertIsNone(bridge.cached_audio(TRACK))

    def test_resolve_uses_cache_before_the_authenticated_stream(self):
        request = {"action": "resolve", "track": TRACK}
        with patch.object(bridge, "fetch_audio", side_effect=self.download):
            bridge.cache_action("download", TRACK)
        output = io.StringIO()
        with patch.object(bridge, "read_request", return_value=request), patch.object(
            bridge, "audio_url"
        ) as audio_url:
            bridge.run(output)
            audio_url.assert_not_called()
        payload = json.loads(output.getvalue())["data"]
        self.assertEqual(payload["track"]["artists"], ["Tycho"])
        self.assertTrue(payload["stream_url"].startswith("file:///"))

    def test_a_cache_miss_streams_from_the_local_server_without_downloading(self):
        request = {"action": "resolve", "track": TRACK}
        output = io.StringIO()
        with patch.object(bridge, "read_request", return_value=request), patch.object(
            bridge, "fetch_audio", side_effect=AssertionError("must not download")
        ), patch.object(bridge, "audio_url", return_value=STREAM) as audio_url:
            bridge.run(output)
            audio_url.assert_called_once_with(TRACK["id"])
        self.assertEqual(json.loads(output.getvalue())["data"]["stream_url"], STREAM)

    def test_cache_storage_failure_does_not_block_stream_resolution(self):
        request = {"action": "resolve", "track": TRACK}
        output = io.StringIO()
        with patch.object(
            bridge, "cache_store", side_effect=OSError("disk unavailable")
        ), patch.object(bridge, "read_request", return_value=request), patch.object(
            bridge, "audio_url", return_value=STREAM
        ):
            bridge.run(output)
        self.assertEqual(json.loads(output.getvalue())["data"]["stream_url"], STREAM)

    def test_eviction_and_interrupted_download_cleanup(self):
        store = bridge.cache_store()
        store.limit = 10
        second = dict(TRACK, id="fedcba9876543210")
        with patch.object(bridge, "fetch_audio", side_effect=self.download), patch.object(
            bridge, "cache_store", return_value=store
        ):
            bridge.cache_action("download", TRACK)
            bridge.cache_action("download", second)
        self.assertIsNone(store.lookup(TRACK))
        self.assertIsNotNone(store.lookup(second))
        orphan = store.cache_root / "ab" / "orphan.webm"
        orphan.parent.mkdir(exist_ok=True)
        orphan.write_bytes(b"orphan")
        abandoned = store.cache_root / "tmp" / "audio-abandoned"
        abandoned.mkdir(parents=True)
        (abandoned / "part").write_bytes(b"partial")
        bridge.cache_action("download", second)
        self.assertFalse(orphan.exists())
        self.assertFalse(abandoned.exists())
        self.assertIsNotNone(store.lookup(second))

    def test_missing_cached_file_is_a_miss(self):
        with patch.object(bridge, "fetch_audio", side_effect=self.download):
            bridge.cache_action("download", TRACK)
        bridge.cache_store().lookup(TRACK)["path"].unlink()
        self.assertIsNone(bridge.cached_audio(TRACK))


if __name__ == "__main__":
    unittest.main()
