#!/usr/bin/env python3
"""Measure loudness for the local collection and write the ReplayGain sidecar.

The catalog's track ids hash file size and content edges, so tagging the
audio files themselves would change every id and orphan the playlists.
The measured gains therefore live in `.replaygain.json` next to the
collection, keyed by those same ids; the backend merges that file with
its import sidecar and serves the values on every track row.

Gains follow the ReplayGain 2.0 convention; see mobile/backend/replaygain.py
for the math and the sidecar format. ffmpeg does the measuring
(loudnorm's analysis pass); nothing here re-encodes audio and nothing
here writes into the collection's files. Re-runs skip already-measured
ids unless --force is given, so the scan can stop and resume at any
point. Album gains are recomputed from every measured member on each
write, so a resumed run cannot leave an album with two different gains.

Imported recordings are measured automatically by the backend at import
time; running this tool again is only needed to pick up files that were
dropped in by hand, and it measures those alone.

Usage (on the machine that can see the collection):

    python3 tools/replaygain_scan.py --music-root /srv/ember/music --jobs 4
"""
from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
for _entry in (str(REPO_ROOT), str(REPO_ROOT / "mobile")):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

from backend.library_catalog import LibraryCatalog  # noqa: E402  (path setup first)
from backend.replaygain import (  # noqa: E402
    SIDECAR_NAME,
    album_gain,
    load_sidecar,
    measure,
    track_values,
    write_sidecar,
)

WRITE_EVERY = 20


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
