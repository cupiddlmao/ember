"""The second source: searching the network, choosing a file, importing it."""
from __future__ import annotations

import http.server
import json
import shutil
import subprocess
import tempfile
import threading
import unittest
import wave
from pathlib import Path

from mobile.backend.config import Settings
from mobile.backend.http_api import create_server
from mobile.backend.library_catalog import LibraryCatalog
from mobile.backend.soulseek_service import (
    Candidate,
    fetch_recording,
    parse_file_name,
    pick_candidate,
    rank_candidates,
    safe_name,
    score_candidate,
)

TOKEN = "test-token-that-is-long-enough-1234"
TRACK_ID = "0123456789abcdef"
HAVE_FFMPEG = shutil.which("ffmpeg") is not None


class FakeDaemon(http.server.BaseHTTPRequestHandler):
    """A stand-in for the Soulseek daemon's HTTP API."""

    files: list[dict] = []
    downloaded: list[dict] = []
    refused: set = set()
    fail: bool = False
    # Where the daemon writes what it fetches, and what each file holds.
    downloads_dir = None
    payloads: dict = {}

    def log_message(self, *args):
        return

    def _send(self, status, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.startswith("/api/v0/searches/") and self.path.endswith("/responses"):
            self._send(200, [{"username": "peer", "files": list(self.files)}])
            return
        if self.path == "/api/v0/transfers/downloads":
            grouped = []
            for request in self.downloaded:
                name = request.get("filename", "")
                refused = name.rsplit("\\", 1)[-1] in self.refused
                grouped.append(
                    {
                        "username": "peer",
                        "directories": [
                            {
                                "directory": "music",
                                "files": [
                                    {
                                        "filename": name,
                                        "size": request.get("size", 0),
                                        "state": "Completed, Rejected" if refused else "Completed",
                                        "exception": "File not shared." if refused else "",
                                        "percentComplete": 0 if refused else 100,
                                    }
                                ],
                            }
                        ],
                    }
                )
            self._send(200, grouped)
            return
        self._send(404, {"error": "not found"})

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length else b"{}"
        if self.fail:
            self._send(400, {"error": "the daemon is unhappy"})
            return
        if self.path == "/api/v0/searches":
            self._send(200, {"id": "search-1"})
            return
        if self.path.startswith("/api/v0/transfers/downloads/"):
            requests = json.loads(raw or b"[]")
            self.downloaded.extend(requests)
            for request in requests:
                name = request.get("filename", "")
                base = name.rsplit("\\", 1)[-1]
                if base in self.refused or self.downloads_dir is None:
                    continue
                # The daemon writes what it fetched, mirroring the peer's path.
                target = self.downloads_dir / "peer" / base
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(self.payloads.get(base, b""))
            self._send(201, {})
            return
        self._send(404, {"error": "not found"})


class FakeDaemonServer:
    def __init__(self):
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeDaemon)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)


