#!/usr/bin/env python3
"""Measure loudness for the local collection and write the ReplayGain sidecar.

The catalog's track ids hash file size and content edges, so tagging the
audio files themselves would change every id and orphan the playlists.
The measured gains therefore live in `.replaygain.json` next to the
collection, keyed by those same ids; the backend serves them as part of
each track row and every player normalizes from there.

Gains follow the ReplayGain 2.0 convention (reference −18 LUFS): the
track gain is the reference minus the integrated loudness, and the album
gain is the reference minus the album's energy-mean loudness so the
dynamics inside an album survive. Peaks are true peaks in linear
amplitude, which lets a player clamp a positive gain before it clips.

ffmpeg does the measuring (loudnorm's analysis pass); nothing here
re-encodes audio and nothing here writes into the collection's files.
Re-runs skip already-measured ids unless --force is given, so the scan
can stop and resume at any point. Album gains are recomputed from every
measured member on each write, so a resumed run cannot leave an album
with two different gains.

Usage (on the machine that can see the collection):

    python3 tools/replaygain_scan.py --music-root /srv/ember/music --jobs 4
"""
from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
for _entry in (str(REPO_ROOT), str(REPO_ROOT / "mobile")):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

from backend.library_catalog import LibraryCatalog  # noqa: E402  (path setup first)

SIDECAR_NAME = ".replaygain.json"
REFERENCE_LUFS = -18.0
SILENCE_LUFS = -70.0
MEASURE_TIMEOUT = 180
WRITE_EVERY = 20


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


def load_sidecar(path: Path) -> dict:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    tracks = data.get("tracks") if isinstance(data, dict) else None
    return tracks if isinstance(tracks, dict) else {}


def write_sidecar(path: Path, tracks: dict) -> None:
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


def merge(known: dict, fresh: dict, album_of: dict) -> None:
    """Fold one batch of measurements into the sidecar rows.

    Album gains are recomputed from every measured member of each album,
    not just the fresh batch, so an interrupted run resumes cleanly.
    """
    for track_id, (lufs, peak_db) in fresh.items():
        gain_db, peak = track_values(lufs, peak_db)
        known[track_id] = {
            "lufs": round(lufs, 3),
            "gain_db": round(gain_db, 2),
            "peak": round(peak, 6),
        }
    groups: dict[str, list[str]] = {}
    for track_id, key in album_of.items():
        if key and track_id in known:
            groups.setdefault(key, []).append(track_id)
    for key, ids in groups.items():
        loudness = [known[i]["lufs"] for i in ids if "lufs" in known[i]]
        gain = album_gain(loudness)
        if gain is None:
            continue
        peak = max(known[i].get("peak", 0.0) for i in ids)
        for track_id in ids:
            known[track_id].update(
                {"album_gain_db": round(gain, 2), "album_peak": round(peak, 6)}
            )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--music-root", required=True, type=Path)
    parser.add_argument("--sidecar", type=Path, default=None)
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--force", action="store_true")
    arguments = parser.parse_args(argv)

    if shutil.which("ffmpeg") is None:
        print("ffmpeg is required to measure loudness.", file=sys.stderr)
        return 1
    root = arguments.music_root
    sidecar = arguments.sidecar or root / SIDECAR_NAME
    catalog = LibraryCatalog(root)
    catalog.refresh()
    entries = catalog.all()
    known = load_sidecar(sidecar)
    album_of = {
        entry.id: entry.album.strip().casefold() if entry.album else "" for entry in entries
    }
    todo = [entry for entry in entries if arguments.force or entry.id not in known]
    print(
        f"{len(entries)} recordings, {len(todo)} to measure "
        f"({len(known)} already measured)."
    )
    if not todo:
        return 0

    def one(entry):
        try:
            return entry.id, measure(root / entry.path)
        except (subprocess.TimeoutExpired, OSError):
            return entry.id, None

    fresh: dict[str, tuple[float, float]] = {}
    failed = 0
    for done, (track_id, result) in enumerate(
        ThreadPoolExecutor(max_workers=max(1, arguments.jobs)).map(one, todo), 1
    ):
        if result is None:
            failed += 1
            print(f"  ! {track_id}: no measurement")
            continue
        fresh[track_id] = result
        if done % WRITE_EVERY == 0:
            merge(known, fresh, album_of)
            write_sidecar(sidecar, known)
            print(f"  … {done}/{len(todo)} measured")
    merge(known, fresh, album_of)
    write_sidecar(sidecar, known)
    print(f"Wrote {sidecar} ({len(known)} recordings, {failed} failed).")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
