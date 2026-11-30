import SwiftUI

struct NowPlayingView: View {
    @ObservedObject var player: PlayerController
    @EnvironmentObject private var model: AppModel
    @Environment(\.dismiss) private var dismiss
    @ObservedObject private var sync = PlaybackSyncService.shared

    @State private var isScrubbing = false
    @State private var scrubTime: Double = 0
    @State private var showingQueue = false
    @State private var showingDevices = false
    @State private var lyricsTrack: Track?

    var body: some View {
        ZStack {
            EmberTheme.backgroundGradient.ignoresSafeArea()

            VStack(spacing: 0) {
                topBar
                Spacer(minLength: 8)

                if sync.mirror != nil {
                    // Another device plays: mirror it and command it.
                    MirrorNowPlaying(sync: sync, model: model, player: player)
                } else if let track = model.queue.current?.track {
                    artwork(track)
                    details(track)
                    progress
                    controls
                } else {
                    VStack(spacing: 12) {
                        Image(systemName: "music.note")
                            .font(.system(size: 38, weight: .light))
                            .foregroundStyle(EmberTheme.faintText)
                        Text("Nothing playing")
                            .font(.system(size: 17, weight: .medium))
                            .foregroundStyle(EmberTheme.secondaryText)
                    }
                }

                Spacer(minLength: 10)
                footer
            }
            .padding(.horizontal, 26)
        }
        .presentationDetents([.large])
        .presentationDragIndicator(.visible)
        .preferredColorScheme(.dark)
        .task {
            sync.start(model: model, player: player)
        }
        .sheet(isPresented: $showingQueue) {
            QueueView()
                .environmentObject(model)
        }
        .sheet(isPresented: $showingDevices) {
            PlaybackDevicesSheet(sync: sync)
                .presentationDetents([.medium])
                .presentationDragIndicator(.visible)
                .preferredColorScheme(.dark)
        }
        .sheet(item: $lyricsTrack) { track in
            LyricsView(track: track, player: player)
                .environmentObject(model)
                .presentationDetents([.large])
                .presentationDragIndicator(.visible)
        }
    }

    private var topBar: some View {
        HStack {
            Text("NOW PLAYING")
                .font(.system(size: 11, weight: .bold))
                .tracking(2.2)
                .foregroundStyle(EmberTheme.faintText)
            Spacer()
            HStack(spacing: 8) {
                Menu {
                    if let track = model.queue.current?.track {
                        SongRadioButton(track: track)
                    }
                } label: {
                    Image(systemName: "ellipsis.circle")
                        .font(.system(size: 22))
                        .frame(width: 34, height: 34)
                        .foregroundStyle(EmberTheme.pink)
                }
                .accessibilityLabel("Song options")
                .disabled(model.queue.current == nil)
                Button {
                    // Nested sheets are unreliable on iOS 26: close now
                    // playing first, then present add-to-playlist from the root.
                    guard let track = model.queue.current?.track else { return }
                    dismiss()
                    Task { @MainActor in
                        try? await Task.sleep(nanoseconds: 450_000_000)
                        model.activeSheet = .addToPlaylist(track)
                    }
                } label: {
                    Image(systemName: "plus.circle")
                        .font(.system(size: 22))
                        .frame(width: 34, height: 34)
                        .foregroundStyle(EmberTheme.pink)
                }
                .accessibilityLabel("Add to playlist")
                .disabled(model.queue.current == nil)

                Button {
                    showingDevices = true
                } label: {
                    Image(systemName: "airplayaudio")
                        .font(.system(size: 14, weight: .semibold))
                        .foregroundStyle(.white)
                        .frame(width: 34, height: 34)
                        .background(Color.white.opacity(0.08))
                        .clipShape(Circle())
                }
                .buttonStyle(.plain)
                .accessibilityLabel("Listen on another device")

                Button {
                    lyricsTrack = model.queue.current?.track
                } label: {
                    Image(systemName: "quote.bubble.fill")
                        .font(.system(size: 14, weight: .semibold))
                        .foregroundStyle(.white)
                        .frame(width: 34, height: 34)
                        .background(Color.white.opacity(0.08))
                        .clipShape(Circle())
                }
                .buttonStyle(.plain)
                .accessibilityLabel("Lyrics")
                .disabled(!model.isCurrentTrackLoaded)

                Button {
                    showingQueue = true
                } label: {
                    Image(systemName: "list.bullet")
                        .font(.system(size: 14, weight: .semibold))
                        .foregroundStyle(.white)
                        .frame(width: 34, height: 34)
                        .background(Color.white.opacity(0.08))
                        .clipShape(Circle())
                }
                .buttonStyle(.plain)
                .accessibilityLabel("Queue")

                Button {
                    dismiss()
                } label: {
                    Image(systemName: "chevron.down")
                        .font(.system(size: 14, weight: .bold))
                        .foregroundStyle(.white)
                        .frame(width: 34, height: 34)
                        .background(Color.white.opacity(0.08))
                        .clipShape(Circle())
                }
                .buttonStyle(.plain)
                .accessibilityLabel("Close player")
            }
        }
        .padding(.top, 18)
    }

