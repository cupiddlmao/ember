import Combine
import Foundation
#if canImport(UIKit)
import UIKit
#endif

/// The parts of the Ember playback protocol that are pure data.
///
/// Kept free of UIKit, AVFoundation and app types so the macOS compile check
/// can exercise parsing, clamping, identity persistence and the heartbeat
/// payload without a running app. Wire keys are camelCase, matching the
/// backend and the desktop client.
enum PlaybackSyncCore {
    static let deviceKind = "iphone"
    static let maxPositionMs = 86_400_000
    static let longPollWaitSeconds = 20
    static let maxPlayTracks = 2_000
    static let deviceIDKey = "ember.playback.device.id"

    struct DeviceIdentity: Equatable {
        let id: String
        let name: String
    }

    struct TrackSummary: Equatable {
        let id: String
        let title: String
        let artist: String
        /// Recording length when the sender knows it: mirrors build a real
        /// seek bar from it. Older summaries omit it.
        let durationMs: Int?

        init(id: String, title: String, artist: String, durationMs: Int? = nil) {
            self.id = id
            self.title = title
            self.artist = artist
            self.durationMs = durationMs
        }
    }

    struct Snapshot: Equatable {
        let track: TrackSummary?
        let positionMs: Int
        let playing: Bool
        let volume: Double
        let claim: Bool
    }

    enum Command: Equatable {
        case play
        case pause
        case next
        case previous
        case seek(Int)
        case volume(Double)
        /// `track` is the source device's summary: a receiver that never had
        /// the recording queued needs it to start playback. Older servers
        /// omit it, and the case then behaves exactly as it always did.
        case transfer(trackID: String?, track: TrackSummary?, positionMs: Int?)
        /// The queue a local play would have started, delivered to the active
        /// device instead (Spotify's "play on the other device"). `positionMs`
        /// starts the remote playhead mid-track like a transfer does.
        case playTrack(tracks: [TrackSummary], index: Int, positionMs: Int)
    }

    struct QueuedCommand: Equatable {
        let seq: Int
        let command: Command
    }

    struct DeviceRow: Identifiable, Equatable {
        let id: String
        let name: String
        let kind: String
        let playing: Bool
        let active: Bool
        let trackTitle: String?
    }

    /// The active device's live state, sent on every heartbeat reply so a
    /// controller can mirror what another device plays.
    struct ListeningSnapshot: Equatable {
        let deviceID: String
        let name: String
        let kind: String
        let track: TrackSummary?
        let positionMs: Int
        let playing: Bool
        let volume: Double
        /// Milliseconds since that device's last heartbeat when the reply was
        /// built; a playing mirror advances by it before ticking on locally.
        let ageMs: Int

        /// The mirrored playhead, ticking locally between heartbeat replies.
        ///
        /// `elapsedMs` is the time since the reply arrived. A stopped remote
        /// stands still however stale its last report is; a playing one drifts.
        func position(elapsedMs: Int) -> Int {
            let drift = playing ? max(ageMs, 0) + max(elapsedMs, 0) : 0
            return min(max(positionMs, 0) + drift, PlaybackSyncCore.maxPositionMs)
        }
    }

    /// A transport press: what the user meant, before choosing the device.
    enum TransportAction: Equatable {
        case play
        case pause
        case toggle
        case next
        case previous
        case seek(Int)

        /// The wire action for this press against a device in `remotePlaying`
        /// state: a toggle becomes the press that device's state calls for.
        func wireAction(remotePlaying: Bool) -> (action: String, value: Int?)? {
            switch self {
            case .play:
                return ("play", nil)
            case .pause:
                return ("pause", nil)
            case .toggle:
                return remotePlaying ? ("pause", nil) : ("play", nil)
            case .next:
                return ("next", nil)
            case .previous:
                return ("prev", nil)
            case .seek(let ms):
                return ("seek", clampPosition(ms))
            }
        }
    }

    // -- identity -------------------------------------------------------

