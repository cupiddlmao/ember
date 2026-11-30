import Combine
import Foundation
import SwiftUI

@MainActor
final class AppModel: ObservableObject {
    enum Sheet: Equatable, Identifiable {
        case nowPlaying
        case settings
        case addToPlaylist(Track)

        var id: String {
            switch self {
            case .nowPlaying: return "nowPlaying"
            case .settings: return "settings"
            case .addToPlaylist(let track): return "addToPlaylist-\(track.id)"
            }
        }
    }

    @Published var serverURL: String
    @Published var accessKey: String
    @Published var searchText = ""
    @Published private(set) var results: [Track] = []
    @Published private(set) var isSearching = false
    @Published private(set) var isConnecting = false
    @Published private(set) var isRestoring = true
    @Published private(set) var connectionError: String?
    @Published private(set) var errorMessage: String?
    @Published private(set) var radioTrackID: String?
    @Published private(set) var preparingTrackID: String?
    @Published private(set) var preparingEntryID: UUID?
    @Published private(set) var queue = PlaybackQueue()
    @Published private(set) var savedPlaylists: [SavedPlaylist] = []
    @Published var activeSheet: Sheet?
    @Published private(set) var lastFMNeedsReauth = false

    let player = PlayerController()

    @Published private(set) var client: APIClient? = nil
    let offline = OfflineStore()
    private var radioTask: Task<Void, Never>?
    private var radioToken = UUID()
    private var searchTask: Task<Void, Never>?
    private var preparationTask: Task<Void, Never>?
    private var prefetchTask: Task<Void, Never>?
    private var playbackGate = PlaybackGate()
    private var playingEntryID: UUID?
    private var didRestore = false
    private let persistsQueue: Bool
    private var queueStateCancellable: AnyCancellable?

    private static let serverURLKey = "ember.server.url"

    init(persistsQueue: Bool = true) {
        self.persistsQueue = persistsQueue
        serverURL = UserDefaults.standard.string(forKey: Self.serverURLKey) ?? ""
        accessKey = ""
        savedPlaylists = PlaylistStore.load()
        if persistsQueue,
           let snapshot = QueueStateStore.load(),
           !snapshot.entries.isEmpty {
            // The queue comes back visible but idle: tapping play fetches the
            // current track again, from the offline copy when one exists.
            queue = PlaybackQueue(snapshot: snapshot)
        }
        if persistsQueue {
            queueStateCancellable = $queue.dropFirst().sink { [weak self] value in
                guard let self, self.persistsQueue else { return }
                QueueStateStore.save(value.snapshot)
            }
        }
        player.lastFM.client = { [weak self] in self?.client }
        player.lastFM.onReauthRequired = { [weak self] needed in
            self?.lastFMNeedsReauth = needed
        }
        player.onTrackEnded = { [weak self] in
            self?.advanceQueueAfterEnd()
        }
        player.onPlaybackFailed = { [weak self] message in
            self?.handlePlaybackFailure(message)
        }
        player.onNext = { [weak self] in
            self?.playNextTrack()
        }
        player.onPrevious = { [weak self] in
            self?.playPreviousTrack()
        }
        player.onPauseRequested = { [weak self] in
            self?.cancelPreparation()
        }
        player.isPreparingPlayback = { [weak self] in
            self?.preparingEntryID != nil
        }
        player.onResumeRequested = { [weak self] in
            guard let self, let entry = self.queue.current else { return false }
            if self.preparingEntryID != nil { return true }
            guard self.playingEntryID != entry.id || self.player.state == .failed else { return false }
            self.beginPlayback(entry)
            return true
        }
    }

    var isConnected: Bool {
        client != nil
    }

    var currentQueueEntry: QueueEntry? {
        queue.current
    }

    var isCurrentTrackLoaded: Bool {
        queue.currentID != nil && playingEntryID == queue.currentID
    }

    var isPlaybackActive: Bool {
        preparingEntryID != nil || (isCurrentTrackLoaded && (player.state == .playing || player.state == .loading))
    }

    func restoreSession() async {
        guard !didRestore else { return }
        didRestore = true
        defer { isRestoring = false }

        serverURL = UserDefaults.standard.string(forKey: Self.serverURLKey) ?? ""
        accessKey = KeychainStore.read() ?? ""
        guard !serverURL.isEmpty, !accessKey.isEmpty else { return }

        isConnecting = true
        defer { isConnecting = false }
        let api: APIClient
        do {
            let url = try normalizedServerURL(serverURL)
            api = APIClient(baseURL: url, token: accessKey)
        } catch {
            client = nil
            connectionError = "Could not reconnect to the saved server. Check Tailscale, then try again."
            return
        }
        do {
            try await api.health()
            client = api
            connectionError = nil
        } catch APIError.unauthorized {
            client = nil
            connectionError = "The server rejected the saved access key. Enter the current key from the server's .env file."
        } catch {
            // A transport failure keeps the client so downloaded playlists and
            // cached audio stay usable offline; online requests fail on their
            // own and the library reads its cached copy read-only.
            client = api
            connectionError = nil
        }
    }

