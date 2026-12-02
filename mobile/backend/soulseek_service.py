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

from .library_catalog import (
    MIN_MATCH_SCORE,
    QUALIFIERS,
    TrackEntry,
    clean_text,
    row_score,
)

logger = logging.getLogger(__name__)

# A remote file name is usually "Artist - Title.ext", but the daemon
# reports exactly what the peer shared, so every shape is accepted. Any
# trailing marker stays in the title: the version check needs to see it.
FILE_TITLE = re.compile(r"^(?P<artist>.+?)\s+-\s+(?P<title>.+)$")
# The version markers the catalog's own matcher refuses, plus the ones
# that name a different take of the same song.
EXTRA_QUALIFIERS = ("acoustic", "unplugged", "rework")
AUDIO_SUFFIXES = {".mp3", ".flac", ".ogg", ".oga", ".m4a", ".aac", ".wav", ".aiff", ".opus", ".wma"}
LOSSLESS_EXTENSIONS = {"flac", "wav", "aiff", "alac", "ape"}
# How many candidates one fetch may try before giving up. A shared
# file is often gone by the time it is asked for, so several peers are
# tried before the recording is called missing.
MAX_ATTEMPTS = 6
# A recording's length is the strongest signal that a file is the same
# recording; a few seconds of slack covers encoder differences.
DURATION_SLACK_MS = 12_000
MAX_CANDIDATES = 40
DEFAULT_SEARCH_TIMEOUT_MS = 15_000
# A search the user is waiting on should answer before the bridge's
# own timeout does.
SEARCH_TIMEOUT_MS = 10_000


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
    # What the peer said about taking the file: a peer with no free
    # upload slot is the one most likely to refuse.
    free_upload_slot: bool = False
    queue_length: int = 0
    upload_speed: int = 0

    def remote_name(self) -> str:
        """The path the daemon asks the peer for.

        The daemon passes this straight to the network, and a search
        result already carries the peer's whole path, so nothing is added
        to it: prefixing it with the peer's name would ask for a path
        that does not exist, and the peer would refuse.
        """
        return self.filename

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

    def search(
        self,
        text: str,
        response_limit: int = 12,
        timeout_ms: int = DEFAULT_SEARCH_TIMEOUT_MS,
    ) -> list[Candidate]:
        """Every audio file the network offered for this text."""
        created = self._request(
            "POST",
            "/searches",
            {
                "searchText": text,
                "responseLimit": response_limit,
                "fileLimit": 500,
                "searchTimeout": timeout_ms,
            },
        )
        search_id = _first(created if isinstance(created, dict) else {}, "id")
        if not search_id:
            raise SoulseekError("The Soulseek daemon did not start the search.")
        deadline = time.monotonic() + timeout_ms / 1000 + 10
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
                candidate = self._candidate(username, file, response)
                if candidate is not None:
                    candidates.append(candidate)
        return candidates[:MAX_CANDIDATES]

    def _candidate(self, username: str, file: dict, response: dict) -> Candidate | None:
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
            free_upload_slot=bool(response.get("hasFreeUploadSlot")),
            queue_length=_int(response.get("queueLength")),
            upload_speed=_int(response.get("uploadSpeed")),
        )

    def download(self, candidate: Candidate) -> None:
        self._request(
            "POST",
            f"/transfers/downloads/{urllib.parse.quote(candidate.username, safe='')}",
            [{"filename": candidate.remote_name(), "size": candidate.size}],
        )

    def transfers(self) -> list[dict]:
        """Every transfer the daemon knows, flattened out of its groups."""
        rows = self._request("GET", "/transfers/downloads")
        flat: list[dict] = []
        for group in _rows(rows):
            for directory in _rows(group.get("directories")):
                for file in _rows(directory.get("files")):
                    flat.append(file)
        return flat

    def transfer_status(self, candidate: Candidate) -> tuple[str, str]:
        """The daemon's state for this file, and why it failed.

        The daemon groups its transfers by peer, so the file is found by
        its own name inside that structure.
        """
        wanted = candidate.filename.replace("\\", "/").rsplit("/", 1)[-1].casefold()
        for row in self.transfers():
            name = str(_first(row, "filename") or "")
            if name.replace("\\", "/").rsplit("/", 1)[-1].casefold() != wanted:
                continue
            state = str(_first(row, "state") or "")
            error = str(_first(row, "exception") or "")
            return state, error
        return "", ""


def parse_file_name(filename: str) -> tuple[str, str]:
    """The title and artist a remote file name names."""
    stem = Path(filename.replace("\\", "/")).stem
    match = FILE_TITLE.match(stem)
    if match is None:
        return stem, ""
    return match.group("title").strip(), match.group("artist").strip()