    /// A stable client-chosen id: a UUID string fits the backend's 8-64
    /// letter/digit/dot/colon/underscore/hyphen contract on every platform.
    static func validDeviceID(_ value: String) -> Bool {
        let allowed = Set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._:-")
        return (8...64).contains(value.count) && value.allSatisfy { allowed.contains($0) }
    }

    static func loadIdentity(defaults: UserDefaults = .standard) -> DeviceIdentity {
        let stored = defaults.string(forKey: deviceIDKey)
        let id: String
        if let stored, validDeviceID(stored) {
            id = stored
        } else {
            id = UUID().uuidString
            defaults.set(id, forKey: deviceIDKey)
        }
        return DeviceIdentity(id: id, name: deviceName())
    }

    static func sanitizeName(_ value: String) -> String {
        String(value
            .trimmingCharacters(in: .whitespacesAndNewlines)
            .filter { !$0.isNewline && !$0.isControlCharacter }
            .prefix(100))
        .trimmingCharacters(in: .whitespacesAndNewlines)
    }

    static func deviceName() -> String {
        #if canImport(UIKit)
        let raw = UIDevice.current.name
        #else
        let raw = Host.current().localizedName ?? ""
        #endif
        let name = sanitizeName(raw)
        return name.isEmpty ? "Ember iPhone" : name
    }

    // -- numeric contract ----------------------------------------------

    static func clampPosition(_ positionMs: Int) -> Int {
        min(max(positionMs, 0), maxPositionMs)
    }

    static func clampVolume(_ volume: Double) -> Double {
        guard volume.isFinite else { return 0 }
        return min(max(volume, 0), 1)
    }

    static func validTrackID(_ value: String) -> Bool {
        value.count == 11 && value.allSatisfy { $0.isASCII && ($0.isLetter || $0.isNumber || $0 == "_" || $0 == "-") }
    }

    // -- heartbeat ------------------------------------------------------

    static func heartbeatBody(
        identity: DeviceIdentity,
        track: TrackSummary?,
        positionMs: Int,
        playing: Bool,
        volume: Double,
        claim: Bool
    ) -> [String: Any] {
        let trackValue: Any
        if let track, validTrackID(track.id) {
            trackValue = trackRow(track)
        } else {
            trackValue = NSNull()
        }
        return [
            "device": ["id": identity.id, "name": identity.name, "kind": deviceKind],
            "track": trackValue,
            "positionMs": clampPosition(positionMs),
            "playing": playing,
            "volume": clampVolume(volume),
            "claim": claim
        ]
    }

    /// Builds the POST body for one transport command to the active device.
    static func commandBody(action: String, target: String, value: Any?) -> [String: Any] {
        [
            "action": action,
            "target": target,
            "value": value ?? NSNull(),
            "trackId": NSNull()
        ]
    }

    /// Builds the POST body for a `play_track` command: the queue a local play
    /// would have started, delivered to the active device instead. Nil when
    /// that queue cannot be sent (empty, oversized, or without that entry).
    static func playTrackBody(
        target: String,
        tracks: [TrackSummary],
        index: Int,
        positionMs: Int? = nil
    ) -> [String: Any]? {
        guard !tracks.isEmpty, tracks.count <= maxPlayTracks,
              tracks.indices.contains(index) else {
            return nil
        }
        return [
            "action": "play_track",
            "target": target,
            "tracks": tracks.map { trackRow($0) },
            "index": index,
            "positionMs": positionMs.map { clampPosition($0) as Any } ?? NSNull()
        ]
    }

    /// Transport presses never claim. Only a device that plays while another
    /// one holds the session claims — recovery — and the server honours it
    /// only while the holder is idle.
    static func claimRecovery(playing: Bool, active: Bool) -> Bool {
        playing && !active
    }

    // -- replies --------------------------------------------------------