    private func artwork(_ track: Track) -> some View {
        ArtworkView(url: track.artworkUrl, size: 300, corner: 26)
            .shadow(color: EmberTheme.pink.opacity(0.28), radius: 34, y: 16)
            .padding(.top, 18)
    }

    private func details(_ track: Track) -> some View {
        VStack(spacing: 6) {
            Text(track.title)
                .font(.system(size: 23, weight: .bold, design: .rounded))
                .foregroundStyle(.white)
                .multilineTextAlignment(.center)
                .lineLimit(2)
            Text(track.artist)
                .font(.system(size: 15, weight: .medium))
                .foregroundStyle(EmberTheme.pinkSoft)
                .lineLimit(1)
            if !track.album.isEmpty {
                Text(track.album)
                    .font(.system(size: 13))
                    .foregroundStyle(EmberTheme.faintText)
                    .lineLimit(1)
            }
            if let error = player.errorMessage {
                Text(error)
                    .font(.system(size: 12))
                    .foregroundStyle(EmberTheme.pinkSoft)
                    .padding(.top, 4)
            }
        }
        .padding(.top, 22)
    }

    private var progress: some View {
        VStack(spacing: 4) {
            Slider(
                value: Binding(
                    get: { isScrubbing ? scrubTime : player.currentTime },
                    set: { scrubTime = $0 }
                ),
                in: 0...max(player.duration, 0.01),
                onEditingChanged: { editing in
                    if editing {
                        scrubTime = player.currentTime
                        isScrubbing = true
                    } else {
                        player.seek(to: scrubTime)
                        isScrubbing = false
                    }
                }
            )
            .tint(EmberTheme.pink)
            .disabled(!model.isCurrentTrackLoaded)

            HStack {
                Text(Track.format(isScrubbing ? scrubTime : player.currentTime))
                Spacer()
                Text(Track.format(player.duration))
            }
            .font(.system(size: 11, weight: .medium, design: .monospaced))
            .foregroundStyle(EmberTheme.faintText)
        }
        .padding(.top, 20)
    }

