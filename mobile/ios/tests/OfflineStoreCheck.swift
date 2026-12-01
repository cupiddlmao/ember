import Foundation

@main
struct OfflineStoreCheck {
    @MainActor
    static func main() async throws {
        let manager = FileManager.default
        let root = manager.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        let directory = root.appendingPathComponent("Offline")
        defer { try? manager.removeItem(at: root) }

        let store = OfflineStore(directory: directory)
        assert(store.playlists.isEmpty)
        assert(store.pinnedTrackIDs().isEmpty)

        // Track ID gate: only 16-character local catalog IDs become file names.
        assert(OfflineStore.isTrackID("d0d0d0d0d0d0d0d0"))
        assert(!OfflineStore.isTrackID("short"))
        assert(!OfflineStore.isTrackID("../../etc/passwd"))
        assert(!OfflineStore.isTrackID("dQw4w9WgXc!"))

        func track(_ id: String) -> SharedPlaylistEntry {
            SharedPlaylistEntry(track: Track(
                id: id, title: "A", artist: "B", album: "C", durationMs: 1, artworkUrl: nil
            ))
        }
        let playlist = SharedPlaylist(
            id: "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeeeeeeee",
            name: "Test",
            revision: 3,
            createdAt: "2026-01-01T00:00:00Z",
            updatedAt: "2026-01-01T00:00:00Z",
            trackCount: 2,
            entries: [track("d0d0d0d0d0d0d0d0"), track("aaaaaaaaaaaaaaaa")],
            coverUrl: nil
        )

        // A download against an unreachable server creates the manifest and
        // leaves it incomplete; nothing on disk counts as downloaded yet.
        let unreachable = APIClient(baseURL: URL(string: "https://127.0.0.1:9/ember")!, token: "k")
        await store.download(playlist: playlist, api: unreachable)
        var state = store.state(for: playlist.id)
        assert(state?.trackIDs == ["d0d0d0d0d0d0d0d0", "aaaaaaaaaaaaaaaa"], "the manifest pins its tracks")
        assert(state?.complete == false, "no files yet, so the download is partial")
        assert(state?.revision == 3)
        assert(store.fileURL(for: "d0d0d0d0d0d0d0d0") == nil)

        // Files appearing on disk make the manifest complete after a sync.
        try Data(repeating: 7, count: 4096).write(to: directory.appendingPathComponent("d0d0d0d0d0d0d0d0.m4a"))
        try Data(repeating: 7, count: 8192).write(to: directory.appendingPathComponent("aaaaaaaaaaaaaaaa.m4a"))
        try store.updateManifest(for: playlist)
        state = store.state(for: playlist.id)
        assert(state?.complete == true, "both files exist so the manifest is complete")
        assert(store.fileURL(for: "d0d0d0d0d0d0d0d0") != nil)
        assert(store.contains("aaaaaaaaaaaaaaaa"))

        // A truncated file is not a download.
        try Data().write(to: directory.appendingPathComponent("aaaaaaaaaaaaaaaa.m4a"))
        assert(store.contains("aaaaaaaaaaaaaaaa") == false)
        try Data(repeating: 7, count: 8192).write(to: directory.appendingPathComponent("aaaaaaaaaaaaaaaa.m4a"))

        // Persistence round-trip survives a new store over the same directory.
        let reloaded = OfflineStore(directory: directory)
        assert(reloaded.state(for: playlist.id)?.trackIDs == ["d0d0d0d0d0d0d0d0", "aaaaaaaaaaaaaaaa"])
        assert(reloaded.contains("d0d0d0d0d0d0d0d0"))

        // A revision change updates the manifest and deletes unshared audio.
        let changed = SharedPlaylist(
            id: playlist.id, name: "Test", revision: 4,
            createdAt: playlist.createdAt, updatedAt: playlist.updatedAt, trackCount: 2,
            entries: [track("d0d0d0d0d0d0d0d0"), track("bbbbbbbbbbbbbbbb")],
            coverUrl: nil
        )
        try store.updateManifest(for: changed)
        let updated = store.state(for: playlist.id)
        assert(updated?.trackIDs == ["d0d0d0d0d0d0d0d0", "bbbbbbbbbbbbbbbb"])
        assert(updated?.revision == 4)
        assert(!manager.fileExists(atPath: directory.appendingPathComponent("aaaaaaaaaaaaaaaa.m4a").path),
               "unshared audio from the old revision is deleted")
        assert(manager.fileExists(atPath: directory.appendingPathComponent("d0d0d0d0d0d0d0d0.m4a").path))

        // A load that carries no entries must never wipe a manifest.
        let empty = SharedPlaylist(
            id: playlist.id, name: "Test", revision: 5,
            createdAt: playlist.createdAt, updatedAt: playlist.updatedAt, trackCount: 0,
            entries: nil,
            coverUrl: nil
        )
        try store.updateManifest(for: empty)
        assert(store.state(for: playlist.id)?.trackIDs == ["d0d0d0d0d0d0d0d0", "bbbbbbbbbbbbbbbb"],
               "an entries-less load keeps the manifest")

        // Orphaned audio (crash leftovers, races with removal) is swept when no
        // manifest pins it. A fresh store sweeps at init.
        try Data(repeating: 7, count: 2048).write(
            to: directory.appendingPathComponent("eeeeeeeeeeeeeeee.m4a")
        )
        let sweeper = OfflineStore(directory: directory)
        assert(!manager.fileExists(atPath: directory.appendingPathComponent("eeeeeeeeeeeeeeee.m4a").path),
               "a new store sweeps audio nothing pins")
        _ = sweeper

        // Audio another playlist still pins survives removing one playlist.
        // Both manifests live on one store so the pins are actually shared.
        let second = SharedPlaylist(
            id: "ffffffff-0000-4ccc-8ddd-11111111111111111",
            name: "Second", revision: 1,
            createdAt: playlist.createdAt, updatedAt: playlist.updatedAt, trackCount: 1,
            entries: [track("d0d0d0d0d0d0d0d0")],
            coverUrl: nil
        )
        await store.download(playlist: second, api: unreachable)
        assert(store.state(for: second.id)?.trackIDs == ["d0d0d0d0d0d0d0d0"])
        try store.remove(playlistID: playlist.id)
        assert(store.state(for: playlist.id) == nil)
        assert(manager.fileExists(atPath: directory.appendingPathComponent("d0d0d0d0d0d0d0d0.m4a").path),
               "shared audio survives removal")
        assert(!manager.fileExists(atPath: directory.appendingPathComponent("bbbbbbbbbbbbbbbb.m4a").path),
               "audio nothing else pins goes with the playlist")

        try store.remove(playlistID: second.id)
        assert(!manager.fileExists(atPath: directory.appendingPathComponent("d0d0d0d0d0d0d0d0.m4a").path))
        assert(store.bytesUsed() == 0)
        assert(OfflineStore.byteText(4096).contains("4"))

        // A recording missing from the local catalog is skipped, so one
        // unmatched track cannot abort a whole playlist download.
        assert(OfflineStore.isTrackFailure(
            .server(502, "That recording is missing.", "upstream_error")
        ), "a missing recording is skipped")
        assert(OfflineStore.isTrackFailure(.server(404, nil, nil)))
        assert(OfflineStore.isTrackFailure(.fileTooLarge))
        assert(OfflineStore.isTrackFailure(.invalidResponse))

        // Server-wide failures still stop the run: a bare gateway error, an
        // overloaded server, a rejected key, or a dropped connection.
        assert(!OfflineStore.isTrackFailure(.server(502, nil, nil)))
        assert(!OfflineStore.isTrackFailure(.server(503, nil, nil)))
        assert(!OfflineStore.isTrackFailure(.unauthorized))
        assert(!OfflineStore.isTrackFailure(.transport("No network connection.")))

        print("Offline store checks passed")
    }
}
