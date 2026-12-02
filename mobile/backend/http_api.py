"""Bounded, authenticated HTTP API for the Ember iPhone app."""
from __future__ import annotations

import hmac
import ipaddress
import json
import logging
import os
import re
import shutil
import sqlite3
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .library_catalog import (
    AUDIO_EXTENSIONS,
    LibraryCatalog,
    first_tag,
    read_tags,
    track_id,
)
from .cover_image import MAX_COVER_BYTES as MAX_COVER_BYTES
from .cover_image import normalize as normalize_cover
from .replaygain import SIDECAR_NAME, measure_row
from .soulseek_service import (
    SoulseekError,
    download_source,
    fetch_recording,
    search_source,
)
from .config import Settings
from .lastfm_service import LastFM
from .library_store import LibraryError, LibraryStore
from .lyrics_service import LyricsError, LyricsService
from .playback_service import (
    MAX_PLAYBACK_BODY,
    MAX_PLAY_TRACK_BODY,
    MAX_WAIT_SECONDS,
    PlaybackCoordinator,
)

VERSION = "0.7.0"


def build_commit() -> str:
    """The commit this server was built from, or "unknown" when unstamped.

    The Dockerfile copies its EMBER_GIT_COMMIT build argument into this variable,
    so a running container can report the revision it came from rather than only
    a version tag that can be moved. Read per call rather than at import so the
    unstamped and stamped cases are both reachable without reimporting.
    """
    return os.environ.get("EMBER_GIT_COMMIT", "").strip() or "unknown"


DEFAULT_SEARCH_LIMIT = 20
MAX_QUERY_CHARS = 200
MAX_RAW_QUERY_CHARS = 512
MAX_PLAYLIST_RAW_QUERY_CHARS = 8192
AUDIO_ROUTE = re.compile(r"^/v1/tracks/([0-9a-f]{16})/audio$", re.ASCII)
ARTWORK_ROUTE = re.compile(r"^/v1/tracks/([0-9a-f]{16})/artwork$", re.ASCII)
# The same bytes on one more path shape. A public funnel is pointed at this
# alias and nothing else, so rich presence can show covers while every
# other route stays inside the tailnet.
ART_ALIAS_ROUTE = re.compile(r"^/art/([0-9a-f]{16})$", re.ASCII)
LOCAL_TRACKS_ROUTE = re.compile(r"^/v1/local/tracks$", re.ASCII)
LOCAL_REFRESH_ROUTE = re.compile(r"^/v1/local/refresh$", re.ASCII)
LOCAL_IMPORT_ROUTE = re.compile(r"^/v1/local/import$", re.ASCII)
# Ask the second source for a recording the library does not hold.
LOCAL_FETCH_ROUTE = re.compile(r"^/v1/local/fetch$", re.ASCII)
# The second source's own search and a chosen one of its files.
LOCAL_SOURCES_ROUTE = re.compile(r"^/v1/local/sources/search$", re.ASCII)
LOCAL_SOURCE_DOWNLOAD_ROUTE = re.compile(
    r"^/v1/local/sources/download$", re.ASCII
)
# One uploaded recording. FLACs stay well under this; the cap bounds the
# disk before the first byte is written.
MAX_IMPORT_BYTES = 256 * 1024 * 1024
LYRICS_ROUTE = re.compile(r"^/v1/tracks/([0-9a-f]{16})/lyrics$", re.ASCII)

LIBRARY_ROOT = "/v1/library/playlists"
LIBRARY_REVISION_ROUTE = "/v1/library/revision"
LIBRARY_ROUTE = re.compile(r"^/v1/library/playlists/([a-f0-9-]{36})$", re.ASCII)
LIBRARY_COVER_ROUTE = re.compile(r"^/v1/library/playlists/([a-f0-9-]{36})/cover$", re.ASCII)
LIBRARY_RECOMMENDATIONS_ROUTE = re.compile(
    r"^/v1/library/playlists/([a-f0-9-]{36})/recommendations$", re.ASCII
)
MAX_LIBRARY_BODY = 8 * 1024 * 1024
# One Last.fm query per seed, five at a time, and at most fifteen suggestions in
# the reply, each resolved against the files the library holds.
MAX_PLAYLIST_SEEDS = 5
MAX_PLAYLIST_RECOMMENDATIONS = 15

logger = logging.getLogger("ember.api")
logger.addHandler(logging.NullHandler())


def track_row(entry, base: str) -> dict:
    """The client-facing track shape for one catalog entry."""
    return {
        "id": entry.id,
        "title": entry.title,
        "artist": entry.artist,
        "album": entry.album,
        "durationMs": entry.duration_ms,
        "artworkUrl": f"{base}/v1/tracks/{entry.id}/artwork" if entry.has_art else None,
        "gainDb": entry.gain_db,
        "peak": entry.peak,
        "albumGainDb": entry.album_gain_db,
        "albumPeak": entry.album_peak,
    }


def _reject_json_constant(_value):
    raise ValueError("Non-finite JSON number")


def recommendation_identity(title: str, artist: str) -> tuple[str, str]:
    """A casefolded artist+title pair, ignoring differences in spacing."""
    return " ".join(title.split()).casefold(), " ".join(artist.split()).casefold()


def usable_track_text(title, artist) -> bool:
    return not any(
        not isinstance(value, str)
        or not value.strip()
        or len(value) > 300
        or any(ord(character) < 32 for character in value)
        for value in (title, artist)
    )


