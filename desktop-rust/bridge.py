#!/usr/bin/env python3
"""Bounded JSON bridge to Ember's local catalog and shared services.

The bridge exposes the checkout's local library search, authenticated audio
stream URLs, the existing playback cache, LRCLIB lyrics, shared playlists and
Last.fm. It never reads or writes login configuration and never prints stream
URLs, access keys or raw subprocess diagnostics.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import contextlib
import fcntl
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
import urllib.parse
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

MAX_INPUT_BYTES = 64 * 1024
MAX_OUTPUT_BYTES = 512 * 1024
MAX_QUERY_CHARS = 200
MAX_TRACKS = 20
MAX_LYRIC_LINES = 800
MAX_LYRIC_TEXT_CHARS = 500
MAX_LYRIC_WORDS = 500
MAX_LYRIC_TIMESTAMP_MS = 24 * 60 * 60 * 1000
MAX_ARTWORK_URL_CHARS = 2048
# How long the section waits for catalog covers, and how many lookups run
# at once. The covers are worth a moment, but not a stall: a song the
# catalog cannot answer for keeps its placeholder.
CATALOG_COVER_SECONDS = 6
CATALOG_COVER_WORKERS = 6
DEEZER_COVER_HOST = "e-cdns-images.dzcdn.net"
# The catalog's images come from both image hosts: older answers name the
# e-cdns one, current answers the cdn one. A cover on any other host is
# never shown.
DEEZER_COVER_HOSTS = {DEEZER_COVER_HOST, "cdn-images.dzcdn.net"}
# Deezer's public catalog API answers search without any account.
DEEZER_API = "https://api.deezer.com"
MAX_STORE_HITS = 25
MAX_STORE_ITEMS = 20
RIP_TIMEOUT = 480
STORE_AUDIO_SUFFIXES = {
    ".flac", ".mp3", ".m4a", ".aac", ".ogg", ".opus", ".wav", ".aiff", ".wma", ".ape", ".wv",
}
MAX_DURATION_MS = 86_400_000
TRACK_ID = re.compile(r"[0-9a-f]{16}", re.ASCII)
URL_PATTERN = re.compile(r"https?://[^\s]+", re.IGNORECASE)
SECRET_PATTERN = re.compile(
    r"\b(token|signature|sig|key|auth|password|secret)=([^&\s]+)",
    re.IGNORECASE,
)
LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}


class RequestError(ValueError):
    """A safe, user-facing request error."""


class DependencyError(RuntimeError):
    """A missing local Python module, not an upstream music failure."""


def sanitize(value: object) -> str:
    text = str(value or "")
    text = URL_PATTERN.sub("[link removed]", text)
    text = SECRET_PATTERN.sub(r"\1=[redacted]", text)
    text = " ".join("".join(ch if ch.isprintable() else " " for ch in text).split())
    return text[:240]


def emit(stream, payload: dict, limit=MAX_OUTPUT_BYTES) -> None:
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    if len(encoded.encode("utf-8")) > limit:
        encoded = json.dumps(
            {
                "ok": False,
                "error": {
                    "code": "bridge",
                    "message": "The music bridge returned too much data.",
                },
            },
            separators=(",", ":"),
        )
    try:
        stream.write(encoded + "\n")
        stream.flush()
    except (BrokenPipeError, OSError):
        pass


def fail(stream, code: str, message: str) -> None:
    message = sanitize(message)
    if not message:
        message = "The music request could not be completed."
    emit(stream, {"ok": False, "error": {"code": code, "message": message}})


def read_request() -> dict:
    raw = sys.stdin.buffer.read(MAX_INPUT_BYTES + 1)
    if len(raw) > MAX_INPUT_BYTES:
        raise RequestError("The music request was too large.")
    try:
        request = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise RequestError("The music request was not valid JSON.") from None
    if not isinstance(request, dict):
        raise RequestError("The music request must be an object.")
    return request


def text_value(value: object, label: str, limit: int) -> str:
    if not isinstance(value, str):
        raise ValueError(f"Invalid {label}.")
    value = value.strip()
    if not value or len(value) > limit or any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError(f"Invalid {label}.")
    return value


def optional_text(value: object, label: str, limit: int) -> str:
    if value is None:
        return ""
    if not isinstance(value, str) or len(value) > limit or any(
        ord(ch) < 32 or ord(ch) == 127 for ch in value
    ):
        raise ValueError(f"Invalid {label}.")
    return value.strip()


def valid_track_id(value: object) -> str:
    if not isinstance(value, str) or not TRACK_ID.fullmatch(value):
        raise ValueError("Invalid local track identifier.")
    return value


def bounded_artwork_url(value: object, track_id: str) -> str | None:
    """This track's own cover-art URL, or nothing.

    The local server mints ``/v1/tracks/<id>/artwork``. The path shape is
    the boundary, not the transport: the server runs over plain HTTP on a
    private network as well as behind TLS, and the desktop's own Rust
    validator accepts the same rule.
    """
    if not isinstance(value, str):
        return None
    value = value.strip()
    if (
        not value
        or len(value) > MAX_ARTWORK_URL_CHARS
        or any(ch.isspace() or unicodedata.category(ch) == "Cc" for ch in value)
    ):
        return None
    parsed = urlsplit(value)
    host = (parsed.hostname or "").lower()
    route = f"/v1/tracks/{track_id}/artwork"
    if (
        parsed.username is not None
        or parsed.password is not None
        or not host
        or parsed.query
        or parsed.fragment
        or parsed.path not in (route, "/ember" + route)
    ):
        return None
    if parsed.scheme not in ("http", "https"):
        return None
    return value


def track_from_row(row: object) -> dict:
    """Map one local-catalog row to the bridge's playable track shape."""
    if not isinstance(row, dict):
        raise ValueError("Invalid local track.")
    track_id = valid_track_id(row.get("id"))
    name = text_value(row.get("title"), "track title", 300)
    artist = text_value(row.get("artist"), "track artist", 300)
    album = optional_text(row.get("album"), "track album", 300)
    duration = row.get("durationMs", 0)
    try:
        duration = int(duration)
    except (TypeError, ValueError):
        raise ValueError("Invalid track duration.") from None
    if duration < 0 or duration > MAX_DURATION_MS:
        raise ValueError("Invalid track duration.")
    result = {
        "id": track_id,
        "name": name,
        "artists": [artist],
        "album": album,
        "duration_ms": duration,
    }
    artwork = bounded_artwork_url(row.get("artworkUrl"), track_id)
    if artwork:
        result["artwork_url"] = artwork
    gain_db = bounded_number(row.get("gainDb"), -60.0, 60.0)
    if gain_db is not None:
        result["gain_db"] = gain_db
    peak = bounded_number(row.get("peak"), 0.0, 4.0)
    if peak is not None:
        result["peak"] = peak
    return result


