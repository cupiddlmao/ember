"""ReplayGain measurement and the sidecar files that carry it.

The catalog's track ids hash file size and content edges, so tagging the
audio files themselves would change every id and orphan the playlists.
The measurements therefore live in sidecar files keyed by those ids:

- the bulk scan writes `.replaygain.json` next to the collection
  (tools/replaygain_scan.py runs ffmpeg over every recording), and
- importing a recording measures it here and records it in the import
  sidecar inside the writable library directory.

The catalog merges both and serves the values on every track row.

Gains follow the ReplayGain 2.0 convention (reference −18 LUFS): the
track gain is the reference minus the integrated loudness, and the album
gain is the reference minus the album's energy-mean loudness so the
dynamics inside an album survive. Peaks are true peaks in linear
amplitude, which lets a player clamp a positive gain before it clips.

ffmpeg does the measuring (loudnorm's analysis pass); nothing here
re-encodes audio and nothing here writes into the collection's files.
"""
from __future__ import annotations

import json
import math
import os
import subprocess
import tempfile
from pathlib import Path

SIDECAR_NAME = ".replaygain.json"
REFERENCE_LUFS = -18.0
SILENCE_LUFS = -70.0
MEASURE_TIMEOUT = 180


def parse_loudnorm(stderr: str) -> tuple[float, float] | None:
    """(integrated LUFS, true-peak dB) from ffmpeg's printed analysis."""
    start = stderr.rfind("{")
    end = stderr.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(stderr[start : end + 1])
        return float(data["input_i"]), float(data["input_tp"])
    except (ValueError, TypeError, KeyError):
        return None


def track_values(lufs: float, peak_db: float) -> tuple[float, float]:
    """ReplayGain-style (gain dB, linear peak) for one measurement.

    Silence gets no gain rather than a wild correction. A positive gain
    may still push the peak over full scale; the players clamp against
    the peak at playback time.
    """
    if lufs <= SILENCE_LUFS:
        return 0.0, 0.0
    return REFERENCE_LUFS - lufs, 10.0 ** (peak_db / 20.0)


def album_gain(loudnesses: list[float]) -> float | None:
    """One gain for a whole album from its tracks' loudness.

    The energy mean keeps quieter and louder songs as they were
    recorded relative to each other, which is the point of album gain.
    """
    audible = [value for value in loudnesses if value > SILENCE_LUFS]
    if not audible:
        return None
    mean_power = sum(10.0 ** (value / 10.0) for value in audible) / len(audible)
    return REFERENCE_LUFS - 10.0 * math.log10(mean_power)


def measure(path: Path) -> tuple[float, float] | None:
    """One analysis pass of a file. Never re-encodes or writes audio."""
    completed = subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-nostats",
            "-i",
            str(path),
            "-map",
            "0:a:0",
            "-af",
            "loudnorm=I=-18:TP=-1.0:LRA=11:print_format=json",
            "-f",
            "null",
            "-",
        ],
        capture_output=True,
        timeout=MEASURE_TIMEOUT,
    )
    return parse_loudnorm(completed.stderr.decode("utf-8", "replace"))


def measure_row(path: Path) -> dict | None:
    """One measurement as a sidecar row, or None when there is none.

    The file is already stored at this point; a missing measurement only
    means the row reports no gain until the collection is scanned again.
    """
    try:
        result = measure(path)
    except (subprocess.TimeoutExpired, OSError):
        return None
    if result is None:
        return None
    lufs, peak_db = result
    gain_db, peak = track_values(lufs, peak_db)
    return {
        "lufs": round(lufs, 3),
        "gain_db": round(gain_db, 2),
        "peak": round(peak, 6),
    }


def clean_row(values: object) -> dict:
    """The finite measurements within range, out of one sidecar row."""
    if not isinstance(values, dict):
        return {}
    row = {}
    for key, low, high in (
        ("lufs", -120.0, 20.0),
        ("gain_db", -60.0, 60.0),
        ("peak", 0.0, 4.0),
        ("album_gain_db", -60.0, 60.0),
        ("album_peak", 0.0, 4.0),
    ):
        value = values.get(key)
        if (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(value)
            and low <= value <= high
        ):
            row[key] = float(value)
    return row


def load_sidecar(path: Path) -> dict:
    """The sidecar's measurement rows; empty when the file is not there."""
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    tracks = data.get("tracks") if isinstance(data, dict) else None
    return tracks if isinstance(tracks, dict) else {}


def write_sidecar(path: Path, tracks: dict) -> None:
    """The sidecar, written atomically and readable by other users."""
    payload = json.dumps(
        {"version": 1, "tracks": tracks}, ensure_ascii=False, indent=1
    )
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".replaygain.")
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write(payload)
        # mkstemp is 0600, but the backend reads this as another user.
        os.chmod(temp, 0o644)
        os.replace(temp, path)
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise
