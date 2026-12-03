"""Private single-library client; never returns or logs the access key."""
import concurrent.futures
import contextlib
import copy
import fcntl
import hashlib
import json
import os
import re
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

MAX_BYTES = 10 * 1024 * 1024
MAX_ERROR_BYTES = 64 * 1024
MAX_RECOMMENDATIONS = 15
MAX_AUDIO_BYTES = 512 * 1024 * 1024
MAX_UPLOAD_BYTES = 256 * 1024 * 1024
AUDIO_SUFFIXES = {
    "audio/mpeg": ".mp3",
    "audio/mp3": ".mp3",
    "audio/mp4": ".m4a",
    "audio/x-m4a": ".m4a",
    "audio/aac": ".aac",
    "audio/flac": ".flac",
    "audio/x-flac": ".flac",
    "audio/ogg": ".ogg",
    "audio/opus": ".opus",
    "audio/webm": ".webm",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
}
# Suggestions are resolved server-side with Last.fm and a local-catalog match
# per seed, so they get a longer budget than an ordinary library read while
# still fitting inside the bridge's 35-second library job.
RECOMMENDATIONS_TIMEOUT = 25
TRACK_ID = re.compile(r"[0-9a-f]{16}", re.ASCII)


def root():
    return Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share")) / "ember-player/rust-library"