    private var controls: some View {
        HStack(spacing: 22) {
            Button {
                model.playPreviousTrack()
            } label: {
                Image(systemName: "backward.fill")
                    .font(.system(size: 22, weight: .semibold))
                    .foregroundStyle(.white.opacity(0.85))
                    .frame(width: 40, height: 48)
            }
            .buttonStyle(.plain)
            .accessibilityLabel("Previous track")

            Button {
                player.seek(to: max(0, player.currentTime - 15))
            } label: {
                Image(systemName: "gobackward.15")
                    .font(.system(size: 21, weight: .medium))
                    .foregroundStyle(.white.opacity(0.7))
            }
            .buttonStyle(.plain)
            .accessibilityLabel("Back 15 seconds")
            .disabled(!model.isCurrentTrackLoaded)

            Button {
                player.togglePlayPause()
            } label: {
                ZStack {
                    Circle()
                        .fill(EmberTheme.accentGradient)
                        .frame(width: 76, height: 76)
                        .shadow(color: EmberTheme.pink.opacity(0.35), radius: 18, y: 6)
                    Image(systemName: model.isPlaybackActive ? "pause.fill" : "play.fill")
                        .font(.system(size: 28, weight: .bold))
                        .foregroundStyle(Color.black.opacity(0.8))
                        .offset(x: model.isPlaybackActive ? 0 : 2)
                }
            }
            .buttonStyle(.plain)
            .accessibilityLabel(model.isPlaybackActive ? "Pause" : "Play or retry selected track")

            Button {
                player.seek(to: min(player.duration, player.currentTime + 15))
            } label: {
                Image(systemName: "goforward.15")
                    .font(.system(size: 21, weight: .medium))
                    .foregroundStyle(.white.opacity(0.7))
            }
            .buttonStyle(.plain)
            .accessibilityLabel("Forward 15 seconds")
            .disabled(!model.isCurrentTrackLoaded)

            Button {
                model.playNextTrack()
            } label: {
                Image(systemName: "forward.fill")
                    .font(.system(size: 22, weight: .semibold))
                    .foregroundStyle(.white.opacity(0.85))
                    .frame(width: 40, height: 48)
            }
            .buttonStyle(.plain)
            .accessibilityLabel("Next track")
        }
        .padding(.top, 10)
    }

    private var footer: some View {
        HStack(spacing: 7) {
            Image(systemName: "lock.fill")
                .font(.system(size: 9))
            Text("Private playback · \(model.queue.upcoming.count) queued")
                .font(.system(size: 11))
        }
        .foregroundStyle(EmberTheme.faintText)
        .padding(.bottom, 12)
    }
}

/// The Now Playing panel while another device plays: this phone mirrors its
/// track and playhead, and every press commands that device rather than
/// claiming the session.
private struct MirrorNowPlaying: View {
    @ObservedObject var sync: PlaybackSyncService
    let model: AppModel
    let player: PlayerController
    @State private var scrubTime: Double = 0
    @State private var isScrubbing = false

    var body: some View {
        if let mirror = sync.mirror {
            VStack(spacing: 0) {
                VStack(spacing: 14) {
                    ZStack {
                        RoundedRectangle(cornerRadius: 18)
                            .fill(Color.white.opacity(0.05))
                        Image(systemName: mirror.kind == "desktop" ? "desktopcomputer" : "iphone")
                            .font(.system(size: 52, weight: .light))
                            .foregroundStyle(EmberTheme.pink.opacity(0.85))
                    }
                    .frame(width: 240, height: 240)

                    VStack(spacing: 5) {
                        Text(mirror.track?.title ?? "Nothing playing")
                            .font(.system(size: 20, weight: .bold))
                            .foregroundStyle(.white)
                            .lineLimit(1)
                        if let track = mirror.track {
                            Text(track.artist)
                                .font(.system(size: 14))
                                .foregroundStyle(EmberTheme.secondaryText)
                                .lineLimit(1)
                        }
                        Text("Listening on \(mirror.name)")
                            .font(.system(size: 11, weight: .semibold))
                            .tracking(0.6)
                            .foregroundStyle(EmberTheme.pink)
                            .padding(.top, 4)
                    }
                }
                .padding(.top, 22)

                progress(mirror)
                controls(mirror)
            }
        }
    }

