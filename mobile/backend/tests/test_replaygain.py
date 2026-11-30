"""The ReplayGain measurement tool and the catalog's sidecar handling."""
from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from mobile.backend.http_api import track_row
from mobile.backend.library_catalog import LibraryCatalog

REPO_ROOT = Path(__file__).resolve().parents[3]
_spec = importlib.util.spec_from_file_location(
    "replaygain_scan", REPO_ROOT / "tools" / "replaygain_scan.py"
)
scan = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(scan)

HAVE_FFMPEG = shutil.which("ffmpeg") is not None

LOUDNORM_OUTPUT = """
[Parsed_loudnorm_0 @ 0x55d0e0a6c740]
{
\t"input_i" : "-23.40",
\t"input_tp" : "-1.71",
\t"input_lra" : "6.10",
\t"input_thresh" : "-33.62",
\t"output_i" : "-18.02",
\t"output_tp" : "-1.00",
\t"output_lra" : "5.30",
\t"output_thresh" : "-28.24",
\t"normalization_type" : "dynamic",
\t"target_offset" : "0.02"
}
"""


def make_audio(path: Path, title=None, artist=None, album=None) -> None:
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
    ]
    for key, value in (("title", title), ("artist", artist), ("album", album)):
        if value is not None:
            cmd += ["-metadata", f"{key}={value}"]
    cmd.append(str(path))
    subprocess.run(cmd, check=True)


class MeasurementMath(unittest.TestCase):
    def test_parses_the_analysis_block_from_ffmpeg_output(self):
        self.assertEqual(scan.parse_loudnorm(LOUDNORM_OUTPUT), (-23.40, -1.71))

    def test_unparseable_output_is_skipped(self):
        self.assertIsNone(scan.parse_loudnorm("no json here"))
        self.assertIsNone(scan.parse_loudnorm("{ not json }"))

    def test_track_gain_is_the_reference_minus_the_loudness(self):
        gain_db, peak = scan.track_values(-23.40, -1.71)
        self.assertAlmostEqual(gain_db, 5.40, places=2)
        self.assertAlmostEqual(peak, 0.821, places=3)

    def test_silence_is_left_alone(self):
        self.assertEqual(scan.track_values(-72.0, -90.0), (0.0, 0.0))

    def test_album_gain_keeps_the_album_dynamics(self):
        # Two equally loud tracks: the album gain equals the track gain.
        self.assertAlmostEqual(scan.album_gain([-20.0, -20.0]), 2.0, places=3)
        # One loud and one quiet track: the album gain sits between the
        # two track gains (−8 and +12), leaning toward the loud one.
        gain = scan.album_gain([-10.0, -30.0])
        self.assertTrue(-8.0 < gain < -2.0, gain)

    def test_merge_recomputes_album_gains_across_resumed_batches(self):
        known: dict = {}
        album_of = {"a": "album", "b": "album"}
        scan.merge(known, {"a": (-20.0, -3.0)}, album_of)
        self.assertAlmostEqual(known["a"]["album_gain_db"], 2.0, places=1)
        # The second half of the album arrives in a later run: both rows
        # must end up with the same album gain.
        scan.merge(known, {"b": (-10.0, -3.0)}, album_of)
        self.assertAlmostEqual(
            known["a"]["album_gain_db"], known["b"]["album_gain_db"], places=3
        )


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg generates the test audio")
class SidecarToRow(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def write_sidecar(self, tracks: dict) -> None:
        (self.root / ".replaygain.json").write_text(
            json.dumps({"version": 1, "tracks": tracks})
        )

    def test_sidecar_values_reach_the_track_rows(self):
        make_audio(self.root / "tone.flac", title="Tone", artist="X")
        entry = LibraryCatalog(self.root)
        entry.refresh()
        track = entry.all()[0]
        self.write_sidecar(
            {
                track.id: {
                    "lufs": -23.4,
                    "gain_db": 5.4,
                    "peak": 0.82,
                    "album_gain_db": 4.9,
                    "album_peak": 0.9,
                }
            }
        )
        entry.refresh()
        track = entry.all()[0]
        self.assertEqual(track.gain_db, 5.4)
        self.assertEqual(track.peak, 0.82)
        self.assertEqual(track.album_gain_db, 4.9)
        self.assertEqual(track.album_peak, 0.9)
        row = track_row(track, "https://api")
        self.assertEqual(row["gainDb"], 5.4)
        self.assertEqual(row["peak"], 0.82)
        self.assertEqual(row["albumGainDb"], 4.9)
        self.assertEqual(row["albumPeak"], 0.9)

    def test_rows_without_measurements_report_no_gain(self):
        make_audio(self.root / "tone.flac", title="Tone", artist="X")
        catalog = LibraryCatalog(self.root)
        catalog.refresh()
        row = track_row(catalog.all()[0], "https://api")
        self.assertIsNone(row["gainDb"])
        self.assertIsNone(row["peak"])

    def test_broken_sidecar_rows_are_dropped_not_trusted(self):
        make_audio(self.root / "tone.flac", title="Tone", artist="X")
        catalog = LibraryCatalog(self.root)
        catalog.refresh()
        track = catalog.all()[0]
        for bad in (
            {"gain_db": "loud", "peak": 9999},
            {"gain_db": 1e9},
            {"peak": -0.5},
        ):
            with self.subTest(bad=bad):
                self.write_sidecar({track.id: bad, "not-a-track": {"gain_db": -1.0}})
                catalog.refresh()
                track = catalog.all()[0]
                self.assertIsNone(track.gain_db)
                self.assertIsNone(track.peak)

    def test_a_missing_or_malformed_sidecar_is_ignored(self):
        make_audio(self.root / "tone.flac", title="Tone", artist="X")
        (self.root / ".replaygain.json").write_text("{ not json")
        catalog = LibraryCatalog(self.root)
        catalog.refresh()  # must not raise
        self.assertEqual(len(catalog.all()), 1)

    def test_the_scan_measures_the_collection_end_to_end(self):
        make_audio(self.root / "01. X - One.flac", title="One", artist="X", album="Smoke")
        make_audio(self.root / "02. X - Two.flac", title="Two", artist="X", album="Smoke")
        self.assertEqual(scan.main(["--music-root", str(self.root), "--jobs", "2"]), 0)
        rows = json.loads((self.root / ".replaygain.json").read_text())["tracks"]
        self.assertEqual(len(rows), 2)
        for row in rows.values():
            self.assertIn("gain_db", row)
            self.assertIn("peak", row)
            self.assertIn("album_gain_db", row)
        catalog = LibraryCatalog(self.root)
        catalog.refresh()
        self.assertEqual(
            sum(1 for entry in catalog.all() if entry.gain_db is not None), 2
        )
        # A second run measures nothing new.
        self.assertEqual(scan.main(["--music-root", str(self.root)]), 0)
