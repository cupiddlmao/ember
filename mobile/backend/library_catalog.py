"""The local music library: one directory of audio files, cataloged and served.

YouTube Music is going away; the collection lives on disk. This module walks
the root once, reads each file's embedded tags (with a filename fallback for
untagged downloads), and hands the HTTP layer a catalog plus safe file access.

Track ids are content-derived — a hash of the file's size and its first and
last 64 KiB — so renaming or re-filing a track keeps its identity and the
playlists that reference it. The id is 16 lowercase hex characters.

The catalog is replaced wholesale on each scan and read without locks after
that: readers see either the old mapping or the new one, never a half-scan.
"""
from __future__ import annotations

import base64
import hashlib
import logging
import re
import threading
import time
import unicodedata
from dataclasses import dataclass, replace
from difflib import SequenceMatcher
from pathlib import Path

from .replaygain import SIDECAR_NAME, clean_row, load_sidecar, write_sidecar

logger = logging.getLogger("ember.library_catalog")

AUDIO_EXTENSIONS = {
    ".flac": "audio/flac",
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".aac": "audio/aac",
    ".ogg": "audio/ogg",
    ".opus": "audio/ogg",
    ".wav": "audio/wav",
    ".aiff": "audio/aiff",
    ".wma": "audio/x-ms-wma",
    ".ape": "audio/x-ape",
    ".wv": "audio/x-wavpack",
}

# Directory names that are never music, whatever their contents.
SKIPPED_DIRS = {"lost+found", "__pycache__"}

_HASH_WINDOW = 64 * 1024

# Filename fallbacks for files without usable tags. The collection arrives
# both from stores (usually well tagged) and from soulseek (often not), and
# the observed naming is track-numbered with artist/title in the name.
_NAME_PATTERNS = (
    # "01. Artist - Title"
    re.compile(r"^(?P<no>\d+)\.\s*(?P<artist>.+?)\s+-\s+(?P<title>.+)$"),
    # "01-01 - Title" (disc-track, no artist)
    re.compile(r"^(?P<no>\d+)\s*-\s*\d+\s+-\s+(?P<title>.+)$"),
    # "01 - Title"
    re.compile(r"^(?P<no>\d+)\s+-\s+(?P<title>.+)$"),
    # "01-slug-title"
    re.compile(r"^(?P<no>\d+)-(?P<title>.+)$"),
    # "01 Title"
    re.compile(r"^(?P<no>\d+)\s+(?P<title>.+)$"),
    # "Artist - Title"
    re.compile(r"^(?P<artist>.+?)\s+-\s+(?P<title>.+)$"),
)

# Matching a CSV row or a radio suggestion to a file: qualifiers never
# cross-match (a remix is not an original), and durations must agree.
QUALIFIERS = ("remix", "cover", "live", "karaoke", "instrumental", "sped", "slowed", "demo")
SPLIT_ARTISTS = re.compile(r"[;,/]| featuring | feat\. | with | & | and ", re.IGNORECASE)
# A featured-artist credit names the same recording ("Caviar (feat. Chino
# Moreno)" is "Caviar"); unlike the version markers below it says nothing
# about which recording this is.
TITLE_CREDIT = re.compile(r"\s+(?:feat(?:uring)?|ft)\s+.*$")
MIN_MATCH_SCORE = 0.80
MAX_DURATION_SKEW_MS = 10_000


def clean_text(value: str) -> str:
    """Comparison form: ASCII-folded, punctuation-folded, lowercase."""
    return re.sub(
        r"[^a-z0-9]+", " ",
        unicodedata.normalize("NFKD", value or "").encode("ascii", "ignore").decode().lower(),
    ).strip()


def row_score(row: dict, entry: "TrackEntry") -> float:
    """0 means 'not the same recording'; higher is a closer match."""
    title = TITLE_CREDIT.sub("", clean_text(row.get("title") or "")).strip()
    candidate = TITLE_CREDIT.sub("", clean_text(entry.title)).strip()
    if not title or not candidate:
        return 0.0
    for word in QUALIFIERS:
        if (word in title.split()) != (word in candidate.split()):
            return 0.0
    wanted = [clean_text(n) for n in SPLIT_ARTISTS.split(row.get("artist") or "") if n.strip()]
    held = [clean_text(n) for n in SPLIT_ARTISTS.split(entry.artist or "") if n.strip()]
    if not wanted or not held:
        return 0.0
    title_score = SequenceMatcher(None, title, candidate).ratio()
    artist_score = max(
        SequenceMatcher(None, one, other).ratio() for one in wanted for other in held
    )
    if title_score < MIN_MATCH_SCORE or artist_score < MIN_MATCH_SCORE:
        return 0.0
    try:
        wanted_duration = int(row.get("duration_ms") or row.get("durationMs") or 0)
    except (TypeError, ValueError):
        wanted_duration = 0
    if wanted_duration and entry.duration_ms:
        if abs(wanted_duration - entry.duration_ms) > MAX_DURATION_SKEW_MS:
            return 0.0
    return round((title_score + artist_score) / 2, 3)


