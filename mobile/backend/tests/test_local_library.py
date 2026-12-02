"""The local music library: scanning, tag fallbacks and the /v1/local routes."""
from __future__ import annotations

import http.client
import json
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path

from mobile.backend.config import Settings
from mobile.backend.http_api import create_server
from mobile.backend.library_catalog import (
    LibraryCatalog,
    TrackEntry,
    parse_filename,
    row_score,
    track_id,
)

TOKEN = "test-token-that-is-long-enough-1234"
HAVE_FFMPEG = shutil.which("ffmpeg") is not None

PNG_1PX = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000d4944415478da63fcff9fa11e000782027e9e77f7f80000000049454e44"
    "ae426082"
)


def make_audio(path: Path, title=None, artist=None, album=None, seconds: int = 1) -> None:
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
    ]
    for key, value in (("title", title), ("artist", artist), ("album", album)):
        if value is not None:
            cmd += ["-metadata", f"{key}={value}"]
    cmd.append(str(path))
    subprocess.run(cmd, check=True)


class FilenameFallbacks(unittest.TestCase):
    def test_observed_naming_patterns(self):
        self.assertEqual(
            parse_filename("01. Abandon the Shore - You Looked Better On Myspace"),
            ("Abandon the Shore", "You Looked Better On Myspace", 1),
        )
        self.assertEqual(
            parse_filename("01-01 - Prices Switch"), ("", "Prices Switch", 1)
        )
        self.assertEqual(
            parse_filename("01 - This Floating World"), ("", "This Floating World", 1)
        )
        self.assertEqual(
            parse_filename("01-a-letter-sent-back-to-me"),
            ("", "a-letter-sent-back-to-me", 1),
        )
        self.assertEqual(parse_filename("01 Secondhand"), ("", "Secondhand", 1))
        self.assertEqual(
            parse_filename("Some Artist - Some Title"),
            ("Some Artist", "Some Title", None),
        )
        self.assertEqual(parse_filename("plainname"), ("", "plainname", None))


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg generates the test audio")
class CatalogScanning(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def scan(self) -> LibraryCatalog:
        catalog = LibraryCatalog(self.root)
        catalog.refresh()
        return catalog

    def test_embedded_tags_win_over_the_filename(self):
        make_audio(
            self.root / "99. Wrong - Wrong.flac",
            title="Real Title", artist="Real Artist", album="Real Album",
        )
        entry = self.scan().all()[0]
        self.assertEqual(entry.title, "Real Title")
        self.assertEqual(entry.artist, "Real Artist")
        self.assertEqual(entry.album, "Real Album")
        self.assertEqual(entry.track_no, 99)  # the filename still names the track no

    def test_duration_comes_from_the_stream(self):
        make_audio(self.root / "tone.flac", title="Tone")
        entry = self.scan().all()[0]
        self.assertTrue(900 <= entry.duration_ms <= 1500, entry.duration_ms)

    def test_untagged_files_fall_back_to_the_filename(self):
        make_audio(self.root / "03. Some Artist - Some Title.mp3")
        entry = self.scan().all()[0]
        self.assertEqual(entry.title, "Some Title")
        self.assertEqual(entry.artist, "Some Artist")
        self.assertEqual(entry.track_no, 3)

    def test_ids_survive_renames_but_not_edits(self):
        make_audio(self.root / "a.flac", title="A", artist="X")
        make_audio(self.root / "b.flac", title="B", artist="X")
        catalog = self.scan()
        first, second = (entry.id for entry in catalog.all())
        self.assertNotEqual(first, second)
        (self.root / "a.flac").rename(self.root / "renamed.flac")
        catalog.refresh()
        self.assertEqual({entry.id for entry in catalog.all()}, {first, second})

    def test_refresh_sees_additions_and_removals(self):
        make_audio(self.root / "one.flac", title="One")
        catalog = self.scan()
        self.assertEqual(len(catalog.all()), 1)
        make_audio(self.root / "two.flac", title="Two")
        catalog.refresh()
        self.assertEqual(len(catalog.all()), 2)
        (self.root / "two.flac").unlink()
        catalog.refresh()
        self.assertEqual([entry.title for entry in catalog.all()], ["One"])

    def test_hidden_and_system_directories_are_skipped(self):
        (self.root / "lost+found").mkdir()
        (self.root / ".hidden").mkdir()
        make_audio(self.root / "lost+found" / "junk.flac")
        make_audio(self.root / ".hidden" / "secret.flac")
        make_audio(self.root / "keep.flac", title="Keep")
        self.assertEqual([entry.title for entry in self.scan().all()], ["Keep"])

    def test_a_symlink_out_of_the_root_is_cataloged_but_never_served(self):
        make_audio(self.root / "real.flac", title="Real")
        (self.root / "escape.flac").symlink_to(Path("/etc/passwd"))
        catalog = self.scan()
        self.assertEqual(len(catalog.all()), 2)
        for entry in catalog.all():
            served = catalog.audio_path(entry.id)
            if entry.title == "escape":
                self.assertIsNone(served)
            else:
                self.assertIsNotNone(served)

    def test_embedded_artwork_is_found(self):
        import mutagen.flac

        make_audio(self.root / "art.flac", title="Art")
        flac = mutagen.flac.FLAC(self.root / "art.flac")
        picture = mutagen.flac.Picture()
        picture.type = 3
        picture.mime = "image/png"
        picture.data = PNG_1PX
        flac.add_picture(picture)
        flac.save()
        catalog = self.scan()
        entry = catalog.all()[0]
        self.assertTrue(entry.has_art)
        mime, data = catalog.artwork(entry.id)
        self.assertEqual(mime, "image/png")
        self.assertEqual(data, PNG_1PX)

    def test_search_matches_title_artist_and_album(self):
        make_audio(self.root / "1.flac", title="Autumn", artist="At A Loss")
        make_audio(self.root / "2.flac", title="Ship", artist="Aspartame", album="Conservation")
        catalog = self.scan()
        self.assertEqual(
            [entry.title for entry in catalog.search("autumn")], ["Autumn"]
        )
        self.assertEqual(
            sorted(entry.title for entry in catalog.search("aspartame")),
            ["Ship"],
        )
        self.assertEqual(
            [entry.title for entry in catalog.search("conservation")], ["Ship"]
        )
        self.assertEqual(catalog.search("zzz"), [])


class LocalLibraryRoutes(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.catalog = LibraryCatalog(self.root)
        self.server = create_server(
            Settings(
                token=TOKEN,
                music_root=self.root,
                library_dir=self.root / "library",
            ),
            local_library=self.catalog,
        )
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.server.server_address[1]

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.tmp.cleanup()

    def request(self, path, token=TOKEN, method="GET", body=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        merged = dict(headers or {})
        if token is not None:
            merged["Authorization"] = f"Bearer {token}"
        if body is not None:
            body = json.dumps(body)
            merged["Content-Type"] = "application/json"
        try:
            connection.request(method, path, body=body, headers=merged)
            response = connection.getresponse()
            return response.status, response.read(), dict(response.getheaders())
        finally:
            connection.close()

    def test_every_local_route_requires_the_bearer_key(self):
        for path, method, body in (
            ("/v1/local/tracks", "GET", None),
            ("/v1/local/refresh", "POST", None),
            ("/v1/tracks/0123456789abcdef/audio", "GET", None),
        ):
            status, _, _ = self.request(path, token=None, method=method, body=body)
            self.assertEqual(status, 401, path)

    def test_cover_art_needs_no_key(self):
        # The artwork route answers without the bearer key so lock-screen
        # artwork loads keep working; an unknown track is still a 404, never 401.
        status, _, _ = self.request(
            "/v1/tracks/0123456789abcdef/artwork", token=None
        )
        self.assertEqual(status, 404)

    def test_lists_and_searches_the_catalog(self):
        if not HAVE_FFMPEG:
            self.skipTest("ffmpeg generates the test audio")
        make_audio(self.root / "1.flac", title="Autumn", artist="At A Loss", album="Fall")
        make_audio(self.root / "2.mp3", title="Ship", artist="Aspartame")
        self.catalog.refresh()
        status, body, _ = self.request("/v1/local/tracks")
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertEqual(payload["count"], 2)
        row = next(r for r in payload["tracks"] if r["title"] == "Ship")
        self.assertEqual(row["artist"], "Aspartame")
        self.assertIn("durationMs", row)
        status, body, _ = self.request("/v1/local/tracks?q=autumn")
        self.assertEqual(json.loads(body)["count"], 1)

    def test_minted_artwork_urls_are_absolute_and_fetchable(self):
        if not HAVE_FFMPEG:
            self.skipTest("ffmpeg generates the test audio")
        import mutagen.flac

        make_audio(self.root / "art.flac", title="Art", artist="A")
        flac = mutagen.flac.FLAC(self.root / "art.flac")
        picture = mutagen.flac.Picture()
        picture.type = 3
        picture.mime = "image/png"
        picture.data = PNG_1PX
        flac.add_picture(picture)
        flac.save()
        self.catalog.refresh()
        status, body, _ = self.request("/v1/local/tracks")
        self.assertEqual(status, 200)
        row = json.loads(body)["tracks"][0]
        # The minted URL must be fetchable as given: absolute, on the
        # scheme the request actually arrived over.
        self.assertEqual(
            row["artworkUrl"],
            f"http://127.0.0.1:{self.port}/v1/tracks/{row['id']}/artwork",
        )


    def test_audio_streams_whole_and_by_range(self):
        if not HAVE_FFMPEG:
            self.skipTest("ffmpeg generates the test audio")
        make_audio(self.root / "song.flac", title="Song", seconds=2)
        self.catalog.refresh()
        track = self.catalog.all()[0]
        data = (self.root / "song.flac").read_bytes()

        status, body, headers = self.request(f"/v1/tracks/{track.id}/audio")
        self.assertEqual(status, 200)
        self.assertEqual(body, data)
        self.assertEqual(headers.get("Content-Type"), "audio/flac")
        self.assertEqual(headers.get("Accept-Ranges"), "bytes")

        status, body, headers = self.request(
            f"/v1/tracks/{track.id}/audio",
            headers={"Range": "bytes=0-9"},
        )
        self.assertEqual(status, 206)
        self.assertEqual(body, data[:10])
        self.assertEqual(
            headers.get("Content-Range"), f"bytes 0-9/{len(data)}"
        )

        status, body, _ = self.request(
            f"/v1/tracks/{track.id}/audio",
            headers={"Range": "bytes=-16"},
        )
        self.assertEqual(status, 206)
        self.assertEqual(body, data[-16:])

        status, body, headers = self.request(
            f"/v1/tracks/{track.id}/audio",
            headers={"Range": f"bytes={len(data) + 5}-"},
        )
        self.assertEqual(status, 416)
        self.assertEqual(headers.get("Content-Range"), f"bytes */{len(data)}")

    def test_head_returns_no_body(self):
        if not HAVE_FFMPEG:
            self.skipTest("ffmpeg generates the test audio")
        make_audio(self.root / "song.flac", title="Song")
        self.catalog.refresh()
        track = self.catalog.all()[0]
        status, body, _ = self.request(
            f"/v1/tracks/{track.id}/audio", method="HEAD"
        )
        self.assertEqual(status, 200)
        self.assertEqual(body, b"")

    def test_artwork_present_and_missing(self):
        if not HAVE_FFMPEG:
            self.skipTest("ffmpeg generates the test audio")
        import mutagen.flac

        make_audio(self.root / "art.flac", title="Art")
        make_audio(self.root / "plain.flac", title="Plain")
        flac = mutagen.flac.FLAC(self.root / "art.flac")
        picture = mutagen.flac.Picture()
        picture.mime = "image/png"
        picture.data = PNG_1PX
        flac.add_picture(picture)
        flac.save()
        self.catalog.refresh()
        by_title = {entry.title: entry for entry in self.catalog.all()}

        status, body, headers = self.request(
            f"/v1/tracks/{by_title['Art'].id}/artwork", token=None
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Type"), "image/png")
        self.assertEqual(body, PNG_1PX)

        status, _, _ = self.request(
            f"/v1/tracks/{by_title['Plain'].id}/artwork", token=None
        )
        self.assertEqual(status, 404)

    def test_art_alias_serves_the_same_keyless_art(self):
        # The art alias is the one route a public funnel points at; it
        # serves the same bytes as the artwork route, key and all.
        if not HAVE_FFMPEG:
            self.skipTest("ffmpeg generates the test audio")
        import mutagen.flac

        make_audio(self.root / "aliased.flac", title="Aliased")
        make_audio(self.root / "plain.flac", title="Plain")
        flac = mutagen.flac.FLAC(self.root / "aliased.flac")
        picture = mutagen.flac.Picture()
        picture.mime = "image/png"
        picture.data = PNG_1PX
        flac.add_picture(picture)
        flac.save()
        self.catalog.refresh()
        by_title = {entry.title: entry for entry in self.catalog.all()}

        status, body, headers = self.request(
            f"/art/{by_title['Aliased'].id}", token=None
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Type"), "image/png")
        self.assertEqual(body, PNG_1PX)

        status, _, _ = self.request(f"/art/{by_title['Plain'].id}", token=None)
        self.assertEqual(status, 404)

    def test_art_alias_only_matches_whole_track_ids(self):
        # The route's shape is the funnel's whole boundary: anything else
        # never reaches the artwork handler.
        for path in (
            "/art/xyz",
            "/art/0123456789abcde",
            "/art/0123456789abcdef0",
            "/art/0123456789ABCDEF",
            "/art/0123456789abcdef/artwork",
        ):
            status, _, _ = self.request(path, token=None)
            self.assertEqual(status, 401, path)

    def test_revision_follows_catalog_scans(self):
        self.catalog.refresh()
        status, body, _ = self.request("/v1/library/revision")
        self.assertEqual(status, 200)
        first = json.loads(body)["revision"]
        self.assertTrue(first.endswith(":1"))
        # Polling the same generation is stable; a rescan is a change even
        # when no file moved, because its measured rows may have changed.
        self.assertEqual(json.loads(self.request("/v1/library/revision")[1])["revision"], first)
        self.catalog.refresh()
        second = json.loads(self.request("/v1/library/revision")[1])["revision"]
        self.assertNotEqual(second, first)
        self.assertTrue(second.endswith(":2"))

    def test_refresh_rescans_the_root(self):
        if not HAVE_FFMPEG:
            self.skipTest("ffmpeg generates the test audio")
        make_audio(self.root / "one.flac", title="One")
        self.catalog.refresh()
        make_audio(self.root / "two.flac", title="Two")
        status, body, _ = self.request("/v1/local/refresh", method="POST")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["tracks"], 2)
        status, body, _ = self.request("/v1/local/tracks")
        self.assertEqual(json.loads(body)["count"], 2)

    def test_unknown_tracks_are_404(self):
        status, _, _ = self.request("/v1/tracks/0123456789abcdef/audio")
        self.assertEqual(status, 404)


class RowScoreTests(unittest.TestCase):
    """The row-to-catalog matcher: credits, casing, version markers."""

    def entry(self, title, artist="Artist", duration=100_000):
        return TrackEntry(
            id="0123456789abcdef",
            title=title,
            artist=artist,
            album="",
            track_no=None,
            duration_ms=duration,
            size=0,
            format="",
            has_art=False,
            path="",
        )

    def test_artist_parts_split_the_same_whatever_the_case(self):
        # The row's "away with words" splits on " with ", and so must the
        # file's "Away With Words": casing may not decide who a band is.
        row = {"title": "Heaven Sent", "artist": "away with words", "durationMs": 183_962}
        self.assertGreater(
            row_score(row, self.entry("Heaven Sent", "Away With Words", 184_000)), 0
        )

    def test_a_feat_credit_is_not_a_different_title(self):
        row = {
            "title": "Caviar (feat. Chino Moreno)",
            "artist": "Dance Gavin Dance",
            "durationMs": 256_346,
        }
        self.assertGreater(
            row_score(row, self.entry("Caviar", "Dance Gavin Dance", 256_000)), 0
        )

    def test_a_feat_credit_on_the_file_matches_too(self):
        row = {
            "title": "r u kitten me right meow?",
            "artist": "Catalyst, Lucideadlimb",
            "durationMs": 137_757,
        }
        self.assertGreater(
            row_score(
                row,
                self.entry("r u kitten me right meow? (feat. Lucideadlimb)", "Catalyst", 138_000),
            ),
            0,
        )

    def test_version_markers_still_refuse(self):
        row = {"title": "Fall For You", "artist": "Secondhand Serenade", "durationMs": 184_000}
        self.assertEqual(
            row_score(row, self.entry("Fall for You (Acoustic)", "Secondhand Serenade", 176_000)),
            0,
        )
        row = {"title": "Sheets", "artist": "quannnic", "durationMs": 198_000}
        self.assertEqual(
            row_score(row, self.entry("Sheets (Demo)", "quannnic", 198_000)), 0
        )


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg generates the test audio")
class PublicBaseMinting(unittest.TestCase):
    def test_configured_public_base_mints_the_artwork_urls(self):
        # Behind a reverse proxy the address clients use - including its
        # path prefix - is in no request header, so it is configured once
        # and wins over the Host header.
        import mutagen.flac

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        make_audio(root / "art.flac", title="Art", artist="A")
        flac = mutagen.flac.FLAC(root / "art.flac")
        picture = mutagen.flac.Picture()
        picture.type = 3
        picture.mime = "image/png"
        picture.data = PNG_1PX
        flac.add_picture(picture)
        flac.save()
        catalog = LibraryCatalog(root)
        catalog.refresh()
        server = create_server(
            Settings(
                token=TOKEN,
                music_root=root,
                library_dir=root / "library",
                public_base="https://music.example/ember",
            ),
            local_library=catalog,
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            connection = http.client.HTTPConnection(
                "127.0.0.1", server.server_address[1], timeout=5
            )
            connection.request(
                "GET", "/v1/local/tracks", headers={"Authorization": f"Bearer {TOKEN}"}
            )
            row = json.loads(connection.getresponse().read())["tracks"][0]
            self.assertEqual(
                row["artworkUrl"],
                f"https://music.example/ember/v1/tracks/{row['id']}/artwork",
            )
            connection.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

class UnconfiguredLibraryRoutes(unittest.TestCase):
    def test_without_a_music_root_the_routes_say_unavailable(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            server = create_server(
                Settings(
                    token=TOKEN,
                    library_dir=base / "library",
                )
            )
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                port = server.server_address[1]
                connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                connection.request(
                    "GET", "/v1/local/tracks",
                    headers={"Authorization": f"Bearer {TOKEN}"},
                )
                response = connection.getresponse()
                self.assertEqual(response.status, 503)
                code = json.loads(response.read())["error"]["code"]
                self.assertEqual(code, "library_unavailable")
                connection.close()
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg generates the test audio")
# The upload route: a desktop or phone adds one recording to the library.
class ImportRoutes(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.catalog = LibraryCatalog(
            self.root, gains_path=self.root / "library" / ".replaygain.json"
        )
        self.server = create_server(
            Settings(
                token=TOKEN,
                music_root=self.root,
                library_dir=self.root / "library",
            ),
            local_library=self.catalog,
        )
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.server.server_address[1]

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.tmp.cleanup()

    def upload(self, name, data, token=TOKEN, declared=None):
        import urllib.parse

        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        if declared is not None:
            headers["Content-Length"] = str(declared)
        query = urllib.parse.quote(name) if name is not None else ""
        try:
            connection.request(
                "POST", f"/v1/local/import?name={query}", body=data, headers=headers
            )
            response = connection.getresponse()
            return response.status, response.read()
        finally:
            connection.close()

    def audio_bytes(self, name="track.flac", title="Song", artist="Artist", seconds=1):
        source = self.root / name
        make_audio(source, title=title, artist=artist, album="Album", seconds=seconds)
        data = source.read_bytes()
        source.unlink()
        return data

    def test_import_needs_the_bearer_key(self):
        status, body = self.upload("Song.flac", b"anything", token=None)
        self.assertEqual(status, 401)
        self.assertIn(b"unauthorized", body)

    def test_names_must_be_plain_audio_file_names(self):
        for name in (
            "",
            "../Escape.flac",
            "/etc/passwd",
            "..\\Escape.flac",
            ".hidden.flac",
            "Song.txt",
            "No Extension",
            "Bad\x01Name.flac",
        ):
            status, body = self.upload(name, b"whatever")
            self.assertEqual(status, 400, name)
            self.assertIn(b"invalid_name", body)

    def test_rejects_bytes_that_are_not_audio(self):
        status, body = self.upload("Song.flac", b"not a recording" * 64)
        self.assertEqual(status, 400)
        self.assertIn(b"invalid_audio", body)
        # The refused file leaves nothing behind, not even a partial.
        self.assertEqual(list((self.root / "downloads").glob("*")), [])

    def test_rejects_an_oversized_declaration_before_reading(self):
        status, body = self.upload(
            "Song.flac", b"", declared=256 * 1024 * 1024 + 1
        )
        self.assertEqual(status, 413)
        self.assertIn(b"too_large", body)

    def test_imports_a_track_and_makes_it_playable(self):
        data = self.audio_bytes(title="Imported Song")
        status, body = self.upload("Imported Song.flac", data)
        self.assertEqual(status, 200, body)
        row = json.loads(body)
        self.assertFalse(row["existing"])
        self.assertEqual(row["track"]["title"], "Imported Song")
        self.assertEqual(
            row["track"]["id"], track_id(self.root / "downloads" / "Imported Song.flac", len(data))
        )
        # Searchable and streamable the moment the reply arrives.
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        connection.request(
            "GET", "/v1/local/tracks?q=Imported",
            headers={"Authorization": f"Bearer {TOKEN}"},
        )
        listed = json.loads(connection.getresponse().read())
        self.assertEqual([t["title"] for t in listed["tracks"]], ["Imported Song"])
        connection.request(
            "GET", f"/v1/tracks/{row['track']['id']}/audio",
            headers={"Authorization": f"Bearer {TOKEN}"},
        )
        served = connection.getresponse()
        self.assertEqual(served.status, 200)
        self.assertEqual(served.read(), data)
        connection.close()

    def test_imports_are_measured_for_replaygain(self):
        status, body = self.upload("Measured.flac", self.audio_bytes(title="Measured"))
        self.assertEqual(status, 200, body)
        row = json.loads(body)["track"]
        # The row answers with its measurement already filled in.
        self.assertIsInstance(row["gainDb"], (int, float))
        self.assertTrue(abs(row["gainDb"]) <= 60, row["gainDb"])
        self.assertTrue(0 < row["peak"] <= 4, row["peak"])
        self.assertEqual(self.catalog.get(row["id"]).gain_db, row["gainDb"])
        # And it is recorded in the import sidecar, so it survives restarts.
        rows = json.loads(
            (self.root / "library" / ".replaygain.json").read_text()
        )["tracks"]
        self.assertEqual(rows[row["id"]]["gain_db"], row["gainDb"])

    def test_reimporting_identical_content_is_idempotent(self):
        data = self.audio_bytes(title="Twice")
        status, body = self.upload("Twice.flac", data)
        self.assertEqual(status, 200)
        first = json.loads(body)["track"]
        status, body = self.upload("Twice Again.flac", data)
        self.assertEqual(status, 200, body)
        again = json.loads(body)
        self.assertTrue(again["existing"])
        self.assertEqual(again["track"]["id"], first["id"])
        # One recording in the library, one file on disk.
        self.assertEqual(len(self.catalog.all()), 1)
        self.assertEqual(
            [p.name for p in (self.root / "downloads").iterdir()], ["Twice.flac"]
        )

    def test_a_different_recording_cannot_take_an_existing_name(self):
        status, _ = self.upload("Taken.flac", self.audio_bytes(title="First"))
        self.assertEqual(status, 200)
        status, body = self.upload("Taken.flac", self.audio_bytes(title="Second"))
        self.assertEqual(status, 409)
        self.assertIn(b"name_in_use", body)
        self.assertEqual(self.catalog.all()[0].title, "First")

    def test_downloading_the_same_recording_again_answers_with_the_stored_one(self):
        # A store download is not byte-for-byte reproducible: the audio
        # carries a timestamp, so the same song arrives as different content.
        # The name is how this collection names a recording, so the second
        # copy answers with the recording already held instead of refusing:
        # fetching a suggestion twice stays harmless.
        status, body = self.upload("Again.flac", self.audio_bytes(title="Again"))
        self.assertEqual(status, 200, body)
        held = json.loads(body)["track"]
        status, body = self.upload(
            "Again.flac", self.audio_bytes(title="Again", seconds=2)
        )
        self.assertEqual(status, 200, body)
        payload = json.loads(body)
        self.assertTrue(payload["existing"])
        self.assertEqual(payload["track"]["id"], held["id"])
        # One recording in the library, one file on disk.
        self.assertEqual(len(self.catalog.all()), 1)
        self.assertEqual(
            [p.name for p in (self.root / "downloads").iterdir()], ["Again.flac"]
        )

    def test_add_file_refuses_junk_and_paths_outside_the_root(self):
        downloads = self.root / "downloads"
        downloads.mkdir()
        junk = downloads / "junk.flac"
        junk.write_bytes(b"noise" * 32)
        with self.assertRaises(ValueError):
            self.catalog.add_file(junk)
        with self.assertRaises(ValueError):
            self.catalog.add_file(self.root.parent / "elsewhere.flac")
        good = downloads / "good.flac"
        make_audio(good, title="Good", artist="A", album="B", seconds=1)
        entry, created = self.catalog.add_file(good)
        self.assertTrue(created)
        self.assertEqual(entry.path, "downloads/good.flac")
        self.assertEqual(self.catalog.add_file(good), (entry, False))


class UnconfiguredImportRoutes(unittest.TestCase):
    def test_import_without_a_library_is_refused(self):
        server = create_server(
            Settings(token=TOKEN, library_dir=Path(tempfile.mkdtemp()))
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            connection = http.client.HTTPConnection(
                "127.0.0.1", server.server_address[1], timeout=5
            )
            connection.request(
                "POST", "/v1/local/import?name=Song.flac", body=b"x",
                headers={"Authorization": f"Bearer {TOKEN}"},
            )
            response = connection.getresponse()
            self.assertEqual(response.status, 503)
            self.assertEqual(json.loads(response.read())["error"]["code"], "library_unavailable")
            connection.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