    /// Parses one heartbeat reply. An unknown action or malformed row is
    /// skipped so a newer server cannot wedge an older client; seq order is
    /// restored and a repeated seq within one drained batch is dropped.
    static func parseHeartbeat(_ data: Data) -> (active: Bool, commands: [QueuedCommand], listening: ListeningSnapshot?)? {
        guard let object = try? JSONSerialization.jsonObject(with: data),
              let reply = object as? [String: Any],
              let active = reply["active"] as? Bool,
              let rows = reply["commands"] as? [[String: Any]] else {
            return nil
        }
        return (active, queuedCommands(from: rows), listeningSnapshot(from: reply["listening"]))
    }

    /// The active device's live state from a heartbeat reply. A missing or
    /// malformed row just means nothing to mirror; a malformed track summary
    /// degrades the mirror to no track rather than no mirror.
    static func listeningSnapshot(from value: Any?) -> ListeningSnapshot? {
        guard let row = value as? [String: Any],
              let deviceID = row["deviceId"] as? String, validDeviceID(deviceID),
              let name = summaryText(row["name"]),
              let positionMs = row["positionMs"] as? Int,
              let playing = row["playing"] as? Bool else {
            return nil
        }
        let kind = summaryText(row["kind"]) ?? "device"
        let volume = (row["volume"] as? Double)
            ?? (row["volume"] as? Int).map { Double($0) } ?? 1
        let ageMs = (row["ageMs"] as? Int)
            ?? (row["ageMs"] as? Double).map { Int($0) } ?? 0
        return ListeningSnapshot(
            deviceID: deviceID,
            name: name,
            kind: kind,
            track: trackSummary(from: row["track"]),
            positionMs: clampPosition(positionMs),
            playing: playing,
            volume: clampVolume(volume),
            ageMs: max(ageMs, 0)
        )
    }

    static func queuedCommands(from rows: [[String: Any]]) -> [QueuedCommand] {
        var parsed: [(seq: Int, command: Command)] = []
        for row in rows {
            guard let seq = row["seq"] as? Int, seq > 0,
                  let command = command(from: row) else { continue }
            parsed.append((seq, command))
        }
        parsed.sort { $0.seq < $1.seq }
        var drained: [QueuedCommand] = []
        var latest = 0
        for (seq, command) in parsed where seq > latest {
            latest = seq
            drained.append(QueuedCommand(seq: seq, command: command))
        }
        return drained
    }

    static func command(from row: [String: Any]) -> Command? {
        guard let action = row["action"] as? String else { return nil }
        let trackID = (row["trackId"] as? String).flatMap { validTrackID($0) ? $0 : nil }
        switch action {
        case "play":
            return .play
        case "pause":
            return .pause
        case "next":
            return .next
        case "prev":
            return .previous
        case "seek":
            guard let value = row["value"] as? Int else { return nil }
            return .seek(clampPosition(value))
        case "volume":
            // A JSON number arrives as NSNumber, but an integer volume
            // (for example exactly 1) is a Swift Int once re-boxed, so accept
            // both rather than dropping the command.
            let value = (row["value"] as? Double) ?? (row["value"] as? Int).map(Double.init)
            guard let value else { return nil }
            return .volume(clampVolume(value))
        case "transfer":
            let position = (row["positionMs"] as? Int).map(clampPosition)
            return .transfer(
                trackID: trackID,
                track: trackSummary(from: row["track"]),
                positionMs: position
            )
        case "play_track":
            guard let rows = row["tracks"] as? [[String: Any]] else { return nil }
            let tracks = rows.compactMap { trackSummary(from: $0) }
            // A malformed row degrades the whole queue: a receiver must not
            // silently drop a recording the sender ordered.
            guard !tracks.isEmpty, tracks.count <= maxPlayTracks,
                  tracks.count == rows.count,
                  let index = row["index"] as? Int,
                  tracks.indices.contains(index) else {
                return nil
            }
            let position = (row["positionMs"] as? Int).map(clampPosition) ?? 0
            return .playTrack(tracks: tracks, index: index, positionMs: position)
        default:
            return nil
        }
    }