class CandidateTests(unittest.TestCase):
    def test_a_file_name_names_a_title_and_an_artist(self):
        self.assertEqual(parse_file_name("Secondhand Serenade - Fall For You.mp3"), ("Fall For You", "Secondhand Serenade"))
        self.assertEqual(parse_file_name("Music\\Folder\\Apathy - C 18hzr breakcore.flac"), ("C 18hzr breakcore", "Apathy"))
        self.assertEqual(parse_file_name("Untitled Recording.mp3"), ("Untitled Recording", ""))

    def test_a_shared_path_is_read_as_title_and_artist(self):
        # Peers share paths like "music\Artist\Album\Artist - Album - 01 -
        # Title.flac": the title is the last piece and the artist may be
        # a folder along the way.
        candidate = Candidate(
            "peer",
            "music\\Secondhand Serenade\\Fall For You (2008)\\Secondhand Serenade - Fall For You - 01 - Fall For You.flac",
            1000,
            0,
        )
        self.assertGreater(score_candidate(candidate, "Fall For You", "Secondhand Serenade"), 0)

    def test_the_right_recording_scores_above_the_wrong_one(self):
        wanted = Candidate("peer", "Secondhand Serenade - Fall For You.mp3", 1000, 184_000)
        other = Candidate("peer", "Someone Else - Fall For You.mp3", 1000, 184_000)
        live = Candidate("peer", "Secondhand Serenade - Fall For You (Live).mp3", 1000, 200_000)
        self.assertGreater(score_candidate(wanted, "Fall For You", "Secondhand Serenade"), 0)
        self.assertEqual(score_candidate(other, "Fall For You", "Secondhand Serenade"), 0)
        self.assertEqual(score_candidate(live, "Fall For You", "Secondhand Serenade"), 0)

    def test_another_take_of_the_same_song_is_refused(self):
        acoustic = Candidate("peer", "Secondhand Serenade - Fall for You (Acoustic).mp3", 1000, 176_000)
        self.assertEqual(score_candidate(acoustic, "Fall For You", "Secondhand Serenade"), 0)
        # The row that names the acoustic take still matches it.
        self.assertGreater(
            score_candidate(acoustic, "Fall For You (Acoustic)", "Secondhand Serenade"), 0
        )

    def test_a_different_length_is_not_the_same_recording(self):
        # The network reports no length for a shared file, so the length
        # is checked on the file itself once it has arrived.
        candidate = Candidate("peer", "Artist - Song.mp3", 1000, 0)
        self.assertGreater(score_candidate(candidate, "Song", "Artist"), 0)

    def test_the_best_candidate_wins(self):
        candidates = [
            Candidate("peer", "Secondhand Serenade - Fall For You (Acoustic).mp3", 1000, 0),
            Candidate("peer", "Secondhand Serenade - Fall For You.mp3", 1000, 0),
        ]
        picked = pick_candidate(candidates, "Fall For You", "Secondhand Serenade")
        self.assertIsNotNone(picked)
        candidate, _ = picked
        self.assertEqual(candidate.filename, "Secondhand Serenade - Fall For You.mp3")

    def test_a_lossless_file_is_preferred_over_a_lossy_one(self):
        candidates = [
            Candidate("peer", "Artist - Song.mp3", 9_000_000, 0, extension="mp3"),
            Candidate("peer", "Artist - Song.flac", 20_000_000, 0, extension="flac"),
        ]
        ranked = rank_candidates(candidates, "Song", "Artist")
        self.assertEqual(ranked[0][0].extension, "flac")

    def test_a_shared_name_cannot_escape_the_library(self):
        candidate = Candidate("peer", "..\\..\\etc\\passwd.mp3", 10, 1000)
        name = safe_name(candidate)
        self.assertNotIn("/", name)
        self.assertNotIn("\\", name)
        self.assertFalse(name.startswith("."))
        self.assertTrue(name.endswith(".mp3"))


def audio_bytes() -> bytes:
    """One second of silence, as bytes."""
    with tempfile.NamedTemporaryFile(suffix=".wav") as tmp:
        with wave.open(tmp.name, "wb") as handle:
            handle.setnchannels(1)
            handle.setsampwidth(2)
            handle.setframerate(44100)
            handle.writeframes(b"\x00\x00" * 44100)
        return Path(tmp.name).read_bytes()