def bounded_number(value: object, minimum: float, maximum: float) -> float | None:
    """A finite ReplayGain measurement within range, or nothing."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number) or not minimum <= number <= maximum:
        return None
    return number


def request_track(value: object) -> dict:
    if not isinstance(value, dict):
        raise ValueError("Select a valid recording.")
    track_id = valid_track_id(value.get("id"))
    name = optional_text(value.get("name"), "track title", 300) or "Unknown recording"
    artists = value.get("artists")
    if not isinstance(artists, list):
        artists = []
    artist_names = [
        text_value(artist, "track artist", 200)
        for artist in artists[:8]
        if isinstance(artist, str) and artist.strip()
    ]
    if not artist_names:
        artist_names = ["Unknown artist"]
    album = optional_text(value.get("album"), "track album", 300)
    duration = value.get("duration_ms", 0)
    if type(duration) is not int or not 0 <= duration <= MAX_DURATION_MS:
        duration = 0
    result = {
        "id": track_id,
        "name": name,
        "artists": artist_names,
        "album": album,
        "duration_ms": duration,
    }
    artwork = bounded_artwork_url(value.get("artwork_url"), track_id)
    if artwork:
        result["artwork_url"] = artwork
    return result


def bounded_milliseconds(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if value < 0 or value > MAX_LYRIC_TIMESTAMP_MS:
        return None
    return value


def lyric_text(value: object) -> str:
    if not isinstance(value, str):
        return ""
    text = "".join(character if character.isprintable() else " " for character in value)
    return " ".join(text.split())[:MAX_LYRIC_TEXT_CHARS]


def lyric_words(value: object, line_text: str) -> list[dict]:
    """Bounded word timings for a synchronized line.

    The provider's Lyricsfile supplies real per-word timestamps. A line whose
    words are missing or malformed keeps an empty list, so the desktop paints
    its line-level state exactly as before instead of inventing timings.

    Words arrive with the spaces that separate them, while the line text is
    trimmed and normalized. They are normalized to single spaces; the caller
    joins them with one space and drops the set unless it rebuilds the line
    exactly, so a mismatch can never paint the wrong part of a line.
    """
    if not isinstance(value, list) or len(value) > MAX_LYRIC_WORDS:
        return []
    words = []
    for item in value:
        if not isinstance(item, dict):
            return []
        raw = item.get("text")
        if not isinstance(raw, str):
            return []
        cleaned = "".join(character if character.isprintable() else " " for character in raw)
        text = " ".join(cleaned.split())
        if not text:
            return []
        start = bounded_milliseconds(item.get("startMs"))
        if start is None:
            return []
        end = bounded_milliseconds(item.get("endMs"))
        if end is not None and end < start:
            return []
        words.append({"text": text[:MAX_LYRIC_TEXT_CHARS], "start_ms": start, "end_ms": end})
    if " ".join(word["text"] for word in words) != line_text:
        return []
    starts = [word["start_ms"] for word in words]
    if any(later < earlier for earlier, later in zip(starts, starts[1:])):
        return []
    for word in words[:-1]:
        word["text"] += " "
    return words


def normalize_lyrics_payload(payload: object, track_id: str) -> dict:
    """Bound and validate the LRCLIB service's line data.

    Timestamps are integer milliseconds. Booleans, floats, non-finite values,
    negative times, reversed intervals and oversized lines are rejected rather
    than estimated. Plain lyrics deliberately carry no seekable timestamps.
    """
    if not isinstance(payload, dict):
        raise RuntimeError("The lyrics service returned invalid data.")
    provider_kind = payload.get("kind")
    if provider_kind not in {"synced", "plain", "instrumental", "none"}:
        raise RuntimeError("The lyrics service returned an invalid state.")
    source = payload.get("source")
    if source not in (None, "lrclib"):
        raise RuntimeError("The lyrics service returned an unsupported source.")

    kind = "missing" if provider_kind == "none" else provider_kind
    raw_lines = payload.get("lines") or []
    if not isinstance(raw_lines, list):
        raise RuntimeError("The lyrics service returned invalid lyric lines.")
    raw_lines = raw_lines[:MAX_LYRIC_LINES]
    lines = []
    message = None

    if provider_kind == "synced":
        for item in raw_lines:
            if not isinstance(item, dict):
                continue
            start = bounded_milliseconds(item.get("startMs"))
            if start is None:
                continue
            end = bounded_milliseconds(item.get("endMs"))
            if end is not None and end < start:
                continue
            text = lyric_text(item.get("text"))
            if text:
                words = lyric_words(item.get("words"), text)
                lines.append(
                    {"text": text, "start_ms": start, "end_ms": end, "words": words}
                )
        lines.sort(key=lambda line: line["start_ms"])
        if not lines:
            kind = "missing"
            message = "LRCLIB returned no usable synchronized lyrics for this recording."
    elif provider_kind == "plain":
        for item in raw_lines:
            text = lyric_text(item.get("text") if isinstance(item, dict) else item)
            if text:
                lines.append({"text": text, "start_ms": None, "end_ms": None, "words": []})
        if not lines:
            kind = "missing"
            message = "LRCLIB returned no usable plain lyrics for this recording."
        else:
            message = "These lyrics have no synchronized timestamps and are not seekable."
    else:
        lines = []
        if kind == "instrumental":
            message = "LRCLIB marks this recording as instrumental."
        elif not message:
            message = "LRCLIB has no lyrics for this recording."

    provider_message = lyric_text(payload.get("message"))
    if provider_message:
        message = provider_message
    if message:
        message = sanitize(message)
    return {
        "track_id": track_id,
        "source": "lrclib",
        "kind": kind,
        "lines": lines[:MAX_LYRIC_LINES],
        "message": message or None,
    }


def lyrics_for(service: object, track: dict) -> dict:
    payload = service.lookup(
        track["id"],
        track["name"],
        track["artists"][0],
        track["album"],
        track["duration_ms"],
    )
    return normalize_lyrics_payload(payload, track["id"])


def cache_root() -> Path:
    return Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "ember-player" / "rust-audio"


def cache_store():
    from core.audio_cache import AudioStore
    root = cache_root()
    return AudioStore(cache_root=root / "audio", download_root=root / "downloads",
                      index_path=root / "index.sqlite3")


def fetch_audio(track, folder):
    """Download one local-library file from the configured Ember server."""
    from library_client import download_audio
    return download_audio(track, folder)


def cached_audio(track):
    try:
        item = cache_store().lookup(track)
        if item:
            path = item["path"].resolve()
            if path.is_relative_to((cache_root() / "audio").resolve()):
                return path.as_uri()
        return None
    except Exception:
        return None  # A broken/unwritable cache must never prevent playback.


def audio_url(track_id: str) -> str:
    from library_client import audio_url as local_audio_url
    return local_audio_url(track_id)


def cache_action(action, track=None):
    store = cache_store()
    root = cache_root()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    # One writer across app instances; cancelled downloads are reclaimed under this lock.
    with (root / "writer.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        store.cleanup()
        indexed = {item["path"].resolve() for item in store.entries().values()}
        for path in store.cache_root.glob("*/*"):
            if path.is_file() and path.resolve() not in indexed:
                path.unlink(missing_ok=True)
        if action == "clear_cache":
            store.clear_auto()
        elif action == "download":
            store.download(track, fetch=fetch_audio)


CSV_IMPORT_MODES = {"import", "add", "repair"}


def csv_file(value: object, label: str) -> Path:
    """Validate a user-picked input file without reading or moving it."""
    if not isinstance(value, str) or not value or "\x00" in value or len(value) > 4096:
        raise RequestError(f"Choose a {label} file.")
    path = Path(value)
    if not path.is_absolute():
        raise RequestError(f"Choose a {label} file with an absolute path.")
    try:
        if not path.is_file() or not os.access(path, os.R_OK):
            raise RequestError(f"That {label} file cannot be read.")
    except OSError:
        raise RequestError(f"That {label} file cannot be read.") from None
    return path


def csv_import_action(command: object, real_stdout) -> None:
    """Run one CSV import step against the local music library.

    Matching happens inside the importer against the on-disk catalog; the
    bridge validates inputs, carries the messages and keeps stdout as
    protocol. A preview (apply=False) never writes; an apply saves through
    the shared library with a deterministic request id, so a retry after a
    dropped response cannot duplicate songs.
    """
    from library_client import Rejected, music_root

    if not isinstance(command, dict):
        raise RequestError("Invalid import command.")
    source = csv_file(command.get("source"), "CSV")
    title = str(command.get("title") or "").strip()
    if not 1 <= len(title) <= 120 or any(ord(ch) < 32 for ch in title):
        raise RequestError("Enter a playlist title of 1–120 characters.")
    mode = command.get("mode")
    if mode not in CSV_IMPORT_MODES:
        raise RequestError("Choose an import mode.")
    apply = command.get("apply") is True
    try:
        root = music_root()
    except ValueError as error:
        raise RequestError(str(error)) from None
    try:
        from tools import import_local_playlists as importer
    except ImportError:
        raise DependencyError(
            "The checkout import module is unavailable. Check the checkout files."
        ) from None
    try:
        messages, detail = importer.run(source, title, mode, root, apply)
    except Rejected:
        fail(
            real_stdout,
            "rejected",
            "Ember rejected the import. Retry the same import unchanged.",
        )
        return
    except ValueError as error:
        fail(real_stdout, "invalid_input", sanitize(str(error) or "Import validation failed."))
        return
    except OSError:
        fail(
            real_stdout,
            "unavailable",
            "The import could not be saved. Check Ember Settings and the connection, then retry the same import.",
        )
        return
    emit(real_stdout, {"ok": True, "data": {"messages": messages, "playlist": detail}})


def configure_error() -> RequestError:
    return RequestError(
        "Configure the Ember server and music library in Ember Settings, then try again."
    )


def store_api() -> str:
    return os.environ.get("EMBER_DEEZER_API", DEEZER_API).rstrip("/")


def store_artwork(value: object) -> str | None:
    """One Deezer cover URL, or nothing. The catalog API is trusted to name
    its own image host; anything else never reaches the UI."""
    if not isinstance(value, str) or not value or len(value) > MAX_ARTWORK_URL_CHARS:
        return None
    if any(ch.isspace() or ord(ch) < 32 for ch in value):
        return None
    parsed = urlsplit(value)
    if (
        parsed.scheme != "https"
        or parsed.hostname not in DEEZER_COVER_HOSTS
        or parsed.username is not None
        or parsed.password is not None
        or parsed.port is not None
    ):
        return None
    return value


def store_hit(row: object, kind: str) -> dict | None:
    """One bounded search hit; rows that do not parse are simply dropped."""
    if not isinstance(row, dict):
        return None
    item_id = row.get("id")
    if isinstance(item_id, bool) or not isinstance(item_id, int) or not 0 < item_id < 10**19:
        return None
    try:
        title = text_value(row.get("title"), "recording title", 300)
        artist_row = row.get("artist")
        album_row = row.get("album")
        artist = text_value(
            artist_row.get("name") if isinstance(artist_row, dict) else None,
            "recording artist", 300,
        )
    except ValueError:
        return None
    album = ""
    if kind == "track":
        try:
            album = optional_text(
                album_row.get("name", "") if isinstance(album_row, dict) else "",
                "recording album", 300,
            )
        except ValueError:
            return None
    duration = row.get("duration", 0) if kind == "track" else 0
    try:
        duration_ms = int(duration) * 1000
    except (TypeError, ValueError):
        return None
    if not 0 <= duration_ms <= 86_400_000:
        return None
    cover = (
        (album_row.get("cover_medium") if isinstance(album_row, dict) else None)
        if kind == "track"
        else row.get("cover_medium")
    )
    return {
        "id": str(item_id),
        "kind": kind,
        "title": title,
        "artist": artist,
        "album": album,
        "durationMs": duration_ms,
        "artworkUrl": store_artwork(cover),
    }


def store_norm(value: str) -> str:
    """Case- and punctuation-insensitive form used to compare names."""
    return "".join(ch for ch in value.casefold() if ch.isalnum())


def artist_matches(row_artist: str, hit_artist: str) -> bool:
    """True when one of the row's artists plausibly is the hit's artist.

    Collaborative rows carry comma-separated names; any part counts. A
    containment must be substantial: "Misery" is not "Misery and
    Company", but a featured credit or a short label variant is.
    """
    hit = store_norm(hit_artist)
    if not hit:
        return False
    for part in (store_norm(name) for name in row_artist.split(",")):
        if len(part) < 3:
            continue
        if part == hit or part in hit or hit in part:
            shorter, longer = sorted((part, hit), key=len)
            if len(shorter) * 2 >= len(longer) or shorter == hit:
                return True
    return False


def title_keys(title: str) -> tuple[str, str]:
    """The normalized title and one without recording variants.

    Editions hide the song: "Creep - 2017 Remaster" is "Creep" here, as
    is "Fall For You (Acoustic)". Matching the stripped form prefers the
    plain recording without refusing the exact edition.
    """
    stripped = re.sub(r"[\(\[].*?[\)\]]", " ", title)
    stripped = re.sub(r"\s[-–—]\s.*$", " ", stripped)
    return store_norm(title), store_norm(stripped) or store_norm(title)


def deezer_rows(path: str, query: str, limit: int, timeout: int = 5) -> list:
    """One bounded catalog call; a source error fails the whole request."""
    url = f"{store_api()}{path}?" + urllib.parse.urlencode({"q": query, "limit": limit})
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read(1024 * 1024 + 1)
    except (urllib.error.URLError, OSError):
        raise RuntimeError(
            "The music catalog is unreachable. Check the connection and retry."
        ) from None
    if len(raw) > 1024 * 1024:
        raise RuntimeError("The music catalog returned too much data.")
    try:
        payload = json.loads(raw)
    except (UnicodeDecodeError, ValueError):
        raise RuntimeError("The music catalog returned invalid data.") from None
    rows = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise RuntimeError("The music catalog returned invalid data.")
    return rows


def store_best_hit(item: dict) -> dict | None:
    """The one catalog hit that plausibly is this recording, or None.

    Only hits whose artist matches the row's artist are candidates, so an
    ambiguous song title can never download the wrong recording. Among
    the artist matches the exact title wins; failing that, the plainest
    (shortest) title that matches without its edition markers.
    """
    query = f"{item['artist']} {item['title']}"
    candidates = [
        hit
        for row in deezer_rows("/search", query, 8)
        if (hit := store_hit(row, "track")) is not None
    ]
    matching = [hit for hit in candidates if artist_matches(item["artist"], hit["artist"])]
    if not matching:
        return None
    exact_title, stripped_title = title_keys(item["title"])
    exact = [hit for hit in matching if store_norm(hit["title"]) == exact_title]
    if exact:
        return min(exact, key=lambda hit: len(store_norm(hit["title"])))
    plain = [
        hit
        for hit in matching
        if title_keys(hit["title"])[1] == stripped_title
    ]
    if plain:
        return min(plain, key=lambda hit: len(store_norm(hit["title"])))
    return matching[0]


def store_match(command: dict) -> dict:
    """Best catalog guess for each missing recording, one search per row."""
    items = command.get("items")
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_STORE_ITEMS:
        raise ValueError(f"Send 1-{MAX_STORE_ITEMS} songs to match.")
    matches = []
    for index, value in enumerate(items):
        if not isinstance(value, dict):
            raise ValueError(f"Item {index} is not a recording.")
        title = value.get("title")
        artist = value.get("artist")
        if not isinstance(title, str) or not isinstance(artist, str):
            raise ValueError(f"Item {index} needs a title and an artist.")
        row = {
            "title": text_value(title, f"Item {index} title", 300),
            "artist": text_value(artist, f"Item {index} artist", 300),
        }
        matches.append({"item": row, "hit": store_best_hit(row)})
    return {"matches": matches}


def store_search(query: str) -> dict:
    """Deezer catalog hits for one query: songs first, then albums."""
    hits = []
    for path, kind, limit in (("/search", "track", MAX_STORE_HITS), ("/search/album", "album", 8)):
        for row in deezer_rows(path, query, limit, timeout=15):
            hit = store_hit(row, kind)
            if hit is not None:
                hits.append(hit)
    return {"hits": hits[:MAX_STORE_HITS]}


def rip_binary() -> str:
    configured = os.environ.get("EMBER_RIP_BIN", "").strip()
    if configured:
        return configured
    found = shutil.which("rip")
    if found:
        return found
    home = Path.home() / ".local/bin/rip"
    if home.is_file():
        return str(home)
    raise RuntimeError(
        "streamrip is not installed. Install it (uv tool install streamrip) "
        "and sign in to Deezer once with `rip config`."
    )


def store_item(value: object, index: int) -> dict:
    if not isinstance(value, dict):
        raise ValueError(f"Item {index} is not a recording.")
    kind = value.get("kind")
    if kind not in ("track", "album"):
        raise ValueError(f"Item {index} must name a song or an album.")
    item_id = value.get("id")
    if not isinstance(item_id, str) or not re.fullmatch(r"[0-9]{1,19}", item_id):
        raise ValueError(f"Item {index} has an invalid recording id.")
    row = {"kind": kind, "id": item_id}
    for key, label in (("title", "title"), ("artist", "artist")):
        value_text = value.get(key)
        if not isinstance(value_text, str):
            value_text = ""
        row[key] = text_value(value_text or "Unknown", f"Item {index} {label}", 300)
    return row


def _download_row(row: dict, server, key) -> dict:
    """Rip one catalog item and upload its files; one receipt section."""
    from library_client import Rejected, upload_file

    label = f"{row['artist']} - {row['title']}"
    added, existing, failed = [], [], []
    staging = tempfile.mkdtemp(prefix="ember-store-")
    try:
        link = f"https://www.deezer.com/{row['kind']}/{row['id']}"
        completed = subprocess.run(
            [rip_binary(), "--folder", staging, "--no-progress", "--no-db", "url", link],
            capture_output=True,
            timeout=RIP_TIMEOUT,
        )
        if completed.returncode != 0:
            raise RuntimeError("streamrip could not download this item.")
        files = sorted(
            path for path in Path(staging).rglob("*")
            if path.is_file() and not path.name.startswith(".")
            and path.suffix.lower() in STORE_AUDIO_SUFFIXES
        )
        if not files:
            return {
                "added": added,
                "existing": existing,
                "failed": [{"item": label, "message": "The source had no file for this item."}],
            }
        for file in files:
            try:
                receipt = upload_file(server, key, file.name, file)
            except Rejected as error:
                failed.append({"item": label, "message": error.message or "The server refused this file."})
                continue
            except (RuntimeError, ValueError, OSError):
                failed.append({"item": label, "message": "The file could not be sent to the library."})
                continue
            row_payload = receipt.get("track") if isinstance(receipt, dict) else None
            if not isinstance(row_payload, dict):
                failed.append({"item": label, "message": "The server returned an invalid receipt."})
                continue
            if isinstance(receipt, dict) and receipt.get("existing"):
                existing.append(row_payload)
            else:
                added.append(row_payload)
    except subprocess.TimeoutExpired:
        failed.append({"item": label, "message": "The download timed out."})
    except OSError:
        failed.append({"item": label, "message": "streamrip is not available on this machine."})
    except RuntimeError as error:
        failed.append({"item": label, "message": str(error)})
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return {"added": added, "existing": existing, "failed": failed}


def _suggestion_cover(row: dict) -> str | None:
    """The catalog's cover for one suggestion, or nothing.

    The cover is the one the store shows for that song and the one the
    download will bring, so the suggestion looks like the recording it
    names instead of a placeholder.
    """
    try:
        hit = store_best_hit({"title": str(row["title"]), "artist": str(row["artist"])})
    except (RuntimeError, ValueError, TypeError):
        return None
    if not isinstance(hit, dict):
        return None
    cover = hit.get("artworkUrl")
    return cover if isinstance(cover, str) and cover else None


def suggestion_covers(rows) -> None:
    """Give suggestions the library does not hold the catalog's cover.

    A suggestion names a recording nobody owns here, so it has no artwork
    of its own and the section shows an empty circle. The music catalog
    knows every song's cover, so the row borrows that picture. The lookups
    run together and stop at a deadline: a song the catalog cannot answer
    for keeps its placeholder rather than holding up the section.
    """
    if not isinstance(rows, list):
        return
    wanted = [
        index
        for index, row in enumerate(rows)
        if isinstance(row, dict)
        and not row.get("id")
        and row.get("title")
        and row.get("artist")
    ]
    if not wanted:
        return
    covers = {}
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=CATALOG_COVER_WORKERS)
    try:
        futures = {pool.submit(_suggestion_cover, rows[index]): index for index in wanted}
        deadline = time.monotonic() + CATALOG_COVER_SECONDS
        for future in concurrent.futures.as_completed(
            futures, timeout=max(0.1, deadline - time.monotonic())
        ):
            index = futures[future]
            try:
                cover = future.result()
            except Exception:
                cover = None
            if cover:
                covers[index] = cover
    except concurrent.futures.TimeoutError:
        # The deadline passed: keep the covers that arrived and leave the
        # rest without one.
        pass
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    for index, cover in covers.items():
        rows[index]["artworkUrl"] = cover


def _install_cover_lookup() -> None:
    """Let the client name the cover of a suggestion the library lacks.

    The music catalog lives here, next to the client that fetches the
    suggestions, so the client asks this module for the pictures.
    """
    try:
        import library_client
    except ImportError:
        return
    library_client.cover_lookup = suggestion_covers


def store_download(command: dict) -> dict:
    """Download items with streamrip and add them to the shared library."""
    items = command.get("items")
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_STORE_ITEMS:
        raise ValueError(f"Send 1-{MAX_STORE_ITEMS} songs or albums to download.")
    rows = [store_item(value, index + 1) for index, value in enumerate(items)]
    from library_client import connection

    server, key = connection()
    added, existing, failed = [], [], []
    for row in rows:
        section = _download_row(row, server, key)
        added.extend(section["added"])
        existing.extend(section["existing"])
        failed.extend(section["failed"])
    return {"added": added, "existing": existing, "failed": failed}


def store_fetch(command: dict) -> dict:
    """One suggestion resolved to its best catalog hit and downloaded.

    The fetch-on-demand path behind Play and Add on a recommended song the
    library does not hold yet. A song the catalog cannot produce reports
    "matched": False instead of a failure, so the desktop can say so.
    """
    try:
        title = text_value(command.get("title"), "recording title", 300)
        artist = text_value(command.get("artist"), "recording artist", 300)
    except ValueError as error:
        raise ValueError(str(error)) from None
    hit = store_best_hit({"title": title, "artist": artist})
    if hit is None:
        section = second_source_fetch(title, artist)
        if section is not None:
            return {"matched": True, **section}
        return {"matched": False, "added": [], "existing": [], "failed": []}
    from library_client import connection

    server, key = connection()
    section = _download_row(store_item(hit, 1), server, key)
    return {"matched": True, **section}


def second_source_fetch(title: str, artist: str) -> dict | None:
    """Ask the server's second source for a recording the catalog lacks.

    The catalog covers the mainstream; a shared playlist also holds
    recordings no streaming catalog carries. The server owns that source,
    so the desktop asks it. Returns None when the server has no second
    source or does not have the recording.
    """
    from library_client import connection, request_json

    try:
        server, key = connection()
        _, payload = request_json(
            server,
            key,
            "POST",
            "/v1/local/fetch",
            {"title": title, "artist": artist},
            timeout=240,
        )
    except Exception:
        return None
    if not isinstance(payload, dict) or not payload.get("matched"):
        return None
    track = payload.get("track")
    if not isinstance(track, dict):
        return None
    if payload.get("existing"):
        return {"added": [], "existing": [track], "failed": []}
    return {"added": [track], "existing": [], "failed": []}


def second_source_search(query: str) -> dict:
    """Files the second source offers for a song.

    The store's search field names a recording; the network answers with
    what peers share. The server owns that source, so the desktop asks it.
    """
    from library_client import connection, request_json

    server, key = connection()
    _, payload = request_json(
        server,
        key,
        "GET",
        "/v1/local/sources/search?q=" + urllib.parse.quote(query, safe=""),
        timeout=60,
    )
    rows = payload.get("results") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise ValueError("The second source returned invalid data.")
    return {"hits": [row for row in rows if isinstance(row, dict)]}


def second_source_download(identifier: str) -> dict:
    """Fetch one file chosen from the second source into the library."""
    from library_client import connection, request_json

    server, key = connection()
    _, payload = request_json(
        server,
        key,
        "POST",
        "/v1/local/sources/download",
        {"id": identifier},
        timeout=600,
    )
    if not isinstance(payload, dict):
        raise ValueError("The second source returned invalid data.")
    track = payload.get("track")
    added, existing, failed = [], [], []
    if payload.get("matched") and isinstance(track, dict):
        (existing if payload.get("existing") else added).append(track)
    elif not payload.get("matched"):
        reason = payload.get("reason")
        message = {
            "refused": "The file was not shared.",
            "not_downloaded": "The file did not arrive.",
            "no_match": "The network could not provide that recording.",
            "not_playable": "The file is not playable audio.",
        }.get(reason, "The second source could not add that recording.")
        failed.append({"item": "", "message": message})
    return {"added": added, "existing": existing, "failed": failed}


def store_action(command: object, real_stdout) -> None:
    """Search and download from the music store; stdout stays protocol-only."""
    if not isinstance(command, dict):
        raise RequestError("Invalid store command.")
    operation = command.get("op")
    if operation == "search":
        query = command.get("query")
        if not isinstance(query, str) or not query.strip():
            raise RequestError("Enter a song or artist.")
        query = query.strip()
        if len(query) > 200 or any(ord(ch) < 32 or ord(ch) == 127 for ch in query):
            raise RequestError("Enter a song or artist (200 characters max).")
        emit(real_stdout, {"ok": True, "data": store_search(query.strip())})
        return
    if operation == "download":
        try:
            payload = store_download(command)
        except ValueError as error:
            raise RequestError(str(error)) from None
        emit(real_stdout, {"ok": True, "data": payload})
        return
    if operation == "match":
        try:
            payload = store_match(command)
        except ValueError as error:
            raise RequestError(str(error)) from None
        emit(real_stdout, {"ok": True, "data": payload})
        return
    if operation == "fetch":
        try:
            payload = store_fetch(command)
        except ValueError as error:
            raise RequestError(str(error)) from None
        emit(real_stdout, {"ok": True, "data": payload})
        return
    if operation == "source_search":
        query = command.get("query")
        if not isinstance(query, str) or not query.strip():
            raise RequestError("Enter a song or artist.")
        query = query.strip()
        if len(query) > 200 or any(ord(ch) < 32 or ord(ch) == 127 for ch in query):
            raise RequestError("Enter a song or artist (200 characters max).")
        try:
            payload = second_source_search(query)
        except Exception as error:
            raise RequestError(str(error)) from None
        emit(real_stdout, {"ok": True, "data": payload})
        return
    if operation == "source_download":
        identifier = command.get("id")
        if not isinstance(identifier, str) or not identifier:
            raise RequestError("Choose a file from the second source.")
        try:
            payload = second_source_download(identifier)
        except Exception as error:
            raise RequestError(str(error)) from None
        emit(real_stdout, {"ok": True, "data": payload})
        return
    raise RequestError("Unknown store command.")


def run(real_stdout) -> None:
    _install_cover_lookup()
    request = read_request()
    action = request.get("action")
    if action not in {"search", "resolve", "lyrics", "cache", "clear_cache", "library", "lastfm", "csv_import", "store"}:
        raise RequestError("Unknown music bridge action.")

    sys.path.insert(0, str(ROOT))
    if action == "store":
        store_action(request.get("command"), real_stdout)
        return
    if action == "csv_import":
        csv_import_action(request.get("command"), real_stdout)
        return
    if action == "lastfm":
        from library_client import LastFMError, lastfm
        command = request.get("command")
        if not isinstance(command, dict):
            raise RequestError("Invalid Last.fm command.")
        try:
            payload = lastfm(command)
        except LastFMError as error:
            fail(real_stdout, error.code, error.message)
            return
        emit(real_stdout, {"ok": True, "data": payload})
        return
    if action == "library":
        from library_client import execute
        command = request.get("command")
        if not isinstance(command, dict):
            raise RequestError("Invalid library command.")
        with contextlib.redirect_stdout(sys.stderr):
            state = execute(command)
        emit(real_stdout, {"ok": True, "data": state}, limit=10 * 1024 * 1024)
        return
    if action == "lyrics":
        track = request_track(request.get("track"))
        try:
            from mobile.backend.lyrics_service import LyricsError, LyricsService  # type: ignore
        except ImportError:
            raise DependencyError(
                "The checkout lyrics module is unavailable. Check the mobile backend files."
            ) from None
        try:
            payload = lyrics_for(LyricsService(timeout=12.0), track)
        except LyricsError as error:
            raise RuntimeError(str(error)) from None
        with contextlib.redirect_stdout(sys.stderr):
            emit(real_stdout, {"ok": True, "data": payload})
        return

    if action in {"cache", "clear_cache"}:
        track = request_track(request.get("track")) if action == "cache" else None
        try:
            with contextlib.redirect_stdout(sys.stderr):
                cache_action("download" if action == "cache" else action, track)
        except (OSError, RuntimeError, ValueError) as error:
            raise RuntimeError(
                sanitize(str(error)) or "The audio cache could not be updated."
            ) from None
        emit(real_stdout, {"ok": True, "data": {"cleared": action == "clear_cache"}})
        return

    if action == "search":
        from library_client import catalog_tracks
        query = request.get("query")
        if not isinstance(query, str):
            raise RequestError("Enter a song or artist.")
        query = query.strip()
        if not query or len(query) > MAX_QUERY_CHARS or any(ord(ch) < 32 or ord(ch) == 127 for ch in query):
            raise RequestError("Enter a song or artist (200 characters max).")
        try:
            with contextlib.redirect_stdout(sys.stderr):
                rows = catalog_tracks(query)
        except FileNotFoundError:
            raise configure_error() from None
        except ValueError:
            raise configure_error() from None
        except OSError:
            raise RuntimeError("The local music library is unavailable. Check the connection and retry.") from None
        tracks = []
        seen = set()
        for row in rows:
            if len(tracks) >= MAX_TRACKS:
                break
            try:
                track = track_from_row(row)
            except ValueError:
                continue
            if track["id"] not in seen:
                seen.add(track["id"])
                tracks.append(track)
        emit(real_stdout, {"ok": True, "data": {"tracks": tracks}})
        return

    track = request_track(request.get("track"))
    with contextlib.redirect_stdout(sys.stderr):
        local = cached_audio(track)
    if local:
        emit(real_stdout, {"ok": True, "data": {"track": track, "stream_url": local}})
        return
    try:
        with contextlib.redirect_stdout(sys.stderr):
            url = audio_url(track["id"])
    except FileNotFoundError:
        raise configure_error() from None
    except ValueError:
        raise configure_error() from None
    emit(real_stdout, {"ok": True, "data": {"track": track, "stream_url": url}})


def main() -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--root", required=True)
    try:
        args = parser.parse_args()
    except SystemExit:
        return 2

    root = Path(args.root).expanduser()
    try:
        root = root.resolve(strict=True)
    except OSError:
        print("Checkout path is unavailable.", file=sys.stderr)
        return 2
    if not (
        (root / "mobile/backend/lyrics_service.py").is_file()
        and (root / "desktop-rust/library_client.py").is_file()
    ):
        print("Checkout does not contain the Ember local-library modules.", file=sys.stderr)
        return 2

    global ROOT
    ROOT = root
    real_stdout = sys.stdout
    sys.stdout = sys.stderr
    try:
        run(real_stdout)
    except RequestError as error:
        fail(real_stdout, "input", str(error))
    except DependencyError as error:
        fail(real_stdout, "dependencies", str(error))
    except ValueError as error:
        fail(real_stdout, "input", str(error))
    except RuntimeError as error:
        fail(real_stdout, "unavailable", str(error))
    except Exception:
        fail(
            real_stdout,
            "internal",
            "Ember could not complete the request. Check the connection and try again.",
        )
    return 0


ROOT = Path(".")
if __name__ == "__main__":
    raise SystemExit(main())