def name_parts(filename: str) -> tuple[list[str], list[str]]:
    """The titles and artists a shared path can be read as.

    A peer shares paths like "music\\Artist\\Album\\Artist - Album - 01 -
    Title.flac": the title is the last piece, the artist may be the
    first piece or any folder along the way. Both are offered, and the
    best reading wins.
    """
    path = filename.replace("\\", "/")
    segments = [part for part in path.split("/") if part]
    if not segments:
        return [], []
    stem = Path(segments[-1]).stem
    pieces = [piece.strip() for piece in stem.split(" - ") if piece.strip()]
    titles = pieces[-1:] + pieces
    titles.append(stem)
    artists = [Path(part).stem for part in segments[:-1]] + pieces[:1]
    return titles, artists


def _ratio(wanted: str, candidate: str) -> float:
    from difflib import SequenceMatcher

    from .library_catalog import clean_text

    return SequenceMatcher(None, clean_text(wanted), clean_text(candidate)).ratio()


def score_candidate(candidate: Candidate, title: str, artist: str, duration_ms: int = 0) -> float:
    """How likely this file is the recording that was asked for.

    The network reports no length for a shared file, so the name is all
    there is at this point; the length is checked on the file itself once
    it has arrived.
    """
    titles, artists = name_parts(candidate.filename)
    wanted_title = clean_text(title)
    wanted_artist = clean_text(artist)
    if not wanted_title or not wanted_artist:
        return 0.0
    # A marker that names another take must appear on both sides or on
    # neither: "Fall for You" is not "Fall for You (Acoustic)".
    markers = QUALIFIERS + EXTRA_QUALIFIERS
    for word in markers:
        if (word in wanted_title.split()) != any(word in clean_text(part).split() for part in titles):
            return 0.0
    title_score = max((_ratio(title, part) for part in titles), default=0.0)
    artist_score = max((_ratio(artist, part) for part in artists), default=0.0)
    if title_score < MIN_MATCH_SCORE or artist_score < MIN_MATCH_SCORE:
        return 0.0
    return round((title_score + artist_score) / 2, 3)


def pick_candidate(
    candidates: list[Candidate], title: str, artist: str, duration_ms: int = 0
) -> tuple[Candidate, float] | None:
    """The best candidate for the recording, or None when nothing fits."""
    ranked = rank_candidates(candidates, title, artist)
    if not ranked:
        return None
    return ranked[0]


def rank_candidates(
    candidates: list[Candidate], title: str, artist: str
) -> list[tuple[Candidate, float]]:
    """Every candidate that could be the recording, best first.

    A peer that has room for another download is tried before one with a
    queue, a lossless file before a lossy one of the same name, and a
    smaller file before a bigger one: the same recording, sooner.
    """
    scored = [
        (score_candidate(candidate, title, artist), candidate)
        for candidate in candidates
    ]
    scored = [pair for pair in scored if pair[0] > 0]
    scored.sort(
        key=lambda pair: (
            -pair[0],
            0 if pair[1].free_upload_slot else 1,
            pair[1].queue_length,
            0 if pair[1].extension in LOSSLESS_EXTENSIONS else 1,
            pair[1].size,
        )
    )
    return [(candidate, score) for score, candidate in scored]


def wait_for_download(
    client: SoulseekClient, candidate: Candidate, directory: Path, deadline: float
) -> Path | None:
    """Wait for the daemon's copy of the file and return its path.

    The daemon is asked about the transfer as well: a peer that refuses
    or loses the file is known at once, and the next candidate can be
    tried instead of waiting out the whole deadline.
    """
    wanted = candidate.local_name().casefold()
    while time.monotonic() < deadline:
        if directory.is_dir():
            for path in directory.rglob("*"):
                try:
                    if path.is_file() and path.name.casefold() == wanted:
                        return path
                except OSError:
                    continue
        state, _ = client.transfer_status(candidate)
        if state and not state.startswith(("Queued", "InProgress", "Requested")):
            # The transfer is over: either the file is here (and was
            # found above) or it is not coming.
            time.sleep(1.0)
            if directory.is_dir():
                for path in directory.rglob("*"):
                    try:
                        if path.is_file() and path.name.casefold() == wanted:
                            return path
                    except OSError:
                        continue
            return None
        time.sleep(2.0)
    return None


def import_file(catalog, source: Path, name: str) -> tuple[TrackEntry, bool]:
    """Move a downloaded file into the library and register it.

    The file lands in the same inbox uploads use, so the collection keeps
    one place for everything the server itself brought in. The copy is
    what matters; removing the daemon's copy is a courtesy, and a file
    that may not be removed does not stop the import.
    """
    inbox = catalog.root / "downloads"
    inbox.mkdir(parents=True, exist_ok=True)
    target = inbox / name
    shutil.copy2(str(source), str(target))
    try:
        source.unlink()
    except OSError:
        logger.info("Left the daemon's copy of %s in place", source.name)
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