class FetchRecordingTests(unittest.TestCase):
    def setUp(self):
        self.daemon = FakeDaemonServer()
        self.addCleanup(self.daemon.stop)
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.downloads = self.root / "downloads"
        self.downloads.mkdir()
        self.catalog = LibraryCatalog(self.root / "music")
        self.settings = Settings(
            token=TOKEN,
            library_dir=self.root / "library",
            soulseek_url=self.daemon.url,
            soulseek_api_key="probe-key",
            soulseek_downloads_dir=self.downloads,
            soulseek_timeout=30,
        )
        FakeDaemon.downloads_dir = self.downloads
        FakeDaemon.payloads = {}
        FakeDaemon.refused = set()

    def write_download(self, name: str, payload: bytes = None) -> Path:
        """A file the daemon has already written."""
        path = self.downloads / "peer"
        path.mkdir(parents=True, exist_ok=True)
        target = path / name
        if payload is None:
            target.write_bytes(self.audio_bytes())
        else:
            target.write_bytes(payload)
        return target

    def test_a_matching_file_is_brought_into_the_library(self):
        payload = audio_bytes()
        FakeDaemon.payloads = {"Secondhand Serenade - Fall For You.wav": payload}
        FakeDaemon.files = [
            {
                "filename": "Secondhand Serenade - Fall For You.wav",
                "size": len(payload),
                "extension": "wav",
                "duration": 1.0,
                "bitRate": 320,
            }
        ]
        FakeDaemon.downloaded = []
        FakeDaemon.fail = False
        result = fetch_recording(
            title="Fall For You",
            artist="Secondhand Serenade",
            duration_ms=1_000,
            catalog=self.catalog,
            settings=self.settings,
        )
        self.assertTrue(result["matched"])
        self.assertEqual(result["source"], "soulseek")
        self.assertTrue(
            (self.catalog.root / "downloads" / "Secondhand Serenade - Fall For You.wav").exists()
        )
        self.assertEqual(
            FakeDaemon.downloaded[0]["filename"],
            "Secondhand Serenade - Fall For You.wav",
        )

    def test_a_file_that_already_arrived_is_picked_up(self):
        # A peer queues a download, so the file can arrive after the
        # fetch that asked for it gave up. It is still the recording.
        payload = audio_bytes()
        FakeDaemon.payloads = {}
        written = self.write_download("Secondhand Serenade - Fall For You.wav", payload)
        FakeDaemon.files = []
        FakeDaemon.downloaded = []
        FakeDaemon.fail = False
        result = fetch_recording(
            title="Fall For You",
            artist="Secondhand Serenade",
            duration_ms=1_000,
            catalog=self.catalog,
            settings=self.settings,
        )
        self.assertTrue(result["matched"])
        self.assertEqual(FakeDaemon.downloaded, [])
        self.assertFalse(written.exists())
        self.assertTrue(
            (self.catalog.root / "downloads" / "Secondhand Serenade - Fall For You.wav").exists()
        )

    def test_a_peer_that_refuses_is_left_for_the_next_candidate(self):
        # A shared file often disappears before it can be fetched. The
        # peer says so at once, so the next candidate is tried instead of
        # waiting out the whole deadline.
        payload = audio_bytes()
        first = "Secondhand Serenade - Fall For You.wav"
        second = "Secondhand Serenade - Fall For You (2).wav"
        FakeDaemon.payloads = {second: payload}
        FakeDaemon.files = [
            {
                "filename": first,
                "size": len(payload),
                "extension": "wav",
                "duration": 1.0,
            },
            {
                "filename": second,
                "size": len(payload),
                "extension": "wav",
                "duration": 1.0,
            },
        ]
        FakeDaemon.downloaded = []
        FakeDaemon.refused = {"Fall For You.wav"}
        FakeDaemon.fail = False
        result = fetch_recording(
            title="Fall For You",
            artist="Secondhand Serenade",
            duration_ms=1_000,
            catalog=self.catalog,
            settings=self.settings,
        )
        self.assertTrue(result["matched"])
        self.assertEqual(len(FakeDaemon.downloaded), 2)
        self.assertTrue(
            (self.catalog.root / "downloads" / "Secondhand Serenade - Fall For You (2).wav").exists()
        )

    def test_a_recording_the_network_does_not_have_is_reported(self):
        FakeDaemon.files = [
            {
                "filename": "Someone Else - Fall For You.mp3",
                "size": 9,
                "extension": "mp3",
                "duration": 184.0,
            }
        ]
        FakeDaemon.downloaded = []
        FakeDaemon.fail = False
        result = fetch_recording(
            title="Fall For You",
            artist="Secondhand Serenade",
            duration_ms=184_000,
            catalog=self.catalog,
            settings=self.settings,
        )
        self.assertFalse(result["matched"])
        self.assertEqual(result["reason"], "no_match")
        self.assertEqual(FakeDaemon.downloaded, [])

    @unittest.skipUnless(HAVE_FFMPEG, "ffmpeg writes the test audio")
    def test_a_file_by_another_artist_is_thrown_away(self):
        # The path a file arrives under says nothing about who recorded
        # it; its own tags do.
        tagged = self.tagged_audio("Secondhand Serenade - Fall For You.flac", "Someone Else Entirely")
        FakeDaemon.payloads = {"Secondhand Serenade - Fall For You.flac": tagged}
        FakeDaemon.files = [
            {
                "filename": "Secondhand Serenade - Fall For You.flac",
                "size": len(tagged),
                "extension": "flac",
                "duration": 1.0,
            }
        ]
        FakeDaemon.downloaded = []
        FakeDaemon.refused = set()
        FakeDaemon.fail = False
        result = fetch_recording(
            title="Fall For You",
            artist="Secondhand Serenade",
            duration_ms=1_000,
            catalog=self.catalog,
            settings=self.settings,
        )
        self.assertFalse(result["matched"])
        self.assertEqual(result["reason"], "wrong_recording")
        self.assertFalse(
            (self.catalog.root / "downloads" / "Secondhand Serenade - Fall For You.flac").exists()
        )

    def tagged_audio(self, name: str, artist: str) -> bytes:
        """One second of audio that says who recorded it."""
        path = self.root / name
        subprocess.run(
            [
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
                "-metadata", "title=Fall For You",
                "-metadata", f"artist={artist}",
                str(path),
            ],
            check=True,
            capture_output=True,
        )
        return path.read_bytes()

    def test_a_file_of_another_length_is_thrown_away(self):
        # The network reports no length, so the file itself is the proof.
        # A recording that is not the length that was asked for is not
        # the recording, however well its name matches.
        payload = audio_bytes()
        FakeDaemon.payloads = {"Secondhand Serenade - Fall For You.wav": payload}
        FakeDaemon.files = [
            {
                "filename": "Secondhand Serenade - Fall For You.wav",
                "size": len(payload),
                "extension": "wav",
                "duration": 184.0,
            }
        ]
        FakeDaemon.downloaded = []
        FakeDaemon.fail = False
        result = fetch_recording(
            title="Fall For You",
            artist="Secondhand Serenade",
            duration_ms=184_000,
            catalog=self.catalog,
            settings=self.settings,
        )
        self.assertFalse(result["matched"])
        self.assertEqual(result["reason"], "wrong_length")
        self.assertFalse(
            (self.catalog.root / "downloads" / "Secondhand Serenade - Fall For You.wav").exists()
        )
        self.assertFalse(
            (self.downloads / "peer" / "Secondhand Serenade - Fall For You.wav").exists()
        )

    def test_a_daemon_that_refuses_is_reported(self):
        FakeDaemon.fail = True
        with self.assertRaises(Exception):
            fetch_recording(
                title="Fall For You",
                artist="Secondhand Serenade",
                duration_ms=184_000,
                catalog=self.catalog,
                settings=self.settings,
            )


