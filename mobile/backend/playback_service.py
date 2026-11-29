"""Ephemeral, in-memory playback coordination between Ember devices.

Playback state is a live session, not library data: a backend restart
legitimately forgets who was playing what, so nothing here touches sqlite.
The only durable facts (device id, connection) live on the clients.

Wire contract (JSON keys are camelCase, matching the rest of this API):

POST /v1/playback/heartbeat[?wait_seconds=0..25]
    {"device": {"id", "name", "kind"}, "track": {"id", "title", "artist"} | null,
     "positionMs": int, "playing": bool, "volume": float, "claim": bool}

    wait_seconds defaults to 0. A positive value long-polls: the reply is held
    until a command is queued for this device, the device's TTL runs out, or
    the wait elapses, so controls feel instant without a busy poll.

POST /v1/playback/command
    {"action": "play|pause|volume|next|prev|seek|transfer",
     "target": device id, "value": number | null, "trackId": video id | null}

    A transfer command also carries the handoff position, derived server-side:
        "positionMs": source device's last heartbeat position + 300 ms of
                      latency compensation, clamped to >= 0 and one day;
                      omitted when no live source device is known.

    When the source device's last heartbeat named a track, a transfer also
    carries that track's summary so the receiver can start it even though it
    was never in the receiver's own queue:
        "track": {"id", "title", "artist"}

    The caller's "trackId" is echoed unchanged; "track" is omitted when the
    source device or its track is unknown.

GET /v1/playback/devices
    {"devices": [{"id", "name", "kind", "playing", "track", "positionMs",
                  "volume", "active", "lastSeenAgeMs"}]}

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

DEVICE_ID = re.compile(r"[A-Za-z0-9_.:-]{8,64}", re.ASCII)
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}", re.ASCII)
ACTIONS = ("play", "pause", "volume", "next", "prev", "seek", "transfer")
NO_VALUE_ACTIONS = ("play", "pause", "next", "prev", "transfer")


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
    return {
        "id": track_id,
        "title": _text(value.get("title"), MAX_TRACK_TEXT, "invalid_track", "Track title"),
        "artist": _text(value.get("artist"), MAX_TRACK_TEXT, "invalid_track", "Track artist"),
    }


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
            # Exactly one live device stays active: the most recently heard.
            self._active = (
                max(self._devices.values(), key=lambda playback: playback.last_seen).id
                if self._devices
                else None
            )

    def _wait_locked(self, device_id: str, timeout: float) -> None:
        """Wait for commands to arrive; the long-poll seam.

        Wakes on a queued command, on this device's expiry (so it heartbeats
        again before another caller reaps it), or when the wait elapses. The
        caller already holds the condition; a fake clock bounds the wait and
        the condition itself still waits in real time.
        """
        playback = self._devices.get(device_id)
        if playback is None:
            return
        deadline = min(
            self.clock() + timeout, playback.last_seen + PLAYBACK_DEVICE_TTL
        )
        while True:
            current = self._devices.get(device_id)
            if current is None or current.commands:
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
                playback.name = device["name"]
                playback.kind = device["kind"]
                playback.track = track
                playback.position_ms = position_ms
                playback.playing = playing
                playback.volume = volume
                playback.last_seen = now

            # A local transport action claims the session on its next heartbeat.
            if claim or self._active is None:
                self._active = device["id"]

            if wait_seconds > 0:
                self._wait_locked(device["id"], min(wait_seconds, PLAYBACK_DEVICE_TTL))
                playback = self._devices.get(device["id"])
                if playback is None:
                    return {"active": False, "commands": []}

            commands = list(playback.commands)
            playback.commands.clear()
            return {"active": self._active == device["id"], "commands": commands}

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

            signature = (action, value, track_id, position_ms, source_track)
            if playback.commands:
                previous = playback.commands[-1]
                if (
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