    /// The wire row for one recording: its duration travels when known so a
    /// mirror can build a real seek bar.
    static func trackRow(_ track: TrackSummary) -> [String: Any] {
        var row: [String: Any] = [
            "id": track.id, "title": track.title, "artist": track.artist
        ]
        if let durationMs = track.durationMs, durationMs > 0 {
            row["durationMs"] = clampPosition(durationMs)
        }
        return row
    }

    /// A summary row from a transfer command, a `play_track` queue or the
    /// mirror snapshot. A malformed or incomplete summary is ignored: its
    /// command still applies with the older fallback.
    static func trackSummary(from value: Any?) -> TrackSummary? {
        guard let row = value as? [String: Any],
              let id = row["id"] as? String, validTrackID(id),
              let title = summaryText(row["title"]),
              let artist = summaryText(row["artist"]) else { return nil }
        let raw = (row["durationMs"] as? Int)
            ?? (row["durationMs"] as? Double).map { Int($0) }
        return TrackSummary(
            id: id,
            title: title,
            artist: artist,
            durationMs: raw.flatMap { $0 > 0 ? clampPosition($0) : nil }
        )
    }

    static func summaryText(_ value: Any?) -> String? {
        guard let text = value as? String else { return nil }
        let cleaned = String(text
            .filter { !$0.isNewline && !$0.isControlCharacter }
            .prefix(300))
            .trimmingCharacters(in: .whitespacesAndNewlines)
        return cleaned.isEmpty ? nil : cleaned
    }

    static func parseDevices(_ data: Data) -> [DeviceRow]? {
        guard let object = try? JSONSerialization.jsonObject(with: data),
              let reply = object as? [String: Any],
              let rows = reply["devices"] as? [[String: Any]] else {
            return nil
        }
        return rows.compactMap { row in
            guard let id = row["id"] as? String, validDeviceID(id) else { return nil }
            let name = sanitizeName(row["name"] as? String ?? "Ember device")
            let kind = sanitizeName(row["kind"] as? String ?? "device")
            return DeviceRow(
                id: id,
                name: name.isEmpty ? "Ember device" : name,
                kind: kind.isEmpty ? "device" : kind,
                playing: row["playing"] as? Bool ?? false,
                active: row["active"] as? Bool ?? false,
                trackTitle: (row["track"] as? [String: Any])?["title"] as? String
            )
        }
    }
}

private extension Character {
    var isControlCharacter: Bool {
        unicodeScalars.allSatisfy { CharacterSet.controlCharacters.contains($0) }
    }
}

/// The iPhone's side of Ember playback sync.
///
/// One long-poll heartbeat drives both presence and control: the server holds
/// the reply for up to 20 s and returns commands as soon as another device
/// sends one. Requests use the same server URL and access key as the shared
/// library (through the closures `start` installs), so there is no second
/// connection configuration. Command application runs on the main actor via
/// the player/model closures the Now Playing screen installs.
///
/// Like Spotify Connect, transport presses command the active device and
/// never claim the session: only an explicit transfer in the device sheet
/// moves playback. Starting playback while another device is active plays on
/// that device, and `claim` exists purely for recovery — a device that plays
/// while inactive reclaims only when the holder goes idle.
@MainActor
final class PlaybackSyncService: ObservableObject {
    static let shared = PlaybackSyncService()

    @Published private(set) var devices: [PlaybackSyncCore.DeviceRow] = []
    @Published private(set) var isRefreshingDevices = false
    @Published private(set) var errorMessage: String?
    @Published private(set) var active = false
    /// The active device's session while this phone only controls it.
    @Published private(set) var listening: PlaybackSyncCore.ListeningSnapshot?

    private(set) var identity: PlaybackSyncCore.DeviceIdentity
    private let session: URLSession
    private var baseURLProvider: (() -> URL?)?
    private var tokenProvider: (() -> String)?
    private var snapshotProvider: (() -> PlaybackSyncCore.Snapshot)?
    private var commandHandler: ((PlaybackSyncCore.Command) -> Void)?
    private var loopTask: Task<Void, Never>?
    private var requestTask: Task<(Data, URLResponse), Error>?
    private var isForeground = true
    private var volume: Double = 1.0
    private var cancellables: Set<AnyCancellable> = []
    private var lifecycleObservers: [NSObjectProtocol] = []
    private var pendingTransferSeek: (trackID: String, positionMs: Int)?
    private var listeningReceivedAt = Date.distantPast
    /// True while sync commands are being applied: their presses are echoes
    /// of another device's decision and must never route back out.
    private var isApplyingCommand = false