def score_file(path: Path, title: str, artist: str, duration_ms: int = 0) -> float:
    """How likely this file on disk is the recording that was asked for.

    A file's own tags are the truth: the path it arrived under is the
    peer's idea of where it keeps things, and says nothing about who
    recorded it. A file without usable tags is judged by its name and
    its length instead.
    """
    from .library_catalog import read_tags

    try:
        tags, actual_ms, _ = read_tags(path)
    except Exception:
        tags, actual_ms = {}, 0
    tag_title = tags.get("title")
    tag_artist = tags.get("artist")
    if isinstance(tag_title, list):
        tag_title = tag_title[0] if tag_title else ""
    if isinstance(tag_artist, list):
        tag_artist = tag_artist[0] if tag_artist else ""
    row = {"title": title, "artist": artist, "durationMs": duration_ms}
    if tag_title and tag_artist:
        entry = TrackEntry(
            id="",
            title=str(tag_title),
            artist=str(tag_artist),
            album="",
            track_no=None,
            duration_ms=actual_ms,
            size=0,
            format=path.suffix.lower().lstrip("."),
            has_art=False,
            path="",
        )
        return row_score(row, entry)
    # No tags to trust: the name must say so, and the length must agree.
    candidate = Candidate("", path.name, 0, actual_ms)
    score = score_candidate(candidate, title, artist)
    if score <= 0:
        return 0.0
    if duration_ms and actual_ms and abs(actual_ms - duration_ms) > DURATION_SLACK_MS:
        return 0.0
    return score


def find_arrived(directory: Path, title: str, artist: str, duration_ms: int = 0) -> Path | None:
    """A file an earlier attempt already brought in.

    A Soulseek peer queues a download, so the file may arrive minutes
    after the fetch that asked for it gave up. It is still in the
    daemon's directory, and it is the one that was asked for, so it is
    worth finding before asking the network for anything again.
    """
    if not directory.is_dir():
        return None
    best: tuple[float, Path] | None = None
    try:
        paths = list(directory.rglob("*"))
    except OSError:
        return None
    for path in paths:
        try:
            if not path.is_file():
                continue
        except OSError:
            continue
        score = score_file(path, title, artist, duration_ms)
        if score <= 0:
            continue
        if best is None or score > best[0]:
            best = (score, path)
    return best[1] if best else None


def fetch_recording(title: str, artist: str, duration_ms: int, catalog, settings) -> dict:
    """Find one recording on the second source and bring it into the library.

    Returns {"matched": False, ...} when the network does not have it;
    otherwise the catalog entry that was added.
    """
    client = SoulseekClient(settings.soulseek_url, settings.soulseek_api_key)
    arrived = find_arrived(
        settings.soulseek_downloads_dir, title, artist, duration_ms
    )
    if arrived is not None:
        logger.info("A file for %s - %s had already arrived: %s", artist, title, arrived.name)
        return import_recording(catalog, arrived, safe_name(Candidate("", arrived.name, arrived.stat().st_size, 0)))
    candidates = client.search(f"{artist} {title}")
    ranked = rank_candidates(candidates, title, artist)
    if not ranked:
        return {"matched": False, "reason": "no_match", "entry": None}
    deadline = time.monotonic() + max(30, settings.soulseek_timeout)
    reason = "not_downloaded"
    for candidate, score in ranked[:MAX_ATTEMPTS]:
        logger.info("Soulseek candidate for %s - %s: %s", artist, title, candidate.filename)
        try:
            client.download(candidate)
        except SoulseekError as error:
            logger.warning("The network refused that file: %s", error)
            reason = "refused"
            continue
        path = wait_for_download(client, candidate, settings.soulseek_downloads_dir, deadline)
        if path is None:
            state, error = client.transfer_status(candidate)
            logger.info(
                "The peer did not deliver %s (%s %s)",
                candidate.filename,
                state or "no state",
                error,
            )
            reason = "refused" if error else "not_downloaded"
            continue
        # The network reports no length for a shared file, so the file
        # itself is the only proof: a recording of another length, or by
        # another artist, is not the one that was asked for.
        if path.stat().st_size != candidate.size:
            path.unlink(missing_ok=True)
            reason = "incomplete"
            continue
        actual = read_duration(path)
        if duration_ms and actual and abs(actual - duration_ms) > DURATION_SLACK_MS:
            logger.info(
                "Discarding %s: %dms against the %dms that was asked for",
                candidate.filename,
                actual,
                duration_ms,
            )
            path.unlink(missing_ok=True)
            reason = "wrong_length"
            continue
        if score_file(path, title, artist, duration_ms) <= 0:
            logger.info(
                "Discarding %s: it is not the recording that was asked for",
                candidate.filename,
            )
            path.unlink(missing_ok=True)
            reason = "wrong_recording"
            continue
        try:
            entry, created = import_file(catalog, path, safe_name(candidate))
        except ValueError:
            path.unlink(missing_ok=True)
            reason = "not_playable"
            continue
        except OSError:
            logger.exception("Could not move the downloaded recording into the library")
            reason = "not_stored"
            continue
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
    return {"matched": False, "reason": reason, "entry": None}