    func connect() async {
        guard !isConnecting else { return }
        connectionError = nil
        errorMessage = nil
        isConnecting = true
        defer { isConnecting = false }

        let key = accessKey.trimmingCharacters(in: .whitespacesAndNewlines)
        do {
            let url = try normalizedServerURL(serverURL)
            guard !key.isEmpty else {
                throw APIError.invalidConfiguration("Enter the access key from the server's .env file.")
            }
            let api = APIClient(baseURL: url, token: key)
            try await api.health()
            try KeychainStore.save(key)
            UserDefaults.standard.set(url.absoluteString, forKey: Self.serverURLKey)
            serverURL = url.absoluteString
            accessKey = key
            client = api
            connectionError = nil
        } catch {
            connectionError = (error as? LocalizedError)?.errorDescription
                ?? "Could not connect to the server."
        }
    }

    func disconnect() {
        cancelRadio()
        searchTask?.cancel()
        searchTask = nil
        preparationTask?.cancel()
        preparationTask = nil
        prefetchTask?.cancel()
        prefetchTask = nil
        _ = playbackGate.next()
        preparingTrackID = nil
        preparingEntryID = nil
        player.stop()
        playingEntryID = nil
        queue.removeAll()
        client = nil
        results = []
        searchText = ""
        isSearching = false
        errorMessage = nil
        connectionError = nil
        lastFMNeedsReauth = false
        KeychainStore.delete()
        accessKey = ""
    }

    func lastFMConnected(reconnected: Bool = false) {
        let recovered = lastFMNeedsReauth
        lastFMNeedsReauth = false
        if recovered || reconnected { player.lastFM.refreshStatusSoon() }
    }

    func lastFMDisconnected() {
        lastFMNeedsReauth = false
        player.lastFM.discardPending()
    }

    func scheduleSearch() {
        searchTask?.cancel()
        let query = searchText.trimmingCharacters(in: .whitespacesAndNewlines)
        guard query.count >= 2 else {
            results = []
            isSearching = false
            return
        }
        isSearching = true
        searchTask = Task { [weak self] in
            try? await Task.sleep(nanoseconds: 350_000_000)
            guard !Task.isCancelled else { return }
            await self?.performSearch(query)
        }
    }

    func searchNow() {
        let query = searchText.trimmingCharacters(in: .whitespacesAndNewlines)
        guard query.count >= 2 else { return }
        searchTask?.cancel()
        searchTask = Task { await performSearch(query) }
    }

    private func cancelRadio() {
        radioToken = UUID()
        radioTask?.cancel()
        radioTask = nil
        radioTrackID = nil
    }

    func startSongRadio(_ seed: Track) {
        guard let api = client else { return }
        cancelRadio()
        let token = radioToken
        radioTrackID = seed.id
        errorMessage = nil
        radioTask = Task { [weak self] in
            do {
                let recommendations = try await api.radio(for: seed)
                guard let self, !Task.isCancelled, self.radioToken == token else { return }
                self.radioTask = nil
                self.radioTrackID = nil
                var seen: Set<String> = [seed.id]
                let related = recommendations.filter { seen.insert($0.id).inserted }
                guard !related.isEmpty else {
                    self.errorMessage = "No matching Last.fm recommendations were found. Your queue is unchanged."
                    return
                }
                self.play(tracks: [seed] + related, startingAt: 0)
            } catch {
                guard let self, !Task.isCancelled, self.radioToken == token else { return }
                self.radioTask = nil
                self.radioTrackID = nil
                self.errorMessage = "Song radio unavailable. \(error.localizedDescription) Your queue is unchanged."
            }
        }
    }

    /// Wire summaries for a queue this phone wants to play: routed to the
    /// active device when one is mirrored.
    private func trackSummaries(_ tracks: [Track]) -> [PlaybackSyncCore.TrackSummary] {
        tracks.map {
            PlaybackSyncCore.TrackSummary(
                id: $0.id, title: $0.title, artist: $0.artist, durationMs: $0.durationMs)
        }
    }

    func play(_ track: Track) {
        // Tapping a song while another device plays: that device takes it,
        // like Spotify, instead of this phone claiming the session.
        if PlaybackSyncService.shared.routeStart(tracks: trackSummaries([track]), index: 0) {
            return
        }
        guard client != nil else { return }
        let entry = queue.start(track: track)
        beginPlayback(entry)
    }

    func play(tracks: [Track], startingAt index: Int) {
        guard !tracks.isEmpty else { return }
        if PlaybackSyncService.shared.routeStart(tracks: trackSummaries(tracks), index: index) {
            return
        }
        guard client != nil else { return }
        guard let entry = queue.replace(tracks: tracks, startingAt: index) else { return }
        beginPlayback(entry)
    }

    func playAll(_ tracks: [Track]) {
        play(tracks: tracks, startingAt: 0)
    }

    func shufflePlay(_ tracks: [Track]) {
        play(tracks: tracks.shuffled(), startingAt: 0)
    }

    func playNext(_ track: Track) {
        guard client != nil else { return }
        let wasIdle = queue.currentID == nil
        let entry = queue.playNext(track)
        if wasIdle {
            beginPlayback(entry)
        } else {
            restartPrefetch()
        }
    }

    func addToQueue(_ track: Track) {
        guard client != nil else { return }
        let wasIdle = queue.currentID == nil
        let entry = queue.append(track)
        if wasIdle {
            beginPlayback(entry)
        } else {
            restartPrefetch()
        }
    }

    func playQueueEntry(_ entry: QueueEntry) {
        // Tapping a queue row while another device plays hands it this queue,
        // starting at that entry: the remote plays from there.
        if let index = queue.entries.firstIndex(where: { $0.id == entry.id }),
           PlaybackSyncService.shared.routeStart(
               tracks: trackSummaries(queue.entries.map(\.track)), index: index) {
            return
        }
        guard client != nil, let selected = queue.select(id: entry.id) else { return }
        beginPlayback(selected)
    }

    func playNextTrack() {
        // A next press commands the active device while this phone mirrors.
        if PlaybackSyncService.shared.routeTransport(.next) { return }
        guard let entry = queue.advanceAfterEnd() else { return }
        beginPlayback(entry)
    }

    func playPreviousTrack() {
        // A previous press commands the active device while this phone mirrors.
        if PlaybackSyncService.shared.routeTransport(.previous) { return }
        if isCurrentTrackLoaded, player.currentTime > 4 {
            player.seek(to: 0)
            return
        }
        guard let entry = queue.previous() else {
            player.seek(to: 0)
            return
        }
        beginPlayback(entry)
    }

    func removeUpcoming(_ entry: QueueEntry) {
        if queue.removeUpcoming(id: entry.id) {
            restartPrefetch()
        }
    }

    func moveUpcoming(_ entry: QueueEntry, offset: Int) {
        if queue.moveUpcoming(id: entry.id, offset: offset) {
            restartPrefetch()
        }
    }

    func clearUpcoming() {
        queue.clearUpcoming()
        restartPrefetch()
    }

    func addPlaylist(_ summary: PlaylistSummary) {
        let saved = SavedPlaylist(summary: summary)
        var updated = savedPlaylists.filter { $0.id != saved.id }
        updated.insert(saved, at: 0)
        updated = Array(updated.prefix(200))
        do {
            try PlaylistStore.save(updated)
            savedPlaylists = updated
        } catch {
            errorMessage = "Could not save this playlist on the iPhone."
        }
    }

    func removePlaylist(_ playlist: SavedPlaylist) {
        let updated = savedPlaylists.filter { $0.id != playlist.id }
        do {
            try PlaylistStore.save(updated)
            savedPlaylists = updated
        } catch {
            errorMessage = "Could not update the saved playlist library."
        }
    }

    func isSavedPlaylist(_ summary: PlaylistSummary) -> Bool {
        savedPlaylists.contains { $0.id == summary.id }
    }

    func previewPlaylist(url: String) async throws -> PlaylistPage {
        guard let api = client else {
            throw APIError.invalidConfiguration("Connect to your Ember server first.")
        }
        let value = url.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !value.isEmpty else {
            throw APIError.invalidConfiguration("Paste a public or unlisted YouTube Music playlist link.")
        }
        return try await api.previewPlaylist(url: value)
    }

    func playlistPage(id: String, offset: Int, limit: Int = 100) async throws -> PlaylistPage {
        guard let api = client else {
            throw APIError.invalidConfiguration("Connect to your Ember server first.")
        }
        return try await api.playlistPage(playlistID: id, offset: offset, limit: limit)
    }

    func lyrics(for track: Track) async throws -> LyricsResponse {
        guard let api = client else {
            throw APIError.invalidConfiguration("Connect to your Ember server first.")
        }
        return try await api.lyrics(for: track)
    }

    func clearError() {
        errorMessage = nil
    }