    var otherDevices: [PlaybackSyncCore.DeviceRow] {
        devices.filter { $0.id != identity.id }
    }

    private init() {
        identity = PlaybackSyncCore.loadIdentity()
        let configuration = URLSessionConfiguration.ephemeral
        configuration.timeoutIntervalForRequest = 30
        configuration.timeoutIntervalForResource = 60
        configuration.requestCachePolicy = .reloadIgnoringLocalCacheData
        configuration.httpCookieStorage = nil
        configuration.urlCache = nil
        configuration.waitsForConnectivity = false
        session = URLSession(configuration: configuration)
    }

    // -- remote control -------------------------------------------------

    /// The active device's session while this phone is only controlling it:
    /// nil while this phone plays (or nothing plays anywhere).
    var mirror: PlaybackSyncCore.ListeningSnapshot? {
        active ? nil : listening
    }

    /// The mirrored playhead in ms, ticking locally between heartbeat replies.
    func mirrorPosition(now: Date = Date()) -> Int? {
        guard let mirror else { return nil }
        let elapsed = Int(max(now.timeIntervalSince(listeningReceivedAt), 0) * 1000)
        return mirror.position(elapsedMs: elapsed)
    }

    /// Routes a transport press to the active device while one is mirrored,
    /// leaving the local player alone. Returns false when this device plays
    /// locally — including while applying a sync command, which never routes
    /// back out — so the caller performs the press here instead. Transport
    /// presses never claim the session; only explicit transfers move it.
    @discardableResult
    func routeTransport(_ action: PlaybackSyncCore.TransportAction) -> Bool {
        guard !isApplyingCommand,
              let mirror,
              let wire = action.wireAction(remotePlaying: mirror.playing) else {
            return false
        }
        sendCommand(PlaybackSyncCore.commandBody(
            action: wire.action, target: mirror.deviceID, value: wire.value
        ))
        return true
    }

    /// Routes the start of playback to the active device while one is
    /// mirrored: that device takes this queue, like Spotify's play. Returns
    /// false when the queue starts here.
    @discardableResult
    func routeStart(tracks: [PlaybackSyncCore.TrackSummary], index: Int) -> Bool {
        guard !isApplyingCommand,
              let mirror,
              let body = PlaybackSyncCore.playTrackBody(
                  target: mirror.deviceID, tracks: tracks, index: index
              ) else {
            return false
        }
        sendCommand(body)
        return true
    }

    /// Posts one command to the active device. Failures surface in the
    /// device sheet; success needs no fanfare because the mirror shows it.
    private func sendCommand(_ body: [String: Any]) {
        guard let baseURL = baseURLProvider?(),
              let token = tokenProvider?(), !token.isEmpty else {
            errorMessage = "Connect to your Ember server first."
            return
        }
        Task { [weak self] in
            guard let self else { return }
            do {
                let request = try self.authorizedRequest(
                    url: self.endpoint(baseURL, "v1", "playback", "command"),
                    token: token,
                    body: body
                )
                let (_, response) = try await self.session.data(for: request)
                guard let http = response as? HTTPURLResponse,
                      (200..<300).contains(http.statusCode) else {
                    self.errorMessage = "The command did not reach the active device."
                    return
                }
            } catch {
                self.errorMessage = "The command did not reach the active device."
            }
        }
    }

    // -- networking -----------------------------------------------------

    private func endpoint(_ baseURL: URL, _ components: String...) -> URL {
        components.reduce(baseURL) { partial, component in
            partial.appendingPathComponent(component)
        }
    }