def search_source(query: str, settings) -> list[dict]:
    """The network's answers for a song, ready for a person to choose.

    The daemon reports what a peer shares, not a tidy catalog, so each
    answer is read as a title and an artist from its own name and
    location. Nothing is downloaded by this step.
    """
    client = SoulseekClient(settings.soulseek_url, settings.soulseek_api_key)
    candidates = client.search(query, response_limit=10, timeout_ms=SEARCH_TIMEOUT_MS)
    rows = []
    seen = set()
    for candidate in candidates:
        if candidate.filename in seen:
            continue
        seen.add(candidate.filename)
        title, artist = display_names(candidate.filename)
        rows.append(
            {
                "id": candidate_id(candidate),
                "title": _printable(title),
                "artist": _printable(artist),
                "extension": _printable(candidate.extension),
                "size": candidate.size,
                "username": _printable(candidate.username),
                "filename": _printable(candidate.filename),
                "free": candidate.free_upload_slot,
                "queue": candidate.queue_length,
            }
        )
    rows.sort(key=lambda row: (not row["free"], row["queue"], row["size"]))
    return rows[:30]


def _printable(value: str, limit: int = 4096) -> str:
    """A peer-supplied name without control characters."""
    return "".join(ch for ch in value if ord(ch) >= 32 and ord(ch) != 127)[:limit]


def display_names(filename: str) -> tuple[str, str]:
    """The title and artist a shared path shows in a search result.

    A file named "Artist - Title" says both. Otherwise the folder beside
    the file is the best artist name there is; a path may be several
    folders deep, and the closest folder is the likeliest one.
    """
    path = filename.replace("\\", "/")
    segments = [part for part in path.split("/") if part]
    stem = Path(segments[-1]).stem if segments else ""
    pieces = [piece.strip() for piece in stem.split(" - ") if piece.strip()]
    if len(pieces) >= 2:
        return pieces[-1], pieces[0]
    folder = Path(segments[-2]).stem if len(segments) >= 2 else ""
    return stem, folder


def candidate_id(candidate: Candidate) -> str:
    """The name a search result carries back to the download."""
    return json.dumps(
        {"u": candidate.username, "f": candidate.filename, "s": candidate.size},
        separators=(",", ":"),
    )


def download_source(identifier: str, settings, catalog) -> dict:
    """Fetch one network file a person chose and import it."""
    try:
        raw = json.loads(identifier)
        candidate = Candidate(
            username=str(raw["u"]),
            filename=str(raw["f"]),
            size=int(raw["s"]),
            duration_ms=0,
        )
    except (ValueError, KeyError, TypeError):
        return {"matched": False, "reason": "invalid", "entry": None}
    client = SoulseekClient(settings.soulseek_url, settings.soulseek_api_key)
    try:
        client.download(candidate)
    except SoulseekError as error:
        logger.warning("The network refused that file: %s", error)
        return {"matched": False, "reason": "refused", "entry": None}
    deadline = time.monotonic() + max(30, settings.soulseek_timeout)
    path = wait_for_download(client, candidate, settings.soulseek_downloads_dir, deadline)
    if path is None:
        return {"matched": False, "reason": "not_downloaded", "entry": None}
    return import_recording(catalog, path, safe_name(candidate))


def import_recording(catalog, path: Path, name: str) -> dict:
    """Bring one downloaded file into the library and measure it."""
    target = catalog.root / "downloads" / name
    if target.exists():
        # The recording is already in the library; the daemon's copy is
        # a leftover. Report what is already held.
        from .library_catalog import track_id

        entry = catalog.get(track_id(target, target.stat().st_size))
        if entry is None:
            entry = catalog.entry_for_path(str(target.relative_to(catalog.root)))
        if entry is not None:
            return {
                "matched": True,
                "reason": "",
                "entry": entry,
                "created": False,
                "score": 1.0,
                "source": "soulseek",
            }
    try:
        entry, created = import_file(catalog, path, name)
    except ValueError:
        path.unlink(missing_ok=True)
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
        "score": 1.0,
        "source": "soulseek",
    }


def read_duration(path: Path) -> int:
    """The playing time of a file, or 0 when it cannot be read."""
    from .library_catalog import read_tags

    try:
        _, duration_ms, _ = read_tags(path)
    except Exception:
        return 0
    return duration_ms
