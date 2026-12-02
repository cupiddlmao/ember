"""Soulseek as a second source for recordings the music catalog lacks.

The music catalog covers the mainstream; a shared playlist also holds
obscure recordings that no streaming catalog carries. Soulseek does, so
this module asks a Soulseek daemon for the recording and imports it into
the library exactly like an upload: the same catalog, the same
measurements, the same one-id-namespace.

The daemon is a separate service (slskd). This module speaks its HTTP
API and never the Soulseek protocol itself. Nothing here is used unless
a daemon is configured, so a deployment without one behaves as before.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from .library_catalog import TrackEntry, row_score

logger = logging.getLogger(__name__)

# A remote file name is usually "Artist - Title.ext", but the daemon
# reports exactly what the peer shared, so every shape is accepted. Any
# trailing marker stays in the title: the version check needs to see it.
FILE_TITLE = re.compile(r"^(?P<artist>.+?)\s+-\s+(?P<title>.+)$")
AUDIO_SUFFIXES = {".mp3", ".flac", ".ogg", ".oga", ".m4a", ".aac", ".wav", ".aiff", ".opus", ".wma"}
# A recording's length is the strongest signal that a file is the same
# recording; a few seconds of slack covers encoder differences.
DURATION_SLACK_MS = 12_000
MAX_CANDIDATES = 40
DEFAULT_SEARCH_TIMEOUT_MS = 15_000


class SoulseekError(RuntimeError):
    """The Soulseek daemon could not be reached or refused the request."""


@dataclass(frozen=True)
class Candidate:
    """One file a peer offered for a search."""

    username: str
    filename: str
    size: int
    duration_ms: int
    bit_rate: int = 0
    extension: str = ""

    def remote_name(self) -> str:
        """The path the daemon expects, with the peer's own directory."""
        return f"{self.username}\\{self.filename}"

    def local_name(self) -> str:
        return self.filename.replace("\\", "/").rsplit("/", 1)[-1]


def _rows(value: object) -> list[dict]:
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []


def _first(row: dict, *keys: str):
    for key in keys:
        value = row.get(key)
        if value is not None:
            return value
    return None


def _int(value: object, default: int = 0) -> int:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


class SoulseekClient:
    """The daemon's HTTP API: search, download, and report the result."""

    def __init__(self, base_url: str, api_key: str, timeout: float = 30.0):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout

    def _request(self, method: str, path: str, payload: object = None) -> object:
        url = f"{self.base_url}/api/v0{path}"
        data = None
        headers = {"X-API-Key": self.api_key, "Accept": "application/json"}
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                body = response.read()
        except urllib.error.HTTPError as error:
            detail = ""
            try:
                detail = error.read().decode("utf-8", "replace").strip()
            except OSError:
                pass
            finally:
                error.close()
            raise SoulseekError(f"The Soulseek daemon refused the request ({error.code}): {detail}") from error
        except (urllib.error.URLError, OSError, TimeoutError) as error:
            raise SoulseekError(f"The Soulseek daemon is unreachable: {error}") from error
        if not body:
            return None
        try:
            return json.loads(body)
        except ValueError as error:
            raise SoulseekError("The Soulseek daemon sent an invalid response.") from error

    def search(self, text: str, response_limit: int = 12) -> list[Candidate]:
        """Every audio file the network offered for this text."""
        created = self._request(
            "POST",
            "/searches",
            {
                "searchText": text,
                "responseLimit": response_limit,
                "fileLimit": 500,
                "searchTimeout": DEFAULT_SEARCH_TIMEOUT_MS,
            },
        )
        search_id = _first(created if isinstance(created, dict) else {}, "id")
        if not search_id:
            raise SoulseekError("The Soulseek daemon did not start the search.")
        deadline = time.monotonic() + DEFAULT_SEARCH_TIMEOUT_MS / 1000 + 10
        responses: list[dict] = []
        while time.monotonic() < deadline:
            responses = _rows(self._request("GET", f"/searches/{search_id}/responses"))
            if responses:
                break
            time.sleep(0.75)
        candidates: list[Candidate] = []
        for response in responses:
            username = str(_first(response, "username") or "")
            if not username:
                continue
            for file in _rows(_first(response, "files")):
                candidate = self._candidate(username, file)
                if candidate is not None:
                    candidates.append(candidate)
        return candidates[:MAX_CANDIDATES]

    def _candidate(self, username: str, file: dict) -> Candidate | None:
        filename = str(_first(file, "filename") or "")
        size = _int(_first(file, "size"))
        if not filename or size <= 0:
            return None
        extension = str(_first(file, "extension") or Path(filename).suffix.lstrip(".")).lower()
        suffix = Path(filename).suffix.lower()
        if extension and f".{extension}" not in AUDIO_SUFFIXES and suffix not in AUDIO_SUFFIXES:
            return None
        duration = _first(file, "duration")
        duration_ms = int(float(duration) * 1000) if isinstance(duration, (int, float)) else 0
        return Candidate(
            username=username,
            filename=filename,
            size=size,
            duration_ms=duration_ms,
            bit_rate=_int(_first(file, "bitRate")),
            extension=extension or suffix,
        )

    def download(self, candidate: Candidate) -> None:
        self._request(
            "POST",
            f"/transfers/downloads/{urllib.parse.quote(candidate.username, safe='')}",
            [{"filename": candidate.remote_name(), "size": candidate.size}],
        )

    def transfers(self) -> list[dict]:
        return _rows(self._request("GET", "/transfers/downloads"))

    def transfer_state(self, candidate: Candidate) -> str:
        """The daemon's state for this file: empty when it does not know it."""
        wanted = candidate.filename.replace("\\", "/").rsplit("/", 1)[-1].casefold()
        for row in self.transfers():
            name = str(_first(row, "filename") or "")
            if name.replace("\\", "/").rsplit("/", 1)[-1].casefold() == wanted:
                return str(_first(row, "state") or "")
        return ""


