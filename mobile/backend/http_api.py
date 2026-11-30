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

from .audio_cache import AudioCache
from .library_catalog import AUDIO_EXTENSIONS, LibraryCatalog
from .config import Settings
from .lastfm_service import LastFM
from .library_store import LibraryError, LibraryStore, track_metadata
from .lyrics_service import LyricsError, LyricsService
from .music_service import (
    SIGNIN_MISSING,
    SIGNIN_NOT_CONFIGURED,
    MusicService,
    SignInBrokenError,
    UpstreamError,
    youtube_signin_state,
)
from .playback_service import (
    MAX_PLAYBACK_BODY,
    MAX_PLAY_TRACK_BODY,
    MAX_WAIT_SECONDS,
    PlaybackCoordinator,
)
from .playlist_service import PlaylistInputError, PlaylistService

VERSION = "0.6.0"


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
AUDIO_ROUTE = re.compile(r"^/v1/tracks/([\w-]{11})/audio$", re.ASCII)
LOCAL_TRACKS_ROUTE = re.compile(r"^/v1/local/tracks$", re.ASCII)
LOCAL_AUDIO_ROUTE = re.compile(r"^/v1/local/tracks/([0-9a-f]{16})/audio$", re.ASCII)
LOCAL_ARTWORK_ROUTE = re.compile(r"^/v1/local/tracks/([0-9a-f]{16})/artwork$", re.ASCII)
LOCAL_REFRESH_ROUTE = re.compile(r"^/v1/local/refresh$", re.ASCII)
PLAYLIST_ROUTE = re.compile(r"^/v1/playlists/([\w-]{10,200})$", re.ASCII)
LYRICS_ROUTE = re.compile(r"^/v1/tracks/([\w-]{11})/lyrics$", re.ASCII)

LIBRARY_ROOT = "/v1/library/playlists"
LIBRARY_ROUTE = re.compile(r"^/v1/library/playlists/([a-f0-9-]{36})$", re.ASCII)
LIBRARY_RECOMMENDATIONS_ROUTE = re.compile(
    r"^/v1/library/playlists/([a-f0-9-]{36})/recommendations$", re.ASCII
)
MAX_LIBRARY_BODY = 8 * 1024 * 1024
# One Last.fm query per seed, five at a time, and at most fifteen suggestions in
# the reply. MusicService.radio resolves twelve of those per call, so the reply
# is bounded by whichever ceiling is lower.
MAX_PLAYLIST_SEEDS = 5
MAX_PLAYLIST_RECOMMENDATIONS = 15

logger = logging.getLogger("ember.api")
logger.addHandler(logging.NullHandler())

# Health is polled, so the cookie file is read at most once a minute per
# identity. The key includes mtime/size/inode, so replacing the export is seen
# immediately; the TTL only avoids re-reading an unchanged file.
SIGNIN_CACHE_TTL = 60.0
_signin_cache: dict[tuple, tuple[float, str]] = {}
_signin_cache_lock = threading.Lock()


def _cached_signin_state() -> str:
    """The saved-cookie state for /v1/health, derived from a local file only.

    A usable file proves the cookies are present and unexpired, not that
    YouTube still accepts them; proving that would need a network probe on
    every poll, which a health check must not do.
    """
    configured = os.environ.get("EMBER_YOUTUBE_COOKIES", "").strip()
    if not configured:
        return SIGNIN_NOT_CONFIGURED
    try:
        info = os.stat(configured)
    except OSError:
        return SIGNIN_MISSING
    key = (configured, info.st_mtime_ns, info.st_size, info.st_ino)
    now = time.monotonic()
    with _signin_cache_lock:
        cached = _signin_cache.get(key)
        if cached is not None and now - cached[0] < SIGNIN_CACHE_TTL:
            return cached[1]
    state = youtube_signin_state(configured)
    with _signin_cache_lock:
        # Only repeated file swaps grow this map; keep the newest handful.
        if len(_signin_cache) >= 8:
            _signin_cache.clear()
        _signin_cache[key] = (now, state)
    return state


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