    private func progress(_ mirror: PlaybackSyncCore.ListeningSnapshot) -> some View {
        TimelineView(.periodic(from: .now, by: 1)) { context in
            VStack(spacing: 4) {
                Slider(
                    value: Binding(
                        get: {
                            isScrubbing ? scrubTime : position(now: context.date)
                        },
                        set: { scrubTime = $0 }
                    ),
                    in: 0...max(duration(mirror), 0.01),
                    onEditingChanged: { editing in
                        if editing {
                            scrubTime = position()
                            isScrubbing = true
                        } else {
                            // Routes to the mirrored device like any scrub.
                            player.seek(to: scrubTime)
                            isScrubbing = false
                        }
                    }
                )
                .tint(EmberTheme.pink)

                HStack {
                    Text(Track.format(isScrubbing ? scrubTime : position(now: context.date)))
                    Spacer()
                    Text(Track.format(duration(mirror)))
                }
                .font(.system(size: 11, weight: .medium, design: .monospaced))
                .foregroundStyle(EmberTheme.faintText)
            }
            .padding(.top, 20)
        }
    }

    private func controls(_ mirror: PlaybackSyncCore.ListeningSnapshot) -> some View {
        HStack(spacing: 22) {
            Button {
                model.playPreviousTrack()
            } label: {
                Image(systemName: "backward.fill")
                    .font(.system(size: 22, weight: .semibold))
                    .foregroundStyle(.white.opacity(0.85))
                    .frame(width: 40, height: 48)
            }
            .buttonStyle(.plain)
            .accessibilityLabel("Previous track")

            Button {
                player.seek(to: max(0, position() - 15))
            } label: {
                Image(systemName: "gobackward.15")
                    .font(.system(size: 21, weight: .medium))
                    .foregroundStyle(.white.opacity(0.7))
            }
            .buttonStyle(.plain)
            .accessibilityLabel("Back 15 seconds")

            Button {
                player.togglePlayPause()
            } label: {
                ZStack {
                    Circle()
                        .fill(EmberTheme.accentGradient)
                        .frame(width: 76, height: 76)
                        .shadow(color: EmberTheme.pink.opacity(0.35), radius: 18, y: 6)
                    Image(systemName: mirror.playing ? "pause.fill" : "play.fill")
                        .font(.system(size: 28, weight: .bold))
                        .foregroundStyle(Color.black.opacity(0.8))
                        .offset(x: mirror.playing ? 0 : 2)
                }
            }
            .buttonStyle(.plain)
            .accessibilityLabel(mirror.playing ? "Pause" : "Play")

            Button {
                let target = position() + 15
                player.seek(to: duration(mirror) > 0 ? min(duration(mirror), target) : target)
            } label: {
                Image(systemName: "goforward.15")
                    .font(.system(size: 21, weight: .medium))
                    .foregroundStyle(.white.opacity(0.7))
            }
            .buttonStyle(.plain)
            .accessibilityLabel("Forward 15 seconds")

            Button {
                model.playNextTrack()
            } label: {
                Image(systemName: "forward.fill")
                    .font(.system(size: 22, weight: .semibold))
                    .foregroundStyle(.white.opacity(0.85))
                    .frame(width: 40, height: 48)
            }
            .buttonStyle(.plain)
            .accessibilityLabel("Next track")
        }
        .padding(.top, 10)
    }

    /// The mirrored playhead in seconds at `now`, ticking between replies.
    private func position(now: Date = Date()) -> Double {
        Double(sync.mirrorPosition(now: now) ?? 0) / 1000
    }

    /// The mirrored recording's length. Without one the seek bar grows past
    /// the known playhead instead of clamping it.
    private func duration(_ mirror: PlaybackSyncCore.ListeningSnapshot) -> Double {
        guard let ms = mirror.track?.durationMs, ms > 0 else {
            return position() + 1
        }
        return Double(ms) / 1000
    }
}

