"""Import a Spotify CSV playlist into Ember's shared library against local files.

Matching happens against the local music catalog (the same content-hash scan
the API serves), not against the internet: a row matches a file when the title
and artist agree closely enough and the durations are near. Rows that cannot be
matched are reported and skipped - the playlist never gains a song the library
does not actually hold.

Saving goes through the shared library API with a deterministic request id, so
re-running the same command after a network blip replays the same request
instead of duplicating songs.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
import sys
import unicodedata
import uuid
from collections import Counter
from difflib import SequenceMatcher
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
for _entry in (str(REPO_ROOT), str(REPO_ROOT / "mobile")):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

import library_client as client  # noqa: E402  (path setup must happen first)
from backend.library_catalog import LibraryCatalog  # noqa: E402
from backend.library_store import entries_metadata  # noqa: E402

QUALIFIERS = ("remix", "cover", "live", "karaoke", "instrumental", "sped", "slowed", "demo")
SPLIT_ARTISTS = re.compile(r"[;,/]| featuring | feat\. | with | & | and ")
MAX_DURATION_SKEW_MS = 10_000
MIN_SCORE = 0.80


def clean(value: str) -> str:
    return re.sub(
        r"[^a-z0-9]+", " ",
        unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode().lower(),
    ).strip()


def read_tracks(path: Path) -> list[dict]:
    with path.open(encoding="utf-8-sig", newline="") as source:
        reader = csv.DictReader(source)
        tracks = []
        for row in reader:
            fields = {clean(key): value for key, value in row.items() if key}
            title = fields.get("track name") or fields.get("name") or fields.get("title")
            artist = (
                fields.get("artist name s") or fields.get("artist name")
                or fields.get("artists") or fields.get("artist")
            )
            if not title or not artist:
                raise ValueError("CSV needs Track Name and Artist Name(s) columns (or title/artist).")
            tracks.append({"title": title, "artist": artist, "duration_ms": fields.get("duration ms", "")})
        if not tracks:
            raise ValueError("CSV contains no tracks.")
        return tracks


def artist_names(value: str) -> list[str]:
    return [clean(name) for name in SPLIT_ARTISTS.split(value or "") if name.strip()]


def score(row: dict, entry) -> float:
    """0 means 'not the same recording'; higher is a closer match."""
    title, candidate = clean(row["title"]), clean(entry.title)
    for word in QUALIFIERS:
        if (word in title.split()) != (word in candidate.split()):
            return 0.0
    wanted = artist_names(row["artist"])
    held = artist_names(entry.artist)
    if not wanted or not held:
        return 0.0
    title_score = SequenceMatcher(None, title, candidate).ratio()
    artist_score = max(
        SequenceMatcher(None, one, other).ratio() for one in wanted for other in held
    )
    if title_score < MIN_SCORE or artist_score < MIN_SCORE:
        return 0.0
    try:
        wanted_duration = int(row.get("duration_ms") or 0)
    except (TypeError, ValueError):
        wanted_duration = 0
    if wanted_duration and entry.duration_ms:
        if abs(wanted_duration - entry.duration_ms) > MAX_DURATION_SKEW_MS:
            return 0.0
    return round((title_score + artist_score) / 2, 3)


def match_rows(tracks: list[dict], catalog: LibraryCatalog):
    """Best catalog file per CSV row: (matched, misses)."""
    catalog_rows = catalog.all()
    matched, misses = [], []
    for index, row in enumerate(tracks):
        ranked = sorted(
            ((score(row, entry), entry) for entry in catalog_rows),
            key=lambda pair: pair[0],
            reverse=True,
        )
        best, entry = ranked[0] if ranked else (0.0, None)
        if best <= 0:
            misses.append((index, row))
            continue
        matched.append((index, row, entry, best))
    return matched, misses


def build_entries(pid: str, matched, api: str, offset: int = 0):
    entries = []
    for index, _row, entry, _best in matched:
        entries.append({
            "id": str(uuid.uuid5(uuid.UUID(pid), f"local:{offset + index}")),
            "track": {
                "id": entry.id,
                "source": "local",
                "title": entry.title,
                "artist": entry.artist,
                "album": entry.album,
                "durationMs": entry.duration_ms,
                "artworkUrl": f"{api}/v1/tracks/{entry.id}/artwork",
            },
        })
    return entries_metadata(entries)


def _fingerprint(body: dict) -> str:
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()


def replace_playlist(server, key, title, entries):
    """Create the playlist, or replace an existing one's entries wholesale."""
    playlists = client.request(server, key, "GET")["playlists"]
    existing = next((p for p in playlists if p["name"] == title), None)
    if existing is None:
        pid = str(uuid.uuid4())
        body = {"id": pid, "name": title, "entries": entries}
        body["requestId"] = str(uuid.uuid5(uuid.UUID(pid), _fingerprint(body)))
        receipt = client.request(server, key, "POST", body=body)
        if receipt.get("id") != pid or receipt.get("revision") != 1:
            raise ValueError(f"Could not verify creating {title!r}: {receipt}")
        return receipt
    pid = existing["id"]
    body = {"name": title, "entries": entries}
    body["expectedRevision"] = existing["revision"]
    body["requestId"] = str(uuid.uuid5(uuid.UUID(pid), _fingerprint(body)))
    receipt = client.request(server, key, "PUT", "/" + pid, body)
    if receipt.get("id") != pid or receipt.get("revision") != existing["revision"] + 1:
        raise ValueError(f"Could not verify updating {title!r}: {receipt}")
    return receipt


