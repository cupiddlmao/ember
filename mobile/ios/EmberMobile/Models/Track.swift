import Foundation

struct Track: Identifiable, Codable, Equatable {
    let id: String
    let title: String
    let artist: String
    let album: String
    let durationMs: Int
    let artworkUrl: URL?
    var gainDb: Double? = nil
    var peak: Double? = nil

    var duration: Double {
        max(0, Double(durationMs) / 1000)
    }

    /// The linear normalization this recording carries (ReplayGain 2.0),
    /// capped by its own peak so a positive gain can never clip it.
    /// AVPlayer's volume tops out at 1, so a quiet recording is lifted at
    /// most to unity; loud recordings are pulled all the way down.
    var gainMultiplier: Double {
        guard let gainDb else { return 1 }
        var multiplier = min(4, pow(10, gainDb / 20))
        if let peak, peak > 0 {
            multiplier = min(multiplier, 1 / peak)
        }
        return multiplier
    }

    var durationText: String {
        Track.format(duration)
    }

    func matchesPlaylistSearch(_ query: String) -> Bool {
        let needle = query.trimmingCharacters(in: .whitespacesAndNewlines)
        return needle.isEmpty || [title, artist, album].contains {
            $0.range(of: needle, options: [.caseInsensitive, .diacriticInsensitive]) != nil
        }
    }

    static func format(_ seconds: Double) -> String {
        guard seconds.isFinite, seconds >= 0 else { return "0:00" }
        let total = Int(seconds.rounded(.down))
        return String(format: "%d:%02d", total / 60, total % 60)
    }
}

struct SearchResponse: Decodable {
    let tracks: [Track]
}

struct APIErrorBody: Decodable {
    struct Detail: Decodable {
        let code: String
        let message: String
    }

    let error: Detail
}

struct LyricsWord: Decodable, Equatable {
    let text: String
    let startMs: Int?
    let endMs: Int?

    var start: Double? { startMs.map { Double($0) / 1000 } }
    var end: Double? { endMs.map { Double($0) / 1000 } }
}

struct LyricsLine: Decodable, Equatable {
    let text: String
    let startMs: Int?
    let endMs: Int?
    let words: [LyricsWord]

    var start: Double? { startMs.map { Double($0) / 1000 } }
    var end: Double? { endMs.map { Double($0) / 1000 } }
    var isTimed: Bool { startMs != nil }
}

struct LyricsResponse: Decodable {
    let trackId: String
    let source: String
    let kind: String
    let lines: [LyricsLine]
    let message: String?
}

struct SharedPlaylistEntry: Codable, Identifiable, Equatable {
    let id: String
    let track: Track
    /// An older provider entry the local catalog could not match. It stays in
    /// the playlist so the user can see and remove it, but it is never queued.
    let unavailable: Bool

    private enum CodingKeys: String, CodingKey { case id, track, unavailable }

    init(track: Track, unavailable: Bool = false) {
        id = UUID().uuidString.lowercased()
        self.track = track
        self.unavailable = unavailable
    }

    init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        id = try container.decode(String.self, forKey: .id)
        track = try container.decode(Track.self, forKey: .track)
        unavailable = try container.decodeIfPresent(Bool.self, forKey: .unavailable) ?? false
    }

    func encode(to encoder: Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encode(id, forKey: .id)
        try container.encode(track, forKey: .track)
        if unavailable { try container.encode(true, forKey: .unavailable) }
    }
}

struct SharedPlaylist: Codable, Identifiable, Equatable {
    let id: String
    let name: String
    let revision: Int
    let createdAt: String
    let updatedAt: String
    let trackCount: Int
    let entries: [SharedPlaylistEntry]?
    /// The playlist's own chosen picture, minted by the server when it
    /// has one; the recordings' collage is the client-side fallback.
    let coverUrl: URL?
}

struct SharedPlaylistList: Decodable {
    let playlists: [SharedPlaylist]
}

struct LibraryRevision: Decodable {
    let revision: String
}

struct LibraryReceipt: Decodable {
    let id: String
    let revision: Int
    let deleted: Bool
}

struct LibraryMutation: Codable {
    enum Operation: String, Codable { case create, update, delete }
    let operation: Operation
    let playlistID: String
    let body: Body

    struct Body: Codable {
        let requestId: String
        let id: String?
        let expectedRevision: Int?
        let name: String?
        let entries: [SharedPlaylistEntry]?
    }

    static func create(name: String, entries: [SharedPlaylistEntry] = []) -> Self {
        let id = UUID().uuidString.lowercased()
        return Self(operation: .create, playlistID: id,
                    body: Body(requestId: UUID().uuidString.lowercased(), id: id,
                               expectedRevision: nil, name: name, entries: entries))
    }

    static func update(_ playlist: SharedPlaylist, name: String, entries: [SharedPlaylistEntry]) -> Self {
        Self(operation: .update, playlistID: playlist.id,
             body: Body(requestId: UUID().uuidString.lowercased(), id: nil,
                        expectedRevision: playlist.revision, name: name, entries: entries))
    }

    static func delete(_ playlist: SharedPlaylist) -> Self {
        Self(operation: .delete, playlistID: playlist.id,
             body: Body(requestId: UUID().uuidString.lowercased(), id: nil,
                        expectedRevision: playlist.revision, name: nil, entries: nil))
    }
}