/// The "Listen on ..." picker: the same roster the desktop shows, with the
/// phone's own row checked and every other live device one tap away.
private struct PlaybackDevicesSheet: View {
    @ObservedObject var sync: PlaybackSyncService
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        ZStack {
            EmberTheme.backgroundGradient.ignoresSafeArea()

            VStack(spacing: 0) {
                HStack {
                    Text("LISTEN ON")
                        .font(.system(size: 11, weight: .bold))
                        .tracking(2.2)
                        .foregroundStyle(EmberTheme.faintText)
                    Spacer()
                    Button {
                        dismiss()
                    } label: {
                        Image(systemName: "xmark")
                            .font(.system(size: 12, weight: .bold))
                            .foregroundStyle(.white)
                            .frame(width: 30, height: 30)
                            .background(Color.white.opacity(0.08))
                            .clipShape(Circle())
                    }
                    .buttonStyle(.plain)
                    .accessibilityLabel("Close device list")
                }
                .padding(.horizontal, 20)
                .padding(.top, 18)
                .padding(.bottom, 12)

                ScrollView {
                    VStack(spacing: 8) {
                        if sync.devices.isEmpty {
                            VStack(spacing: 10) {
                                Image(systemName: "airplayaudio")
                                    .font(.system(size: 30, weight: .light))
                                    .foregroundStyle(EmberTheme.faintText)
                                Text("No other devices")
                                    .font(.system(size: 15, weight: .semibold))
                                    .foregroundStyle(EmberTheme.secondaryText)
                                Text("Open Ember on your desktop or another device and it will appear here.")
                                    .font(.system(size: 12))
                                    .foregroundStyle(EmberTheme.faintText)
                                    .multilineTextAlignment(.center)
                            }
                            .frame(maxWidth: .infinity)
                            .padding(.top, 36)
                            .padding(.horizontal, 20)
                        } else {
                            ForEach(sync.devices) { device in
                                row(device)
                            }
                        }

                        if let error = sync.errorMessage {
                            Text(error)
                                .font(.system(size: 12))
                                .foregroundStyle(EmberTheme.pinkSoft)
                                .padding(.top, 6)
                        }
                    }
                    .padding(.horizontal, 20)
                    .padding(.bottom, 24)
                }
            }
        }
        .task {
            await sync.refreshDevices()
        }
    }

    private func row(_ device: PlaybackSyncCore.DeviceRow) -> some View {
        let isSelf = device.id == sync.identity.id
        // The self row is "listen here": it takes the session back only while
        // someone else holds it. The active row is where playback already is.
        let canTakeHere = isSelf && sync.mirror != nil
        let enabled = !device.active && (!isSelf || canTakeHere)
        return Button {
            Task {
                await sync.transfer(to: device.id)
                dismiss()
            }
        } label: {
            HStack(spacing: 12) {
                Image(systemName: device.kind == "desktop" ? "desktopcomputer" : "iphone")
                    .font(.system(size: 16, weight: .medium))
                    .foregroundStyle(EmberTheme.pink)
                    .frame(width: 26)

                VStack(alignment: .leading, spacing: 3) {
                    Text(device.name)
                        .font(.system(size: 15, weight: .semibold))
                        .foregroundStyle(.white)
                        .lineLimit(1)
                    Text(isSelf ? (canTakeHere ? "Listen here" : "This iPhone")
                         : (device.playing ? "Playing now" : "Paused"))
                        .font(.system(size: 12))
                        .foregroundStyle(EmberTheme.faintText)
                        .lineLimit(1)
                }

                Spacer()

                if device.active {
                    Image(systemName: "checkmark.circle.fill")
                        .font(.system(size: 17))
                        .foregroundStyle(EmberTheme.pink)
                }
            }
            .padding(.horizontal, 14)
            .padding(.vertical, 12)
            .background(Color.white.opacity(device.active ? 0.10 : 0.06))
            .clipShape(RoundedRectangle(cornerRadius: 16))
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .disabled(!enabled)
        .opacity(enabled ? 1 : 0.72)
        .accessibilityLabel(canTakeHere ? "Listen here" : "Listen on \(device.name)")
    }
}