    private func authorizedRequest(url: URL, token: String, method: String = "POST",
                                   body: Any? = nil, timeout: TimeInterval = 30) throws -> URLRequest {
        var request = URLRequest(url: url)
        request.httpMethod = method
        request.timeoutInterval = timeout
        request.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        request.setValue("application/json", forHTTPHeaderField: "Accept")
        if let body {
            request.setValue("application/json", forHTTPHeaderField: "Content-Type")
            request.httpBody = try JSONSerialization.data(withJSONObject: body)
        }
        return request
    }

    private func runLoop() async {
        while !Task.isCancelled {
            guard isForeground else {
                try? await Task.sleep(nanoseconds: 500_000_000)
                continue
            }
            guard let baseURL = baseURLProvider?(),
                  let token = tokenProvider?(), !token.isEmpty,
                  let snapshot = snapshotProvider?() else {
                // Not connected yet (or signed out): wait for the shared
                // library's configuration to come up.
                try? await Task.sleep(nanoseconds: 2_000_000_000)
                continue
            }
            let started = Date()
            do {
                let (data, response) = try await performHeartbeat(
                    baseURL: baseURL, token: token, snapshot: snapshot
                )
                guard let http = response as? HTTPURLResponse, http.statusCode == 200,
                      let reply = PlaybackSyncCore.parseHeartbeat(data) else {
                    errorMessage = "Playback sync returned an unexpected reply."
                    try? await Task.sleep(nanoseconds: 1_500_000_000)
                    continue
                }
                active = reply.active
                listening = reply.active ? nil : reply.listening
                listeningReceivedAt = Date()
                errorMessage = nil
                if !reply.commands.isEmpty {
                    // Applied commands are another device's decisions; their
                    // presses must never route back out as fresh ones.
                    isApplyingCommand = true
                    for queued in reply.commands {
                        commandHandler?(queued.command)
                    }
                    isApplyingCommand = false
                }
                // A server without long polls answers immediately; keep the
                // old plain cadence instead of spinning.
                if Date().timeIntervalSince(started) < 1.0 {
                    try? await Task.sleep(nanoseconds: 1_500_000_000)
                }
            } catch is CancellationError {
                continue
            } catch let error as URLError where error.code == .cancelled {
                continue
            } catch {
                // A failed long poll must not make every control wait 20 s:
                // fall back to plain polling until a reply succeeds again.
                try? await Task.sleep(nanoseconds: 1_500_000_000)
            }
        }
    }

    private func performHeartbeat(
        baseURL: URL, token: String, snapshot: PlaybackSyncCore.Snapshot
    ) async throws -> (Data, URLResponse) {
        var components = URLComponents(
            url: endpoint(baseURL, "v1", "playback", "heartbeat"),
            resolvingAgainstBaseURL: false
        )
        components?.queryItems = [
            URLQueryItem(name: "wait_seconds", value: String(PlaybackSyncCore.longPollWaitSeconds))
        ]
        guard let url = components?.url else { throw URLError(.badURL) }
        let body = PlaybackSyncCore.heartbeatBody(
            identity: PlaybackSyncCore.DeviceIdentity(
                id: identity.id, name: PlaybackSyncCore.deviceName()
            ),
            track: snapshot.track,
            positionMs: snapshot.positionMs,
            playing: snapshot.playing,
            volume: snapshot.volume,
            claim: snapshot.claim
        )
        let request = try authorizedRequest(url: url, token: token, body: body)
        let task = Task { try await session.data(for: request) }
        requestTask = task
        defer { requestTask = nil }
        return try await task.value
    }

    /// One last heartbeat on the way to the background so the roster stops
    /// offering a phone that is no longer listening.
    private func sendFinalHeartbeat() async {
        guard let baseURL = baseURLProvider?(),
              let token = tokenProvider?(), !token.isEmpty,
              let snapshot = snapshotProvider?() else { return }
        var components = URLComponents(
            url: endpoint(baseURL, "v1", "playback", "heartbeat"),
            resolvingAgainstBaseURL: false
        )
        components?.queryItems = [URLQueryItem(name: "wait_seconds", value: "0")]
        guard let url = components?.url else { return }
        let body = PlaybackSyncCore.heartbeatBody(
            identity: identity,
            track: snapshot.track,
            positionMs: snapshot.positionMs,
            playing: false,
            volume: snapshot.volume,
            claim: false
        )
        guard let request = try? authorizedRequest(
            url: url, token: token, body: body, timeout: 5
        ) else { return }
        _ = try? await session.data(for: request)
    }