def parse_file_name(filename: str) -> tuple[str, str]:
    """The title and artist a remote file name names."""
    stem = Path(filename.replace("\\", "/")).stem
    match = FILE_TITLE.match(stem)
    if match is None:
        return stem, ""
    return match.group("title").strip(), match.group("artist").strip()


def score_candidate(candidate: Candidate, title: str, artist: str, duration_ms: int = 0) -> float:
    """How likely this file is the recording that was asked for."""
    file_title, file_artist = parse_file_name(candidate.filename)
    entry = TrackEntry(
        id="",
        title=file_title,
        artist=file_artist,
        album="",
        track_no=None,
        duration_ms=candidate.duration_ms,
        size=candidate.size,
        format=candidate.extension,
        has_art=False,
        path="",
    )
    row = {"title": title, "artist": artist, "durationMs": duration_ms}
    score = row_score(row, entry)
    if score <= 0:
        return 0.0
    if duration_ms and candidate.duration_ms:
        skew = abs(candidate.duration_ms - duration_ms)
        if skew > DURATION_SLACK_MS:
            return 0.0
    return score


def pick_candidate(
    candidates: list[Candidate], title: str, artist: str, duration_ms: int = 0
) -> tuple[Candidate, float] | None:
    """The best candidate for the recording, or None when nothing fits."""
    ranked = [
        (score_candidate(candidate, title, artist, duration_ms), candidate)
        for candidate in candidates
    ]
    ranked = [pair for pair in ranked if pair[0] > 0]
    if not ranked:
        return None
    score, candidate = max(ranked, key=lambda pair: (pair[0], -pair[1].size))
    return candidate, score


def find_downloaded(directory: Path, candidate: Candidate, deadline: float) -> Path | None:
    """Wait for the daemon's copy of the file and return its path."""
    wanted = candidate.local_name().casefold()
    while time.monotonic() < deadline:
        if directory.is_dir():
            for path in directory.rglob("*"):
                try:
                    if path.is_file() and path.name.casefold() == wanted:
                        return path
                except OSError:
                    continue
        time.sleep(1.0)
    return None


def import_file(catalog, source: Path, name: str) -> tuple[TrackEntry, bool]:
    """Move a downloaded file into the library and register it.

    The file lands in the same inbox uploads use, so the collection keeps
    one place for everything the server itself brought in.
    """
    inbox = catalog.root / "downloads"
    inbox.mkdir(parents=True, exist_ok=True)
    target = inbox / name
    shutil.move(str(source), str(target))
    return catalog.add_file(target)


def safe_name(candidate: Candidate) -> str:
    """A plain file name for a file a stranger shared.

    Only the last part of the name is kept, and nothing that could
    escape the inbox or hide a file survives.
    """
    name = Path(candidate.local_name()).name
    name = re.sub(r"[^\w .()\[\]-]", "_", name, flags=re.UNICODE).strip()
    while name.startswith("."):
        name = name[1:]
    suffix = Path(name).suffix.lower()
    if suffix not in AUDIO_SUFFIXES:
        suffix = f".{candidate.extension}" if candidate.extension else ".mp3"
        name = name[: -len(Path(name).suffix)] if Path(name).suffix else name
        name = f"{name}{suffix}"
    return name[:200] or "recording.mp3"


def fetch_recording(title: str, artist: str, duration_ms: int, catalog, settings) -> dict:
    """Find one recording on the second source and bring it into the library.

    Returns {"matched": False, ...} when the network does not have it;
    otherwise the catalog entry that was added.
    """
    client = SoulseekClient(settings.soulseek_url, settings.soulseek_api_key)
    candidates = client.search(f"{artist} {title}")
    picked = pick_candidate(candidates, title, artist, duration_ms)
    if picked is None:
        return {"matched": False, "reason": "no_match", "entry": None}
    candidate, score = picked
    logger.info("Soulseek candidate for %s - %s: %s", artist, title, candidate.filename)
    client.download(candidate)
    deadline = time.monotonic() + max(30, settings.soulseek_timeout)
    path = find_downloaded(settings.soulseek_downloads_dir, candidate, deadline)
    if path is None:
        return {"matched": False, "reason": "not_downloaded", "entry": None}
    try:
        entry, created = import_file(catalog, path, safe_name(candidate))
    except ValueError:
        return {"matched": False, "reason": "not_playable", "entry": None}
    except OSError:
        logger.exception("Could not move the downloaded recording into the library")
        return {"matched": False, "reason": "not_stored", "entry": None}
    if entry.gain_db is None:
        from .replaygain import measure_row

        row = measure_row(catalog.root / entry.path)
        if row is not None:
            entry = catalog.set_gain(entry.id, row)
    return {
        "matched": True,
        "reason": "",
        "entry": entry,
        "created": created,
        "score": score,
        "source": "soulseek",
    }
