import Foundation

/// Compile and behaviour check for the iPhone playback-sync protocol core.
///
/// Compiled together with `Services/PlaybackSyncService.swift` on macOS CI.
/// The service's UIKit half is behind `#if canImport(UIKit)`, so everything
/// here runs with Foundation only: identity persistence, the heartbeat payload,
/// command parsing and draining, position/volume clamping and the device list.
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
            id: "dQw4w9WgXcQ", title: "Song", artist: "Artist")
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
        assert((body["track"] as? [String: Any])?["id"] as? String == "dQw4w9WgXcQ")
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
          {"seq":5,"action":"transfer","trackId":"dQw4w9WgXcQ","positionMs":-5},
          {"seq":6,"action":"next"},
          {"seq":6,"action":"previous"},
          {"seq":7,"action":"transfer","trackId":"dQw4w9WgXcQ","positionMs":1500,
           "track":{"id":"dQw4w9WgXcQ","title":"Relayed Song","artist":"Relayed Artist"}}
        ]}
        """#
        let reply = PlaybackSyncCore.parseHeartbeat(Data(replyJSON.utf8))
        assert(reply?.active == true)
        assert(reply?.commands.map(\.seq) == [1, 2, 3, 5, 6, 7])
        assert(reply?.commands[0].command == .pause)
        assert(reply?.commands[1].command == .volume(1))
        assert(reply?.commands[2].command == .seek(61_000))
        assert(reply?.commands[3].command == .transfer(
            trackID: "dQw4w9WgXcQ", track: nil, positionMs: 0))
        let repeatedSeq = reply?.commands[4].command
        assert(repeatedSeq == .next || repeatedSeq == .previous)
        // The newer command carries the source track summary so a receiver
        // without the recording queued can start it.
        assert(reply?.commands[5].command == .transfer(
            trackID: "dQw4w9WgXcQ",
            track: PlaybackSyncCore.TrackSummary(
                id: "dQw4w9WgXcQ", title: "Relayed Song", artist: "Relayed Artist"),
            positionMs: 1_500))
        assert(PlaybackSyncCore.parseHeartbeat(Data(#"{"active":true}"#.utf8)) == nil)

        assert(PlaybackSyncCore.command(from: ["action": "play"]) == .play)
        assert(PlaybackSyncCore.command(from: ["action": "prev"]) == .previous)
        assert(PlaybackSyncCore.command(from: ["action": "seek", "value": 900]) == .seek(900))
        assert(PlaybackSyncCore.command(from: ["action": "seek", "value": "9"]) == nil)
        assert(PlaybackSyncCore.command(from: ["action": "volume", "value": -2]) == .volume(0))
        let legacyTransfer = PlaybackSyncCore.command(
            from: ["action": "transfer", "trackId": "dQw4w9WgXcQ"])
        assert(legacyTransfer == .transfer(
            trackID: "dQw4w9WgXcQ", track: nil, positionMs: nil))
        let badTransfer = PlaybackSyncCore.command(
            from: ["action": "transfer", "trackId": "short", "positionMs": 900])
        assert(badTransfer == .transfer(trackID: nil, track: nil, positionMs: 900))

        // A well-formed summary parses into the transfer command.
        let summarizedTransfer = PlaybackSyncCore.command(from: [
            "action": "transfer",
            "trackId": "dQw4w9WgXcQ",
            "positionMs": 1500,
            "track": ["id": "dQw4w9WgXcQ", "title": "Song", "artist": "Artist"]
        ])
        assert(summarizedTransfer == .transfer(
            trackID: "dQw4w9WgXcQ",
            track: PlaybackSyncCore.TrackSummary(
                id: "dQw4w9WgXcQ", title: "Song", artist: "Artist"),
            positionMs: 1_500))

        // A malformed or incomplete summary is ignored without losing the
        // command itself.
        let badSummary = PlaybackSyncCore.command(from: [
            "action": "transfer", "trackId": "dQw4w9WgXcQ",
            "track": ["id": "short", "title": "Song", "artist": "Artist"]
        ])
        assert(badSummary == .transfer(
            trackID: "dQw4w9WgXcQ", track: nil, positionMs: nil))
        let blankSummary = PlaybackSyncCore.command(from: [
            "action": "transfer", "trackId": "dQw4w9WgXcQ",
            "track": ["id": "dQw4w9WgXcQ", "title": "  ", "artist": "Artist"]
        ])
        assert(blankSummary == .transfer(
            trackID: "dQw4w9WgXcQ", track: nil, positionMs: nil))
        let scalarSummary = PlaybackSyncCore.command(from: [
            "action": "transfer", "trackId": "dQw4w9WgXcQ", "track": "not-an-object"
        ])
        assert(scalarSummary == .transfer(
            trackID: "dQw4w9WgXcQ", track: nil, positionMs: nil))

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

        print("Playback sync: stable device identity, heartbeat payload, seq draining, transfer summaries, position clamping and device list passed")
    }
}