def private_save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    data = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()
    if len(data) > 24 * 1024 * 1024:
        raise ValueError("Playlist cache exceeds its storage limit.")
    fd, temp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
        directory = os.open(path.parent, os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(temp).unlink(missing_ok=True)


def read_json(path, limit=24 * 1024 * 1024):
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError("Private library file is too large.")
    return json.loads(data)


CACHE_UNREADABLE = "Private library cache cannot be read. The file was left untouched; restore it before editing."


@contextlib.contextmanager
def library_lock():
    """Serialize cache reads and writes between bridge processes.

    Every command runs as its own process. A busy lock means another command
    is mid-write, which takes milliseconds except while a save receipt is being
    verified; retrying briefly keeps a recommendation merge from blocking a
    click, and the final blocking wait guarantees the write eventually lands.
    """
    with (root() / "library.lock").open("a") as lock:
        for attempt in range(40):
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if attempt == 39:
                    fcntl.flock(lock, fcntl.LOCK_EX)
                    break
                time.sleep(0.05)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def connection():
    config = read_json(root() / "connection.json", 16384)
    address = str(config.get("server", "")).strip().rstrip("/")
    key = str(config.get("key", "")).strip()
    parsed = urllib.parse.urlsplit(address)
    if (not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment
            or any(ch.isspace() or ord(ch) < 32 for ch in address)
            or len(address) > 2048
            or not (parsed.scheme == "https" or (parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1", "::1"}))):
        raise ValueError("Use an HTTPS server address, including /ember if configured. HTTP is only allowed on loopback.")
    if not key or len(key) > 4096 or any(ord(ch) < 33 or ord(ch) > 126 for ch in key):
        raise ValueError("Enter the existing Ember access key in Settings.")
    return address, key


def music_root():
    """The music library folder: connection.json's musicRoot, or the env.

    The folder is the same one the API catalog scans - a mounted drive or a
    network share - and holds the actual files the desktop plays.
    """
    configured = ""
    try:
        configured = str(read_json(root() / "connection.json", 16384).get("musicRoot") or "").strip()
    except (OSError, ValueError):
        pass
    configured = configured or os.environ.get("EMBER_MUSIC_ROOT", "").strip()
    path = Path(configured) if configured else None
    if path is None or not path.is_dir():
        raise ValueError(
            "Set musicRoot in the Ember connection settings to the music library folder."
        )
    return path


class Rejected(Exception):
    def __init__(self, status, code="", message=""):
        self.status = status
        self.code = code
        self.message = message


class LastFMError(Exception):
    def __init__(self, code, message):
        self.code = code
        self.message = message


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def request_json(server, key, method, path, body=None, timeout=15):
    data = None if body is None else json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
    if data is not None and len(data) > 8 * 1024 * 1024:
        raise Rejected(413)
    headers = {"Authorization": "Bearer " + key, "Accept": "application/json"}
    if data is not None:
        headers.update({"Content-Type": "application/json", "Content-Length": str(len(data))})
    req = urllib.request.Request(server + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.build_opener(NoRedirect).open(req, timeout=timeout) as response:
            raw = response.read(MAX_BYTES + 1)
            status = response.status
    except urllib.error.HTTPError as error:
        raw = b""
        try:
            raw = error.read(MAX_ERROR_BYTES + 1)
        except OSError:
            pass
        finally:
            # The error object owns the response socket; leaving it open
            # keeps a connection alive until the collector runs.
            error.close()
        code = message = ""
        try:
            payload = json.loads(raw[:MAX_ERROR_BYTES])
            detail = payload.get("error") if isinstance(payload, dict) else None
            if isinstance(detail, dict):
                code = str(detail.get("code", ""))
                message = str(detail.get("message", ""))
        except (UnicodeDecodeError, ValueError, TypeError):
            pass
        raise Rejected(error.code, code, message) from None
    if len(raw) > MAX_BYTES:
        raise ValueError("Ember response is too large.")
    return status, json.loads(raw)


def request(server, key, method, suffix="", body=None):
    _, payload = request_json(server, key, method, "/v1/library/playlists" + suffix, body)
    return payload


def local_track_id(value):
    if not isinstance(value, str) or not TRACK_ID.fullmatch(value):
        raise ValueError("Invalid local track identifier.")
    return value


def catalog_tracks(query=None):
    """Rows from the server's local catalog, optionally filtered by text."""
    server, key = connection()
    path = "/v1/local/tracks"
    if query:
        path += "?q=" + urllib.parse.quote(query, safe="")
    _, payload = request_json(server, key, "GET", path, timeout=20)
    rows = payload.get("tracks") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise ValueError("The local library returned invalid data.")
    return rows


def audio_url(track_id):
    """The authenticated stream URL for one catalog track."""
    track_id = local_track_id(track_id)
    server, _ = connection()
    return f"{server}/v1/tracks/{track_id}/audio"


def audio_suffix(content_type):
    return AUDIO_SUFFIXES.get(str(content_type or "").split(";", 1)[0].strip().lower(), ".audio")


def download_audio(track, folder):
    """Fetch one track's file into ``folder`` without following redirects.

    The access key is only ever sent to the configured server. The body is
    bounded while streaming so a bad response cannot fill the disk.
    """
    track_id = local_track_id((track or {}).get("id"))
    server, key = connection()
    request = urllib.request.Request(
        f"{server}/v1/tracks/{track_id}/audio",
        headers={"Authorization": "Bearer " + key, "Accept": "audio/*"},
        method="GET",
    )
    path = Path(folder) / "audio"
    fd = None
    try:
        with urllib.request.build_opener(NoRedirect).open(request, timeout=30) as response:
            length = response.headers.get("Content-Length")
            try:
                declared = int(length) if length is not None else 0
            except (TypeError, ValueError):
                declared = 0
            if declared > MAX_AUDIO_BYTES:
                raise ValueError("This audio file is too large for the desktop cache.")
            path = Path(folder) / ("audio" + audio_suffix(response.headers.get_content_type()))
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            total = 0
            with os.fdopen(fd, "wb") as output:
                fd = None
                while True:
                    chunk = response.read(65536)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > MAX_AUDIO_BYTES:
                        raise ValueError("This audio file is too large for the desktop cache.")
                    output.write(chunk)
            if total == 0:
                raise RuntimeError("The local library returned an empty audio file.")
        return track, path
    except urllib.error.HTTPError as error:
        error.close()
        path.unlink(missing_ok=True)
        raise RuntimeError("The local library could not provide this audio.") from None
    except urllib.error.URLError:
        path.unlink(missing_ok=True)
        raise RuntimeError("The local library is unavailable. Check the connection and retry.") from None
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    finally:
        if fd is not None:
            os.close(fd)


def set_cover(server, key, playlist_id, path):
    """Upload one chosen image as a playlist's cover.

    The server decodes and normalizes whatever it accepts into a small
    JPEG, so the file is sent as it is; an image that does not decode
    comes back as a rejection instead of a cover.
    """
    if not isinstance(path, str) or not path:
        raise ValueError("Choose a cover image first.")
    try:
        body = Path(path).read_bytes()
    except OSError:
        raise ValueError("The cover image cannot be read.") from None
    if not body or len(body) > MAX_UPLOAD_BYTES:
        raise ValueError("Cover images must be between 1 byte and 8 MiB.")
    request = urllib.request.Request(
        server + f"/v1/library/playlists/{playlist_id}/cover",
        data=body,
        headers={
            "Authorization": "Bearer " + key,
            "Content-Type": "application/octet-stream",
            "Content-Length": str(len(body)),
            "Accept": "application/json",
        },
        method="PUT",
    )
    _cover_request(request)


def remove_cover(server, key, playlist_id):
    request = urllib.request.Request(
        server + f"/v1/library/playlists/{playlist_id}/cover",
        headers={"Authorization": "Bearer " + key, "Accept": "application/json"},
        method="DELETE",
    )
    _cover_request(request)


def _cover_request(request):
    """One cover request, carrying the server's own message back out."""
    try:
        with urllib.request.build_opener(NoRedirect).open(request, timeout=120) as response:
            response.read(MAX_BYTES + 1)
    except urllib.error.HTTPError as error:
        raw = b""
        try:
            raw = error.read(MAX_ERROR_BYTES + 1)
        except OSError:
            pass
        finally:
            error.close()
        code = message = ""
        try:
            payload = json.loads(raw[:MAX_ERROR_BYTES])
            detail = payload.get("error") if isinstance(payload, dict) else None
            if isinstance(detail, dict):
                code = str(detail.get("code", ""))
                message = str(detail.get("message", ""))
        except (UnicodeDecodeError, ValueError, TypeError):
            pass
        raise Rejected(error.code, code, message) from None
    except urllib.error.URLError:
        raise RuntimeError(
            "The Ember server is unreachable. Check the connection and retry."
        ) from None


def upload_file(server, key, name, path):
    """Send one downloaded recording to the library's import route.

    The body streams from disk under a hard cap. The reply carries the
    catalog row; "existing" is true when identical content was already in
    the library, in which case nothing was stored twice.
    """
    path = Path(path)
    try:
        size = path.stat().st_size
    except OSError:
        raise ValueError("The downloaded file is missing.") from None
    if not 1 <= size <= MAX_UPLOAD_BYTES:
        raise ValueError("This file cannot be uploaded (size).")
    body = path.open("rb")
    try:
        request = urllib.request.Request(
            server + "/v1/local/import?name=" + urllib.parse.quote(name),
            data=body,
            headers={
                "Authorization": "Bearer " + key,
                "Content-Type": "application/octet-stream",
                "Content-Length": str(size),
                "Accept": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.build_opener(NoRedirect).open(request, timeout=600) as response:
                raw = response.read(MAX_BYTES + 1)
        except urllib.error.HTTPError as error:
            raw = b""
            try:
                raw = error.read(MAX_ERROR_BYTES + 1)
            except OSError:
                pass
            finally:
                error.close()
            code = message = ""
            try:
                payload = json.loads(raw[:MAX_ERROR_BYTES])
                detail = payload.get("error") if isinstance(payload, dict) else None
                if isinstance(detail, dict):
                    code = str(detail.get("code", ""))
                    message = str(detail.get("message", ""))
            except (UnicodeDecodeError, ValueError, TypeError):
                pass
            raise Rejected(error.code, code, message) from None
        except urllib.error.URLError:
            raise RuntimeError(
                "The Ember server is unreachable. Check the connection and retry."
            ) from None
    finally:
        body.close()
    if len(raw) > MAX_BYTES:
        raise ValueError("Ember response is too large.")
    return json.loads(raw)


def lastfm(command):
    if not isinstance(command, dict):
        raise ValueError("Invalid Last.fm command.")
    operation = command.get("operation")
    if operation not in {"status", "connect", "finish", "disconnect", "now", "scrobble"}:
        raise ValueError("Unknown Last.fm command.")
    body = {"action": operation}
    for field in ("id", "title", "artist", "album", "duration", "listened", "started"):
        if field in command:
            body[field] = command[field]
    try:
        _, payload = request_json(*connection(), "POST", "/v1/lastfm", body)
    except Rejected as error:
        code = error.code if error.code in {"event_conflict", "lastfm_disconnected", "invalid_listen", "invalid_id"} else "unavailable"
        message = error.message or "Last.fm could not complete this request. Retry shortly."
        raise LastFMError(code, message) from None
    return payload


def valid_artwork(value, track_id):
    """This track's own artwork URL on the server, or nothing.

    The path shape is the boundary, not the transport or host: the server
    mints its own ``/v1/tracks/<id>/artwork`` route over HTTPS or plain
    HTTP on a private network, and may sit behind an ``/ember`` path
    prefix. The bridge's and the desktop's Rust validators use the same
    rule.
    """
    if not isinstance(value, str) or len(value) > 2048 or any(
        character.isspace() or ord(character) < 32 for character in value
    ):
        return None
    parsed = urllib.parse.urlsplit(value)
    route = f"/v1/tracks/{track_id}/artwork"
    if (
        parsed.scheme not in ("https", "http")
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or parsed.path not in (route, "/ember" + route)
    ):
        return None
    return value


def recommendation_track(value):
    """One suggested recording, shaped like a library track so Add can reuse it.

    A suggestion the library does not hold yet travels as a "remote" row
    with no recording id: the desktop fetches it on demand, and it can
    never be stored in a playlist before it is downloaded.
    """
    if not isinstance(value, dict):
        raise ValueError("Invalid recommendation.")
    title, artist = value.get("title"), value.get("artist")
    if any(
        not isinstance(text, str)
        or not 1 <= len(text.strip()) <= 300
        or any(ord(character) < 32 for character in text)
        for text in (title, artist)
    ):
        raise ValueError("Invalid recommendation.")
    if value.get("source") == "remote":
        if value.get("id") not in (None, ""):
            raise ValueError("Invalid recommendation.")
        return {
            "id": "",
            "title": title.strip(),
            "artist": artist.strip(),
            "album": "",
            "durationMs": 0,
            "artworkUrl": None,
            "source": "remote",
        }
    track_id = value.get("id")
    if not isinstance(track_id, str) or not TRACK_ID.fullmatch(track_id):
        raise ValueError("Invalid recommendation.")
    duration = value.get("durationMs", 0)
    if type(duration) is not int or not 0 <= duration <= 86_400_000:
        duration = 0
    return {
        "id": track_id,
        "title": title.strip(),
        "artist": artist.strip(),
        "album": "",
        "durationMs": duration,
        "artworkUrl": valid_artwork(value.get("artworkUrl"), track_id),
        "source": "local",
    }


# The music catalog lives in the bridge next door. When the bridge is
# running, it hands over a lookup that names the cover for a suggestion
# the library does not hold; without one, those rows keep their
# placeholder.
cover_lookup = None


def suggestion_covers(rows) -> None:
    """Let the catalog name the cover of the suggestions that lack one.

    A picture is never worth a broken section: a catalog that cannot answer
    leaves the row as it was.
    """
    lookup = cover_lookup
    if lookup is None:
        return
    try:
        lookup(rows)
    except Exception:
        return


def refresh_recommendations(server, key, playlist_id, state):
    """Refresh one playlist's suggestions, keeping failures inside the section.

    A failed suggestion request proves nothing about the rest of the library,
    which has already answered, so it records a section error instead of
    marking the whole cache offline.
    """
    state["recommendations"] = []
    state["recommendationError"] = ""
    try:
        _, payload = request_json(
            server,
            key,
            "POST",
            "/v1/library/playlists/" + playlist_id + "/recommendations",
            timeout=RECOMMENDATIONS_TIMEOUT,
        )
    except Rejected as error:
        state["recommendationError"] = error.message or "Recommended songs are unavailable right now."
        return
    except (OSError, ValueError):
        state["recommendationError"] = "Recommended songs are unavailable right now. Refresh to try again."
        return
    tracks = payload.get("tracks") if isinstance(payload, dict) else None
    if not isinstance(tracks, list) or len(tracks) > MAX_RECOMMENDATIONS:
        state["recommendationError"] = "Recommended songs were not understood. Refresh to try again."
        return
    for track in tracks:
        try:
            state["recommendations"].append(recommendation_track(track))
        except ValueError:
            continue
    # A suggestion the library does not hold has no artwork of its own:
    # the catalog names the cover the store shows for that song.
    suggestion_covers(state["recommendations"])


def cached_state(path):
    try:
        state = read_json(path) if path.exists() else empty_state()
        if not isinstance(state, dict) or not isinstance(state.get("playlists"), list):
            raise ValueError("Invalid cache")
        return state
    except (OSError, ValueError, TypeError):
        return None


def recommendations_action(server, key, path, command):
    """Refresh one playlist's suggestions without holding the library lock.

    The Last.fm-backed request may take RECOMMENDATIONS_TIMEOUT seconds. The
    lock guards the cache every other command reads and writes, so holding it
    across the fetch would queue playlist opens behind recommendations; the
    fetch runs unlocked and only the merge back into the cache takes the lock.
    """
    try:
        pid = identifier(command.get("id"))
    except (TypeError, ValueError):
        return {**empty_state(), "pending": False, "online": False, "error": "Invalid library request."}
    # A different playlist was opened while this request was queued; there is
    # nothing to fetch and nothing to merge.
    with library_lock():
        state = cached_state(path)
        if state is None:
            return {**empty_state(), "pending": False, "online": False, "error": CACHE_UNREADABLE}
        detail = state.get("detail")
        if not isinstance(detail, dict) or detail.get("id") != pid:
            return {**state, "pending": state.get("pending") is not None}
    fetched = {"recommendations": [], "recommendationError": ""}
    refresh_recommendations(server, key, pid, fetched)
    with library_lock():
        state = cached_state(path)
        if state is None:
            return {**empty_state(), "pending": False, "online": False, "error": CACHE_UNREADABLE}
        state["online"] = True
        state["error"] = ""
        state["acknowledged"] = False
        detail = state.get("detail")
        if isinstance(detail, dict) and detail.get("id") == pid:
            state["recommendations"] = fetched["recommendations"]
            state["recommendationError"] = fetched["recommendationError"]
            try:
                private_save(path, state)
            except OSError:
                pass
        return {**state, "pending": state.get("pending") is not None}


def identifier(value):
    if not isinstance(value, str) or str(uuid.UUID(value)) != value:
        raise ValueError("Invalid playlist identifier.")
    return value


def name(value):
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= 120 or any(ord(c) < 32 for c in value):
        raise ValueError("Playlist names must contain 1–120 characters.")
    return value.strip()


def empty_state():
    return {
        "playlists": [],
        "detail": None,
        "pending": None,
        "recommendations": [],
        "recommendationError": "",
    }


def library_revision():
    """The server's cheap change token for the whole rendered library."""
    server, key = connection()
    _, payload = request_json(server, key, "GET", "/v1/library/revision", timeout=10)
    token = payload.get("revision") if isinstance(payload, dict) else None
    if not isinstance(token, str) or not token or len(token) > 200:
        raise ValueError("The local library returned an invalid revision.")
    return token


def execute(command):
    try:
        server, key = connection()
    except FileNotFoundError:
        return {**empty_state(), "pending": False, "online": False, "error": "Configure the shared playlist server and access key in Ember Settings."}
    except (OSError, ValueError, TypeError):
        return {**empty_state(), "pending": False, "online": False, "error": "The private playlist connection file cannot be read. Restore or remove it in Settings, then retry."}
    path = root() / (hashlib.sha256(server.encode()).hexdigest() + ".json")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    action = command.get("operation", "refresh")
    if action == "revision":
        try:
            return {"revision": library_revision()}
        except Rejected as error:
            if error.status == 404:
                return {"revision": ""}
            return {"revision": "", "error": error.message or "Library unavailable."}
        except (OSError, ValueError, TypeError):
            return {"revision": "", "error": "Library unavailable. Check the connection and retry."}
    if action == "recommendations":
        return recommendations_action(server, key, path, command)
    with library_lock():
        state = cached_state(path)
        if state is None:
            # Do not overwrite an unreadable pending mutation.
            return {**empty_state(), "pending": False, "online": False, "error": CACHE_UNREADABLE}
        state["online"] = False
        state["error"] = ""
        acknowledged = False
        try:
            if action == "retry":
                if state.get("pending") is None:
                    raise ValueError("There is no pending save.")
            elif action == "discard":
                if state.get("pending") is None:
                    raise ValueError("There is no pending save to discard.")
                pending = state["pending"]
                state["pending"] = None
                try:
                    private_save(path, state)
                except OSError:
                    state["pending"] = pending
                    raise
            elif action in {"cover", "remove-cover"}:
                # Covers are pictures, not playlist edits: no expected
                # revision and no pending save, just the file itself.
                pid = identifier(command.get("id"))
                try:
                    if action == "cover":
                        set_cover(server, key, pid, command.get("file"))
                    else:
                        remove_cover(server, key, pid)
                except (Rejected, ValueError, OSError) as error:
                    # Say what went wrong with the picture itself; the
                    # library's generic offline wording would mislead here.
                    state["error"] = (
                        getattr(error, "message", "")
                        or str(error)
                        or "The cover could not be saved."
                    )
                    return {**state, "pending": state.get("pending") is not None}
                if state.get("detail") and state["detail"].get("id") == pid:
                    state["detail"] = request(server, key, "GET", "/" + pid)
            elif action in {"create", "rename", "delete", "add", "remove", "move"}:
                if state.get("pending") is not None:
                    raise ValueError("Retry the pending save before editing.")
                # A fresh read is required before preparing any write.
                state["playlists"] = request(server, key, "GET")["playlists"]
                if action == "create":
                    pid = str(uuid.uuid4())
                    body = {"id": pid, "requestId": str(uuid.uuid4()), "name": name(command.get("name")), "entries": []}
                    method, suffix, revision = "POST", "", 1
                else:
                    pid = identifier(command.get("id"))
                    detail = request(server, key, "GET", "/" + pid)
                    if action != "add" and detail["revision"] != command.get("revision"):
                        state["detail"] = detail
                        raise Rejected(409)
                    body = {"requestId": str(uuid.uuid4()), "expectedRevision": detail["revision"]}
                    method, suffix, revision = "PUT", "/" + pid, detail["revision"] + 1
                    if action == "delete":
                        method = "DELETE"
                    else:
                        entries = copy.deepcopy(detail["entries"])
                        title = detail["name"]
                        if action == "rename":
                            title = name(command.get("name"))
                        elif action == "add":
                            if len(entries) >= 5000:
                                raise ValueError("This playlist already has 5000 songs.")
                            entries.append({"id": str(uuid.uuid4()), "track": command["track"]})
                        else:
                            eid = identifier(command.get("entry"))
                            index = next((i for i, entry in enumerate(entries) if entry["id"] == eid), None)
                            if index is None:
                                raise Rejected(409)
                            if action == "remove":
                                entries.pop(index)
                            else:
                                delta = command.get("delta")
                                if delta not in (-1, 1) or not 0 <= index + delta < len(entries):
                                    raise ValueError("Cannot move this song further.")
                                entries[index], entries[index + delta] = entries[index + delta], entries[index]
                        body.update({"name": title, "entries": entries})
                state["pending"] = {"method": method, "suffix": suffix, "body": body, "id": pid, "revision": revision}
                try:
                    private_save(path, state)
                except Exception:
                    state["pending"] = None
                    raise
            elif action not in {"refresh", "load"}:
                raise ValueError("Unknown library operation.")

            refresh_detail = None
            if action == "retry" or action in {"create", "rename", "delete", "add", "remove", "move"}:
                pending = state["pending"]
                receipt = request(server, key, pending["method"], pending["suffix"], pending["body"])
                if (receipt.get("id") != pending["id"] or receipt.get("revision") != pending["revision"]
                        or receipt.get("deleted") is not (pending["method"] == "DELETE")):
                    raise ValueError("Save receipt could not be verified. Retry the pending save.")
                state["pending"] = None
                try:
                    private_save(path, state)
                except OSError:
                    state["pending"] = pending
                    raise
                acknowledged = True
                if pending["method"] == "DELETE":
                    state["detail"] = None
                else:
                    # Re-read the detail below, after the change token, so the
                    # token is never newer than the data it describes.
                    refresh_detail = pending["id"]
            elif action == "load":
                # Opening a playlist is a plain read. Suggestions arrive from
                # the separate recommendations action, whose 25-second Last.fm
                # budget must never sit inside this reply.
                pid = identifier(command.get("id"))
                if not state.get("detail") or state["detail"].get("id") != pid:
                    state["detail"] = None
                    state["recommendations"] = []
                    state["recommendationError"] = ""
                refresh_detail = pid
            # Read the change token before the data. If the server changes
            # while this read is in flight, the next poll sees the newer
            # token and reloads; reading it afterwards could instead adopt
            # a token newer than the data and miss that change entirely.
            # After a write the token already includes that write, so our
            # own edit does not come back as an extra refresh.
            revision = ""
            try:
                revision = library_revision()
            except (Rejected, OSError, ValueError, TypeError):
                # The revision is only a polling optimization; a server that
                # does not serve it yet must not break the library itself.
                revision = ""
            # The detail and the list are independent reads, so wait for one
            # round trip instead of two. The change token is still read
            # before both, so it can never describe data older than itself.
            detail_id = refresh_detail
            if detail_id is None and action == "refresh" and state.get("detail"):
                detail_id = state["detail"]["id"]
            if detail_id is not None:
                with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                    detail_read = pool.submit(request, server, key, "GET", "/" + detail_id)
                    playlists_read = pool.submit(request, server, key, "GET")
                    state["detail"] = detail_read.result()
                    state["playlists"] = playlists_read.result()["playlists"]
            else:
                state["playlists"] = request(server, key, "GET")["playlists"]
            ids = {p["id"] for p in state["playlists"]}
            if state.get("detail") and state["detail"]["id"] not in ids:
                state["detail"] = None
            state["online"] = True
            state["revision"] = revision
            private_save(path, state)
        except Rejected as error:
            # A server rejection never proves the mutation was safe to forget.
            # Keep it until the user explicitly discards it.
            try:
                private_save(path, state)
            except OSError:
                pass
            messages = {
                400: "The server rejected this save. Discard the pending save, refresh, and try again.",
                401: "Access key rejected. Fix the key in Settings, then retry the pending save.",
                404: "Playlist missing, or update the laptop backend to 0.3.0. Discard the pending save after refreshing.",
                409: "Playlist changed on another device. Refresh, then use Discard pending save to reapply your edit.",
                413: "This save is too large for the server. Discard the pending save before trying again.",
                415: "The server rejected this save format. Discard the pending save before trying again.",
                429: "The library server is busy right now. Try again in a moment.",
                500: "The library server had a problem. Try again shortly.",
                502: "The library server could not be reached. Try again shortly.",
                503: "The library server is temporarily unavailable. Try again shortly.",
                504: "The library server took too long to answer. Try again shortly.",
            }
            state["error"] = messages.get(error.status, "Library request rejected. Retry or discard the pending save.")
        except Exception:
            if state.get("pending"):
                state["error"] = "Save not confirmed. Retry the pending save before editing."
            elif acknowledged:
                state["error"] = "Saved, but refresh failed. Refresh to see the latest library."
            else:
                state["error"] = "Library unavailable. Cached playlists are read only. Refresh to reconnect."
        state["acknowledged"] = acknowledged
        # Return pending existence, never expose an entire retry command to the UI.
        return {**state, "pending": state.get("pending") is not None}