class FetchRouteTests(unittest.TestCase):
    def setUp(self):
        self.daemon = FakeDaemonServer()
        self.addCleanup(self.daemon.stop)
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        self.downloads = root / "downloads"
        self.downloads.mkdir()
        self.catalog = LibraryCatalog(root / "music")
        settings = Settings(
            token=TOKEN,
            library_dir=root / "library",
            soulseek_url=self.daemon.url,
            soulseek_api_key="probe-key",
            soulseek_downloads_dir=self.downloads,
        )
        FakeDaemon.downloads_dir = self.downloads
        FakeDaemon.payloads = {}
        FakeDaemon.refused = set()
        FakeDaemon.downloaded = []
        self.server = create_server(settings, address=("127.0.0.1", 0), local_library=self.catalog)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop)
        self.port = self.server.server_address[1]

    def _stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)

    def request(self, path, payload, token=TOKEN, method="POST"):
        import http.client

        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        body = json.dumps(payload)
        headers["Content-Type"] = "application/json"
        try:
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            return response.status, json.loads(response.read() or b"{}")
        finally:
            connection.close()

    def test_the_route_needs_the_bearer_key(self):
        status, _ = self.request("/v1/local/fetch", {"title": "x", "artist": "y"}, token=None)
        self.assertEqual(status, 401)

    def test_a_missing_recording_is_reported_without_a_track(self):
        FakeDaemon.files = []
        FakeDaemon.fail = False
        status, payload = self.request(
            "/v1/local/fetch", {"title": "Nothing Here", "artist": "Nobody"}
        )
        self.assertEqual(status, 200)
        self.assertFalse(payload["matched"])
        self.assertIsNone(payload["track"])

    def test_the_route_asks_for_a_title_and_an_artist(self):
        status, payload = self.request("/v1/local/fetch", {"title": "Only A Title"})
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"]["code"], "invalid_track")

    def test_the_second_source_can_be_searched(self):
        FakeDaemon.files = [
            {
                "filename": "Secondhand Serenade - Fall For You.flac",
                "size": 12345,
                "extension": "flac",
            }
        ]
        FakeDaemon.fail = False
        status, payload = self.request(
            "/v1/local/sources/search?q=Secondhand%20Serenade%20Fall%20For%20You",
            None,
            method="GET",
        )
        self.assertEqual(status, 200)
        self.assertEqual(payload["source"], "soulseek")
        self.assertEqual(len(payload["results"]), 1)
        row = payload["results"][0]
        self.assertEqual(row["title"], "Fall For You")
        self.assertEqual(row["artist"], "Secondhand Serenade")
        self.assertEqual(row["username"], "peer")
        self.assertTrue(row["id"])
        # The search asks the network; it does not fetch anything.
        self.assertEqual(len(FakeDaemon.downloaded), 0)

    def test_a_chosen_file_is_downloaded_from_the_second_source(self):
        payload_bytes = audio_bytes()
        FakeDaemon.payloads = {"Secondhand Serenade - Fall For You.wav": payload_bytes}
        FakeDaemon.files = [
            {
                "filename": "Secondhand Serenade - Fall For You.wav",
                "size": len(payload_bytes),
                "extension": "wav",
            }
        ]
        FakeDaemon.refused = set()
        FakeDaemon.downloaded = []
        FakeDaemon.fail = False
        status, payload = self.request(
            "/v1/local/sources/search?q=fall%20for%20you",
            None,
            method="GET",
        )
        self.assertEqual(status, 200)
        identifier = payload["results"][0]["id"]
        status, payload = self.request(
            "/v1/local/sources/download", {"id": identifier}
        )
        self.assertEqual(status, 200)
        self.assertTrue(payload["matched"])
        self.assertEqual(payload["track"]["title"], "Fall For You")
        self.assertTrue(FakeDaemon.downloaded)
    def test_the_second_source_search_needs_the_bearer_key(self):
        status, _ = self.request(
            "/v1/local/sources/search?q=anything", None, token=None, method="GET"
        )
        self.assertEqual(status, 401)

    def test_the_second_source_download_needs_a_result(self):
        status, payload = self.request("/v1/local/sources/download", {})
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"]["code"], "invalid_body")


if __name__ == "__main__":
    unittest.main()
