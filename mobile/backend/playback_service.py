"""Ephemeral, in-memory playback coordination between Ember devices.

Playback state is a live session, not library data: a backend restart
legitimately forgets who was playing what, so nothing here touches sqlite.
The only durable facts (device id, connection) live on the clients.

Wire contract (JSON keys are camelCase, matching the rest of this API):

POST /v1/playback/heartbeat[?wait_seconds=0..25]
    {"device": {"id", "name", "kind"}, "track": {"id", "title", "artist"} | null,
     "positionMs": int, "playing": bool, "volume": float, "claim": bool}
    -> {"active": bool, "commands": [...], "listening": snapshot | null}

    wait_seconds defaults to 0. A positive value long-polls: the reply is held
    until a command is queued for this device, the device's TTL runs out, the
    ACTIVE device's state changes meaningfully (track, playing, volume, device
    or a seek), or the wait elapses, so controls and the mirror feel instant
    without a busy poll.

    "listening" is the active device's live state:
        {"deviceId", "name", "kind", "track", "positionMs", "playing",
         "volume", "ageMs"}
    where ageMs is milliseconds since that device's last heartbeat; null when
    nothing is active. A passive controller mirrors it: its transport controls
    become commands to the active device and its displayed position ticks
    locally from positionMs + ageMs + elapsed.

POST /v1/playback/command
    {"action": "play|pause|volume|next|prev|seek|transfer|play_track",
     "target": device id, "value": number | null, "trackId": video id | null}

    A play_track command plays a queue on the target:
        "tracks": [{"id", "title", "artist"}, ...], "index": int,
        "positionMs": int (optional, default 0)
    plays tracks[index] from positionMs. At most 2000 tracks; the command route
    accepts up to 512 KiB while heartbeats and simple commands stay at 8 KiB.
    A pending play_track is replaced by a newer play_track (latest play wins).

    A transfer command also carries the handoff position, derived server-side:
        "positionMs": source device's last heartbeat position + 300 ms of
                      latency compensation, clamped to >= 0 and one day;
                      omitted when no live source device is known.

    When the source device's last heartbeat named a track, a transfer also
    carries that track's summary so the receiver can start it even though it
    was never in the receiver's own queue:
        "track": {"id", "title", "artist"}

    The source's "track" summary is omitted when the source device or its
    track is unknown; when it is present, "trackId" names that same recording
    (what the receiver plays), which is what lets a device take playback over
    to itself ("listen here") and still start the right song.

GET /v1/playback/devices
    {"devices": [{"id", "name", "kind", "playing", "track", "positionMs",
                  "volume", "active", "lastSeenAgeMs"}]}

Transport controls never take over: only an explicit transfer moves the
session. Two recovery rules keep playback with the audio: a device that is
producing audio while not active sends claim:true and is honoured only while
the active device is idle (or none exists), and expiry reassignment prefers a
device that is playing.

Commands are drained on read: every command a heartbeat returns is applied
exactly once by that device. A lost response therefore loses that command
rather than replaying it later.
"""
from __future__ import annotations

import math
import re
import threading
import time
from collections import deque
from dataclasses import dataclass, field

from .library_store import LibraryError

# A device that has not heartbeated for this long is gone: its last track and
# commands are dropped so a stale laptop cannot be transferred to.
PLAYBACK_DEVICE_TTL = 10.0
MAX_PLAYBACK_DEVICES = 64
# A handoff restarts the track on the target; the source's last heartbeat can
# be up to one poll behind, so the receiver adds this much when seeking.
TRANSFER_LATENCY_MS = 300
# The heartbeat long poll is deliberately shorter than the HTTP idle timeout
# of the clients that use it and never longer than a device's own lifetime.
MAX_WAIT_SECONDS = 25
MAX_PENDING_COMMANDS = 64
MAX_POSITION_MS = 86_400_000
MAX_TRACK_TEXT = 300
MAX_PLAYBACK_BODY = 8 * 1024
# A play_track command names a whole queue; the command route accepts a much
# larger body than a heartbeat or a simple transport command.
MAX_PLAY_TRACK_BODY = 512 * 1024
MAX_PLAY_TRACKS = 2000

DEVICE_ID = re.compile(r"[A-Za-z0-9_.:-]{8,64}", re.ASCII)
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}", re.ASCII)
ACTIONS = ("play", "pause", "volume", "next", "prev", "seek", "transfer", "play_track")
NO_VALUE_ACTIONS = ("play", "pause", "next", "prev", "transfer", "play_track")
# A skip, pause or seek on the active device is a real change worth waking
# passive controllers for; ordinary playback drift between its heartbeats is
# not (its heartbeats are ~1.5 s apart).
SEEK_JUMP_MS = 2_500