    func refreshDevices() async {
        guard !isRefreshingDevices else { return }
        guard let baseURL = baseURLProvider?(),
              let token = tokenProvider?(), !token.isEmpty else {
            devices = []
            return
        }
        isRefreshingDevices = true
        defer { isRefreshingDevices = false }
        do {
            let url = endpoint(baseURL, "v1", "playback", "devices")
            let request = try authorizedRequest(
                url: url, token: token, method: "GET", timeout: 10
            )
            let (data, response) = try await session.data(for: request)
            guard let http = response as? HTTPURLResponse, http.statusCode == 200,
                  let rows = PlaybackSyncCore.parseDevices(data) else {
                errorMessage = "Could not load the device list."
                return
            }
            devices = rows
            errorMessage = nil
        } catch {
            devices = []
            errorMessage = "Could not load the device list."
        }
    }

    /// Hands the session to another device — or takes it here, "listen here".
    /// The server carries the source's track and position across, so the
    /// target keeps playing where the source left off. This is the only way
    /// to move the session; transport presses never do.
    func transfer(to deviceID: String) async {
        guard let baseURL = baseURLProvider?(),
              let token = tokenProvider?(), !token.isEmpty else { return }
        let here = deviceID == identity.id
        var trackValue: Any = NSNull()
        if let trackID = snapshotProvider?().track?.id {
            trackValue = trackID
        }
        let body: [String: Any] = [
            "action": "transfer",
            "target": deviceID,
            "value": NSNull(),
            "trackId": trackValue
        ]
        do {
            let request = try authorizedRequest(
                url: endpoint(baseURL, "v1", "playback", "command"),
                token: token,
                body: body
            )
            let (data, response) = try await session.data(for: request)
            guard let http = response as? HTTPURLResponse, http.statusCode == 200 else {
                errorMessage = "Could not transfer playback."
                return
            }
            _ = data
            errorMessage = nil
            if here {
                // Taking the session here: stop mirroring at once instead of
                // waiting for the next heartbeat. The server's queued
                // transfer command starts the source's track momentarily.
                active = true
                listening = nil
            } else {
                // The source device goes quiet after handing off, like
                // Spotify.
                active = false
                commandHandler?(.pause)
            }
        } catch {
            errorMessage = "Could not transfer playback."
        }
    }
}

#if canImport(UIKit)
extension PlaybackSyncService {
    /// Installs the live player, album queue and existing server configuration.
    /// Safe to call on every Now Playing appearance; only the first call starts
    /// the loop.
    func start(model: AppModel, player: PlayerController) {
        guard loopTask == nil else { return }
        baseURLProvider = { [weak model] in
            model?.client?.baseURL ?? URL(string: model?.serverURL ?? "")
        }
        tokenProvider = { [weak model] in model?.accessKey ?? "" }
        snapshotProvider = { [weak self, weak player] in
            guard let self, let player else {
                return PlaybackSyncCore.Snapshot(
                    track: nil, positionMs: 0, playing: false, volume: 1, claim: false
                )
            }
            let track: PlaybackSyncCore.TrackSummary?
            if let loaded = player.track, PlaybackSyncCore.validTrackID(loaded.id) {
                track = PlaybackSyncCore.TrackSummary(
                    id: loaded.id, title: loaded.title, artist: loaded.artist,
                    durationMs: loaded.durationMs)
            } else {
                track = nil
            }
            let playing = player.state == .playing
            let positionMs = player.currentTime.isFinite
                ? Int((max(0, player.currentTime) * 1000).rounded()) : 0
            return PlaybackSyncCore.Snapshot(
                track: track,
                positionMs: PlaybackSyncCore.clampPosition(positionMs),
                playing: playing,
                volume: self.volume,
                claim: PlaybackSyncCore.claimRecovery(playing: playing, active: self.active)
            )
        }
        commandHandler = { [weak self, weak model, weak player] command in
            self?.apply(command, model: model, player: player)
        }
        observePlayback(player)
        observeLifecycle()
        loopTask = Task { [weak self] in
            await self?.runLoop()
        }
    }