@dataclass(frozen=True)
class TrackEntry:
    id: str
    title: str
    artist: str
    album: str
    track_no: int | None
    duration_ms: int
    size: int
    format: str
    has_art: bool
    path: str  # relative to the library root
    gain_db: float | None = None
    peak: float | None = None
    album_gain_db: float | None = None
    album_peak: float | None = None

    def as_dict(self, artwork_route: str | None = None) -> dict:
        row = {
            "id": self.id,
            "title": self.title,
            "artist": self.artist,
            "album": self.album,
            "durationMs": self.duration_ms,
            "size": self.size,
            "format": self.format,
            "path": self.path,
            "gainDb": self.gain_db,
            "peak": self.peak,
            "albumGainDb": self.album_gain_db,
            "albumPeak": self.album_peak,
        }
        if artwork_route:
            row["artworkUrl"] = (
                f"{artwork_route}/{self.id}/artwork" if self.has_art else None
            )
        return row


def track_id(path: Path, size: int) -> str:
    """A stable 16-hex id from the file's content edges.

    Size plus the first and last window is cheap to hash and survives moves
    and renames; full-file hashing buys nothing for a personal library.
    """
    digest = hashlib.blake2b(digest_size=8)
    digest.update(str(size).encode("ascii"))
    with path.open("rb") as handle:
        digest.update(handle.read(_HASH_WINDOW))
        if size > _HASH_WINDOW:
            handle.seek(max(0, size - _HASH_WINDOW))
            digest.update(handle.read(_HASH_WINDOW))
    return digest.hexdigest()


def _first(tags, key: str) -> str:
    values = tags.get(key)
    if isinstance(values, (list, tuple)):
        return str(values[0]).strip() if values else ""
    return str(values).strip() if values else ""


def first_tag(tags, key: str) -> str:
    """One tag value as text; some formats hand them back as a list."""
    return _first(tags, key)


def _track_number(raw: str) -> int | None:
    match = re.match(r"\s*(\d+)", raw or "")
    return int(match.group(1)) if match else None


def parse_filename(stem: str) -> tuple[str, str, int | None]:
    """(artist, title, track number) from a filename, best effort."""
    for pattern in _NAME_PATTERNS:
        match = pattern.match(stem)
        if not match:
            continue
        groups = match.groupdict()
        title = groups.get("title", "").strip()
        if not title:
            continue
        artist = groups.get("artist", "").strip()
        number = _track_number(groups.get("no") or "")
        return artist, title, number
    return "", stem.strip(), None


def read_tags(path: Path):
    """(tags, duration_ms, has_art) for one file; never raises for junk."""
    try:
        import mutagen

        audio = mutagen.File(path, easy=True)
        if audio is None:
            return {}, 0, False
        tags = audio.tags or {}
        duration_ms = int(
            round(float(getattr(audio.info, "length", 0) or 0) * 1000)
        )
        return tags, duration_ms, extract_artwork(path) is not None
    except Exception as error:  # unreadable or corrupt file: fall back
        logger.warning("Tag read failed for %s (%s)", path.name, type(error).__name__)
        return {}, 0, False


def extract_artwork(path: Path):
    """(mime, bytes) of the first embedded picture, or None."""
    try:
        import mutagen.flac
        import mutagen.mp3
        import mutagen.mp4

        suffix = path.suffix.lower()
        if suffix in (".flac", ".ogg", ".opus"):
            if suffix == ".flac":
                pictures = mutagen.flac.FLAC(path).pictures
            else:
                import mutagen.oggopus
                import mutagen.oggvorbis

                opener = mutagen.oggopus if suffix == ".opus" else mutagen.oggvorbis
                comments = opener.Open(path).tags or {}
                pictures = []
                for raw in comments.get("metadata_block_picture", []):
                    try:
                        pictures.append(mutagen.flac.Picture(base64.b64decode(raw)))
                    except Exception:
                        continue
            if pictures:
                return pictures[0].mime or "image/png", bytes(pictures[0].data)
        elif suffix == ".mp3":
            for tag in mutagen.mp3.MP3(path).tags.getall("APIC"):
                return tag.mime or "image/jpeg", bytes(tag.data)
        elif suffix in (".m4a", ".aac"):
            covers = mutagen.mp4.MP4(path).tags.get("covr") or []
            if covers:
                mime = (
                    "image/png"
                    if covers[0].imageformat == mutagen.mp4.MP4Cover.FORMAT_PNG
                    else "image/jpeg"
                )
                return mime, bytes(covers[0])
    except Exception as error:
        logger.debug("No artwork read for %s (%s)", path.name, type(error).__name__)
    return None