def _invalid(code: str, message: str) -> LibraryError:
    return LibraryError(400, code, message)


def _text(value, limit: int, code: str, label: str) -> str:
    if not isinstance(value, str):
        raise _invalid(code, f"{label} must be text.")
    value = value.strip()
    if (
        not value
        or len(value) > limit
        or any(ord(character) < 32 or ord(character) == 127 for character in value)
    ):
        raise _invalid(
            code, f"{label} must be 1-{limit} characters without control characters."
        )
    return value


def _device(value) -> dict:
    if not isinstance(value, dict):
        raise _invalid("invalid_device", "A device object is required.")
    device_id = value.get("id")
    if not isinstance(device_id, str) or not DEVICE_ID.fullmatch(device_id):
        raise _invalid(
            "invalid_device",
            "A device ID must be 8-64 letters, digits, dots, colons, underscores or hyphens.",
        )
    return {
        "id": device_id,
        "name": _text(value.get("name"), 100, "invalid_device", "Device name"),
        "kind": _text(value.get("kind"), 20, "invalid_device", "Device kind"),
    }


def _track(value) -> dict | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise _invalid("invalid_track", "Track must be an object or null.")
    track_id = value.get("id")
    if not isinstance(track_id, str) or not VIDEO_ID.fullmatch(track_id):
        raise _invalid("invalid_track", "A canonical YouTube recording ID is required.")
    track = {
        "id": track_id,
        "title": _text(value.get("title"), MAX_TRACK_TEXT, "invalid_track", "Track title"),
        "artist": _text(value.get("artist"), MAX_TRACK_TEXT, "invalid_track", "Track artist"),
    }
    # Optional, sent by clients so a mirror can show and seek a real progress
    # bar; a summary without it keeps working.
    if "durationMs" in value:
        track["durationMs"] = _position(value["durationMs"])
    return track


def _position(value) -> int:
    if type(value) is not int or not 0 <= value <= MAX_POSITION_MS:
        raise _invalid(
            "invalid_position", "positionMs must be a whole number within one day."
        )
    return value


def _volume(value) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or not 0.0 <= value <= 1.0
    ):
        raise _invalid("invalid_volume", "volume must be a number between 0.0 and 1.0.")
    return float(value)


def _tracks(value) -> list[dict]:
    if not isinstance(value, list) or not 1 <= len(value) <= MAX_PLAY_TRACKS:
        raise _invalid(
            "invalid_tracks",
            f"tracks must be a list of 1-{MAX_PLAY_TRACKS} recordings.",
        )
    tracks = []
    for item in value:
        track = _track(item)
        if track is None:
            raise _invalid("invalid_track", "Every track needs an id, title and artist.")
        tracks.append(track)
    return tracks


def _play_index(value, count: int) -> int:
    if type(value) is not int or not 0 <= value < count:
        raise _invalid("invalid_index", "index must name one of the listed tracks.")
    return value


def _position_jump(old: "_DevicePlayback", position_ms: int, playing: bool, now: float) -> bool:
    """Whether this report moved the playhead where playback alone would not.

    Ordinary drift between two ~1.5 s heartbeats is a few thousand ms and is
    not a change worth waking mirror followers for; a skip or a seek is.
    """
    if old.playing and playing:
        expected = old.position_ms + (now - old.last_seen) * 1000
    else:
        expected = old.position_ms
    return abs(position_ms - expected) > SEEK_JUMP_MS


@dataclass
class _DevicePlayback:
    id: str
    name: str
    kind: str
    track: dict | None
    position_ms: int
    playing: bool
    volume: float
    last_seen: float
    seq: int = 0
    commands: deque = field(default_factory=deque)