def playlist_seeds(entries) -> list[dict]:
    """Sample up to five recordings spread across a playlist's entries.

    Repeats of one artist+title are collapsed first, so a playlist that holds
    the same song twice cannot spend every seed on it. The sampling positions
    are evenly spaced, which keeps a few adjacent favourites from deciding the
    suggestions for the whole playlist.
    """
    tracks, seen = [], set()
    for entry in entries if isinstance(entries, list) else []:
        track = entry.get("track") if isinstance(entry, dict) else None
        if not isinstance(track, dict):
            continue
        title, artist = track.get("title"), track.get("artist")
        if not usable_track_text(title, artist):
            continue
        identity = recommendation_identity(title, artist)
        if identity in seen:
            continue
        seen.add(identity)
        tracks.append({"title": title.strip(), "artist": artist.strip()})
    count = min(MAX_PLAYLIST_SEEDS, len(tracks))
    return [tracks[index * len(tracks) // count] for index in range(count)]


def playlist_recommendation_candidates(results, entries) -> list[dict]:
    """Merge per-seed suggestions, one seed at a time, and bound the mix.

    Interleaving keeps the first seed from filling the whole section. Anything
    already in the playlist, or already taken from an earlier seed, is dropped
    by its casefolded artist+title identity.
    """
    excluded = set()
    for entry in entries if isinstance(entries, list) else []:
        track = entry.get("track") if isinstance(entry, dict) else None
        if isinstance(track, dict) and usable_track_text(track.get("title"), track.get("artist")):
            excluded.add(recommendation_identity(track["title"], track["artist"]))
    candidates, seen, row = [], set(), 0
    while (
        len(candidates) < MAX_PLAYLIST_RECOMMENDATIONS
        and any(row < len(result) for result in results)
    ):
        for result in results:
            if row >= len(result):
                continue
            item = result[row]
            title, artist = (item.get("title"), item.get("artist")) if isinstance(item, dict) else (None, None)
            if not usable_track_text(title, artist):
                continue
            identity = recommendation_identity(title, artist)
            if identity in excluded or identity in seen:
                continue
            candidates.append({"title": title.strip(), "artist": artist.strip()})
            seen.add(identity)
            if len(candidates) >= MAX_PLAYLIST_RECOMMENDATIONS:
                break
        row += 1
    return candidates


class RateLimiter:
    """A small per-client sliding-window limiter for one-user deployments."""

    def __init__(self, limit: int, window: float = 60.0):
        self.limit = max(1, int(limit))
        self.window = float(window)
        self._events: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        with self._lock:
            events = self._events.setdefault(key, deque())
            while events and now - events[0] >= self.window:
                events.popleft()
            if len(events) >= self.limit:
                return False
            events.append(now)
            if len(self._events) > 512:
                for stale_key, stale in list(self._events.items()):
                    if not stale or now - stale[-1] >= self.window:
                        self._events.pop(stale_key, None)
            return True


class EmberServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        address,
        settings: Settings,
        limiter: RateLimiter | None = None,
        lyrics=None,
        library=None,
        playback=None,
        local=None,
    ):
        self.settings = settings
        self.lyrics = lyrics or LyricsService()
        self.library = library if library is not None else LibraryStore(settings.library_dir)
        # Playback is a live session, so it is intentionally in memory only.
        self.playback = playback if playback is not None else PlaybackCoordinator()
        # The local music collection: scanned files on disk, served read-only.
        # None when no music root is configured; the /v1/local routes then
        # answer 503 instead of pretending to be empty.
        if local is not None:
            self.local = local
        else:
            self.local = (
                LibraryCatalog(
                    settings.music_root,
                    gains_path=settings.library_dir / SIDECAR_NAME,
                )
                if settings.music_root
                else None
            )
        self.lastfm = LastFM(settings)
        self.limiter = limiter or RateLimiter(settings.rate_limit_per_minute)
        # Playback sync keeps its own budget. A device heartbeats every 1.5 s
        # and asks for the device roster on the side; sharing the owner's
        # budget would starve library reads, Last.fm calls and uploads -
        # the traffic a person actually waits for.
        self.playback_limiter = RateLimiter(settings.rate_limit_per_minute * 4)
        # The shared-library revision token is polled by every client that
        # has the library open. It is one tiny read, but polling it on the
        # owner's budget would starve the reads a person actually waits
        # for, so it keeps its own allowance and spends none of theirs.
        self.revision_limiter = RateLimiter(settings.rate_limit_per_minute * 4)
        # Failed sign-ins are limited on their own, so unauthenticated traffic can
        # never use up the budget of the signed-in owner (all clients share one
        # address behind a reverse proxy).
        self.auth_failures = RateLimiter(10)
        self.jobs = threading.BoundedSemaphore(max(1, settings.max_concurrent_jobs))
        super().__init__(address, ApiHandler)

    def server_close(self):
        self.lastfm.close()
        super().server_close()


class ApiHandler(BaseHTTPRequestHandler):
    server: EmberServer
    protocol_version = "HTTP/1.1"
    server_version = "EmberMobileAPI/" + VERSION

    # The default logger writes full request paths. Never log query strings,
    # headers, access keys or upstream URLs.
    def log_message(self, _format, *_args):
        return

    def log_error(self, _format, *_args):
        return

    def version_string(self):
        return self.server_version

    def do_GET(self):
        # Reject/close unread bodies on auth and framing errors; never parse them as another request.
        # A GET that carries a body is closed too, so its bytes are never parsed as the next request.
        if (
            self.command not in ("GET", "HEAD")
            or self.headers.get("Transfer-Encoding") is not None
            or self.headers.get("Content-Length", "0").strip() not in ("", "0")
        ):
            self.close_connection = True
        parsed = urlsplit(self.path)
        started = time.monotonic()
        status = 500
        try:
            status = self._route(parsed)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
            status = 499
        except Exception as error:  # never return exception details to clients
            logger.error("Unhandled request failure (%s)", type(error).__name__)
            try:
                self._send_error(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    "internal_error",
                    "The server hit an unexpected problem.",
                )
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True
            status = 500
        finally:
            logger.info(
                "%s %s %d %dms",
                self.command,
                parsed.path,
                status,
                round((time.monotonic() - started) * 1000),
            )

    do_HEAD = do_GET
    do_POST = do_GET
    do_PUT = do_GET
    do_DELETE = do_GET
    do_PATCH = do_GET

    def do_OPTIONS(self):
        """The browser preflight for a cross-origin request with a bearer key.

        Only an origin on the configured list is answered, and the answer
        never carries credentials of its own: the caller already holds the
        access key it sends in the request.
        """
        origin = self.headers.get("Origin", "")
        allowed = self._cors_origin(origin)
        if not allowed:
            self.send_response(HTTPStatus.FORBIDDEN)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(HTTPStatus.NO_CONTENT)
        self.send_header("Access-Control-Allow-Origin", allowed)
        self.send_header("Access-Control-Allow-Methods", "GET, HEAD, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
        self.send_header("Access-Control-Max-Age", "600")
        self.send_header("Vary", "Origin")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _cors_origin(self, origin: str) -> str:
        """The origin to answer with, or none when it is not allowed."""
        if not origin:
            return ""
        return origin if origin in self.server.settings.cors_origins else ""

    def _cors_headers(self) -> list[tuple[str, str]]:
        allowed = self._cors_origin(self.headers.get("Origin", ""))
        if not allowed:
            return []
        return [
            ("Access-Control-Allow-Origin", allowed),
            ("Vary", "Origin"),
        ]

    @staticmethod
    def _route_path(path: str) -> str:
        """Accept the public /ember base path with or without a stripping proxy."""
        if path == "/ember":
            return "/"
        if path.startswith("/ember/"):
            return path[len("/ember"):]
        return path

    def _client_key(self) -> str:
        """The caller's address; X-Forwarded-For counts only from a trusted proxy.

        Only the rightmost entry is read, because that is the one an appending proxy
        writes itself; anything to its left is whatever the caller sent. It must also
        parse as an address, so junk -- or a proxy that merely forwards the header
        instead of appending -- falls back to the socket peer rather than handing the
        caller a bucket of their own choosing.
        """
        peer = self.client_address[0]
        if peer not in self.server.settings.trusted_proxies:
            return peer
        forwarded = self.headers.get("X-Forwarded-For", "").rsplit(",", 1)[-1].strip()
        if not forwarded or len(forwarded) > 64:
            return peer
        if forwarded.startswith("["):
            # Brackets mark an IPv6 literal, possibly followed by a port.
            candidate = forwarded[1:].split("]", 1)[0]
        elif forwarded.count(":") == 1:
            # A single colon is an IPv4 address with a port appended by the proxy.
            candidate = forwarded.split(":", 1)[0]
        else:
            candidate = forwarded
        try:
            return str(ipaddress.ip_address(candidate))
        except ValueError:
            return peer

    def _too_many_requests(self) -> int:
        self._send_error(
            HTTPStatus.TOO_MANY_REQUESTS,
            "rate_limited",
            "Too many requests. Wait a moment and try again.",
            {"Retry-After": "30"},
        )
        return HTTPStatus.TOO_MANY_REQUESTS

    def _route(self, parsed) -> int:
        client = self._client_key()
        # Cover art is public: lock-screen artwork loads cannot carry the
        # bearer key, and the bytes are album art, not private data.
        artwork = ARTWORK_ROUTE.fullmatch(self._route_path(parsed.path))
        if artwork:
            return self._artwork(artwork.group(1))
        alias = ART_ALIAS_ROUTE.fullmatch(self._route_path(parsed.path))
        if alias:
            return self._artwork(alias.group(1))
        cover = LIBRARY_COVER_ROUTE.fullmatch(self._route_path(parsed.path))
        if cover and self.command in ("GET", "HEAD"):
            # Playlist covers are public for the same reason as cover art:
            # image loads cannot carry the bearer key, and the bytes are a
            # picture, not private data. Setting one stays owner-only below.
            return self._library_cover(cover.group(1))
        authorized = self._authorized()
        # Playback sync carries its own budget, so a device that must keep
        # its place in the live session cannot spend the owner's.
        limiter = (
            self.server.playback_limiter
            if self._route_path(parsed.path).startswith("/v1/playback/")
            else self.server.revision_limiter
            if self._route_path(parsed.path) == LIBRARY_REVISION_ROUTE
            else self.server.limiter
        )
        if authorized and not limiter.allow(client):
            return self._too_many_requests()
        if not authorized:
            if not self.server.auth_failures.allow(client):
                return self._too_many_requests()
            self._send_error(
                HTTPStatus.UNAUTHORIZED,
                "unauthorized",
                "A valid access key is required.",
                {"WWW-Authenticate": 'Bearer realm="ember"'},
            )
            return HTTPStatus.UNAUTHORIZED

        route_path = self._route_path(parsed.path)
        if route_path == "/v1/lastfm":
            if self.command != "POST":
                self._send_error(405, "method_not_allowed", "Use POST.", {"Allow": "POST"})
                return 405
            try:
                length = self.headers.get("Content-Length", "")
                if not re.fullmatch(r"[0-9]{1,4}", length) or not 0 < int(length) <= 4096:
                    raise LibraryError(413, "body_too_large", "Last.fm requests are limited to 4 KiB.")
                body = self._library_body()
                if not isinstance(body, dict):
                    raise LibraryError(400, "invalid_body", "Expected a JSON object.")
                if body.get("action") == "radio":
                    if not self._begin_job():
                        return HTTPStatus.SERVICE_UNAVAILABLE
                    try:
                        recommendations = self.server.lastfm.recommendations(body)
                        base = self._request_base()
                        tracks, seen = [], set()
                        for suggestion in recommendations:
                            entry = self.server.local.match(suggestion) if self.server.local else None
                            if entry is None or entry.id in seen:
                                continue
                            seen.add(entry.id)
                            tracks.append(track_row(entry, base))
                        result = {"tracks": tracks}
                    finally:
                        self.server.jobs.release()
                else:
                    result = self.server.lastfm.handle(body)
                self._send_json(200, result)
                return 200
            except LibraryError as error:
                self._send_error(error.status, error.code, str(error))
                return error.status
        if route_path == LIBRARY_REVISION_ROUTE:
            return self._library_revision()
        recommendation_route = LIBRARY_RECOMMENDATIONS_ROUTE.fullmatch(route_path)
        if recommendation_route:
            return self._library_recommendations(recommendation_route.group(1))
        cover_route = LIBRARY_COVER_ROUTE.fullmatch(route_path)
        if cover_route:
            return self._library_cover(cover_route.group(1))
        library_match = LIBRARY_ROUTE.fullmatch(route_path)
        if route_path == LIBRARY_ROOT or library_match:
            return self._library(library_match.group(1) if library_match else None)
        if route_path.startswith("/v1/playback/"):
            return self._playback(route_path, parsed)
        # The local library routes check their own methods: refresh is a POST.
        local_tracks = LOCAL_TRACKS_ROUTE.fullmatch(route_path)
        if local_tracks:
            return self._local_tracks(parsed)
        local_refresh = LOCAL_REFRESH_ROUTE.fullmatch(route_path)
        if local_refresh:
            return self._local_refresh()
        local_import = LOCAL_IMPORT_ROUTE.fullmatch(route_path)
        if local_import:
            return self._local_import()
        local_fetch = LOCAL_FETCH_ROUTE.fullmatch(route_path)
        if local_fetch:
            return self._local_fetch()
        local_sources = LOCAL_SOURCES_ROUTE.fullmatch(route_path)
        if local_sources:
            return self._local_source_search(parsed)
        local_source_download = LOCAL_SOURCE_DOWNLOAD_ROUTE.fullmatch(route_path)
        if local_source_download:
            return self._local_source_download()
        if self.command not in ("GET", "HEAD"):
            self._send_error(405, "method_not_allowed", "Only GET is supported for this route.", {"Allow": "GET"})
            return 405

        if route_path == "/v1/health":
            self._send_json(
                HTTPStatus.OK,
                {
                    "status": "ok",
                    "version": VERSION,
                    "commit": build_commit(),
                    "library_tracks": len(self.server.local.all()) if self.server.local else 0,
                },
            )
            return HTTPStatus.OK

        if route_path == "/v1/search":
            return self._search(parsed)

        audio = AUDIO_ROUTE.fullmatch(route_path)
        if audio:
            return self._audio(audio.group(1))

        lyrics = LYRICS_ROUTE.fullmatch(route_path)
        if lyrics:
            return self._track_lyrics(lyrics.group(1), parsed)

        self._send_error(HTTPStatus.NOT_FOUND, "not_found", "Unknown API route.")
        return HTTPStatus.NOT_FOUND

    def _library_body(self):
        return self._bounded_json(
            MAX_LIBRARY_BODY, "Playlist requests must be between 1 byte and 8 MiB."
        )

    def _playback_body(self):
        return self._bounded_json(
            MAX_PLAY_TRACK_BODY, "Playback requests are limited to 512 KiB."
        )

    def _bounded_json(self, limit, too_large):
        lengths = self.headers.get_all("Content-Length", [])
        if self.headers.get("Transfer-Encoding") is not None or len(lengths) != 1:
            raise LibraryError(400, "invalid_body", "Exactly one Content-Length is required; chunked bodies are unsupported.")
        try:
            if not re.fullmatch(r"[0-9]+", lengths[0]):
                raise ValueError
            size = int(lengths[0])
        except ValueError:
            raise LibraryError(400, "invalid_body", "Invalid Content-Length.") from None
        if not 0 < size <= limit:
            raise LibraryError(413, "body_too_large", too_large)
        if self.headers.get_content_type() != "application/json":
            raise LibraryError(415, "invalid_body", "Use application/json.")
        deadline = time.monotonic() + 10
        previous_timeout = self.connection.gettimeout()
        body = bytearray()
        try:
            while len(body) < size:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError
                self.connection.settimeout(remaining)
                chunk = self.rfile.read1(min(65536, size - len(body)))
                if not chunk:
                    raise ValueError
                body.extend(chunk)
            return json.loads(body.decode("utf-8"), parse_constant=_reject_json_constant)
        except (OSError, ValueError, RecursionError):
            raise LibraryError(400, "invalid_body", "Incomplete, invalid or timed-out JSON body.") from None
        finally:
            self.connection.settimeout(previous_timeout)

    def _library_revision(self) -> int:
        """A cheap poll target: an opaque token for all rendered library data.

        Playlist revisions and covers come from the store. The catalog
        generation catches local scans, imports, and loudness changes, which
        can change what a playlist renders without changing its own revision.
        """
        if self.command not in ("GET", "HEAD"):
            self._send_error(405, "method_not_allowed", "Use GET.", {"Allow": "GET"})
            return 405
        try:
            token = self.server.library.revision()
        except sqlite3.OperationalError:
            self._send_error(503, "library_unavailable", "Playlist storage is busy or unavailable. Retry the same request.")
            return 503
        generation = getattr(self.server.local, "generation", None)
        if generation is not None:
            token += f":{generation}"
        self._send_json(HTTPStatus.OK, {"revision": token})
        return HTTPStatus.OK

    def _library(self, playlist_id):
        allowed = "GET, PUT, DELETE" if playlist_id else "GET, POST"
        if self.command not in allowed.split(", "):
            self._send_error(405, "method_not_allowed", "Unsupported library method.", {"Allow": allowed})
            return 405
        try:
            if self.command == "GET":
                data = (
                    self.server.library.get(playlist_id, self.server.local, self._request_base())
                    if playlist_id else self.server.library.list(self._request_base())
                )
                status = 200
            else:
                status, data = self.server.library.mutate(self.command, playlist_id, self._library_body())
        except LibraryError as error:
            self._send_error(error.status, error.code, str(error))
            return error.status
        except sqlite3.OperationalError:
            self._send_error(503, "library_unavailable", "Playlist storage is busy or unavailable. Retry the same request.")
            return 503
        self._send_json(status, data)
        return status

    def _library_cover(self, playlist_id):
        """A playlist's own cover image.

        Fetching it is public, like album art; setting and removing it
        belong to the owner. The stored bytes are always a normalized
        small JPEG, so serving them needs no size guards here.
        """
        if self.command not in ("GET", "HEAD", "PUT", "DELETE"):
            self._send_error(
                405,
                "method_not_allowed",
                "Unsupported cover method.",
                {"Allow": "GET, HEAD, PUT, DELETE"},
            )
            return 405
        store = self.server.library
        try:
            path = store.cover_path(playlist_id)
        except LibraryError as error:
            self._send_error(error.status, error.code, str(error))
            return error.status
        if self.command in ("GET", "HEAD"):
            try:
                data = path.read_bytes()
            except OSError:
                self._send_error(404, "not_found", "This playlist has no cover.")
                return 404
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "private, max-age=86400")
            self.send_header("X-Content-Type-Options", "nosniff")
            if self.close_connection:
                self.send_header("Connection", "close")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)
            return HTTPStatus.OK
        if self.command == "DELETE":
            store.remove_cover(playlist_id)
            self._send_json(200, {"coverUrl": None})
            return 200
        try:
            body = self._bounded_body(MAX_COVER_BYTES)
        except LibraryError as error:
            self._send_error(error.status, error.code, str(error))
            return error.status
        jpeg = normalize_cover(body)
        if jpeg is None:
            self._send_error(
                400, "invalid_image", "The cover must be an image that decodes."
            )
            return 400
        store.set_cover(playlist_id, jpeg)
        self._send_json(200, {"coverUrl": store.cover_url(playlist_id, self._request_base())})
        return 200

    def _bounded_body(self, limit):
        """One raw request body of at most `limit` bytes."""
        lengths = self.headers.get_all("Content-Length", [])
        if self.headers.get("Transfer-Encoding") is not None or len(lengths) != 1:
            raise LibraryError(400, "invalid_body", "Exactly one Content-Length is required; chunked bodies are unsupported.")
        try:
            if not re.fullmatch(r"[0-9]+", lengths[0]):
                raise ValueError
            size = int(lengths[0])
        except ValueError:
            raise LibraryError(400, "invalid_body", "Invalid Content-Length.") from None
        if not 0 < size <= limit:
            raise LibraryError(413, "body_too_large", "Covers are limited to 8 MiB.")
        deadline = time.monotonic() + 10
        previous_timeout = self.connection.gettimeout()
        body = bytearray()
        try:
            while len(body) < size:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError
                self.connection.settimeout(remaining)
                chunk = self.rfile.read1(min(65536, size - len(body)))
                if not chunk:
                    raise ValueError
                body.extend(chunk)
            return bytes(body)
        except (OSError, ValueError):
            raise LibraryError(400, "invalid_body", "Incomplete or timed-out request body.") from None
        finally:
            self.connection.settimeout(previous_timeout)

    def _library_recommendations(self, playlist_id):
        if self.command != "POST":
            self._send_error(405, "method_not_allowed", "Use POST.", {"Allow": "POST"})
            return 405
        # This route takes no body. Unread bytes would be parsed as the next
        # request on a kept-alive connection, so refuse to reuse it.
        if (
            self.headers.get("Transfer-Encoding") is not None
            or self.headers.get("Content-Length", "0").strip() not in ("", "0")
        ):
            self.close_connection = True
        try:
            playlist = self.server.library.get(playlist_id)
        except LibraryError as error:
            self._send_error(error.status, error.code, str(error))
            return error.status
        except sqlite3.OperationalError:
            self._send_error(503, "library_unavailable", "Playlist storage is busy or unavailable. Retry the same request.")
            return 503
        entries = playlist.get("entries") or []
        seeds = playlist_seeds(entries)
        if not seeds:
            # Nothing to base suggestions on, and no upstream call worth a job.
            self._send_json(HTTPStatus.OK, {"tracks": []})
            return HTTPStatus.OK

        if not self._begin_job():
            return HTTPStatus.SERVICE_UNAVAILABLE
        try:
            failure = None
            results = []
            with ThreadPoolExecutor(max_workers=MAX_PLAYLIST_SEEDS) as pool:
                futures = [pool.submit(self.server.lastfm.recommendations, seed) for seed in seeds]
                for future in futures:
                    try:
                        results.append(future.result())
                    except LibraryError as error:
                        # One unavailable seed must not discard the others, but
                        # when every seed fails the first reason is the real one.
                        failure = failure or error
                        results.append([])
            if failure is not None and not any(results):
                raise failure
            candidates = playlist_recommendation_candidates(results, entries)
            base = self._request_base()
            tracks, seen_ids = [], set()
            for suggestion in candidates:
                entry = self.server.local.match(suggestion) if self.server.local else None
                if entry is None:
                    # A suggestion the library does not hold yet still belongs
                    # in the section: it travels as a remote row the desktop
                    # can fetch on demand. It carries no recording id and a
                    # source no playlist accepts, so it can never be stored
                    # before it is downloaded.
                    tracks.append({
                        "id": "",
                        "title": suggestion["title"],
                        "artist": suggestion["artist"],
                        "album": "",
                        "durationMs": 0,
                        "artworkUrl": None,
                        "source": "remote",
                    })
                elif entry.id not in seen_ids:
                    seen_ids.add(entry.id)
                    tracks.append(track_row(entry, base))
                if len(tracks) >= MAX_PLAYLIST_RECOMMENDATIONS:
                    break
        except LibraryError as error:
            self._send_error(error.status, error.code, str(error))
            return error.status
        finally:
            self.server.jobs.release()

        self._send_json(HTTPStatus.OK, {"tracks": tracks})
        return HTTPStatus.OK

    def _playback(self, route_path: str, parsed) -> int:
        if route_path == "/v1/playback/heartbeat":
            try:
                wait_seconds = self._playback_wait_seconds(parsed)
            except LibraryError as error:
                self._send_error(error.status, error.code, str(error))
                return error.status
            return self._playback_post(
                lambda body: self.server.playback.heartbeat(body, wait_seconds)
            )
        if route_path == "/v1/playback/command":
            return self._playback_post(self.server.playback.command)
        if route_path == "/v1/playback/devices":
            if self.command != "GET":
                self._send_error(405, "method_not_allowed", "Use GET.", {"Allow": "GET"})
                return 405
            # This route takes no body; unread bytes would be parsed as the
            # next request on a kept-alive connection.
            if (
                self.headers.get("Transfer-Encoding") is not None
                or self.headers.get("Content-Length", "0").strip() not in ("", "0")
            ):
                self.close_connection = True
            self._send_json(HTTPStatus.OK, self._devices_with_covers())
            return HTTPStatus.OK
        self._send_error(HTTPStatus.NOT_FOUND, "not_found", "Unknown playback route.")
        return HTTPStatus.NOT_FOUND

    def _playback_wait_seconds(self, parsed) -> int:
        """The optional heartbeat long-poll duration; never a body field."""
        if len(parsed.query) > 64:
            raise LibraryError(
                400, "invalid_wait", "wait_seconds must be a whole number from 0 to 25."
            )
        values = parse_qs(parsed.query, keep_blank_values=True)
        raw = (values.get("wait_seconds") or ["0"])[0]
        if not re.fullmatch(r"[0-9]{1,2}", raw or "") or int(raw) > MAX_WAIT_SECONDS:
            raise LibraryError(
                400, "invalid_wait", "wait_seconds must be a whole number from 0 to 25."
            )
        return int(raw)

    def _playback_post(self, operation) -> int:
        if self.command != "POST":
            self._send_error(405, "method_not_allowed", "Use POST.", {"Allow": "POST"})
            return 405
        try:
            body = self._playback_body()
            if not isinstance(body, dict):
                raise LibraryError(400, "invalid_body", "Expected a JSON object.")
            # Only play_track names a whole queue; heartbeats and simple
            # transport commands keep the small body bound.
            if (
                body.get("action") != "play_track"
                and int(self.headers.get("Content-Length", "0")) > MAX_PLAYBACK_BODY
            ):
                raise LibraryError(
                    413, "body_too_large", "Playback requests are limited to 8 KiB."
                )
            result = operation(body)
        except LibraryError as error:
            self._send_error(error.status, error.code, str(error))
            return error.status
        self._send_json(HTTPStatus.OK, result)
        return HTTPStatus.OK

    def _authorized(self) -> bool:
        header = self.headers.get("Authorization", "")
        scheme, separator, supplied = header.partition(" ")
        if not separator or scheme.lower() != "bearer":
            return False
        supplied = supplied.strip()
        if not supplied:
            return False
        return hmac.compare_digest(supplied.encode("utf-8"), self.server.settings.token.encode("utf-8"))

    def _begin_job(self) -> bool:
        acquired = self.server.jobs.acquire(timeout=5)
        if not acquired:
            self._send_error(
                HTTPStatus.SERVICE_UNAVAILABLE,
                "busy",
                "The server is busy preparing music. Try again in a moment.",
                {"Retry-After": "5"},
            )
        return acquired

    def _search(self, parsed) -> int:
        if len(parsed.query) > MAX_RAW_QUERY_CHARS:
            self._send_error(HTTPStatus.BAD_REQUEST, "invalid_query", "The search request is too large.")
            return HTTPStatus.BAD_REQUEST
        values = parse_qs(parsed.query, keep_blank_values=True)
        query = (values.get("q") or [""])[0].strip()
        if not query:
            self._send_error(HTTPStatus.BAD_REQUEST, "invalid_query", "Enter a search term.")
            return HTTPStatus.BAD_REQUEST
        if len(query) > MAX_QUERY_CHARS:
            self._send_error(HTTPStatus.BAD_REQUEST, "invalid_query", "Search terms are limited to 200 characters.")
            return HTTPStatus.BAD_REQUEST

        raw_limit = (values.get("limit") or [str(DEFAULT_SEARCH_LIMIT)])[0]
        try:
            limit = int(raw_limit)
        except (TypeError, ValueError):
            self._send_error(HTTPStatus.BAD_REQUEST, "invalid_limit", "The limit must be a whole number.")
            return HTTPStatus.BAD_REQUEST
        limit = max(1, min(self.server.settings.max_search_limit, limit))

        failed = self._local_guard()
        if failed is not None:
            return failed
        rows = [
            track_row(entry, self._request_base())
            for entry in self.server.local.search(query, limit)
        ]
        self._send_json(HTTPStatus.OK, {"tracks": rows})
        return HTTPStatus.OK

    def _track_lyrics(self, track_id: str, parsed) -> int:
        if len(parsed.query) > MAX_PLAYLIST_RAW_QUERY_CHARS:
            self._send_error(
                HTTPStatus.BAD_REQUEST,
                "invalid_lyrics",
                "The lyrics request is too large.",
            )
            return HTTPStatus.BAD_REQUEST
        values = parse_qs(parsed.query, keep_blank_values=True)
        title = (values.get("title") or [""])[0].strip()
        artist = (values.get("artist") or [""])[0].strip()
        album = (values.get("album") or [""])[0].strip()
        raw_duration = (values.get("durationMs") or ["0"])[0]
        if not title or not artist:
            self._send_error(
                HTTPStatus.BAD_REQUEST,
                "invalid_lyrics",
                "Track title and artist are required for lyrics.",
            )
            return HTTPStatus.BAD_REQUEST
        if len(title) > MAX_QUERY_CHARS or len(artist) > MAX_QUERY_CHARS or len(album) > MAX_QUERY_CHARS:
            self._send_error(
                HTTPStatus.BAD_REQUEST,
                "invalid_lyrics",
                "Track metadata is too long for a lyrics lookup.",
            )
            return HTTPStatus.BAD_REQUEST
        try:
            duration_ms = int(raw_duration)
        except (TypeError, ValueError):
            self._send_error(
                HTTPStatus.BAD_REQUEST,
                "invalid_duration",
                "The track duration must be a whole number.",
            )
            return HTTPStatus.BAD_REQUEST
        if duration_ms < 0:
            self._send_error(
                HTTPStatus.BAD_REQUEST,
                "invalid_duration",
                "The track duration cannot be negative.",
            )
            return HTTPStatus.BAD_REQUEST

        if not self._begin_job():
            return HTTPStatus.SERVICE_UNAVAILABLE
        try:
            result = self.server.lyrics.lookup(track_id, title, artist, album, duration_ms)
        except ValueError:
            self._send_error(
                HTTPStatus.BAD_REQUEST,
                "invalid_lyrics",
                "Invalid lyrics request.",
            )
            return HTTPStatus.BAD_REQUEST
        except LyricsError as error:
            self._send_error(HTTPStatus.BAD_GATEWAY, "lyrics_error", str(error))
            return HTTPStatus.BAD_GATEWAY
        except Exception as error:
            logger.error("Lyrics lookup failed (%s)", type(error).__name__)
            self._send_error(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                "internal_error",
                "The server could not load lyrics.",
            )
            return HTTPStatus.INTERNAL_SERVER_ERROR
        finally:
            self.server.jobs.release()

        self._send_json(HTTPStatus.OK, result)
        return HTTPStatus.OK

    # -- local music library ----------------------------------------------

    def _request_base(self) -> str:
        """This server's own address, for minting artwork URLs.

        The Host header names the address the client already reached us on;
        the scheme is the one the request actually arrived over, so the
        minted URL is fetchable as given. A trusted reverse proxy may declare
        the original scheme via X-Forwarded-Proto. When the deployment sits
        behind a proxy with a path prefix, the configured public base is
        the only source of truth: no request header carries the prefix.
        """
        configured = (self.server.settings.public_base or "").strip().rstrip("/")
        if configured:
            parsed = urlsplit(configured)
            if (
                parsed.scheme in {"http", "https"}
                and parsed.hostname
                and parsed.username is None
                and parsed.password is None
                and not parsed.query
                and not parsed.fragment
                and not any(ch.isspace() or not ch.isprintable() for ch in configured)
            ):
                return configured
        host = (self.headers.get("Host") or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9.\-]+(:[0-9]{1,5})?|\[[0-9a-fA-F:]+\](:[0-9]{1,5})?", host):
            host = "localhost"
        scheme = "http"
        if self.client_address[0] in self.server.settings.trusted_proxies:
            forwarded = (self.headers.get("X-Forwarded-Proto") or "").strip().lower()
            if forwarded in {"http", "https"}:
                scheme = forwarded
        return f"{scheme}://{host}"

    def _public_art_base(self) -> str:
        """The configured public art-alias address, or "" when unusable.

        A rich presence shows covers that Discord's own servers fetch, so
        the URL must be reachable from the public internet. Without a
        configured address covers are omitted rather than minted at URLs
        only the tailnet can reach.
        """
        configured = (self.server.settings.public_art_base or "").strip().rstrip("/")
        if configured:
            parsed = urlsplit(configured)
            if (
                parsed.scheme in {"http", "https"}
                and parsed.hostname
                and parsed.username is None
                and parsed.password is None
                and not parsed.query
                and not parsed.fragment
                and not any(ch.isspace() or not ch.isprintable() for ch in configured)
            ):
                return configured
        return ""

    def _devices_with_covers(self) -> dict:
        payload = self.server.playback.devices()
        base = self._public_art_base()
        if base:
            for row in payload["devices"]:
                track = row.get("track")
                if track and track.get("id"):
                    track["artworkUrl"] = f"{base}/{track['id']}"
        return payload

    def _local_guard(self) -> int | None:
        """503 when no music root is configured."""
        if self.server.local is None:
            self._send_error(
                HTTPStatus.SERVICE_UNAVAILABLE,
                "library_unavailable",
                "The local music library is not configured on this server.",
            )
            return HTTPStatus.SERVICE_UNAVAILABLE
        return None

    def _local_tracks(self, parsed) -> int:
        if self.command != "GET":
            self._send_error(
                405, "method_not_allowed", "Only GET is supported for this route.", {"Allow": "GET"}
            )
            return 405
        failed = self._local_guard()
        if failed:
            return failed
        query = parse_qs(parsed.query)
        search = (query.get("q") or [""])[0][:200]
        rows = self.server.local.search(search) if search else self.server.local.all()
        self._send_json(
            200,
            {
                "tracks": [
                    entry.as_dict(f"{self._request_base()}/v1/tracks") for entry in rows
                ],
                "count": len(rows),
                "scannedAt": self.server.local.scanned_at,
            },
        )
        return 200

    def _local_refresh(self) -> int:
        if self.command != "POST":
            self._send_error(405, "method_not_allowed", "Use POST.", {"Allow": "POST"})
            return 405
        failed = self._local_guard()
        if failed:
            return failed
        count = self.server.local.refresh()
        self._send_json(
            200, {"tracks": count, "scannedAt": self.server.local.scanned_at}
        )
        return 200

    def _same_recording(self, uploaded, held) -> bool:
        """Whether an upload is the recording a stored file already holds.

        The collection names its files "01. Artist - Title", so the same name
        means the same recording unless the audio says otherwise. Tags decide:
        a file with no usable tags is trusted by its name alone.
        """
        tags, _, _ = read_tags(uploaded)
        # Tag values come as a list for some formats, so take the first.
        title = first_tag(tags, "title").casefold()
        artist = first_tag(tags, "artist").casefold()
        if not title and not artist:
            return True
        held_title = held.title.strip().casefold()
        held_artist = held.artist.strip().casefold()
        if title and title != held_title:
            return False
        if artist and artist != held_artist:
            return False
        return True

    def _measure_gain(self, catalog, entry):
        """Fills in one recording's loudness, best effort.

        The upload has already succeeded at this point; a missing
        measurement only means the row reports no gain until the
        collection is scanned again.
        """
        row = measure_row(catalog.root / entry.path)
        if row is None:
            logger.warning("No loudness measurement for %s", entry.path)
            return entry
        return catalog.set_gain(entry.id, row)

    def _import_name(self) -> str | None:
        """The upload's file name: a plain name with an audio extension."""
        query = parse_qs(self.path.split("?", 1)[1] if "?" in self.path else "")
        name = (query.get("name") or [""])[0]
        if (
            not name
            or len(name) > 200
            or name in (".", "..")
            or "/" in name
            or "\\" in name
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in name)
            or name.startswith(".")
            or Path(name).suffix.lower() not in AUDIO_EXTENSIONS
        ):
            self._send_error(
                400,
                "invalid_name",
                "Use a plain file name with an audio extension.",
            )
            return None
        return name

    def _local_import(self) -> int:
        """One uploaded recording lands in the collection's downloads folder.

        The file is written beside the library and registered in the catalog
        in the same step, so it is playable the moment the reply arrives.
        Identical content already in the library is never stored twice.
        """
        if self.command != "POST":
            self._send_error(405, "method_not_allowed", "Use POST.", {"Allow": "POST"})
            return 405
        failed = self._local_guard()
        if failed:
            return failed
        name = self._import_name()
        if name is None:
            return 400
        lengths = self.headers.get_all("Content-Length", [])
        if self.headers.get("Transfer-Encoding") is not None or len(lengths) != 1:
            self._send_error(
                400, "invalid_body", "Exactly one Content-Length is required; chunked bodies are unsupported."
            )
            return 400
        if not re.fullmatch(r"[0-9]+", lengths[0]):
            self._send_error(400, "invalid_body", "Invalid Content-Length.")
            return 400
        size = int(lengths[0])
        if not 1 <= size <= MAX_IMPORT_BYTES:
            self._send_error(
                413,
                "too_large",
                f"Uploads are limited to {MAX_IMPORT_BYTES // (1024 * 1024)} MiB.",
            )
            return 413
        catalog = self.server.local
        inbox = catalog.root / "downloads"
        target = inbox / name
        temp = inbox / f".{name}.part"
        try:
            inbox.mkdir(parents=True, exist_ok=True)
            received = 0
            with temp.open("wb") as output:
                while received < size:
                    chunk = self.rfile.read(min(64 * 1024, size - received))
                    if not chunk:
                        break
                    output.write(chunk)
                    received += len(chunk)
            if received != size:
                temp.unlink(missing_ok=True)
                self._send_error(400, "invalid_body", "The upload ended early.")
                return 400
            entry_id = track_id(temp, size)
            existing = catalog.get(entry_id)
            if existing is not None:
                temp.unlink(missing_ok=True)
                if existing.gain_db is None:
                    existing = self._measure_gain(catalog, existing)
                self._send_json(
                    200,
                    {"track": track_row(existing, self._request_base()), "existing": True},
                )
                return 200
            if target.exists():
                # The name is taken. When the file that holds it is the same
                # recording, this is a repeated download of a song the
                # library already has: answer with what is already stored
                # instead of refusing, so fetching a suggestion twice is
                # harmless.
                held = catalog.entry_for_path(str(target.relative_to(catalog.root)))
                if held is not None and self._same_recording(temp, held):
                    temp.unlink(missing_ok=True)
                    if held.gain_db is None:
                        held = self._measure_gain(catalog, held)
                    self._send_json(
                        200,
                        {"track": track_row(held, self._request_base()), "existing": True},
                    )
                    return 200
                temp.unlink(missing_ok=True)
                self._send_error(
                    409,
                    "name_in_use",
                    "A different recording already uses that file name.",
                )
                return 409
            os.replace(temp, target)
            try:
                entry, created = catalog.add_file(target)
            except ValueError:
                target.unlink(missing_ok=True)
                self._send_error(
                    400, "invalid_audio", "The uploaded file is not playable audio."
                )
                return 400
            if not created:
                target.unlink(missing_ok=True)
            if entry.gain_db is None:
                entry = self._measure_gain(catalog, entry)
            self._send_json(
                200,
                {"track": track_row(entry, self._request_base()), "existing": not created},
            )
            return 200
        except OSError:
            temp.unlink(missing_ok=True)
            self._send_error(500, "import_failed", "The upload could not be stored.")
            return 500

    def _second_source_settings(self) -> bool:
        """Answer with a message when no second source is configured."""
        settings = self.server.settings
        if settings.soulseek_url and settings.soulseek_api_key:
            return True
        self._send_error(
            HTTPStatus.SERVICE_UNAVAILABLE,
            "source_unavailable",
            "No second source is configured on this server.",
        )
        return False

    def _local_source_search(self, parsed) -> int:
        """Search the second source for files to choose from."""
        if self.command != "GET":
            self._send_error(405, "method_not_allowed", "Use GET.", {"Allow": "GET"})
            return 405
        if not self._second_source_settings():
            return HTTPStatus.SERVICE_UNAVAILABLE
        if len(parsed.query) > MAX_RAW_QUERY_CHARS:
            self._send_error(400, "invalid_query", "The search query is too long.")
            return 400
        values = parse_qs(parsed.query, keep_blank_values=True)
        query = (values.get("q") or [""])[0].strip()
        if (
            not query
            or len(query) > MAX_QUERY_CHARS
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in query)
        ):
            self._send_error(400, "invalid_query", "Enter a song or an artist.")
            return 400
        if not self._begin_job():
            return HTTPStatus.SERVICE_UNAVAILABLE
        try:
            rows = search_source(query, self.server.settings)
        except SoulseekError as error:
            self._send_error(HTTPStatus.BAD_GATEWAY, "source_failed", str(error))
            return HTTPStatus.BAD_GATEWAY
        except Exception:
            logger.exception("The second source search failed")
            self._send_error(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                "source_failed",
                "The second source could not be searched.",
            )
            return HTTPStatus.INTERNAL_SERVER_ERROR
        finally:
            self.server.jobs.release()
        self._send_json(HTTPStatus.OK, {"source": "soulseek", "results": rows})
        return HTTPStatus.OK

    def _local_source_download(self) -> int:
        """Fetch one file a person chose from the second source."""
        catalog = self.server.local
        if catalog is None:
            self._send_error(
                HTTPStatus.SERVICE_UNAVAILABLE,
                "library_unavailable",
                "The local music library is not configured on this server.",
            )
            return HTTPStatus.SERVICE_UNAVAILABLE
        if not self._second_source_settings():
            return HTTPStatus.SERVICE_UNAVAILABLE
        try:
            body = self._library_body()
        except LibraryError as error:
            self._send_error(error.status, error.code, str(error))
            return error.status
        if not isinstance(body, dict) or not isinstance(body.get("id"), str):
            self._send_error(400, "invalid_body", "A search result is required.")
            return 400
        identifier = body["id"]
        if len(identifier) > 4096:
            self._send_error(400, "invalid_body", "That search result is too large.")
            return 400
        if not self._begin_job():
            return HTTPStatus.SERVICE_UNAVAILABLE
        try:
            result = download_source(identifier, self.server.settings, catalog)
        except SoulseekError as error:
            self._send_error(HTTPStatus.BAD_GATEWAY, "source_failed", str(error))
            return HTTPStatus.BAD_GATEWAY
        except Exception:
            logger.exception("The second source could not deliver a recording")
            self._send_error(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                "source_failed",
                "The second source could not deliver that recording.",
            )
            return HTTPStatus.INTERNAL_SERVER_ERROR
        finally:
            self.server.jobs.release()
        entry = result.get("entry")
        self._send_json(
            HTTPStatus.OK,
            {
                "matched": bool(result.get("matched")),
                "reason": result.get("reason", ""),
                "source": "soulseek",
                "existing": not bool(result.get("created")),
                "track": track_row(entry, self._request_base()) if entry is not None else None,
            },
        )
        return HTTPStatus.OK

    def _local_fetch(self) -> int:
        """Find one missing recording on the second source and import it."""
        catalog = self.server.local
        if catalog is None:
            self._send_error(
                HTTPStatus.SERVICE_UNAVAILABLE,
                "library_unavailable",
                "The local music library is not configured on this server.",
            )
            return HTTPStatus.SERVICE_UNAVAILABLE
        settings = self.server.settings
        if not settings.soulseek_url or not settings.soulseek_api_key:
            self._send_error(
                HTTPStatus.SERVICE_UNAVAILABLE,
                "source_unavailable",
                "No second source is configured on this server.",
            )
            return HTTPStatus.SERVICE_UNAVAILABLE
        try:
            body = self._library_body()
        except LibraryError as error:
            self._send_error(error.status, error.code, str(error))
            return error.status
        if not isinstance(body, dict):
            self._send_error(400, "invalid_body", "Expected a JSON object.")
            return 400
        title = body.get("title")
        artist = body.get("artist")
        if not isinstance(title, str) or not title.strip() or not isinstance(artist, str) or not artist.strip():
            self._send_error(400, "invalid_track", "A title and an artist are required.")
            return 400
        duration = body.get("durationMs")
        if duration is not None and (type(duration) is not int or duration < 0):
            self._send_error(400, "invalid_track", "durationMs must be a whole number.")
            return 400
        if not self._begin_job():
            return HTTPStatus.SERVICE_UNAVAILABLE
        try:
            result = fetch_recording(
                title=title.strip(),
                artist=artist.strip(),
                duration_ms=duration or 0,
                catalog=catalog,
                settings=settings,
            )
        except SoulseekError as error:
            self._send_error(HTTPStatus.BAD_GATEWAY, "source_failed", str(error))
            return HTTPStatus.BAD_GATEWAY
        except Exception:
            logger.exception("The second source could not deliver a recording")
            self._send_error(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                "source_failed",
                "The second source could not deliver that recording.",
            )
            return HTTPStatus.INTERNAL_SERVER_ERROR
        finally:
            self.server.jobs.release()
        entry = result.get("entry")
        self._send_json(
            HTTPStatus.OK,
            {
                "matched": bool(result.get("matched")),
                "reason": result.get("reason", ""),
                "source": "soulseek",
                "existing": not bool(result.get("created")),
                "track": track_row(entry, self._request_base()) if entry is not None else None,
            },
        )
        return HTTPStatus.OK

    def _audio(self, track_id: str) -> int:
        if self.command not in ("GET", "HEAD"):
            self._send_error(
                405,
                "method_not_allowed",
                "Only GET is supported for this route.",
                {"Allow": "GET, HEAD"},
            )
            return 405
        failed = self._local_guard()
        if failed:
            return failed
        path = self.server.local.audio_path(track_id)
        if path is None:
            self._send_error(HTTPStatus.NOT_FOUND, "not_found", "Unknown track.")
            return HTTPStatus.NOT_FOUND
        size = path.stat().st_size
        start, end, status = 0, size - 1, HTTPStatus.OK
        range_header = self.headers.get("Range", "").strip()
        if range_header:
            match = re.fullmatch(r"bytes=(\d*)-(\d*)", range_header)
            if not match or (not match.group(1) and not match.group(2)):
                self._send_error(
                    HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE,
                    "bad_range",
                    "That range cannot be satisfied.",
                    {"Content-Range": f"bytes */{size}"},
                )
                return HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE
            first, last = match.group(1), match.group(2)
            if first:
                start = int(first)
                end = int(last) if last else size - 1
            else:  # suffix range: the final N bytes
                start = max(0, size - int(last))
            if start > end or start >= size or size == 0:
                self._send_error(
                    HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE,
                    "bad_range",
                    "That range cannot be satisfied.",
                    {"Content-Range": f"bytes */{size}"},
                )
                return HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE
            status = HTTPStatus.PARTIAL_CONTENT
        length = end - start + 1
        self.send_response(status)
        self.send_header(
            "Content-Type",
            AUDIO_EXTENSIONS.get(path.suffix.lower(), "application/octet-stream"),
        )
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        if status == HTTPStatus.PARTIAL_CONTENT:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Cache-Control", "private, max-age=86400")
        self.send_header("X-Content-Type-Options", "nosniff")
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            with path.open("rb") as handle:
                handle.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = handle.read(min(64 * 1024, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        return status

    def _artwork(self, track_id: str) -> int:
        if self.command not in ("GET", "HEAD"):
            self._send_error(
                405,
                "method_not_allowed",
                "Only GET is supported for this route.",
                {"Allow": "GET, HEAD"},
            )
            return 405
        failed = self._local_guard()
        if failed:
            return failed
        art = self.server.local.artwork(track_id)
        if art is None:
            self._send_error(
                HTTPStatus.NOT_FOUND, "not_found", "This track has no artwork."
            )
            return HTTPStatus.NOT_FOUND
        mime, data = art
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "private, max-age=86400")
        self.send_header("X-Content-Type-Options", "nosniff")
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)
        return HTTPStatus.OK

    def _send_json(self, status: int, payload) -> None:
        body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for name, value in self._cors_headers():
            self.send_header(name, value)
        if self.close_connection:
            self.send_header("Connection", "close")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_error(self, status: int, code: str, message: str, headers=None) -> None:
        body = json.dumps(
            {"error": {"code": code, "message": message}},
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if self.close_connection:
            self.send_header("Connection", "close")
        self.send_header("X-Content-Type-Options", "nosniff")
        for name, value in self._cors_headers():
            self.send_header(name, value)
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)


def create_server(
    settings: Settings,
    address=None,
    limiter=None,
    lyrics=None,
    library=None,
    playback=None,
    local_library=None,
) -> EmberServer:
    return EmberServer(
        address or (settings.host, settings.port),
        settings,
        limiter=limiter,
        lyrics=lyrics,
        library=library,
        playback=playback,
        local=local_library,
    )