def append_missing(server, key, title, matched, api: str):
    """Add only the CSV rows whose recording is not already in the playlist."""
    playlists = client.request(server, key, "GET")["playlists"]
    existing = next((p for p in playlists if p["name"] == title), None)
    if existing is None:
        raise ValueError(f"No playlist named {title!r} exists yet; use import.")
    detail = client.request(server, key, "GET", "/" + existing["id"])
    held = Counter(entry["track"]["id"] for entry in detail["entries"])
    additions = []
    for index, row, entry, best in matched:
        if held[entry.id] > 0:
            held[entry.id] -= 1
            continue
        additions.append((index, row, entry, best))
    if not additions:
        return None, 0
    entries = detail["entries"] + build_entries(
        existing["id"], additions, api, offset=10_000
    )
    receipt = replace_playlist(server, key, title, entries)
    return receipt, len(additions)


def run(source: Path, title: str, mode: str, music_root: Path, apply: bool, api: str | None = None):
    """Match one CSV and (optionally) save it. Returns (messages, detail|None).

    The bridge calls this and shows the returned messages; `mode` is one of
    "import" (replace), "add" (append missing rows) or "repair" (a no-op:
    album names now come straight from the files' own tags).
    """
    if source.stat().st_size > 16 * 1024 * 1024:
        raise ValueError("CSV exceeds 16 MiB.")
    catalog = LibraryCatalog(music_root)
    scanned = catalog.refresh()
    tracks = read_tracks(source)
    matched, misses = match_rows(tracks, catalog)

    messages = [f"catalog: {scanned} local tracks; csv: {len(tracks)} rows"]
    for index, row in misses:
        messages.append(f"MISS #{index + 1}: {row['artist']} - {row['title']}")
    messages.append(f"matched {len(matched)} of {len(tracks)} rows")

    server, key = client.connection()
    api = (api or server).rstrip("/")

    if mode == "repair":
        messages.append("Album names come from the files now; nothing to repair.")
        return messages, None
    if not apply:
        messages.append("Preview only. Save to write to the configured Ember server.")
        return messages, None

    if mode == "add":
        receipt, added = append_missing(server, key, title, matched, api)
        if receipt is None:
            messages.append("Nothing missing; the playlist already holds every matched row.")
            return messages, None
        detail = client.request(server, key, "GET", "/" + receipt["id"])
        messages.append(f"Saved {detail['name']}: +{added} songs ({detail['trackCount']} total).")
        return messages, detail

    pid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"ember:playlist:{title}"))
    entries = build_entries(pid, matched, api)
    receipt = replace_playlist(server, key, title, entries)
    detail = client.request(server, key, "GET", "/" + receipt["id"])
    messages.append(f"Saved {detail['name']}: {detail['trackCount']} songs at revision {receipt['revision']}.")
    return messages, detail


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("csv", type=Path, help="Spotify CSV export")
    parser.add_argument("--title", required=True, help="Playlist name in Ember")
    parser.add_argument("--music-root", type=Path, required=True)
    parser.add_argument("--mode", choices=("import", "add", "repair"), default="import")
    parser.add_argument("--api", default=None, help="Ember server base URL")
    parser.add_argument("--apply", action="store_true", help="Save to the server")
    args = parser.parse_args()
    messages, _detail = run(
        args.csv, args.title, args.mode, args.music_root, args.apply, args.api
    )
    for line in messages:
        print(line)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except ValueError as error:
        print(f"error: {error}", file=sys.stderr)
        raise SystemExit(1)