def recommendation_track(track) -> dict | None:
    """One resolved recording, projected onto the fields a suggestion carries.

    The library store's own track validator decides what is playable; artwork
    on an unapproved host is dropped rather than hiding the whole song.
    """
    if not isinstance(track, dict):
        return None
    candidate = {
        key: track.get(key)
        for key in ("id", "title", "artist", "album", "durationMs", "artworkUrl", "source")
        if key in track
    }
    try:
        clean = track_metadata(candidate)
    except LibraryError:
        try:
            clean = track_metadata({key: value for key, value in candidate.items() if key != "artworkUrl"})
        except LibraryError:
            return None
    return {
        "id": clean["id"],
        "title": clean["title"],
        "artist": clean["artist"],
        "durationMs": clean["durationMs"],
        "artworkUrl": clean["artworkUrl"],
    }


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
        service,
        limiter: RateLimiter | None = None,
        playlists=None,
        lyrics=None,
        library=None,
        playback=None,
        local=None,
    ):
        self.settings = settings
        self.service = service
        self.playlists = playlists or PlaylistService()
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
                LibraryCatalog(settings.music_root) if settings.music_root else None
            )
        self.lastfm = LastFM(settings)
        self.limiter = limiter or RateLimiter(settings.rate_limit_per_minute)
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
        authorized = self._authorized()
        if authorized and not self.server.limiter.allow(client):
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
                        result = {"tracks": self.server.service.radio(recommendations)}
                    finally:
                        self.server.jobs.release()
                else:
                    result = self.server.lastfm.handle(body)
                self._send_json(200, result)
                return 200
            except LibraryError as error:
                self._send_error(error.status, error.code, str(error))
                return error.status
        recommendation_route = LIBRARY_RECOMMENDATIONS_ROUTE.fullmatch(route_path)
        if recommendation_route:
            return self._library_recommendations(recommendation_route.group(1))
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
        local_audio = LOCAL_AUDIO_ROUTE.fullmatch(route_path)
        if local_audio:
            return self._local_audio(local_audio.group(1))
        local_artwork = LOCAL_ARTWORK_ROUTE.fullmatch(route_path)
        if local_artwork:
            return self._local_artwork(local_artwork.group(1))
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
                    "youtube_signin": _cached_signin_state(),
                },
            )
            return HTTPStatus.OK

        if route_path == "/v1/search":
            return self._search(parsed)

        if route_path == "/v1/playlists/preview":
            return self._playlist_preview(parsed)

        playlist = PLAYLIST_ROUTE.fullmatch(route_path)
        if playlist:
            return self._playlist_page(playlist.group(1), parsed)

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

    def _library(self, playlist_id):
        allowed = "GET, PUT, DELETE" if playlist_id else "GET, POST"
        if self.command not in allowed.split(", "):
            self._send_error(405, "method_not_allowed", "Unsupported library method.", {"Allow": allowed})
            return 405
        try:
            if self.command == "GET":
                data = self.server.library.get(playlist_id) if playlist_id else self.server.library.list()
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
            tracks, seen_ids = [], set()
            # Same resolution path as the Last.fm radio action, which itself
            # resolves at most twelve suggestions per call.
            for track in self.server.service.radio(candidates):
                projected = recommendation_track(track)
                if projected is None or projected["id"] in seen_ids:
                    continue
                seen_ids.add(projected["id"])
                tracks.append(projected)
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
            self._send_json(HTTPStatus.OK, self.server.playback.devices())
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

        if not self._begin_job():
            return HTTPStatus.SERVICE_UNAVAILABLE
        try:
            tracks = self.server.service.search(query, limit)
        except UpstreamError as error:
            self._send_error(HTTPStatus.BAD_GATEWAY, "upstream_error", str(error))
            return HTTPStatus.BAD_GATEWAY
        except Exception as error:
            logger.error("Search failed (%s)", type(error).__name__)
            self._send_error(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                "internal_error",
                "The server could not search right now.",
            )
            return HTTPStatus.INTERNAL_SERVER_ERROR
        finally:
            self.server.jobs.release()

        self._send_json(HTTPStatus.OK, {"tracks": tracks})
        return HTTPStatus.OK

    def _audio(self, video_id: str) -> int:
        if not self._begin_job():
            return HTTPStatus.SERVICE_UNAVAILABLE
        try:
            path = self.server.service.audio_file(video_id)
        except ValueError:
            self._send_error(HTTPStatus.BAD_REQUEST, "invalid_track", "Invalid track ID.")
            return HTTPStatus.BAD_REQUEST
        except SignInBrokenError as error:
            # A distinct code lets the phone stop and name the broken sign-in
            # instead of silently counting every gated track as unavailable.
            self._send_error(HTTPStatus.BAD_GATEWAY, "signin_broken", str(error))
            return HTTPStatus.BAD_GATEWAY
        except UpstreamError as error:
            self._send_error(HTTPStatus.BAD_GATEWAY, "upstream_error", str(error))
            return HTTPStatus.BAD_GATEWAY
        except Exception as error:
            logger.error("Audio preparation failed (%s)", type(error).__name__)
            self._send_error(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                "internal_error",
                "The server could not prepare this audio.",
            )
            return HTTPStatus.INTERNAL_SERVER_ERROR
        finally:
            self.server.jobs.release()

        try:
            handle = Path(path).open("rb")
        except OSError:
            self._send_error(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                "internal_error",
                "The prepared audio is unavailable.",
            )
            return HTTPStatus.INTERNAL_SERVER_ERROR

        with handle:
            size = handle.seek(0, 2)
            handle.seek(0)
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "audio/mp4")
            self.send_header("Content-Length", str(size))
            self.send_header("Content-Disposition", f'attachment; filename="{video_id}.m4a"')
            self.send_header("Cache-Control", "private, max-age=86400")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            if self.command != "HEAD":
                shutil.copyfileobj(handle, self.wfile, length=64 * 1024)
        return HTTPStatus.OK

    def _playlist_preview(self, parsed) -> int:
        if len(parsed.query) > MAX_PLAYLIST_RAW_QUERY_CHARS:
            self._send_error(
                HTTPStatus.BAD_REQUEST,
                "invalid_playlist",
                "The playlist request is too large.",
            )
            return HTTPStatus.BAD_REQUEST
        values = parse_qs(parsed.query, keep_blank_values=True)
        playlist_url = (values.get("url") or [""])[0].strip()
        raw_limit = (values.get("limit") or ["50"])[0]
        try:
            limit = max(1, min(100, int(raw_limit)))
        except (TypeError, ValueError):
            self._send_error(
                HTTPStatus.BAD_REQUEST,
                "invalid_limit",
                "The playlist page size must be a whole number.",
            )
            return HTTPStatus.BAD_REQUEST

        if not self._begin_job():
            return HTTPStatus.SERVICE_UNAVAILABLE
        try:
            page = self.server.playlists.preview(playlist_url, limit)
        except PlaylistInputError as error:
            self._send_error(HTTPStatus.BAD_REQUEST, "invalid_playlist", str(error))
            return HTTPStatus.BAD_REQUEST
        except UpstreamError as error:
            self._send_error(HTTPStatus.BAD_GATEWAY, "upstream_error", str(error))
            return HTTPStatus.BAD_GATEWAY
        except Exception as error:
            logger.error("Playlist preview failed (%s)", type(error).__name__)
            self._send_error(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                "internal_error",
                "The server could not load that playlist.",
            )
            return HTTPStatus.INTERNAL_SERVER_ERROR
        finally:
            self.server.jobs.release()

        self._send_json(HTTPStatus.OK, page)
        return HTTPStatus.OK

    def _playlist_page(self, playlist_id: str, parsed) -> int:
        if len(parsed.query) > MAX_PLAYLIST_RAW_QUERY_CHARS:
            self._send_error(
                HTTPStatus.BAD_REQUEST,
                "invalid_playlist",
                "The playlist request is too large.",
            )
            return HTTPStatus.BAD_REQUEST
        values = parse_qs(parsed.query, keep_blank_values=True)
        raw_offset = (values.get("offset") or ["0"])[0]
        raw_limit = (values.get("limit") or ["50"])[0]
        query = (values.get("q") or [""])[0].strip()
        try:
            offset = int(raw_offset)
            limit = int(raw_limit)
        except (TypeError, ValueError):
            self._send_error(
                HTTPStatus.BAD_REQUEST,
                "invalid_pagination",
                "Playlist pagination values must be whole numbers.",
            )
            return HTTPStatus.BAD_REQUEST
        if offset < 0 or limit < 1:
            self._send_error(
                HTTPStatus.BAD_REQUEST,
                "invalid_pagination",
                "Playlist pagination values are out of range.",
            )
            return HTTPStatus.BAD_REQUEST
        if len(query) > MAX_QUERY_CHARS:
            self._send_error(
                HTTPStatus.BAD_REQUEST,
                "invalid_query",
                "Playlist searches are limited to 200 characters.",
            )
            return HTTPStatus.BAD_REQUEST

        if not self._begin_job():
            return HTTPStatus.SERVICE_UNAVAILABLE
        try:
            page = self.server.playlists.page(playlist_id, offset, limit, query)
        except PlaylistInputError as error:
            self._send_error(HTTPStatus.BAD_REQUEST, "invalid_playlist", str(error))
            return HTTPStatus.BAD_REQUEST
        except UpstreamError as error:
            self._send_error(HTTPStatus.BAD_GATEWAY, "upstream_error", str(error))
            return HTTPStatus.BAD_GATEWAY
        except Exception as error:
            logger.error("Playlist page failed (%s)", type(error).__name__)
            self._send_error(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                "internal_error",
                "The server could not load that playlist.",
            )
            return HTTPStatus.INTERNAL_SERVER_ERROR
        finally:
            self.server.jobs.release()

        self._send_json(HTTPStatus.OK, page)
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
                "tracks": [entry.as_dict("/v1/local/tracks") for entry in rows],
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

    def _local_audio(self, track_id: str) -> int:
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

    def _local_artwork(self, track_id: str) -> int:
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
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)


def create_server(
    settings: Settings,
    service=None,
    address=None,
    limiter=None,
    playlists=None,
    lyrics=None,
    library=None,
    playback=None,
    local_library=None,
) -> EmberServer:
    if service is None:
        cache = AudioCache(
            settings.cache_dir,
            settings.cache_max_bytes,
            max_entry_bytes=settings.max_audio_bytes,
        )
        service = MusicService(cache, settings.max_audio_bytes)
    return EmberServer(
        address or (settings.host, settings.port),
        settings,
        service,
        limiter=limiter,
        playlists=playlists,
        lyrics=lyrics,
        library=library,
        playback=playback,
        local=local_library,
    )
