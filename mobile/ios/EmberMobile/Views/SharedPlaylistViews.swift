import SwiftUI

struct SharedLibraryStatus: View {
    var onRetrySuccess: (() -> Void)? = nil
    @EnvironmentObject private var library: SharedLibraryModel

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            if library.isRefreshing { ProgressView("Refreshing playlists…") }
            if !library.isOnline {
                if library.canEdit {
                    Label(library.queue.isEmpty
                        ? "Offline • edits will sync when you reconnect"
                        : "Offline • \(library.queue.count) edit\(library.queue.count == 1 ? "" : "s") will sync when you reconnect",
                        systemImage: "wifi.slash")
                        .font(.caption).foregroundStyle(EmberTheme.secondaryText)
                } else {
                    Label("Cached library • read only until refreshed", systemImage: "wifi.slash")
                        .font(.caption).foregroundStyle(EmberTheme.secondaryText)
                }
            }
            if let message = library.errorMessage {
                Text(message).font(.caption).foregroundStyle(EmberTheme.pinkSoft)
            }
            if !library.queue.isEmpty {
                Button(library.queue.count == 1 ? "Sync pending edit" : "Sync \(library.queue.count) pending edits") {
                    Task { if await library.retryPending() { onRetrySuccess?() } }
                }
                    .disabled(library.isSaving || !library.isOnline)
            }
            Button("Refresh library") { Task { await library.refresh() } }
                .disabled(library.isSaving || library.isRefreshing)
        }
    }
}

struct SharedLibrarySection: View {
    @EnvironmentObject private var library: SharedLibraryModel
    @EnvironmentObject private var offline: OfflineStore
    @Environment(\.scenePhase) private var scenePhase
    @State private var creating = false

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack {
                Text("Ember playlists").font(.title2.bold())
                Spacer()
                Button { creating = true } label: { Image(systemName: "plus") }
                    .accessibilityLabel("Create Ember playlist")
                    .disabled(!library.canEdit)
            }
            SharedLibraryStatus()
            if library.playlists.isEmpty && !library.isRefreshing {
                Text("Create a playlist, then add songs from Search. No music account needed.")
                    .foregroundStyle(EmberTheme.secondaryText)
            }
            ForEach(library.playlists) { playlist in
                NavigationLink {
                    SharedPlaylistDetailView(playlistID: playlist.id)
                } label: {
                    HStack(spacing: 12) {
                        if let cover = playlist.coverUrl {
                            ArtworkView(url: cover, size: 44, corner: 8)
                        } else {
                            Image(systemName: "music.note.list").foregroundStyle(EmberTheme.pink)
                        }
                        VStack(alignment: .leading) {
                            Text(playlist.name).font(.headline)
                            Text("\(playlist.trackCount) song\(playlist.trackCount == 1 ? "" : "s")").font(.caption)
                                .foregroundStyle(EmberTheme.secondaryText)
                        }
                        Spacer()
                        if offline.state(for: playlist.id)?.complete == true {
                            Image(systemName: "arrow.down.circle.fill")
                                .foregroundStyle(EmberTheme.pink)
                                .accessibilityLabel("Downloaded for offline play")
                        }
                        Image(systemName: "chevron.right").font(.caption)
                    }.padding(12).emberCard()
                }.buttonStyle(EmberRowPressStyle(radius: EmberTheme.cardRadius))
            }
        }
        .task {
            library.startRevisionWatch()
            await library.refresh()
        }
        .onDisappear { library.stopRevisionWatch() }
        .onChange(of: scenePhase) { _, phase in
            if phase == .active {
                library.startRevisionWatch()
                Task { await library.refresh() }
            } else {
                library.stopRevisionWatch()
            }
        }
        .sheet(isPresented: $creating) {
            PlaylistNameSheet(title: "New playlist", initialName: "") { name in
                await library.submit(.create(name: name))
            }
        }
    }
}

struct PlaylistNameSheet: View {
    @EnvironmentObject private var library: SharedLibraryModel
    @Environment(\.dismiss) private var dismiss
    let title: String
    let initialName: String
    let save: (String) async -> Bool
    @State private var name = ""
    @State private var working = false

    var body: some View {
        NavigationStack {
            Form {
                TextField("Playlist name", text: $name)
                SharedLibraryStatus(onRetrySuccess: { dismiss() })
            }
            .navigationTitle(title)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button("Cancel") { dismiss() }.disabled(working)
                }
                ToolbarItem(placement: .confirmationAction) {
                    Button("Save") {
                        working = true
                        Task {
                            let saved = await save(name.trimmingCharacters(in: .whitespacesAndNewlines))
                            working = false
                            if saved { dismiss() }
                        }
                    }.disabled(working || !library.canEdit || trimmedName.isEmpty || trimmedName.count > 120)
                }
            }
            .onAppear { name = initialName }
            .interactiveDismissDisabled(working)
        }.preferredColorScheme(.dark)
    }

    private var trimmedName: String { name.trimmingCharacters(in: .whitespacesAndNewlines) }
}