class LibraryCatalog:
    """The scanned library: immutable between refreshes, safe to read from
    request threads."""

    def __init__(self, root: Path, gains_path: Path | None = None):
        self.root = Path(root)
        self.gains_path = Path(gains_path) if gains_path else None
        self._lock = threading.Lock()
        self._tracks: dict[str, TrackEntry] = {}
        self._gains: dict[str, dict] = {}
        self._scanned_at: float | None = None
        # A cheap change stamp for clients that poll. Every catalog mutation
        # bumps it under the same lock that publishes the new rows.
        self._generation = 0

    @property
    def scanned_at(self) -> float | None:
        return self._scanned_at

    @property
    def generation(self) -> int:
        with self._lock:
            return self._generation

    def refresh(self) -> int:
        self._gains = self._load_gains()
        found = self._scan()
        with self._lock:
            self._tracks = found
            self._scanned_at = time.time()
            self._generation += 1
        return len(found)

    def _entry(self, path: Path, relative: Path) -> TrackEntry:
        size = path.stat().st_size
        entry_id = track_id(path, size)
        tags, duration_ms, art = read_tags(path)
        artist, fallback_title, fallback_no = parse_filename(path.stem)
        title = _first(tags, "title") or fallback_title or path.stem
        artist = _first(tags, "artist") or artist or "Unknown Artist"
        album = _first(tags, "album")
        number = _track_number(_first(tags, "tracknumber")) or fallback_no
        gain = self._gains.get(entry_id, {})
        return TrackEntry(
            id=entry_id,
            title=title[:300],
            artist=artist[:300],
            album=album[:300],
            track_no=number,
            duration_ms=duration_ms,
            size=size,
            format=AUDIO_EXTENSIONS[path.suffix.lower()],
            has_art=art,
            path=str(relative),
            gain_db=gain.get("gain_db"),
            peak=gain.get("peak"),
            album_gain_db=gain.get("album_gain_db"),
            album_peak=gain.get("album_peak"),
        )

    def _load_gains(self) -> dict[str, dict]:
        """ReplayGain measurements from both sidecar files.

        The bulk of the numbers lives next to the collection in the file
        tools/replaygain_scan.py writes; imported recordings are measured
        at import time and recorded in the import sidecar inside the
        writable library directory. Both are keyed by the content-hash
        ids, so the import rows simply win where they overlap. Values
        that fail the sanity bounds are dropped rather than trusted.
        """
        merged: dict[str, dict] = {}
        for path in (self.root / SIDECAR_NAME, self.gains_path):
            if path is None:
                continue
            for track_id_, values in load_sidecar(path).items():
                row = clean_row(values)
                if row:
                    merged[str(track_id_)] = row
        return merged

    def set_gain(self, track_id: str, gain: dict) -> TrackEntry:
        """Records one loudness measurement and serves it from now on.

        The row is merged over what is already known and persisted in the
        import sidecar; the scan sidecar next to the collection belongs
        to tools/replaygain_scan.py. Returns the refreshed entry.
        """
        row = clean_row(gain)
        with self._lock:
            entry = self._tracks.get(track_id)
            if entry is None:
                raise KeyError(track_id)
            merged = {**self._gains.get(track_id, {}), **row}
            if not merged:
                return entry
            self._gains[track_id] = merged
            self._generation += 1
            entry = replace(
                entry,
                gain_db=merged.get("gain_db"),
                peak=merged.get("peak"),
                album_gain_db=merged.get("album_gain_db"),
                album_peak=merged.get("album_peak"),
            )
            self._tracks[track_id] = entry
            self._persist_gain(track_id, merged)
        return entry

    def _persist_gain(self, track_id: str, row: dict) -> None:
        """Read-modify-write of the import sidecar, under the lock."""
        if self.gains_path is None:
            return
        rows = load_sidecar(self.gains_path)
        rows[track_id] = clean_row({**rows.get(track_id, {}), **row})
        try:
            self.gains_path.parent.mkdir(parents=True, exist_ok=True)
            write_sidecar(self.gains_path, rows)
        except OSError as error:
            logger.warning("Could not record the gain (%s)", type(error).__name__)

    def add_file(self, path: Path) -> tuple[TrackEntry, bool]:
        """Register one file that just appeared under the root.

        The file is parsed exactly like a scan would; anything mutagen
        cannot read as playable audio is refused, so the catalog never
        holds a broken entry. Identical content already cataloged wins:
        the existing entry is returned with created=False and the caller
        can drop its copy, which makes a repeated download a no-op.
        """
        path = Path(path)
        relative = path.relative_to(self.root)
        if any(
            part.startswith(".") or part in SKIPPED_DIRS for part in relative.parts
        ):
            raise ValueError("The file is not inside the library.")
        if path.suffix.lower() not in AUDIO_EXTENSIONS:
            raise ValueError("Not an audio file.")
        entry = self._entry(path, relative)
        if entry.duration_ms <= 0:
            raise ValueError("The file is not playable audio.")
        with self._lock:
            existing = self._tracks.get(entry.id)
            if existing is not None:
                return existing, False
            self._tracks[entry.id] = entry
            self._generation += 1
        return entry, True

    def _scan(self) -> dict[str, TrackEntry]:
        found: dict[str, TrackEntry] = {}
        if not self.root.is_dir():
            logger.warning("Music root %s is not a directory", self.root)
            return found
        for path in sorted(self.root.rglob("*")):
            try:
                if path.is_dir():
                    continue
                relative = path.relative_to(self.root)
                if any(
                    part.startswith(".") or part in SKIPPED_DIRS
                    for part in relative.parts
                ):
                    continue
                if path.suffix.lower() not in AUDIO_EXTENSIONS:
                    continue
                entry = self._entry(path, relative)
                if entry.id in found:
                    continue
                found[entry.id] = entry
            except OSError as error:
                logger.warning("Skipping unreadable %s (%s)", path, type(error).__name__)
        return found

    def all(self) -> list[TrackEntry]:
        with self._lock:
            rows = list(self._tracks.values())
        return sorted(
            rows,
            key=lambda entry: (
                entry.artist.lower(),
                entry.album.lower(),
                entry.track_no or 0,
                entry.title.lower(),
            ),
        )

    def get(self, track_id_: str) -> TrackEntry | None:
        with self._lock:
            return self._tracks.get(track_id_)

    def entry_for_path(self, relative: str) -> TrackEntry | None:
        """The entry that owns one file, looked up by its path in the root.

        The upload path needs it when a file name is already taken: the
        recording that owns that name is the one a repeated download means.
        """
        with self._lock:
            for entry in self._tracks.values():
                if entry.path == relative:
                    return entry
        return None

    def search(self, query: str, limit: int = 50) -> list[TrackEntry]:
        needle = query.strip().lower()
        if not needle:
            return []
        return [
            entry
            for entry in self.all()
            if needle in entry.title.lower()
            or needle in entry.artist.lower()
            or needle in entry.album.lower()
        ][:limit]

    def match(self, row: dict) -> TrackEntry | None:
        """The best entry for a {title, artist} row, or None when nothing is close.

        Used to resolve a radio suggestion or a CSV row against the files the
        library actually holds; it never invents a recording.
        """
        ranked = sorted(
            ((row_score(row, entry), entry) for entry in self.all()),
            key=lambda pair: pair[0],
            reverse=True,
        )
        best, entry = ranked[0] if ranked else (0.0, None)
        return entry if best > 0 else None

    def audio_path(self, track_id_: str) -> Path | None:
        """The entry's file, resolved and confined to the root.

        A library can contain symlinks; serving one that points outside the
        root would turn the API into a file reader, so anything that resolves
        out of the root is refused.
        """
        entry = self.get(track_id_)
        if entry is None:
            return None
        resolved = (self.root / entry.path).resolve()
        try:
            resolved.relative_to(self.root.resolve())
        except ValueError:
            logger.warning("Refusing %s: resolves outside the library root", entry.path)
            return None
        return resolved if resolved.is_file() else None

    def artwork(self, track_id_: str):
        path = self.audio_path(track_id_)
        return extract_artwork(path) if path else None