    private func beginPlayback(_ entry: QueueEntry) {
        cancelRadio()
        player.pause()
        playingEntryID = nil
        preparationTask?.cancel()
        prefetchTask?.cancel()
        prefetchTask = nil

        // Downloaded audio plays without any server round trip — even signed
        // out or with the server unreachable.
        if let offlineURL = offline.fileURL(for: entry.track.id) {
            preparingTrackID = nil
            preparingEntryID = nil
            playingEntryID = entry.id
            player.play(track: entry.track, fileURL: offlineURL)
            startPrefetch()
            return
        }

        guard let api = client else { return }
        let token = playbackGate.next()
        preparingTrackID = entry.track.id
        preparingEntryID = entry.id
        errorMessage = nil

        let protected = offline.pinnedTrackIDs()
            .union([player.track?.id, Optional(entry.track.id)].compactMap { $0 })
        preparationTask = Task { [weak self] in
            guard let self else { return }
            do {
                let fileURL = try await api.downloadAudio(
                    for: entry.track,
                    protectingTrackIDs: protected
                )
                guard !Task.isCancelled,
                      self.playbackGate.accepts(token),
                      self.queue.currentID == entry.id,
                      self.client != nil else {
                    return
                }
                self.preparingTrackID = nil
                self.preparingEntryID = nil
                self.playingEntryID = entry.id
                self.player.play(track: entry.track, fileURL: fileURL)
                self.startPrefetch()
            } catch {
                guard !Task.isCancelled,
                      self.playbackGate.accepts(token),
                      self.queue.currentID == entry.id else {
                    return
                }
                self.preparingTrackID = nil
                self.preparingEntryID = nil
                self.player.stop()
                self.playingEntryID = nil
                self.errorMessage = (error as? LocalizedError)?.errorDescription
                    ?? "Could not play this track."
            }
        }
    }

    private func cancelPreparation() {
        cancelRadio()
        guard preparingEntryID != nil else { return }
        _ = playbackGate.next()
        preparationTask?.cancel()
        preparationTask = nil
        prefetchTask?.cancel()
        prefetchTask = nil
        preparingTrackID = nil
        preparingEntryID = nil
    }

    private func advanceQueueAfterEnd() {
        guard isCurrentTrackLoaded, preparingEntryID == nil else { return }
        guard let entry = queue.advanceAfterEnd() else {
            return
        }
        beginPlayback(entry)
    }

    private func handlePlaybackFailure(_ message: String) {
        preparingTrackID = nil
        preparingEntryID = nil
        prefetchTask?.cancel()
        prefetchTask = nil
        errorMessage = message
    }

    private func restartPrefetch() {
        prefetchTask?.cancel()
        prefetchTask = nil
        if queue.current != nil {
            startPrefetch()
        }
    }

    private func startPrefetch() {
        guard let api = client, let currentIndex = queue.currentIndex else { return }
        let candidates = Array(queue.entries.dropFirst(currentIndex + 1).prefix(2))
        guard !candidates.isEmpty else { return }
        let token = playbackGate.value
        let currentID = queue.currentID
        let protected = offline.pinnedTrackIDs().union(
            Set(
                ([queue.current?.track.id] + candidates.map { Optional($0.track.id) }).compactMap { $0 }
            )
        )
        prefetchTask = Task { [weak self] in
            for candidate in candidates {
                guard let self,
                      !Task.isCancelled,
                      self.playbackGate.accepts(token),
                      self.queue.currentID == currentID,
                      self.client != nil else {
                    return
                }
                // Already-downloaded audio needs no prefetch request.
                guard self.offline.fileURL(for: candidate.track.id) == nil else { continue }
                _ = try? await api.downloadAudio(
                    for: candidate.track,
                    protectingTrackIDs: protected
                )
            }
        }
    }

    private func performSearch(_ query: String) async {
        guard let api = client else { return }
        isSearching = true
        defer {
            if currentQuery == query {
                isSearching = false
            }
        }
        do {
            let tracks = try await api.search(query)
            guard !Task.isCancelled, client != nil, currentQuery == query else { return }
            results = tracks
        } catch {
            guard !Task.isCancelled, client != nil, currentQuery == query else { return }
            errorMessage = (error as? LocalizedError)?.errorDescription
                ?? "Search failed. Try again."
        }
    }

    private var currentQuery: String {
        searchText.trimmingCharacters(in: .whitespacesAndNewlines)
    }

    private func normalizedServerURL(_ raw: String) throws -> URL {
        var trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        while trimmed.hasSuffix("/") {
            trimmed.removeLast()
        }
        guard let components = URLComponents(string: trimmed),
              components.scheme?.lowercased() == "https",
              let host = components.host,
              !host.isEmpty,
              components.user == nil,
              components.password == nil,
              components.query == nil,
              components.fragment == nil,
              let url = components.url else {
            throw APIError.invalidConfiguration(
                "Enter an HTTPS address such as https://ember.your-tailnet.ts.net/ember."
            )
        }
        return url
    }
}