struct AddToPlaylistView: View {
    @EnvironmentObject private var library: SharedLibraryModel
    @Environment(\.dismiss) private var dismiss
    let track: Track
    @State private var working = false
    @State private var newName = ""

    var body: some View {
        NavigationStack {
            List {
                Section {
                    Text(track.title).font(.headline)
                    SharedLibraryStatus(onRetrySuccess: { dismiss() })
                }
                Section("Ember playlists") {
                    ForEach(library.playlists) { playlist in
                        Button(playlist.name) {
                            working = true
                            Task {
                                // Always fetch the current revision before adding; never append to
                                // stale cache. Offline, the cached copy is the freshest state there is.
                                let current = await library.load(playlist.id) ?? library.details[playlist.id]
                                if let current, let entries = current.entries {
                                    let saved = await library.submit(.update(current, name: current.name,
                                        entries: entries + [SharedPlaylistEntry(track: track)]))
                                    if saved { dismiss() }
                                }
                                working = false
                            }
                        }.disabled(working || !library.canEdit || playlist.trackCount >= 5000)
                    }
                }
                Section("New playlist") {
                    TextField("Name", text: $newName)
                    Button("Create and add song") {
                        working = true
                        Task {
                            let saved = await library.submit(.create(
                                name: newName.trimmingCharacters(in: .whitespacesAndNewlines),
                                entries: [SharedPlaylistEntry(track: track)]))
                            working = false
                            if saved { dismiss() }
                        }
                    }.disabled(working || !library.canEdit || newName.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty || newName.count > 120)
                }
            }
            .navigationTitle("Add to playlist")
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button("Close") { dismiss() }.disabled(working)
                }
            }
            .task { await library.refresh() }
            .interactiveDismissDisabled(working)
        }.preferredColorScheme(.dark)
    }
}

struct SharedPlaylistDetailView: View {
    @EnvironmentObject private var model: AppModel
    @EnvironmentObject private var library: SharedLibraryModel
    @EnvironmentObject private var offline: OfflineStore
    @Environment(\.dismiss) private var dismiss
    @Environment(\.scenePhase) private var scenePhase
    let playlistID: String
    @State private var renaming = false
    @State private var deleting = false
    @State private var addingTrack: Track?
    @State private var searchText = ""

    private var playlist: SharedPlaylist? { library.details[playlistID] }
    private var entries: [SharedPlaylistEntry] { playlist?.entries ?? [] }
    private var playableEntries: [SharedPlaylistEntry] { entries.filter { !$0.unavailable } }
    private var unavailableCount: Int { entries.count - playableEntries.count }
    private var isSearching: Bool { !searchText.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty }
    private var visibleEntries: [(offset: Int, element: SharedPlaylistEntry)] {
        entries.enumerated().filter { $0.element.track.matchesPlaylistSearch(searchText) }
    }
    private var editable: Bool { library.canEdit && playlist != nil && !library.loadingDetails.contains(playlistID) }

    @ViewBuilder
    private var downloadMenu: some View {
        if offline.activePlaylistID == playlistID {
            Button("Cancel download") { offline.cancelDownload() }
        } else if let api = model.client, library.isOnline, let playlist {
            if offline.state(for: playlistID) != nil {
                Button("Refresh download") {
                    Task { await offline.download(playlist: playlist, api: api) }
                }
            } else {
                Button("Download for offline") {
                    Task { await offline.download(playlist: playlist, api: api) }
                }
            }
        } else {
            Text("Connect to download")
        }
        // Removal is local-only, so it works offline too.
        Button("Remove download", role: .destructive) {
            try? offline.remove(playlistID: playlistID)
        }
        .disabled(offline.state(for: playlistID) == nil)
    }

