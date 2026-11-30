import Foundation

/// Compile and behaviour check for the iPhone playback-sync protocol core.
///
/// Compiled together with `Services/PlaybackSyncService.swift` on macOS CI.
/// The service's UIKit half is behind `#if canImport(UIKit)`, so everything
/// here runs with Foundation only: identity persistence, the heartbeat payload,
/// command parsing and draining, transport routing shapes, `play_track` queues,
/// mirror snapshots, position/volume clamping and the device list.
@main
struct PlaybackSyncCheck {
    @MainActor
    static func main() {
        // A stable client-chosen id survives relaunches and repairs bad data.
        let defaults = UserDefaults(suiteName: "PlaybackSyncCheck")!
        defaults.removePersistentDomain(forName: "PlaybackSyncCheck")
        let first = PlaybackSyncCore.loadIdentity(defaults: defaults)
        let second = PlaybackSyncCore.loadIdentity(defaults: defaults)
        assert(first.id == second.id)
        assert(PlaybackSyncCore.validDeviceID(first.id))
        assert(UUID(uuidString: first.id) != nil)
        defaults.set("bad id!", forKey: PlaybackSyncCore.deviceIDKey)
        let repaired = PlaybackSyncCore.loadIdentity(defaults: defaults)
        assert(repaired.id != "bad id!" && PlaybackSyncCore.validDeviceID(repaired.id))
        defaults.set("desktop-one", forKey: PlaybackSyncCore.deviceIDKey)
        assert(PlaybackSyncCore.loadIdentity(defaults: defaults).id == "desktop-one")

        assert(PlaybackSyncCore.clampPosition(-50) == 0)
        assert(PlaybackSyncCore.clampPosition(86_400_001) == 86_400_000)
        assert(PlaybackSyncCore.clampVolume(-1) == 0)
        assert(PlaybackSyncCore.clampVolume(2) == 1)
        assert(PlaybackSyncCore.clampVolume(.nan) == 0)

        // The heartbeat payload matches the desktop/backend wire shape.
        let identity = PlaybackSyncCore.DeviceIdentity(id: "iphone-1", name: "Noah's iPhone")
        let track = PlaybackSyncCore.TrackSummary(
            id: "d0d0d0d0d0d0d0d0", title: "Song", artist: "Artist")
        let body = PlaybackSyncCore.heartbeatBody(
            identity: identity, track: track, positionMs: -1,
            playing: true, volume: 4, claim: true)
        let device = body["device"] as? [String: Any]
        assert(device?["id"] as? String == "iphone-1")
        assert(device?["kind"] as? String == "iphone")
        assert(device?["name"] as? String == "Noah's iPhone")
        assert(body["positionMs"] as? Int == 0)
        assert(body["playing"] as? Bool == true)
        assert(body["volume"] as? Double == 1)
        assert(body["claim"] as? Bool == true)
        assert((body["track"] as? [String: Any])?["id"] as? String == "d0d0d0d0d0d0d0d0")
        // The recording length travels when known: mirrors build their seek
        // bar from it.
        let durationed = PlaybackSyncCore.TrackSummary(
            id: "d0d0d0d0d0d0d0d0", title: "Song", artist: "Artist", durationMs: 212_000)
        let durationedBody = PlaybackSyncCore.heartbeatBody(
            identity: identity, track: durationed, positionMs: 0,
            playing: true, volume: 1, claim: false)
        assert((durationedBody["track"] as? [String: Any])?["durationMs"] as? Int == 212_000)
        assert((body["track"] as? [String: Any])?["durationMs"] == nil)
        let idle = PlaybackSyncCore.heartbeatBody(
            identity: identity, track: nil, positionMs: 1234,
            playing: false, volume: 0.25, claim: false)
        assert(idle["track"] is NSNull)
        assert(idle["positionMs"] as? Int == 1234)
        assert(idle["volume"] as? Double == 0.25)

        // Commands are applied in seq order, unknown actions are skipped and a
        // repeated seq inside one drained batch runs once.
        let replyJSON = #"""
        {"active":true,"commands":[
          {"seq":3,"action":"seek","value":61000},
          {"seq":1,"action":"pause"},
          {"seq":2,"action":"volume","value":2.5},
          {"seq":4,"action":"definitely-not-real"},
          {"seq":5,"action":"transfer","trackId":"d0d0d0d0d0d0d0d0","positionMs":-5},
          {"seq":6,"action":"next"},
          {"seq":6,"action":"previous"},
          {"seq":7,"action":"transfer","trackId":"d0d0d0d0d0d0d0d0","positionMs":1500,
           "track":{"id":"d0d0d0d0d0d0d0d0","title":"Relayed Song","artist":"Relayed Artist"}}
        ]}
        """#
        let reply = PlaybackSyncCore.parseHeartbeat(Data(replyJSON.utf8))
        assert(reply?.active == true)
        assert(reply?.commands.map(\.seq) == [1, 2, 3, 5, 6, 7])
        assert(reply?.commands[0].command == .pause)
        assert(reply?.commands[1].command == .volume(1))
        assert(reply?.commands[2].command == .seek(61_000))
        assert(reply?.commands[3].command == .transfer(
            trackID: "d0d0d0d0d0d0d0d0", track: nil, positionMs: 0))
        let repeatedSeq = reply?.commands[4].command
        assert(repeatedSeq == .next || repeatedSeq == .previous)
        // The newer command carries the source track summary so a receiver
        // without the recording queued can start it.
        assert(reply?.commands[5].command == .transfer(
            trackID: "d0d0d0d0d0d0d0d0",
            track: PlaybackSyncCore.TrackSummary(
                id: "d0d0d0d0d0d0d0d0", title: "Relayed Song", artist: "Relayed Artist"),
            positionMs: 1_500))
        assert(PlaybackSyncCore.parseHeartbeat(Data(#"{"active":true}"#.utf8)) == nil)

        assert(PlaybackSyncCore.command(from: ["action": "play"]) == .play)
        assert(PlaybackSyncCore.command(from: ["action": "prev"]) == .previous)
        assert(PlaybackSyncCore.command(from: ["action": "seek", "value": 900]) == .seek(900))
        assert(PlaybackSyncCore.command(from: ["action": "seek", "value": "9"]) == nil)
        assert(PlaybackSyncCore.command(from: ["action": "volume", "value": -2]) == .volume(0))
        let legacyTransfer = PlaybackSyncCore.command(
            from: ["action": "transfer", "trackId": "d0d0d0d0d0d0d0d0"])
        assert(legacyTransfer == .transfer(
            trackID: "d0d0d0d0d0d0d0d0", track: nil, positionMs: nil))
        let badTransfer = PlaybackSyncCore.command(
            from: ["action": "transfer", "trackId": "short", "positionMs": 900])
        assert(badTransfer == .transfer(trackID: nil, track: nil, positionMs: 900))

        // A well-formed summary parses into the transfer command.
        let summarizedTransfer = PlaybackSyncCore.command(from: [
            "action": "transfer",
            "trackId": "d0d0d0d0d0d0d0d0",
            "positionMs": 1500,
            "track": ["id": "d0d0d0d0d0d0d0d0", "title": "Song", "artist": "Artist"]
        ])
        assert(summarizedTransfer == .transfer(
            trackID: "d0d0d0d0d0d0d0d0",
            track: PlaybackSyncCore.TrackSummary(
                id: "d0d0d0d0d0d0d0d0", title: "Song", artist: "Artist"),
            positionMs: 1_500))

        // A malformed or incomplete summary is ignored without losing the
        // command itself.
        let badSummary = PlaybackSyncCore.command(from: [
            "action": "transfer", "trackId": "d0d0d0d0d0d0d0d0",
            "track": ["id": "short", "title": "Song", "artist": "Artist"]
        ])
        assert(badSummary == .transfer(
            trackID: "d0d0d0d0d0d0d0d0", track: nil, positionMs: nil))
        let blankSummary = PlaybackSyncCore.command(from: [
            "action": "transfer", "trackId": "d0d0d0d0d0d0d0d0",
            "track": ["id": "d0d0d0d0d0d0d0d0", "title": "  ", "artist": "Artist"]
        ])
        assert(blankSummary == .transfer(
            trackID: "d0d0d0d0d0d0d0d0", track: nil, positionMs: nil))
        let scalarSummary = PlaybackSyncCore.command(from: [
            "action": "transfer", "trackId": "d0d0d0d0d0d0d0d0", "track": "not-an-object"
        ])
        assert(scalarSummary == .transfer(
            trackID: "d0d0d0d0d0d0d0d0", track: nil, positionMs: nil))

        let devicesJSON = #"""
        {"devices":[
          {"id":"desktop-one","name":"Noah's PC","kind":"desktop","playing":false,
           "active":true,"track":{"title":"Song"}},
          {"id":"!","name":"Bad","kind":"desktop","playing":false,"active":false}
        ]}
        """#
        let devices = PlaybackSyncCore.parseDevices(Data(devicesJSON.utf8))
        assert(devices?.count == 1)
        assert(devices?.first?.name == "Noah's PC")
        assert(devices?.first?.active == true)
        assert(devices?.first?.trackTitle == "Song")
        assert(PlaybackSyncCore.parseDevices(Data(#"{}"#.utf8)) == nil)

        // Transport presses map onto the wire: a toggle becomes the press the
        // remote's state calls for, and nothing claims the session.
        assert(PlaybackSyncCore.TransportAction.toggle.wireAction(remotePlaying: true)?
                .action == "pause")
        assert(PlaybackSyncCore.TransportAction.toggle.wireAction(remotePlaying: false)?
                .action == "play")
        assert(PlaybackSyncCore.TransportAction.play.wireAction(remotePlaying: true)?
                .action == "play")
        assert(PlaybackSyncCore.TransportAction.next.wireAction(remotePlaying: true)?
                .action == "next")
        assert(PlaybackSyncCore.TransportAction.previous.wireAction(remotePlaying: false)?
                .action == "prev")
        assert(PlaybackSyncCore.TransportAction.seek(61_500).wireAction(remotePlaying: true)?
                .value == 61_500)
        assert(PlaybackSyncCore.claimRecovery(playing: true, active: false))
        assert(!PlaybackSyncCore.claimRecovery(playing: true, active: true))
        assert(!PlaybackSyncCore.claimRecovery(playing: false, active: false))
        assert(!PlaybackSyncCore.claimRecovery(playing: false, active: true))

        // A play_track command carries the queue and its index; a bad queue
        // (empty, oversized entry-less) is never sent.
        let playTrackBody = PlaybackSyncCore.playTrackBody(
            target: "desktop-one",
            tracks: [durationed, PlaybackSyncCore.TrackSummary(
                id: "abc1234567890abc", title: "Other", artist: "Artist")],
            index: 1)
        assert(playTrackBody?["action"] as? String == "play_track")
        assert(playTrackBody?["target"] as? String == "desktop-one")
        assert(playTrackBody?["index"] as? Int == 1)
        assert((playTrackBody?["tracks"] as? [[String: Any]])?.count == 2)
        assert((playTrackBody?["tracks"] as? [[String: Any]])?[0]["durationMs"] as? Int == 212_000)
        assert((playTrackBody?["positionMs"] as? NSNull) != nil)
        assert(PlaybackSyncCore.playTrackBody(
            target: "desktop-one", tracks: [durationed], index: 3) == nil)
        assert(PlaybackSyncCore.playTrackBody(
            target: "desktop-one", tracks: [], index: 0) == nil)

        // A play_track wire row parses into the command, including the queue.
        let playTrackCommand = PlaybackSyncCore.command(from: [
            "action": "play_track",
            "index": 1,
            "positionMs": 4_000,
            "tracks": [
                ["id": "d0d0d0d0d0d0d0d0", "title": "One", "artist": "A", "durationMs": 100],
                ["id": "abc1234567890abc", "title": "Two", "artist": "B"]
            ]
        ])
        assert(playTrackCommand == .playTrack(
            tracks: [
                PlaybackSyncCore.TrackSummary(
                    id: "d0d0d0d0d0d0d0d0", title: "One", artist: "A", durationMs: 100),
                PlaybackSyncCore.TrackSummary(id: "abc1234567890abc", title: "Two", artist: "B")
            ],
            index: 1,
            positionMs: 4_000))
        // A malformed row or a bad index degrades the whole command: a
        // receiver must not silently drop a recording the sender ordered.
        assert(PlaybackSyncCore.command(from: [
            "action": "play_track", "index": 0,
            "tracks": [["id": "short", "title": "One", "artist": "A"]]
        ]) == nil)
        assert(PlaybackSyncCore.command(from: [
            "action": "play_track", "index": 2,
            "tracks": [["id": "d0d0d0d0d0d0d0d0", "title": "One", "artist": "A"]]
        ]) == nil)

        // The mirror snapshot: a playing remote drifts forward by the reply's
        // staleness and the time since it arrived; a paused one stands still
        // however stale its last report is.
        let listeningJSON = #"""
        {"active":false,"commands":[],"listening":{
          "deviceId":"desktop-one","name":"Noah's PC","kind":"desktop",
          "track":{"id":"d0d0d0d0d0d0d0d0","title":"Song","artist":"Artist","durationMs":212000},
          "positionMs":30000,"playing":true,"volume":0.4,"ageMs":1500}}
        """#
        let mirrorReply = PlaybackSyncCore.parseHeartbeat(Data(listeningJSON.utf8))
        assert(mirrorReply?.active == false)
        let mirror = mirrorReply?.listening
        assert(mirror?.deviceID == "desktop-one")
        assert(mirror?.name == "Noah's PC")
        assert(mirror?.kind == "desktop")
        assert(mirror?.playing == true)
        assert(mirror?.volume == 0.4)
        assert(mirror?.track == PlaybackSyncCore.TrackSummary(
            id: "d0d0d0d0d0d0d0d0", title: "Song", artist: "Artist", durationMs: 212_000))
        assert(mirror?.position(elapsedMs: 500) == 32_000)
        let pausedMirror = PlaybackSyncCore.ListeningSnapshot(
            deviceID: "desktop-one", name: "Noah's PC", kind: "desktop", track: nil,
            positionMs: 30_000, playing: false, volume: 0.4, ageMs: 9_000)
        assert(pausedMirror.position(elapsedMs: 5_000) == 30_000)
        // A malformed summary degrades the mirror to no track, not no mirror.
        let noTrackJSON = #"""
        {"active":false,"commands":[],"listening":{
          "deviceId":"desktop-one","name":"Noah's PC",
          "track":{"id":"short","title":"Song","artist":"Artist"},
          "positionMs":30000,"playing":false}}
        """#
        let noTrack = PlaybackSyncCore.parseHeartbeat(Data(noTrackJSON.utf8))?.listening
        assert(noTrack?.deviceID == "desktop-one")
        assert(noTrack?.track == nil)
        assert(PlaybackSyncCore.parseHeartbeat(
            Data(#"{"active":true,"commands":[]}"#.utf8))?.listening == nil)

        print("Playback sync: stable device identity, heartbeat payload, seq draining, transfer summaries, transport routing, play_track queues, mirror snapshots, position clamping and device list passed")
    }
}