    private func apply(_ command: PlaybackSyncCore.Command,
                       model: AppModel?, player: PlayerController?) {
        guard let player else { return }
        switch command {
        case .play:
            player.resume()
        case .pause:
            player.pause()
        case .next:
            model?.playNextTrack()
        case .previous:
            model?.playPreviousTrack()
        case .seek(let positionMs):
            player.seekLocally(to: Double(positionMs) / 1000)
        case .volume(let position):
            volume = position
            player.setVolume(position)
        case .playTrack(let tracks, let index, let positionMs):
            // Another device chose what plays next: this phone takes its
            // queue, exactly as if the play had started here.
            let list = tracks.map {
                Track(id: $0.id, title: $0.title, artist: $0.artist,
                      album: "", durationMs: $0.durationMs ?? 0, artworkUrl: nil)
            }
            model?.play(tracks: list, startingAt: index)
            if positionMs > 0, list.indices.contains(index) {
                pendingTransferSeek = (list[index].id, positionMs)
            }
        case .transfer(let trackID, let summary, let positionMs):
            if let trackID, player.track?.id != trackID {
                if let entry = model?.queue.entries.first(where: { $0.track.id == trackID }) {
                    model?.playQueueEntry(entry)
                    if let positionMs {
                        pendingTransferSeek = (trackID, positionMs)
                    }
                } else if let summary, summary.id == trackID, let model {
                    // This device never had the recording queued, so the
                    // command summary is the only copy of its metadata. Start
                    // it the way a search result does; the handoff seek waits
                    // for the resolved player exactly like the queue path.
                    model.play(Track(
                        id: summary.id,
                        title: summary.title,
                        artist: summary.artist,
                        album: "",
                        durationMs: summary.durationMs ?? 0,
                        artworkUrl: nil
                    ))
                    if let positionMs {
                        pendingTransferSeek = (trackID, positionMs)
                    }
                } else if let positionMs {
                    player.seekLocally(to: Double(positionMs) / 1000)
                }
            } else if let positionMs {
                player.seekLocally(to: Double(positionMs) / 1000)
            }
            if player.state != .playing {
                player.resume()
            }
        }
    }

    private func observePlayback(_ player: PlayerController) {
        player.$state
            .dropFirst()
            .sink { [weak self, weak player] state in
                Task { @MainActor [weak self] in
                    guard let self, let player else { return }
                    if let pending = self.pendingTransferSeek,
                       player.track?.id == pending.trackID,
                       state != .loading {
                        self.pendingTransferSeek = nil
                        // A handoff resume point: local, never routed back
                        // out to whoever just handed playback over.
                        player.seekLocally(to: Double(pending.positionMs) / 1000)
                    }
                }
            }
            .store(in: &cancellables)
    }

    private func observeLifecycle() {
        guard lifecycleObservers.isEmpty else { return }
        let center = NotificationCenter.default
        lifecycleObservers.append(center.addObserver(
            forName: UIApplication.didEnterBackgroundNotification, object: nil, queue: .main
        ) { [weak self] _ in
            Task { @MainActor [weak self] in
                guard let self else { return }
                self.isForeground = false
                self.requestTask?.cancel()
                await self.sendFinalHeartbeat()
            }
        })
        for name in [UIApplication.willEnterForegroundNotification,
                     UIApplication.didBecomeActiveNotification] {
            lifecycleObservers.append(center.addObserver(
                forName: name, object: nil, queue: .main
            ) { [weak self] _ in
                Task { @MainActor [weak self] in
                    self?.isForeground = true
                }
            })
        }
    }
}
#endif