    var body: some View {
        List {
            Section { SharedLibraryStatus() }
            Section {
                if let cover = playlist?.coverUrl {
                    HStack(spacing: 14) {
                        ArtworkView(url: cover, size: 96, corner: 12)
                        VStack(alignment: .leading, spacing: 4) {
                            Text(playlist?.name ?? "").font(.title3.bold()).lineLimit(2)
                            Text("\(playlist?.trackCount ?? 0) song\((playlist?.trackCount ?? 0) == 1 ? "" : "s")")
                                .font(.caption)
                                .foregroundStyle(EmberTheme.secondaryText)
                        }
                        Spacer()
                    }
                    .padding(.vertical, 4)
                }
                if let status = offline.statusLine(for: playlistID) {
                    Label(status, systemImage: offline.isDownloading && offline.activePlaylistID == playlistID
                        ? "arrow.down.circle" : "arrow.down.circle.fill")
                        .font(.footnote)
                        .foregroundStyle(EmberTheme.secondaryText)
                        .accessibilityLabel("Offline download status")
                }
                if let notice = offline.notice, offline.noticePlaylistID == playlistID {
                    Text(notice).font(.caption).foregroundStyle(EmberTheme.pinkSoft)
                }
                Button("Play all") { model.playAll(playableEntries.map(\.track)) }
                    .disabled(playableEntries.isEmpty)
                if unavailableCount > 0 {
                    Label(
                        "\(unavailableCount) song\(unavailableCount == 1 ? " is" : "s are") unavailable in the local catalog. It stays here until you remove it.",
                        systemImage: "exclamationmark.triangle"
                    )
                    .font(.caption)
                    .foregroundStyle(EmberTheme.pinkSoft)
                }
                if entries.isEmpty { Text("No songs yet. Add music from Search.").foregroundStyle(.secondary) }
            }
            Section("Songs") {
                if isSearching && visibleEntries.isEmpty {
                    Text("No songs match “\(searchText)”.").foregroundStyle(.secondary)
                }
                ForEach(visibleEntries, id: \.element.id) { _, entry in
                    Button {
                        guard !entry.unavailable,
                              let index = playableEntries.firstIndex(where: { $0.id == entry.id })
                        else { return }
                        model.play(tracks: playableEntries.map(\.track), startingAt: index)
                    } label: {
                        HStack(spacing: 12) {
                            ArtworkView(url: entry.track.artworkUrl, size: 44, corner: 8)
                            VStack(alignment: .leading) {
                                Text(entry.track.title).lineLimit(1)
                                Text(entry.unavailable
                                    ? "\(entry.track.artist) · Unavailable"
                                    : entry.track.artist)
                                    .font(.caption)
                                    .foregroundStyle(entry.unavailable
                                        ? EmberTheme.pinkSoft : EmberTheme.secondaryText)
                                    .lineLimit(1)
                            }
                            Spacer(minLength: 0)
                            if entry.unavailable {
                                Image(systemName: "exclamationmark.triangle")
                                    .font(.caption)
                                    .foregroundStyle(EmberTheme.pinkSoft)
                            }
                        }
                    }
                    .opacity(entry.unavailable ? 0.72 : 1)
                    .contextMenu {
                        if !entry.unavailable {
                            SongRadioButton(track: entry.track)
                            Button("Play next") { model.playNext(entry.track) }
                            Button("Add to queue") { model.addToQueue(entry.track) }
                            Button("Add to playlist") { addingTrack = entry.track }
                        }
                    }
                    .deleteDisabled(!editable)
                    .moveDisabled(!editable || isSearching)
                }
                .onDelete { offsets in
                    var updated = entries
                    let originalIndices = visibleEntries.map(\.offset)
                    updated.remove(atOffsets: IndexSet(offsets.map { originalIndices[$0] }))
                    saveEntries(updated)
                }
                .onMove { source, destination in
                    guard !isSearching else { return }
                    var updated = entries
                    updated.move(fromOffsets: source, toOffset: destination)
                    saveEntries(updated)
                }
            }
        }
        .searchable(text: $searchText, placement: .navigationBarDrawer(displayMode: .always), prompt: "Search this playlist")
        .textInputAutocapitalization(.never)
        .autocorrectionDisabled()
        .navigationTitle(playlist?.name ?? "Ember playlist")
        .toolbar {
            ToolbarItem(placement: .topBarTrailing) { EditButton().disabled(!editable) }
            ToolbarItem(placement: .topBarTrailing) {
                Menu {
                    downloadMenu
                    Divider()
                    Button("Rename") { renaming = true }.disabled(!editable)
                    Button("Delete playlist", role: .destructive) { deleting = true }.disabled(!editable)
                } label: { Image(systemName: "ellipsis.circle") }
                .accessibilityLabel("Playlist actions")
            }
        }
        .toolbar(.visible, for: .tabBar)
        .task {
            if let loaded = await library.load(playlistID) {
                try? offline.updateManifest(for: loaded)
            }
        }
        .refreshable {
            if let loaded = await library.load(playlistID) {
                try? offline.updateManifest(for: loaded)
            }
            await library.refresh()
        }
        .onChange(of: scenePhase) { _, phase in
            if phase == .active { Task { await library.load(playlistID) } }
        }
        .sheet(isPresented: $renaming) {
            PlaylistNameSheet(title: "Rename playlist", initialName: playlist?.name ?? "") { name in
                guard let playlist, let entries = playlist.entries else { return false }
                return await library.submit(.update(playlist, name: name, entries: entries))
            }
        }
        .sheet(item: $addingTrack) { track in
            AddToPlaylistView(track: track)
                .environmentObject(library)
                .environmentObject(model)
        }
        .confirmationDialog("Delete this playlist from all devices?", isPresented: $deleting, titleVisibility: .visible) {
            Button("Delete playlist", role: .destructive) {
                guard let playlist else { return }
                Task { if await library.submit(.delete(playlist)) { dismiss() } }
            }
        }
    }

    private func saveEntries(_ updated: [SharedPlaylistEntry]) {
        guard editable, let playlist else { return }
        Task { _ = await library.submit(.update(playlist, name: playlist.name, entries: updated)) }
    }
}