class PlaybackCoordinator:
    """The live device roster and each device's pending command queue."""

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self._condition = threading.Condition(threading.Lock())
        self._devices: dict[str, _DevicePlayback] = {}
        self._active: str | None = None
        # Bumped when the active session changes in a way mirror followers
        # care about; long polls wake and return a fresh "listening" snapshot.
        self._state_rev = 0

    # -- device roster ---------------------------------------------------

    def _purge_locked(self, now: float) -> None:
        expired = [
            device_id
            for device_id, playback in self._devices.items()
            if now - playback.last_seen > PLAYBACK_DEVICE_TTL
        ]
        for device_id in expired:
            del self._devices[device_id]
        if expired:
            # Long polls waiting on an expired device wake and re-register.
            self._condition.notify_all()
        if self._active not in self._devices:
            # Exactly one live device stays active: a device that is playing
            # (playback follows the audio) and failing that, the most recently
            # heard one.
            self._active = (
                max(
                    self._devices.values(),
                    key=lambda playback: (playback.playing, playback.last_seen),
                ).id
                if self._devices
                else None
            )
            self._state_rev += 1

    def _wait_locked(self, device_id: str, timeout: float, state_rev: int) -> None:
        """Wait for commands or a mirror-relevant change; the long-poll seam.

        Wakes on a queued command, on this device's expiry (so it heartbeats
        again before another caller reaps it), when the active session changes
        for a mirror follower (a skip, pause, seek or takeover), or when the
        wait elapses. The caller already holds the condition; a fake clock
        bounds the wait and the condition itself still waits in real time.
        """
        playback = self._devices.get(device_id)
        if playback is None:
            return
        deadline = min(
            self.clock() + timeout, playback.last_seen + PLAYBACK_DEVICE_TTL
        )
        while True:
            current = self._devices.get(device_id)
            if current is None or current.commands or self._state_rev != state_rev:
                return
            remaining = deadline - self.clock()
            if remaining <= 0:
                return
            self._condition.wait(remaining)

    # -- heartbeat -------------------------------------------------------

    def heartbeat(self, body, wait_seconds: float = 0.0) -> dict:
        if not isinstance(body, dict):
            raise LibraryError(400, "invalid_body", "Expected a JSON object.")
        device = _device(body.get("device"))
        track = _track(body.get("track"))
        position_ms = _position(body.get("positionMs"))
        playing = body.get("playing")
        if not isinstance(playing, bool):
            raise _invalid("invalid_playing", "playing must be true or false.")
        volume = _volume(body.get("volume"))
        claim = body.get("claim", False)
        if not isinstance(claim, bool):
            raise _invalid("invalid_claim", "claim must be true or false.")

        now = self.clock()
        with self._condition:
            self._purge_locked(now)
            playback = self._devices.get(device["id"])
            state_changed = False
            if playback is None:
                if len(self._devices) >= MAX_PLAYBACK_DEVICES:
                    raise LibraryError(
                        503, "playback_full", "Too many devices are connected to this server."
                    )
                playback = _DevicePlayback(
                    id=device["id"],
                    name=device["name"],
                    kind=device["kind"],
                    track=track,
                    position_ms=position_ms,
                    playing=playing,
                    volume=volume,
                    last_seen=now,
                )
                self._devices[device["id"]] = playback
            else:
                # Only changes a mirror follower cares about wake it: the
                # active device's track, playing flag, volume, or a real
                # playhead jump (skip/seek). Ordinary drift is not one.
                state_changed = (
                    self._active == playback.id
                    and (
                        playback.track != track
                        or playback.playing != playing
                        or playback.volume != volume
                        or _position_jump(playback, position_ms, playing, now)
                    )
                )
                playback.name = device["name"]
                playback.kind = device["kind"]
                playback.track = track
                playback.position_ms = position_ms
                playback.playing = playing
                playback.volume = volume
                playback.last_seen = now

            # A device producing audio while not active reclaims the session
            # (network blip recovery), but never steals it from a device that
            # is itself playing. Transport presses send no claim at all.
            if self._active is None:
                self._active = playback.id
                state_changed = True
            elif (
                claim
                and playing
                and self._active != playback.id
            ):
                holder = self._devices.get(self._active)
                if holder is None or not holder.playing:
                    self._active = playback.id
                    state_changed = True
            if state_changed:
                self._state_rev += 1
                self._condition.notify_all()

            state_rev = self._state_rev
            if wait_seconds > 0:
                self._wait_locked(
                    device["id"], min(wait_seconds, PLAYBACK_DEVICE_TTL), state_rev
                )
                playback = self._devices.get(device["id"])
                if playback is None:
                    return {
                        "active": False,
                        "commands": [],
                        "listening": self._listening_locked(self.clock()),
                    }

            commands = list(playback.commands)
            playback.commands.clear()
            return {
                "active": self._active == playback.id,
                "commands": commands,
                "listening": self._listening_locked(self.clock()),
            }

    def _listening_locked(self, now: float) -> dict | None:
        """The active device's live state for passive controllers to mirror."""
        active = self._devices.get(self._active) if self._active else None
        if active is None:
            return None
        return {
            "deviceId": active.id,
            "name": active.name,
            "kind": active.kind,
            "track": dict(active.track) if active.track else None,
            "positionMs": active.position_ms,
            "playing": active.playing,
            "volume": active.volume,
            "ageMs": max(0, round((now - active.last_seen) * 1000)),
        }

    # -- commands --------------------------------------------------------

    def command(self, body) -> dict:
        if not isinstance(body, dict):
            raise LibraryError(400, "invalid_body", "Expected a JSON object.")
        action = body.get("action")
        if action not in ACTIONS:
            raise _invalid("invalid_action", "Unknown playback action.")
        target = body.get("target")
        if not isinstance(target, str) or not DEVICE_ID.fullmatch(target):
            raise _invalid("invalid_target", "A target device ID is required.")
        value = body.get("value")
        track_id = body.get("trackId")
        if track_id is not None and (
            not isinstance(track_id, str) or not VIDEO_ID.fullmatch(track_id)
        ):
            raise _invalid("invalid_track", "trackId must be a canonical YouTube recording ID.")
        tracks = None
        index = None
        play_position = None
        if action == "play_track":
            tracks = _tracks(body.get("tracks"))
            index = _play_index(body.get("index"), len(tracks))
            raw_position = body.get("positionMs", 0)
            play_position = _position(0 if raw_position is None else raw_position)

        if action == "volume":
            value = _volume(value)
        elif action == "seek":
            value = _position(value)
        elif value is not None:
            raise _invalid("invalid_value", f"The {action} action takes no value.")

        now = self.clock()
        with self._condition:
            self._purge_locked(now)
            playback = self._devices.get(target)
            if playback is None:
                raise LibraryError(404, "not_found", "That device is not connected.")
            position_ms = None
            source_track = None
            if action == "transfer":
                # The source is whoever was active before the handoff; its last
                # heartbeat is the only position the server knows, so the
                # receiver can resume instead of restarting from zero. That
                # heartbeat is also the only copy of the track's metadata, and
                # a receiver without the recording in its queue needs it to
                # start playback at all.
                source = self._devices.get(self._active) if self._active else None
                self._active = target
                if source is not None and source.id != target:
                    position_ms = min(
                        MAX_POSITION_MS,
                        max(0, source.position_ms + TRANSFER_LATENCY_MS),
                    )
                    if source.track is not None:
                        source_track = dict(source.track)
                        # The source's recording is what the receiver plays,
                        # so the id names it even when the caller's echo
                        # named the caller's own track ("listen here").
                        track_id = source_track["id"]

            signature = (action, value, track_id, position_ms, source_track)
            if playback.commands:
                previous = playback.commands[-1]
                if action == "play_track" and previous["action"] == "play_track":
                    # Latest play wins over a play still waiting to be
                    # delivered; the queue keeps its tail-slot semantics.
                    playback.commands.pop()
                elif (
                    previous["action"],
                    previous["value"],
                    previous["trackId"],
                    previous.get("positionMs"),
                    previous.get("track"),
                ) == signature:
                    # A repeat of the command still sitting at the tail replaces
                    # it rather than growing the queue (volume scratch, etc.).
                    return {"ok": True, "seq": previous["seq"]}
            if len(playback.commands) >= MAX_PENDING_COMMANDS:
                raise LibraryError(
                    503,
                    "playback_busy",
                    "This device has too many pending commands. Retry shortly.",
                )
            playback.seq += 1
            command = {
                "seq": playback.seq,
                "action": action,
                "value": value,
                "trackId": track_id,
            }
            if action == "play_track":
                command["tracks"] = tracks
                command["index"] = index
                command["positionMs"] = play_position
            if position_ms is not None:
                command["positionMs"] = position_ms
            if source_track is not None:
                command["track"] = source_track
            playback.commands.append(command)
            self._condition.notify_all()
            return {"ok": True, "seq": playback.seq}
    # -- reading the roster ----------------------------------------------

    def devices(self) -> dict:
        now = self.clock()
        with self._condition:
            self._purge_locked(now)
            rows = [
                {
                    "id": playback.id,
                    "name": playback.name,
                    "kind": playback.kind,
                    "playing": playback.playing,
                    "track": dict(playback.track) if playback.track else None,
                    "positionMs": playback.position_ms,
                    "volume": playback.volume,
                    "active": playback.id == self._active,
                    "lastSeenAgeMs": max(0, round((now - playback.last_seen) * 1000)),
                }
                for playback in self._devices.values()
            ]
        rows.sort(key=lambda row: (row["name"].casefold(), row["id"]))
        return {"devices": rows}
