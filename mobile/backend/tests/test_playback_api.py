"""Focused tests for the in-memory playback coordinator (no network access)."""
from __future__ import annotations

import dataclasses
import http.client
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path

from mobile.backend.config import Settings
from mobile.backend.http_api import create_server
from mobile.backend.library_store import LibraryError
from mobile.backend.playback_service import (
    PLAYBACK_DEVICE_TTL,
    PlaybackCoordinator,
)

TOKEN = "test-token-that-is-long-enough-1234"
TRACK_ID = "0123456789abcdef"


class FakeClock:
    def __init__(self, now: float = 1_000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeLibrary:
    """The playback routes must never touch durable library storage."""

    def list(self):
        return {"playlists": []}

    def get(self, playlist_id):
        raise LibraryError(404, "not_found", "Unknown playlist.")

    def mutate(self, *_args):
        raise LibraryError(405, "method_not_allowed", "Unsupported library method.")


def heartbeat_body(device_id: str = "desktop-one", **overrides):
    body = {
        "device": {"id": device_id, "name": "Studio", "kind": "desktop"},
        "track": {"id": TRACK_ID, "title": "Test Song", "artist": "Test Artist"},
        "positionMs": 1234,
        "playing": True,
        "volume": 0.7,
    }
    body.update(overrides)
    return body


def command_body(action: str, target: str = "desktop-one", **overrides):
    body = {"action": action, "target": target, "value": None}
    body.update(overrides)
    return body


def expected_listening(device_id: str = "desktop-one", **overrides):
    """The mirror snapshot for a heartbeat_body device; ageMs checked apart."""
    snapshot = {
        "deviceId": device_id,
        "name": "Studio",
        "kind": "desktop",
        "track": {"id": TRACK_ID, "title": "Test Song", "artist": "Test Artist"},
        "positionMs": 1234,
        "playing": True,
        "volume": 0.7,
    }
    snapshot.update(overrides)
    return snapshot


def assert_listening(test, reply, **overrides):
    listening = reply["listening"]
    age_ms = listening.pop("ageMs")
    test.assertIsInstance(age_ms, int)
    test.assertGreaterEqual(age_ms, 0)
    test.assertEqual(listening, expected_listening(**overrides))


class PlaybackCoordinatorTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.coordinator = PlaybackCoordinator(clock=self.clock)

    def test_heartbeat_upserts_one_device_and_updates_its_state(self):
        first = self.coordinator.heartbeat(heartbeat_body())
        self.assertTrue(first["active"])
        self.assertEqual(first["commands"], [])
        assert_listening(self, first)
        self.coordinator.heartbeat(
            heartbeat_body(positionMs=5000, playing=False, volume=0.25)
        )
        devices = self.coordinator.devices()["devices"]
        self.assertEqual(len(devices), 1)
        device = devices[0]
        self.assertEqual(device["id"], "desktop-one")
        self.assertEqual(device["name"], "Studio")
        self.assertEqual(device["kind"], "desktop")
        self.assertFalse(device["playing"])
        self.assertEqual(device["positionMs"], 5000)
        self.assertEqual(device["volume"], 0.25)
        self.assertTrue(device["active"])
        self.assertEqual(device["lastSeenAgeMs"], 0)

    def test_devices_expire_after_ten_seconds_of_silence(self):
        self.coordinator.heartbeat(heartbeat_body("desktop-one"))
        self.clock.advance(PLAYBACK_DEVICE_TTL)
        self.assertEqual(len(self.coordinator.devices()["devices"]), 1)
        self.clock.advance(0.01)
        self.assertEqual(self.coordinator.devices()["devices"], [])
        # The next heartbeat starts a fresh session and becomes active.
        response = self.coordinator.heartbeat(heartbeat_body("desktop-two"))
        self.assertTrue(response["active"])

    def test_an_expired_active_device_hands_active_to_a_live_one(self):
        self.coordinator.heartbeat(heartbeat_body("desktop-one"))
        self.clock.advance(5)
        self.coordinator.heartbeat(heartbeat_body("desktop-two"))
        self.clock.advance(6)
        devices = self.coordinator.devices()["devices"]
        self.assertEqual([device["id"] for device in devices], ["desktop-two"])
        self.assertTrue(devices[0]["active"])
        self.assertEqual(sum(device["active"] for device in devices), 1)

    def test_claim_is_refused_while_the_active_device_is_playing(self):
        # Transport presses send no claim; the one claim that exists (audio
        # running on a device that lost the session) never steals from a
        # device that is itself playing.
        self.coordinator.heartbeat(heartbeat_body("desktop-one"))
        self.coordinator.heartbeat(heartbeat_body("desktop-two"))
        refused = self.coordinator.heartbeat(heartbeat_body("desktop-two", claim=True))
        self.assertFalse(refused["active"])
        active = [
            device["id"]
            for device in self.coordinator.devices()["devices"]
            if device["active"]
        ]
        self.assertEqual(active, ["desktop-one"])

    def test_claim_reclaims_the_session_while_the_active_device_is_idle(self):
        self.coordinator.heartbeat(heartbeat_body("desktop-one"))
        self.clock.advance(1)
        self.coordinator.heartbeat(heartbeat_body("desktop-one", playing=False))
        self.coordinator.heartbeat(heartbeat_body("desktop-two"))
        claimed = self.coordinator.heartbeat(heartbeat_body("desktop-two", claim=True))
        self.assertTrue(claimed["active"])
        active = [
            device["id"]
            for device in self.coordinator.devices()["devices"]
            if device["active"]
        ]
        self.assertEqual(active, ["desktop-two"])

    def test_claim_from_an_idle_device_does_not_take_the_session(self):
        self.coordinator.heartbeat(heartbeat_body("desktop-one"))
        self.clock.advance(1)
        self.coordinator.heartbeat(heartbeat_body("desktop-one", playing=False))
        idle = self.coordinator.heartbeat(
            heartbeat_body("desktop-two", playing=False, claim=True)
        )
        self.assertFalse(idle["active"])

    def test_transfer_stamps_the_source_recording_on_the_command(self):
        # "Listen here": the caller names its OWN track, but the receiver must
        # play what the source was playing, so the server stamps the source's
        # recording id on the command.
        self.coordinator.heartbeat(heartbeat_body("desktop-one"))
        self.clock.advance(1)
        self.coordinator.heartbeat(heartbeat_body("desktop-two"))
        self.coordinator.command(
            {
                "action": "transfer",
                "target": "desktop-two",
                "value": None,
                "trackId": "aaaaaaaaaaaaaaaa",
            }
        )
        command = self.coordinator.heartbeat(heartbeat_body("desktop-two"))["commands"][0]
        self.assertEqual(command["trackId"], TRACK_ID)
        self.assertEqual(command["track"]["id"], TRACK_ID)

    def test_track_summaries_may_carry_a_duration_for_mirrors(self):
        self.coordinator.heartbeat(
            heartbeat_body("desktop-one", track={
                "id": TRACK_ID,
                "title": "Test Song",
                "artist": "Test Artist",
                "durationMs": 215_000,
            })
        )
        listening = self.coordinator.heartbeat(heartbeat_body("desktop-two"))["listening"]
        self.assertEqual(listening["track"]["durationMs"], 215_000)

    def test_commands_drain_in_seq_order_only_for_their_device(self):
        self.coordinator.heartbeat(heartbeat_body("desktop-one"))
        self.coordinator.heartbeat(heartbeat_body("desktop-two"))
        for body in (
            command_body("play"),
            command_body("volume", value=0.5),
            command_body("seek", value=30_000),
        ):
            self.assertEqual(self.coordinator.command(body)["ok"], True)

        first = self.coordinator.heartbeat(heartbeat_body("desktop-one"))
        self.assertEqual([command["seq"] for command in first["commands"]], [1, 2, 3])
        self.assertEqual(
            [command["action"] for command in first["commands"]],
            ["play", "volume", "seek"],
        )
        self.assertEqual(first["commands"][1]["value"], 0.5)
        self.assertEqual(first["commands"][2]["value"], 30_000)

        self.assertEqual(self.coordinator.heartbeat(heartbeat_body("desktop-one"))["commands"], [])
        self.assertEqual(self.coordinator.heartbeat(heartbeat_body("desktop-two"))["commands"], [])

    def test_a_repeated_pending_command_replaces_instead_of_queueing(self):
        self.coordinator.heartbeat(heartbeat_body("desktop-one"))
        first = self.coordinator.command(command_body("volume", value=0.4))
        again = self.coordinator.command(command_body("volume", value=0.4))
        self.assertEqual(first["seq"], again["seq"])
        self.assertEqual(len(self.coordinator.heartbeat(heartbeat_body("desktop-one"))["commands"]), 1)

        # A different value is a genuinely new command.
        self.assertEqual(self.coordinator.command(command_body("volume", value=0.5))["seq"], 2)
        # After draining, the same command is new again rather than deduped.
        self.coordinator.heartbeat(heartbeat_body("desktop-one"))
        self.assertEqual(self.coordinator.command(command_body("volume", value=0.5))["seq"], 3)

    def test_transfer_switches_the_active_device_and_queues_its_command(self):
        self.coordinator.heartbeat(heartbeat_body("desktop-one"))
        self.coordinator.heartbeat(heartbeat_body("desktop-two"))
        self.assertFalse(self.coordinator.heartbeat(heartbeat_body("desktop-two"))["active"])

        result = self.coordinator.command(
            {
                "action": "transfer",
                "target": "desktop-two",
                "value": None,
                "trackId": TRACK_ID,
            }
        )
        self.assertTrue(result["ok"])
        response = self.coordinator.heartbeat(heartbeat_body("desktop-two"))
        self.assertTrue(response["active"])
        self.assertEqual(
            response["commands"],
            [
                {
                    "seq": 1,
                    "action": "transfer",
                    "value": None,
                    "trackId": TRACK_ID,
                    "positionMs": 1534,
                    "track": {
                        "id": TRACK_ID,
                        "title": "Test Song",
                        "artist": "Test Artist",
                    },
                }
            ],
        )
        devices = self.coordinator.devices()["devices"]
        active = [device["id"] for device in devices if device["active"]]
        self.assertEqual(active, ["desktop-two"])

    def test_transfer_hands_off_the_source_position_with_latency_compensation(self):
        self.coordinator.heartbeat(heartbeat_body("desktop-one", positionMs=61_000))
        self.coordinator.heartbeat(heartbeat_body("desktop-two", positionMs=0))
        self.coordinator.command(
            {
                "action": "transfer",
                "target": "desktop-two",
                "value": None,
                "trackId": TRACK_ID,
            }
        )
        command = self.coordinator.heartbeat(heartbeat_body("desktop-two"))["commands"][0]
        self.assertEqual(command["action"], "transfer")
        self.assertEqual(command["positionMs"], 61_300)

        # A second handoff reads the new source's own last heartbeat, so a
        # transfer never carries a stale position from the first device.
        self.coordinator.heartbeat(heartbeat_body("desktop-two", positionMs=5_000))
        self.coordinator.command(
            {
                "action": "transfer",
                "target": "desktop-one",
                "value": None,
                "trackId": TRACK_ID,
            }
        )
        command = self.coordinator.heartbeat(heartbeat_body("desktop-one"))["commands"][0]
        self.assertEqual(command["positionMs"], 5_300)

    def test_transfer_position_is_clamped_to_the_wire_contract(self):
        self.coordinator.heartbeat(heartbeat_body("desktop-one", positionMs=0))
        self.coordinator.heartbeat(heartbeat_body("desktop-two", positionMs=0))
        self.coordinator.command(
            {"action": "transfer", "target": "desktop-two", "value": None, "trackId": TRACK_ID}
        )
        command = self.coordinator.heartbeat(heartbeat_body("desktop-two"))["commands"][0]
        # Never negative, even for a source sitting at the very start.
        self.assertEqual(command["positionMs"], 300)

        # A source at the far end of the day is clamped to the same bound the
        # heartbeat and seek fields use rather than overflowing it.
        self.coordinator.heartbeat(
            heartbeat_body("desktop-two", positionMs=86_400_000)
        )
        self.coordinator.command(
            {"action": "transfer", "target": "desktop-one", "value": None, "trackId": TRACK_ID}
        )
        command = self.coordinator.heartbeat(heartbeat_body("desktop-one"))["commands"][0]
        self.assertEqual(command["positionMs"], 86_400_000)

    def test_transfer_without_a_live_source_omits_the_position(self):
        # The only device transfers to itself: there is no other playhead to
        # hand off, so the field is absent rather than zero.
        self.coordinator.heartbeat(heartbeat_body("desktop-one"))
        self.coordinator.command(
            {"action": "transfer", "target": "desktop-one", "value": None, "trackId": TRACK_ID}
        )
        command = self.coordinator.heartbeat(heartbeat_body("desktop-one"))["commands"][0]
        self.assertNotIn("positionMs", command)
        self.assertNotIn("track", command)

    def test_transfer_embeds_the_source_track_summary(self):
        source_track = {
            "id": "abcdef1234567890",
            "title": "Source Song",
            "artist": "Source Artist",
        }
        self.coordinator.heartbeat(
            heartbeat_body("desktop-one", track=source_track, positionMs=61_000)
        )
        self.coordinator.heartbeat(heartbeat_body("desktop-two", positionMs=0))
        self.coordinator.command(
            {
                "action": "transfer",
                "target": "desktop-two",
                "value": None,
                "trackId": "abcdef1234567890",
            }
        )
        command = self.coordinator.heartbeat(heartbeat_body("desktop-two"))["commands"][0]
        # The receiver can start the recording without having it queued; the
        # caller's trackId, the clamped handoff and the camelCase wire keys all
        # survive alongside the new summary.
        self.assertEqual(
            command,
            {
                "seq": 1,
                "action": "transfer",
                "value": None,
                "trackId": "abcdef1234567890",
                "positionMs": 61_300,
                "track": source_track,
            },
        )
        self.assertEqual(set(command["track"]), {"id", "title", "artist"})

    def test_transfer_without_a_source_track_omits_the_summary(self):
        # A source device that is not playing anything has no summary to hand
        # over; trackId still travels for older receivers and this one falls
        # back to its own queue.
        self.coordinator.heartbeat(heartbeat_body("desktop-one", track=None, playing=False))
        self.coordinator.heartbeat(heartbeat_body("desktop-two"))
        self.coordinator.command(
            {"action": "transfer", "target": "desktop-two", "value": None, "trackId": TRACK_ID}
        )
        command = self.coordinator.heartbeat(heartbeat_body("desktop-two"))["commands"][0]
        self.assertNotIn("track", command)
        self.assertEqual(command["trackId"], TRACK_ID)
        self.assertEqual(command["positionMs"], 1534)

    def test_unknown_device_id_shapes_and_actions_are_rejected(self):
        self.coordinator.heartbeat(heartbeat_body("desktop-one"))
        cases = [
            ({"action": "play", "target": "short", "value": None}, "invalid_target"),
            ({"action": "explode", "target": "desktop-one"}, "invalid_action"),
            ({"action": "play", "target": "desktop-one", "value": 1}, "invalid_value"),
            ({"action": "volume", "target": "desktop-one", "value": 2}, "invalid_volume"),
            ({"action": "seek", "target": "desktop-one", "value": -1}, "invalid_position"),
            ({"action": "play", "target": "desktop-one", "trackId": "short"}, "invalid_track"),
        ]
        for body, code in cases:
            with self.assertRaises(LibraryError) as caught:
                self.coordinator.command(body)
            self.assertEqual(caught.exception.code, code)
            self.assertEqual(caught.exception.status, 400)

        with self.assertRaises(LibraryError) as caught:
            self.coordinator.command(command_body("play", target="missing-device"))
        self.assertEqual((caught.exception.status, caught.exception.code), (404, "not_found"))

    def test_heartbeat_validation_rejects_out_of_range_fields(self):
        cases = [
            (heartbeat_body(device={"id": "abc", "name": "A", "kind": "desktop"}), "invalid_device"),
            (heartbeat_body(device={"id": "desktop-one", "name": "", "kind": "desktop"}), "invalid_device"),
            (heartbeat_body(device={"id": "desktop-one", "name": "A" * 101, "kind": "desktop"}), "invalid_device"),
            (heartbeat_body(device={"id": "desktop-one", "name": "A", "kind": "k" * 21}), "invalid_device"),
            (heartbeat_body(track={"id": "short", "title": "T", "artist": "A"}), "invalid_track"),
            (heartbeat_body(track={"id": TRACK_ID, "title": "", "artist": "A"}), "invalid_track"),
            (heartbeat_body(positionMs=-1), "invalid_position"),
            (heartbeat_body(positionMs=86_400_001), "invalid_position"),
            (heartbeat_body(positionMs=1.5), "invalid_position"),
            (heartbeat_body(playing="yes"), "invalid_playing"),
            (heartbeat_body(volume=1.5), "invalid_volume"),
            (heartbeat_body(volume=True), "invalid_volume"),
            (heartbeat_body(claim="yes"), "invalid_claim"),
        ]
        for body, code in cases:
            with self.assertRaises(LibraryError) as caught:
                self.coordinator.heartbeat(body)
            self.assertEqual((caught.exception.status, caught.exception.code), (400, code))
        self.assertEqual(self.coordinator.devices()["devices"], [])

    def test_a_null_track_clears_the_now_playing_state(self):
        self.coordinator.heartbeat(heartbeat_body())
        self.coordinator.heartbeat(heartbeat_body(track=None, playing=False))
        device = self.coordinator.devices()["devices"][0]
        self.assertIsNone(device["track"])
        self.assertFalse(device["playing"])

    def test_expiry_prefers_a_device_that_is_playing(self):
        self.coordinator.heartbeat(heartbeat_body("desktop-one"))
        self.clock.advance(1)
        self.coordinator.heartbeat(heartbeat_body("desktop-three"))
        self.clock.advance(1)
        self.coordinator.heartbeat(heartbeat_body("desktop-two", playing=False))
        self.clock.advance(8.9)
        self.coordinator.devices()  # purge; desktop-one (active) has expired
        active = [
            device["id"]
            for device in self.coordinator.devices()["devices"]
            if device["active"]
        ]
        self.assertEqual(active, ["desktop-three"])

    def test_play_track_queues_a_full_play_request(self):
        self.coordinator.heartbeat(heartbeat_body("desktop-one"))
        result = self.coordinator.command(
            {
                "action": "play_track",
                "target": "desktop-one",
                "tracks": [
                    {"id": TRACK_ID, "title": "One", "artist": "A"},
                    {"id": "aaaaaaaaaaaaaaaa", "title": "Two", "artist": "B"},
                ],
                "index": 1,
                "positionMs": 4_000,
            }
        )
        self.assertTrue(result["ok"])
        commands = self.coordinator.heartbeat(heartbeat_body("desktop-one"))["commands"]
        self.assertEqual(len(commands), 1)
        command = commands[0]
        self.assertEqual(command["action"], "play_track")
        self.assertEqual(command["index"], 1)
        self.assertEqual(command["positionMs"], 4_000)
        self.assertEqual(
            command["tracks"],
            [
                {"id": TRACK_ID, "title": "One", "artist": "A"},
                {"id": "aaaaaaaaaaaaaaaa", "title": "Two", "artist": "B"},
            ],
        )

    def test_a_new_play_track_replaces_a_pending_one(self):
        self.coordinator.heartbeat(heartbeat_body("desktop-one"))
        first = self.coordinator.command(
            {
                "action": "play_track",
                "target": "desktop-one",
                "tracks": [{"id": TRACK_ID, "title": "One", "artist": "A"}],
                "index": 0,
            }
        )
        second = self.coordinator.command(
            {
                "action": "play_track",
                "target": "desktop-one",
                "tracks": [{"id": "aaaaaaaaaaaaaaaa", "title": "Two", "artist": "B"}],
                "index": 0,
            }
        )
        self.assertGreater(second["seq"], first["seq"])
        commands = self.coordinator.heartbeat(heartbeat_body("desktop-one"))["commands"]
        self.assertEqual(len(commands), 1)
        self.assertEqual(commands[0]["tracks"][0]["id"], "aaaaaaaaaaaaaaaa")

    def test_play_track_validates_its_queue(self):
        self.coordinator.heartbeat(heartbeat_body("desktop-one"))
        bad_bodies = (
            {"tracks": [], "index": 0},
            {
                "tracks": [{"id": "short", "title": "One", "artist": "A"}],
                "index": 0,
            },
            {
                "tracks": [{"id": TRACK_ID, "title": "One", "artist": "A"}],
                "index": 1,
            },
            {
                "tracks": [{"id": TRACK_ID, "title": "One", "artist": "A"}],
                "index": 0,
                "positionMs": -1,
            },
            {
                "tracks": [{"id": TRACK_ID, "title": "One", "artist": "A"}],
                "index": 0,
                "value": 3,
            },
        )
        for body in bad_bodies:
            with self.assertRaises(LibraryError) as raised:
                self.coordinator.command(
                    {"action": "play_track", "target": "desktop-one", **body}
                )
            self.assertEqual(raised.exception.status, 400)
        self.assertEqual(
            self.coordinator.heartbeat(heartbeat_body("desktop-one"))["commands"], []
        )


class PlaybackLongPollTests(unittest.TestCase):
    """The heartbeat wait itself, with real wall-clock waits under one second."""

    def test_a_waiting_heartbeat_wakes_as_soon_as_a_command_is_queued(self):
        coordinator = PlaybackCoordinator()
        coordinator.heartbeat(heartbeat_body("desktop-one"))
        coordinator.heartbeat(heartbeat_body("desktop-two"))
        result = {}

        def wait():
            result["reply"] = coordinator.heartbeat(
                heartbeat_body("desktop-two"), wait_seconds=5
            )

        waiter = threading.Thread(target=wait, daemon=True)
        waiter.start()
        time.sleep(0.05)
        started = time.monotonic()
        coordinator.command(command_body("pause", target="desktop-two"))
        waiter.join(timeout=1)
        self.assertFalse(waiter.is_alive())
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertEqual(
            [command["action"] for command in result["reply"]["commands"]],
            ["pause"],
        )
        self.assertFalse(result["reply"]["active"])

    def test_a_wait_that_times_out_returns_no_commands(self):
        coordinator = PlaybackCoordinator()
        coordinator.heartbeat(heartbeat_body("desktop-one"))
        started = time.monotonic()
        reply = coordinator.heartbeat(heartbeat_body("desktop-one"), wait_seconds=0.05)
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertTrue(reply["active"])
        self.assertEqual(reply["commands"], [])
        assert_listening(self, reply)

    def test_a_waiter_wakes_when_its_device_expires(self):
        clock = FakeClock()
        coordinator = PlaybackCoordinator(clock=clock)
        coordinator.heartbeat(heartbeat_body("desktop-one"))
        result = {}

        def wait():
            result["reply"] = coordinator.heartbeat(
                heartbeat_body("desktop-one"), wait_seconds=5
            )

        waiter = threading.Thread(target=wait, daemon=True)
        waiter.start()
        time.sleep(0.05)
        clock.advance(PLAYBACK_DEVICE_TTL + 0.01)
        # Any roster read purges, and the purge wakes the held heartbeat so it
        # can register again instead of hanging until its own deadline.
        self.assertEqual(coordinator.devices()["devices"], [])
        waiter.join(timeout=1)
        self.assertFalse(waiter.is_alive())
        self.assertEqual(
            result["reply"], {"active": False, "commands": [], "listening": None}
        )

    def test_a_mirror_follower_wakes_when_the_active_device_changes(self):
        # The desktop plays; the phone long-polls as a passive controller.
        # A skip on the desktop must wake the phone's wait so its mirror
        # shows the new track immediately instead of at the timeout.
        coordinator = PlaybackCoordinator()
        coordinator.heartbeat(heartbeat_body("desktop-one"))
        result = {}

        def wait():
            result["reply"] = coordinator.heartbeat(
                heartbeat_body("desktop-two"), wait_seconds=10
            )

        waiter = threading.Thread(target=wait, daemon=True)
        waiter.start()
        time.sleep(0.05)
        started = time.monotonic()
        coordinator.heartbeat(
            heartbeat_body(
                "desktop-one",
                track={"id": "aaaaaaaaaaaaaaaa", "title": "Next", "artist": "B"},
                positionMs=0,
            )
        )
        waiter.join(timeout=2)
        self.assertFalse(waiter.is_alive())
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertEqual(
            result["reply"]["listening"]["track"]["id"], "aaaaaaaaaaaaaaaa"
        )

    def test_a_mirror_follower_is_not_woken_by_ordinary_drift(self):
        # The active device's own ~1.5 s heartbeats move its position by a
        # few seconds; that is not a change worth returning early for.
        coordinator = PlaybackCoordinator()
        coordinator.heartbeat(heartbeat_body("desktop-one"))
        result = {}

        def wait():
            result["reply"] = coordinator.heartbeat(
                heartbeat_body("desktop-two"), wait_seconds=0.3
            )

        waiter = threading.Thread(target=wait, daemon=True)
        waiter.start()
        time.sleep(0.05)
        started = time.monotonic()
        coordinator.heartbeat(heartbeat_body("desktop-one", positionMs=2_800))
        waiter.join(timeout=2)
        self.assertFalse(waiter.is_alive())
        self.assertGreaterEqual(time.monotonic() - started, 0.2)
        self.assertEqual(result["reply"]["listening"]["positionMs"], 2_800)


class PlaybackApiTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        settings = Settings(
            token=TOKEN,
            library_dir=root / "library",
            rate_limit_per_minute=1000,
        )
        self.clock = FakeClock()
        self.coordinator = PlaybackCoordinator(clock=self.clock)
        self.server = create_server(
            settings,
            address=("127.0.0.1", 0),
            lyrics=object(),
            library=FakeLibrary(),
            playback=self.coordinator,
        )
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop)
        self.port = self.server.server_address[1]

    def _stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)

    def request(self, path, token=TOKEN, method="GET", body=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        headers = {}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        if body is not None:
            body = json.dumps(body)
            headers["Content-Type"] = "application/json"
        try:
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            return response.status, response.read()
        finally:
            connection.close()

    def error_code(self, body):
        return json.loads(body)["error"]["code"]

    def test_devices_mint_public_artwork_urls_when_configured(self):
        # Rich presence images are fetched by Discord's own servers, so
        # the roster points covers at the public art alias, never at a
        # URL only the tailnet can reach.
        self.server.settings = dataclasses.replace(
            self.server.settings, public_art_base="https://art.example/art"
        )
        status, raw = self.request(
            "/v1/playback/heartbeat", method="POST", body=heartbeat_body()
        )
        self.assertEqual(status, 200)
        status, raw = self.request("/v1/playback/devices")
        self.assertEqual(status, 200)
        track = json.loads(raw)["devices"][0]["track"]
        self.assertEqual(track["artworkUrl"], f"https://art.example/art/{TRACK_ID}")

    def test_devices_omit_artwork_urls_without_a_public_art_base(self):
        status, raw = self.request(
            "/v1/playback/heartbeat", method="POST", body=heartbeat_body()
        )
        self.assertEqual(status, 200)
        status, raw = self.request("/v1/playback/devices")
        self.assertEqual(status, 200)
        track = json.loads(raw)["devices"][0]["track"]
        self.assertNotIn("artworkUrl", track)

    def test_every_playback_route_requires_the_bearer_key(self):
        for path, method, body in (
            ("/v1/playback/heartbeat", "POST", heartbeat_body()),
            ("/v1/playback/command", "POST", command_body("play")),
            ("/v1/playback/devices", "GET", None),
        ):
            status, raw = self.request(path, token=None, method=method, body=body)
            self.assertEqual(status, 401, path)
            self.assertEqual(self.error_code(raw), "unauthorized")
        self.assertEqual(self.coordinator.devices()["devices"], [])

    def test_heartbeat_lists_the_device_and_returns_its_commands(self):
        status, raw = self.request("/v1/playback/heartbeat", method="POST", body=heartbeat_body())
        self.assertEqual(status, 200)
        reply = json.loads(raw)
        self.assertTrue(reply["active"])
        self.assertEqual(reply["commands"], [])
        age_ms = reply["listening"].pop("ageMs")
        self.assertGreaterEqual(age_ms, 0)
        self.assertEqual(reply["listening"], expected_listening())

        status, raw = self.request("/v1/playback/devices")
        self.assertEqual(status, 200)
        devices = json.loads(raw)["devices"]
        self.assertEqual(len(devices), 1)
        self.assertEqual(
            set(devices[0]),
            {
                "id", "name", "kind", "playing", "track", "positionMs",
                "volume", "active", "lastSeenAgeMs",
            },
        )
        self.assertEqual(devices[0]["track"]["artist"], "Test Artist")

    def test_command_queue_is_drained_in_order_for_the_target_only(self):
        self.request("/v1/playback/heartbeat", method="POST", body=heartbeat_body("desktop-one"))
        self.request("/v1/playback/heartbeat", method="POST", body=heartbeat_body("desktop-two"))

        for body in (
            command_body("play", target="desktop-one"),
            command_body("volume", target="desktop-one", value=0.5),
            command_body("next", target="desktop-one"),
        ):
            status, raw = self.request("/v1/playback/command", method="POST", body=body)
            self.assertEqual(status, 200)
            self.assertTrue(json.loads(raw)["ok"])

        status, raw = self.request(
            "/v1/playback/heartbeat", method="POST", body=heartbeat_body("desktop-one")
        )
        commands = json.loads(raw)["commands"]
        self.assertEqual([command["seq"] for command in commands], [1, 2, 3])
        self.assertEqual([command["action"] for command in commands], ["play", "volume", "next"])

        status, raw = self.request(
            "/v1/playback/heartbeat", method="POST", body=heartbeat_body("desktop-one")
        )
        self.assertEqual(json.loads(raw)["commands"], [])

        status, raw = self.request(
            "/v1/playback/heartbeat", method="POST", body=heartbeat_body("desktop-two")
        )
        self.assertEqual(json.loads(raw)["commands"], [])

    def test_a_long_poll_heartbeat_returns_as_soon_as_a_command_arrives(self):
        self.request("/v1/playback/heartbeat", method="POST", body=heartbeat_body("desktop-one"))
        self.request("/v1/playback/heartbeat", method="POST", body=heartbeat_body("desktop-two"))
        received = {}

        def wait():
            status, raw = self.request(
                "/v1/playback/heartbeat?wait_seconds=5",
                method="POST",
                body=heartbeat_body("desktop-two"),
            )
            received["status"] = status
            received["body"] = json.loads(raw)

        waiter = threading.Thread(target=wait, daemon=True)
        waiter.start()
        time.sleep(0.1)
        started = time.monotonic()
        status, _ = self.request(
            "/v1/playback/command",
            method="POST",
            body=command_body("next", target="desktop-two"),
        )
        self.assertEqual(status, 200)
        waiter.join(timeout=2)
        self.assertFalse(waiter.is_alive())
        self.assertLess(time.monotonic() - started, 2.0)
        self.assertEqual(received["status"], 200)
        self.assertEqual(
            [command["action"] for command in received["body"]["commands"]],
            ["next"],
        )

    def test_wait_seconds_is_optional_and_bounded(self):
        status, raw = self.request(
            "/v1/playback/heartbeat?wait_seconds=0", method="POST", body=heartbeat_body()
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["commands"], [])

        for query in ("wait_seconds=26", "wait_seconds=-1", "wait_seconds=nope", "wait_seconds="):
            status, raw = self.request(
                f"/v1/playback/heartbeat?{query}",
                method="POST",
                body=heartbeat_body(),
            )
            self.assertEqual(status, 400, query)
            self.assertEqual(self.error_code(raw), "invalid_wait")

    def test_validation_failures_use_the_house_error_shape(self):
        self.request("/v1/playback/heartbeat", method="POST", body=heartbeat_body())
        cases = [
            ("/v1/playback/heartbeat", heartbeat_body(volume=2.0), "invalid_volume"),
            ("/v1/playback/heartbeat", heartbeat_body(positionMs=-5), "invalid_position"),
            ("/v1/playback/heartbeat", {"device": {"id": "tiny"}}, "invalid_device"),
            ("/v1/playback/command", command_body("play", target="short"), "invalid_target"),
            ("/v1/playback/command", command_body("rumble"), "invalid_action"),
            ("/v1/playback/command", command_body("play", value=2), "invalid_value"),
            ("/v1/playback/command", command_body("volume"), "invalid_volume"),
            ("/v1/playback/command", command_body("seek", value=86_400_001), "invalid_position"),
        ]
        for path, body, code in cases:
            status, raw = self.request(path, method="POST", body=body)
            self.assertEqual(status, 400, (path, body))
            payload = json.loads(raw)["error"]
            self.assertEqual(payload["code"], code)
            self.assertTrue(payload["message"])

        status, raw = self.request("/v1/playback/command", method="POST", body=[])
        self.assertEqual(status, 400)
        self.assertEqual(self.error_code(raw), "invalid_body")

        status, raw = self.request(
            "/v1/playback/command",
            method="POST",
            body=command_body("play", target="missing-device"),
        )
        self.assertEqual(status, 404)
        self.assertEqual(self.error_code(raw), "not_found")

    def test_exactly_one_device_is_active_and_transfer_moves_it(self):
        self.request(
            "/v1/playback/heartbeat",
            method="POST",
            body=heartbeat_body("desktop-one", device={"id": "desktop-one", "name": "Alpha", "kind": "desktop"}),
        )
        self.request(
            "/v1/playback/heartbeat",
            method="POST",
            body=heartbeat_body("desktop-two", device={"id": "desktop-two", "name": "Beta", "kind": "desktop"}),
        )
        devices = json.loads(self.request("/v1/playback/devices")[1])["devices"]
        self.assertEqual([device["id"] for device in devices], ["desktop-one", "desktop-two"])
        self.assertEqual([device["active"] for device in devices], [True, False])

        status, raw = self.request(
            "/v1/playback/command",
            method="POST",
            body={"action": "transfer", "target": "desktop-two", "value": None, "trackId": TRACK_ID},
        )
        self.assertEqual(status, 200)

        devices = json.loads(self.request("/v1/playback/devices")[1])["devices"]
        self.assertEqual([device["active"] for device in devices], [False, True])
        self.assertEqual(sum(device["active"] for device in devices), 1)

        status, raw = self.request(
            "/v1/playback/heartbeat", method="POST", body=heartbeat_body("desktop-one")
        )
        self.assertFalse(json.loads(raw)["active"])
        status, raw = self.request(
            "/v1/playback/heartbeat", method="POST", body=heartbeat_body("desktop-two")
        )
        payload = json.loads(raw)
        self.assertTrue(payload["active"])
        self.assertEqual(payload["commands"][0]["action"], "transfer")
        self.assertEqual(payload["commands"][0]["trackId"], TRACK_ID)

    def test_expired_devices_disappear_and_the_session_restarts(self):
        self.request("/v1/playback/heartbeat", method="POST", body=heartbeat_body("desktop-one"))
        self.clock.advance(PLAYBACK_DEVICE_TTL + 0.01)
        self.assertEqual(json.loads(self.request("/v1/playback/devices")[1])["devices"], [])
        status, raw = self.request(
            "/v1/playback/heartbeat", method="POST", body=heartbeat_body("desktop-two")
        )
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(raw)["active"])

    def test_playback_bodies_are_bounded_and_methods_are_enforced(self):
        oversized = heartbeat_body(device={"id": "desktop-one", "name": "N" * 9000, "kind": "desktop"})
        status, raw = self.request("/v1/playback/heartbeat", method="POST", body=oversized)
        self.assertEqual(status, 413)
        self.assertEqual(self.error_code(raw), "body_too_large")

        self.assertEqual(self.request("/v1/playback/heartbeat")[0], 405)
        self.assertEqual(self.request("/v1/playback/command")[0], 405)
        self.assertEqual(self.request("/v1/playback/devices", method="POST", body={})[0], 405)
        self.assertEqual(self.request("/v1/playback/nope")[0], 404)

    def test_devices_response_is_not_cacheable(self):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            connection.request(
                "GET", "/v1/playback/devices", headers={"Authorization": "Bearer " + TOKEN}
            )
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            self.assertEqual(response.getheader("Cache-Control"), "no-store")
            response.read()
        finally:
            connection.close()


if __name__ == "__main__":
    unittest.main()
