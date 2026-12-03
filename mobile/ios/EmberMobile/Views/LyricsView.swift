import Foundation
import SwiftUI

struct LyricsView: View {
    @ObservedObject var player: PlayerController
    @EnvironmentObject private var model: AppModel
    @Environment(\.dismiss) private var dismiss
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @Environment(\.verticalSizeClass) private var verticalSizeClass
    @StateObject private var session: LyricsSession
    @State private var clock = LyricsClock()
    @State private var lineTicker = Timer.publish(every: 0.2, on: .main, in: .common).autoconnect()
    @State private var retryToken = 0
    @State private var showingFullscreen = false
    @State private var appeared = false
    @ScaledMetric(relativeTo: .title2) private var lyricSize: CGFloat = 28
    @ScaledMetric(relativeTo: .title2) private var titleSize: CGFloat = 21
    @ScaledMetric(relativeTo: .subheadline) private var artistSize: CGFloat = 13

    init(track: Track, player: PlayerController) {
        _player = ObservedObject(wrappedValue: player)
        _session = StateObject(wrappedValue: LyricsSession(track: track))
    }

    private var loadKey: String {
        "\(session.track.id)-\(retryToken)"
    }

    var body: some View {
        ZStack {
            LyricsBackdrop(url: session.track.artworkUrl)

            ScrollViewReader { proxy in
                ZStack(alignment: .bottom) {
                    ScrollView {
                        LazyVStack(alignment: .leading, spacing: verticalSizeClass == .compact ? 12 : 16) {
                            LyricsContentView(
                                session: session,
                                player: player,
                                clock: clock,
                                lyricSize: lyricSize,
                                compact: verticalSizeClass == .compact
                            ) {
                                retryToken += 1
                            }
                        }
                        .padding(.horizontal, 26)
                        .padding(.top, verticalSizeClass == .compact ? 28 : 86)
                        .padding(.bottom, verticalSizeClass == .compact ? 72 : 132)
                    }
                    .scrollIndicators(.hidden)
                    .mask(LyricsFadeMask())
                    .modifier(PausesLyricsFollow(session: session))
                    .opacity(appeared ? 1 : 0)
                    .animation(reduceMotion ? nil : .easeOut(duration: 0.3), value: appeared)

                    if !session.following && session.isSynced {
                        LyricsResumeButton {
                            session.following = true
                            scrollLyrics(proxy, to: session.activeIndex, animated: !reduceMotion)
                        }
                        .padding(.bottom, 18)
                    }
                }
                .onAppear {
                    appeared = true
                    session.sync(time: player.currentTime)
                    clock.sync(to: player.currentTime, playing: player.state == .playing)
                    if session.following {
                        scrollLyrics(proxy, to: session.activeIndex, animated: false)
                    }
                }
                .onChange(of: session.activeIndex) { _, index in
                    guard session.following, !showingFullscreen else { return }
                    scrollLyrics(proxy, to: index, animated: !reduceMotion)
                }
                .onChange(of: player.currentTime) { _, time in
                    clock.sync(to: time, playing: player.state == .playing)
                    guard !showingFullscreen else { return }
                    session.sync(time: clock.now)
                }
                .onChange(of: player.state) { _, state in
                    clock.sync(to: player.currentTime, playing: state == .playing)
                }
                .onChange(of: showingFullscreen) { _, expanded in
                    clock.sync(to: player.currentTime, playing: player.state == .playing)
                    guard !expanded else { return }
                    session.sync(time: player.currentTime)
                    if session.following {
                        scrollLyrics(proxy, to: session.activeIndex, animated: !reduceMotion)
                    }
                }
                .onDisappear {
                    clock.stop()
                }
                // Which line is active is decided off the interpolated clock at
                // 5 Hz, so a new line lights within 200 ms instead of waiting up
                // to a second for the player's next sample. The fill itself is
                // display-rate; this only picks the row. The immersive sheet
                // shares the same session, so one ticker covers both.
                .onReceive(lineTicker) { _ in
                    guard session.isSynced, player.state == .playing else { return }
                    session.sync(time: clock.now)
                }
            }
        }
        .safeAreaInset(edge: .top, spacing: 0) {
            header
        }
        .safeAreaInset(edge: .bottom, spacing: 0) {
            transportBar
        }
        .preferredColorScheme(.dark)
        .task(id: loadKey) {
            await loadLyrics()
        }
        .onChange(of: model.queue.current?.track.id) { _, _ in
            updateTrack()
        }
        .fullScreenCover(isPresented: $showingFullscreen) {
            ImmersiveLyricsView(
                session: session,
                player: player,
                clock: clock,
                onClose: { showingFullscreen = false },
                onRetry: { retryToken += 1 }
            )
            .environmentObject(model)
        }
    }

    private var header: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack(alignment: .top, spacing: 12) {
                VStack(alignment: .leading, spacing: 3) {
                    Text("LYRICS")
                        .font(.system(size: 9.5, weight: .bold))
                        .tracking(1.8)
                        .foregroundStyle(EmberTheme.pinkSoft)
                    Text(session.track.title)
                        .font(.system(size: titleSize, weight: .bold, design: .rounded))
                        .tracking(-0.4)
                        .foregroundStyle(.white)
                        .lineLimit(2)
                    Text(session.track.artist)
                        .font(.system(size: artistSize, weight: .medium))
                        .foregroundStyle(EmberTheme.secondaryText)
                        .lineLimit(1)
                }
                Spacer(minLength: 8)

                HStack(spacing: 8) {
                    Button {
                        showingFullscreen = true
                    } label: {
                        Image(systemName: "arrow.up.left.and.arrow.down.right")
                            .font(.system(size: 13, weight: .semibold))
                            .foregroundStyle(.white)
                            .frame(width: 36, height: 36)
                            .background(.ultraThinMaterial, in: Circle())
                            .overlay(Circle().stroke(Color.white.opacity(0.10), lineWidth: 1))
                    }
                    .buttonStyle(.plain)
                    .accessibilityLabel("Expand lyrics")
                    .accessibilityHint("Opens lyrics in full screen")

                    Button {
                        dismiss()
                    } label: {
                        Image(systemName: "chevron.down")
                            .font(.system(size: 13, weight: .bold))
                            .foregroundStyle(.white)
                            .frame(width: 36, height: 36)
                            .background(.ultraThinMaterial, in: Circle())
                            .overlay(Circle().stroke(Color.white.opacity(0.10), lineWidth: 1))
                    }
                    .buttonStyle(.plain)
                    .accessibilityLabel("Close lyrics")
                }
            }

            if session.isSynced && !session.isLoading {
                timingControls
            }
        }
        .padding(.horizontal, 26)
        .padding(.top, 10)
        .padding(.bottom, 14)
        .background(
            LinearGradient(
                stops: [
                    .init(color: EmberTheme.background.opacity(0.94), location: 0),
                    .init(color: EmberTheme.background.opacity(0.74), location: 0.72),
                    .init(color: EmberTheme.background.opacity(0), location: 1)
                ],
                startPoint: .top,
                endPoint: .bottom
            )
        )
    }

    private var timingControls: some View {
        HStack(spacing: 9) {
            Text("SYNC")
                .font(.system(size: 9, weight: .bold))
                .tracking(1.4)
                .foregroundStyle(EmberTheme.faintText)

            timingButton(
                "Earlier",
                systemImage: "minus",
                direction: -1,
                disabled: session.timingOffset <= -LyricsTiming.limit
            )
            Text(LyricsTiming.offsetText(session.timingOffset))
                .font(.system(size: 12, weight: .semibold, design: .monospaced))
                .foregroundStyle(EmberTheme.pinkSoft)
                .frame(minWidth: 52)
                .accessibilityValue(LyricsTiming.directionText(session.timingOffset))
            timingButton(
                "Later",
                systemImage: "plus",
                direction: 1,
                disabled: session.timingOffset >= LyricsTiming.limit
            )

            Spacer(minLength: 2)

            Button("Reset") {
                setTimingOffset(0)
            }
            .font(.system(size: 11, weight: .semibold))
            .foregroundStyle(session.timingOffset == 0 ? EmberTheme.faintText : EmberTheme.pink)
            .disabled(session.timingOffset == 0)
        }
        .padding(.horizontal, 12)
        .padding(.vertical, 7)
        .background(Color.white.opacity(0.045))
        .clipShape(Capsule())
        .overlay(Capsule().stroke(EmberTheme.hairline, lineWidth: 1))
    }

    private func timingButton(
        _ title: String,
        systemImage: String,
        direction: Int,
        disabled: Bool
    ) -> some View {
        Button {
            setTimingOffset(LyricsTiming.stepped(session.timingOffset, by: direction))
        } label: {
            Image(systemName: systemImage)
                .font(.system(size: 10, weight: .bold))
                .foregroundStyle(.white)
                .frame(width: 26, height: 26)
                .background(Color.white.opacity(0.08))
                .clipShape(Circle())
        }
        .buttonStyle(.plain)
        .disabled(disabled)
        .opacity(disabled ? 0.35 : 1)
        .accessibilityLabel("Move lyrics \(title.lowercased()) by 0.25 seconds")
    }

    private var transportBar: some View {
        VStack(spacing: 0) {
            LyricsProgressBar(player: player)
            LyricsTransportControls(player: player)
                .padding(.horizontal, 26)
                .padding(.vertical, 10)
        }
        .background(EmberTheme.background.opacity(0.94))
    }

    @MainActor
    private func loadLyrics() async {
        let requested = session.track
        session.isLoading = true
        session.errorMessage = nil
        session.lyrics = nil
        session.activeIndex = nil
        session.following = true

        do {
            let result = try await model.lyrics(for: requested)
            guard !Task.isCancelled, session.track.id == requested.id else { return }
            session.lyrics = result
            session.isLoading = false
            session.sync(time: player.currentTime)
        } catch APIError.server(404, _, _) {
            guard !Task.isCancelled, session.track.id == requested.id else { return }
            session.errorMessage = "This server does not have the lyrics endpoint. Update the Ember backend to version 0.2.0 or later."
            session.isLoading = false
        } catch is CancellationError {
            return
        } catch {
            guard !Task.isCancelled, session.track.id == requested.id else { return }
            session.errorMessage = (error as? LocalizedError)?.errorDescription
                ?? "Could not load lyrics for this track."
            session.isLoading = false
        }
    }

    private func updateTrack() {
        guard let next = model.queue.current?.track else { return }
        guard next.id != session.track.id else { return }
        session.replaceTrack(next)
    }

    private func setTimingOffset(_ value: Double) {
        // This only shifts lyric presentation; it never seeks or changes audio playback.
        let normalized = LyricsTiming.normalized(value)
        guard normalized != session.timingOffset else { return }
        session.timingOffset = normalized
        LyricsOffsetStore.set(normalized, for: session.track.id)
        session.sync(time: player.currentTime)
    }
}

final class LyricsSession: ObservableObject {
    @Published var track: Track
    @Published var lyrics: LyricsResponse?
    @Published var isLoading = true
    @Published var errorMessage: String?
    @Published var activeIndex: Int?
    @Published var following = true
    @Published var timingOffset: Double

    init(track: Track) {
        self.track = track
        timingOffset = LyricsOffsetStore.offset(for: track.id)
    }

    func replaceTrack(_ next: Track) {
        guard next.id != track.id else { return }
        track = next
        timingOffset = LyricsOffsetStore.offset(for: next.id)
        lyrics = nil
        isLoading = true
        errorMessage = nil
        activeIndex = nil
        following = true
    }

    var isSynced: Bool { lyrics?.kind == "synced" }

    func sync(time: Double) {
        let selected: Int?
        if let lyrics {
            selected = LyricsTiming.activeLineIndex(
                in: lyrics.lines,
                playbackTime: time,
                offset: timingOffset
            )
        } else {
            selected = nil
        }
        if selected != activeIndex {
            activeIndex = selected
        }
    }
}

private struct LyricsContentView: View {
    @ObservedObject var session: LyricsSession
    @ObservedObject var player: PlayerController
    let clock: LyricsClock
    @EnvironmentObject private var model: AppModel
    let lyricSize: CGFloat
    let compact: Bool
    var centered = false
    let onRetry: () -> Void

    private var canSeek: Bool {
        model.isCurrentTrackLoaded && model.queue.current?.track.id == session.track.id
    }

    var body: some View {
        if session.isLoading {
            HStack(spacing: 12) {
                ProgressView().tint(EmberTheme.pink)
                Text("Looking for lyrics…")
                    .font(.system(size: 14))
                    .foregroundStyle(EmberTheme.secondaryText)
            }
            .padding(.vertical, compact ? 24 : 48)
        } else if let errorMessage = session.errorMessage {
            errorState(errorMessage)
        } else if let lyrics = session.lyrics {
            lyricsBody(lyrics)
        } else {
            stateCard(
                icon: "text.quote",
                title: "No lyrics available",
                message: "LRCLIB has no lyrics for this recording."
            )
        }
    }

    @ViewBuilder
    private func lyricsBody(_ lyrics: LyricsResponse) -> some View {
        if lyrics.kind == "instrumental" {
            stateCard(
                icon: "waveform",
                title: "Instrumental",
                message: lyrics.message ?? "This recording has no lyrics."
            )
            attribution(lyrics)
        } else if lyrics.kind == "plain" {
            if !lyrics.lines.isEmpty {
                Text(lyrics.message ?? "These lyrics are not synchronized.")
                    .font(.system(size: 12))
                    .foregroundStyle(EmberTheme.faintText)
                    .padding(.bottom, 4)
                ForEach(lyrics.lines.indices, id: \.self) { index in
                    LyricLineText(
                        line: lyrics.lines[index],
                        state: .plain,
                        fontSize: lyricSize,
                        offset: session.timingOffset,
                        centered: centered
                    )
                }
                attribution(lyrics)
            } else {
                stateCard(
                    icon: "text.quote",
                    title: "No lyrics available",
                    message: lyrics.message ?? "LRCLIB has no lyrics for this recording."
                )
            }
        } else if lyrics.kind == "synced" {
            ForEach(lyrics.lines.indices, id: \.self) { index in
                let line = lyrics.lines[index]
                if line.isTimed {
                    Button {
                        seek(to: line, index: index)
                    } label: {
                        lyricRow(line, index: index)
                            .padding(.vertical, compact ? 2 : 4)
                            .contentShape(Rectangle())
                    }
                    .buttonStyle(.plain)
                    .disabled(!canSeek)
                    .accessibilityLabel("Seek to \(line.text)")
                    .id(index)
                } else {
                    LyricLineText(
                        line: line,
                        state: .upcoming,
                        fontSize: lyricSize,
                        offset: session.timingOffset,
                        centered: centered
                    )
                    .id(index)
                }
            }
            attribution(lyrics)
        } else {
            stateCard(
                icon: "text.quote",
                title: "No lyrics available",
                message: lyrics.message ?? "LRCLIB has no lyrics for this recording."
            )
        }
    }

    private func seek(to line: LyricsLine, index: Int) {
        guard canSeek, let start = line.start else { return }
        let seekTime = LyricsTiming.playbackTime(
            forLyricStart: start,
            offset: session.timingOffset
        )
        player.seek(to: seekTime)
        session.following = true
        session.activeIndex = index
    }

    private func lineState(for index: Int) -> LyricLineState {
        guard let active = session.activeIndex else { return .upcoming }
        if index == active { return .current }
        return index < active ? .past : .upcoming
    }

    @ViewBuilder
    private func lyricRow(_ line: LyricsLine, index: Int) -> some View {
        let state = lineState(for: index)
        if state == .current {
            LyricLineText(
                line: line,
                state: state,
                fontSize: lyricSize,
                offset: session.timingOffset,
                centered: centered,
                clock: clock
            )
        } else {
            LyricLineText(
                line: line,
                state: state,
                fontSize: lyricSize,
                offset: session.timingOffset,
                centered: centered
            )
        }
    }

    private func attribution(_ lyrics: LyricsResponse) -> some View {
        HStack(spacing: 7) {
            Image(systemName: "text.quote")
                .font(.system(size: 10))
            Text(lyrics.source == "lrclib" ? "Lyrics from LRCLIB" : "Lyrics")
                .font(.system(size: 11))
            if lyrics.kind == "synced" {
                Text("· timings supplied by the provider")
                    .font(.system(size: 11))
            }
        }
        .foregroundStyle(EmberTheme.faintText)
        .padding(.top, 20)
    }

    private func errorState(_ message: String) -> some View {
        VStack(alignment: .leading, spacing: 12) {
            Label("Lyrics unavailable", systemImage: "exclamationmark.triangle.fill")
                .font(.system(size: 15, weight: .semibold))
                .foregroundStyle(EmberTheme.pinkSoft)
            Text(message)
                .font(.system(size: 13))
                .foregroundStyle(EmberTheme.secondaryText)
                .fixedSize(horizontal: false, vertical: true)
            Button("Try again", action: onRetry)
                .font(.system(size: 13, weight: .semibold))
                .foregroundStyle(EmberTheme.pink)
        }
        .padding(.vertical, compact ? 22 : 34)
    }

    private func stateCard(icon: String, title: String, message: String) -> some View {
        VStack(alignment: .leading, spacing: 10) {
            Image(systemName: icon)
                .font(.system(size: 28, weight: .light))
                .foregroundStyle(EmberTheme.pink.opacity(0.85))
            Text(title)
                .font(.system(.title3, design: .rounded, weight: .bold))
                .foregroundStyle(.white)
            Text(message)
                .font(.system(size: 14))
                .foregroundStyle(EmberTheme.secondaryText)
                .fixedSize(horizontal: false, vertical: true)
        }
        .padding(.vertical, compact ? 20 : 30)
    }
}

private enum LyricLineState: Equatable {
    case past
    case current
    case upcoming
    case plain
}

private struct LyricLineText: View {
    let line: LyricsLine
    let state: LyricLineState
    let fontSize: CGFloat
    let offset: Double
    var centered = false
    var clock: LyricsClock? = nil
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    private var isCurrent: Bool { state == .current }

    /// Only the line being sung is broken into words, and only when there is a
    /// clock to drive them. Everything else is one plain text run.
    private var karaoke: KaraokeLine? {
        guard state == .current, clock != nil else { return nil }
        return KaraokeLine.from(line, offset: offset)
    }

    var body: some View {
        Group {
            if let karaoke, let clock {
                KaraokeLineView(line: karaoke, clock: clock, fontSize: fontSize, centered: centered)
                    .transition(.opacity)
            } else {
                Text(line.text)
                    .font(.system(size: fontSize, weight: isCurrent ? .bold : .semibold, design: .rounded))
                    .tracking(-0.3)
                    .foregroundStyle(baseColor)
                    .multilineTextAlignment(centered ? .center : .leading)
                    .transition(.opacity)
            }
        }
        // The line hands over to the next one with a cross-fade, so the fill
        // drains out of a finished line instead of vanishing in one step.
        .animation(reduceMotion ? nil : .easeInOut(duration: 0.26), value: state)
        .frame(maxWidth: .infinity, alignment: centered ? .center : .leading)
        .fixedSize(horizontal: false, vertical: true)
        .scaleEffect(isCurrent || state == .plain ? 1 : 0.965, anchor: centered ? .center : .leading)
        .animation(reduceMotion ? nil : .spring(response: 0.42, dampingFraction: 0.86), value: state)
    }

    private var baseColor: Color {
        switch state {
        case .current:
            return .white
        case .past:
            return Color.white.opacity(0.24)
        case .upcoming:
            return Color.white.opacity(0.36)
        case .plain:
            return Color.white.opacity(0.74)
        }
    }
}

/// The karaoke line. One word at a time is lit, and only the word being sung
/// changes between frames, so the fill costs a mask width and nothing else:
/// no text is re-measured, no attributed string is rebuilt, and the sheet
/// around it does not re-render.
private struct KaraokeLineView: View {
    let line: KaraokeLine
    let clock: LyricsClock
    let fontSize: CGFloat
    let centered: Bool
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    var body: some View {
        TimelineView(.animation(minimumInterval: 1.0 / 60.0, paused: !clock.isRunning)) { context in
            let time = clock.time(at: context.date)
            let fill = line.fill(at: time)
            WordFlow(centered: centered) {
                ForEach(Array(line.words.enumerated()), id: \.offset) { index, word in
                    KaraokeWordView(
                        word: word,
                        fraction: fraction(of: index, fill: fill),
                        settle: word.settle(at: time, duration: settleDuration),
                        fontSize: fontSize
                    )
                }
            }
        }
    }

    private var settleDuration: Double {
        reduceMotion ? 0 : KaraokeLine.settleDuration
    }

    private func fraction(of index: Int, fill: KaraokeFill?) -> Double {
        guard let fill else { return 0 }
        if index < fill.index { return 1 }
        if index > fill.index { return 0 }
        return fill.fraction
    }
}

/// One word: grey until it is sung, bright pink while it is being sung with
/// the colour sweeping across it from the leading edge, Ember pink behind it.
private struct KaraokeWordView: View {
    let word: KaraokeWord
    let fraction: Double
    let settle: Double
    let fontSize: CGFloat

    var body: some View {
        if fraction <= 0.001 {
            text.foregroundStyle(KaraokeColors.upcoming)
        } else if fraction >= 0.999 {
            // The word the fill has left sinks from the lead colour into the
            // sung pink, so the move to the next word is a fade.
            text.foregroundStyle(KaraokeColors.settled(settle))
        } else {
            ZStack(alignment: .leading) {
                text.foregroundStyle(KaraokeColors.upcoming)
                text
                    .foregroundStyle(KaraokeColors.current)
                    .mask(alignment: .leading) { fillMask }
            }
        }
    }

    /// The lit part of the word. The edge is feathered so the sweep does not
    /// stop on a hard line.
    private var fillMask: some View {
        GeometryReader { proxy in
            LinearGradient(
                stops: maskStops(width: proxy.size.width),
                startPoint: .leading,
                endPoint: .trailing
            )
        }
    }

    private func maskStops(width: CGFloat) -> [Gradient.Stop] {
        let lit = width * CGFloat(fraction)
        // The feather only fits in front of the fill, so it shrinks as the
        // word fills up and the edge stays soft without a jump at the end.
        let feather = min(12, (width - lit) * 0.6)
        let solid = width > 0 ? max(0, (lit - feather) / width) : 0
        let edge = width > 0 ? min(1, lit / width) : 0
        return [
            .init(color: .white, location: 0),
            .init(color: .white, location: solid),
            .init(color: .clear, location: edge),
            .init(color: .clear, location: 1)
        ]
    }

    private var text: Text {
        // A trailing space can be trimmed out of a measured run, which would
        // glue the words together in the flow. A no-break space is always
        // counted, and the row still reads as written.
        Text(verbatim: word.text.replacingOccurrences(of: " ", with: "\u{00A0}"))
            .font(.system(size: fontSize, weight: .bold, design: .rounded))
            .tracking(-0.3)
    }
}

/// The karaoke colours, matched to the desktop palette so both apps read the
/// same way: a pink trail, a lighter head, grey for what has not been sung.
private enum KaraokeColors {
    static let current = EmberTheme.pinkSoft
    static let upcoming = Color.white.opacity(0.55)

    /// The lead colour easing into the sung pink as a word finishes.
    static func settled(_ amount: Double) -> Color {
        let t = min(1, max(0, amount))
        let lead = EmberTheme.pinkSoftRGB
        let sung = EmberTheme.pinkRGB
        return Color(
            red: lead.red + (sung.red - lead.red) * t,
            green: lead.green + (sung.green - lead.green) * t,
            blue: lead.blue + (sung.blue - lead.blue) * t
        )
    }
}

/// Words laid out left to right and wrapped. This runs when the line changes,
/// never on a frame: the fill only moves a mask inside an already-placed word.
private struct WordFlow: Layout {
    var centered = false

    private struct Row {
        var frames: [CGRect] = []
        var width: CGFloat = 0
        var height: CGFloat = 0
    }

    func sizeThatFits(proposal: ProposedViewSize, subviews: Subviews, cache: inout Void) -> CGSize {
        let laid = arrange(subviews: subviews, width: proposal.width ?? .infinity)
        let height = laid.reduce(0) { $0 + $1.height }
        let width = laid.reduce(0) { max($0, $1.width) }
        if let proposed = proposal.width {
            return CGSize(width: proposed, height: height)
        }
        return CGSize(width: width, height: height)
    }

    func placeSubviews(in bounds: CGRect, proposal: ProposedViewSize, subviews: Subviews, cache: inout Void) {
        var index = 0
        var y = bounds.minY
        for row in arrange(subviews: subviews, width: bounds.width) {
            let offset = centered ? max(0, (bounds.width - row.width) / 2) : 0
            for frame in row.frames {
                guard index < subviews.count else { break }
                subviews[index].place(
                    at: CGPoint(x: bounds.minX + offset + frame.minX, y: y),
                    anchor: .topLeading,
                    proposal: .unspecified
                )
                index += 1
            }
            y += row.height
        }
    }

    private func arrange(subviews: Subviews, width: CGFloat) -> [Row] {
        var rows: [Row] = []
        var row = Row()
        for subview in subviews {
            let size = subview.sizeThatFits(.unspecified)
            if row.width + size.width > width, !row.frames.isEmpty {
                rows.append(row)
                row = Row()
            }
            row.frames.append(CGRect(x: row.width, y: 0, width: size.width, height: size.height))
            row.width += size.width
            row.height = max(row.height, size.height)
        }
        if !row.frames.isEmpty {
            rows.append(row)
        }
        return rows
    }
}

private struct ImmersiveLyricsView: View {
    @ObservedObject var session: LyricsSession
    @ObservedObject var player: PlayerController
    let clock: LyricsClock
    @EnvironmentObject private var model: AppModel
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @State private var appeared = false
    @ScaledMetric(relativeTo: .title) private var lyricSize: CGFloat = 38
    @ScaledMetric(relativeTo: .title2) private var titleSize: CGFloat = 24
    @ScaledMetric(relativeTo: .subheadline) private var artistSize: CGFloat = 13
    let onClose: () -> Void
    let onRetry: () -> Void

    var body: some View {
        GeometryReader { geometry in
            let compact = geometry.size.height < 520
            let horizontal = geometry.size.width > 700
                ? max(80, (geometry.size.width - 620) / 2)
                : 26
            ZStack {
                LyricsBackdrop(url: session.track.artworkUrl, immersive: true)

                VStack(spacing: 0) {
                    header(compact: compact, horizontal: horizontal)
                    lyricsStage(compact: compact, horizontal: horizontal)
                    VStack(spacing: 0) {
                        LyricsProgressBar(player: player)
                        LyricsTransportControls(player: player, compact: compact)
                            .padding(.horizontal, horizontal)
                            .padding(.top, compact ? 5 : 11)
                            .padding(.bottom, compact ? 6 : 10)
                    }
                }
                .opacity(appeared ? 1 : 0)
                .animation(reduceMotion ? nil : .easeOut(duration: 0.32), value: appeared)
            }
        }
        .preferredColorScheme(.dark)
        .onAppear {
            appeared = true
            session.sync(time: player.currentTime)
            clock.sync(to: player.currentTime, playing: player.state == .playing)
        }
        .onChange(of: player.currentTime) { _, time in
            clock.sync(to: time, playing: player.state == .playing)
            session.sync(time: clock.now)
        }
        .onChange(of: player.state) { _, state in
            clock.sync(to: player.currentTime, playing: state == .playing)
        }
        .onChange(of: session.track.id) { _, _ in
            clock.sync(to: player.currentTime, playing: player.state == .playing)
            session.sync(time: clock.now)
        }
    }

    private func header(compact: Bool, horizontal: CGFloat) -> some View {
        HStack(alignment: .center, spacing: 12) {
            VStack(alignment: .leading, spacing: 3) {
                if !compact {
                    Text("LYRICS")
                        .font(.system(size: 9.5, weight: .bold))
                        .tracking(1.8)
                        .foregroundStyle(EmberTheme.pinkSoft)
                }
                Text(session.track.title)
                    .font(.system(size: compact ? titleSize * 0.84 : titleSize, weight: .bold, design: .rounded))
                    .tracking(-0.4)
                    .foregroundStyle(.white)
                    .lineLimit(1)
                Text(session.track.artist)
                    .font(.system(size: compact ? artistSize * 0.94 : artistSize, weight: .medium))
                    .foregroundStyle(EmberTheme.secondaryText)
                    .lineLimit(1)
            }
            Spacer(minLength: 10)
            Button(action: onClose) {
                Image(systemName: "chevron.down")
                    .font(.system(size: 15, weight: .bold))
                    .foregroundStyle(.white)
                    .frame(width: 38, height: 38)
                    .background(.ultraThinMaterial, in: Circle())
                    .overlay(Circle().stroke(Color.white.opacity(0.10), lineWidth: 1))
            }
            .buttonStyle(.plain)
            .accessibilityLabel("Collapse lyrics")
        }
        .padding(.horizontal, horizontal)
        .padding(.top, compact ? 6 : 12)
        .padding(.bottom, compact ? 6 : 10)
        .background(
            LinearGradient(
                stops: [
                    .init(color: EmberTheme.background.opacity(0.82), location: 0),
                    .init(color: EmberTheme.background.opacity(0), location: 1)
                ],
                startPoint: .top,
                endPoint: .bottom
            )
        )
        .contentShape(Rectangle())
        .simultaneousGesture(
            DragGesture(minimumDistance: 18)
                .onEnded { value in
                    let vertical = value.translation.height
                    if vertical > 90 && vertical > abs(value.translation.width) {
                        onClose()
                    }
                }
        )
    }

    private func lyricsStage(compact: Bool, horizontal: CGFloat) -> some View {
        ScrollViewReader { proxy in
            ZStack(alignment: .bottom) {
                ScrollView {
                    LazyVStack(alignment: .center, spacing: compact ? 14 : 24) {
                        LyricsContentView(
                            session: session,
                            player: player,
                            clock: clock,
                            lyricSize: min(lyricSize, compact ? 40 : 46),
                            compact: compact,
                            centered: true
                        ) {
                            onRetry()
                        }
                    }
                    .padding(.horizontal, horizontal)
                    .padding(.top, compact ? 24 : 76)
                    .padding(.bottom, compact ? 72 : 118)
                }
                .scrollIndicators(.hidden)
                .mask(LyricsFadeMask())
                .modifier(PausesLyricsFollow(session: session))

                if !session.following && session.isSynced {
                    LyricsResumeButton {
                        session.following = true
                        scrollLyrics(proxy, to: session.activeIndex, animated: !reduceMotion)
                    }
                    .padding(.bottom, 10)
                }
            }
            .onAppear {
                if session.following {
                    scrollLyrics(proxy, to: session.activeIndex, animated: false)
                }
            }
            .onChange(of: session.activeIndex) { _, index in
                guard session.following else { return }
                scrollLyrics(proxy, to: index, animated: !reduceMotion)
            }
        }
    }
}

private struct LyricsResumeButton: View {
    let action: () -> Void

    var body: some View {
        Button(action: action) {
            Label("Resume following", systemImage: "arrow.down.to.line")
                .font(.system(size: 13, weight: .semibold))
                .foregroundStyle(.white)
                .padding(.horizontal, 16)
                .padding(.vertical, 11)
                .background(.ultraThinMaterial)
                .clipShape(Capsule())
                .overlay(Capsule().stroke(Color.white.opacity(0.16), lineWidth: 1))
        }
        .buttonStyle(.plain)
    }
}

private struct PausesLyricsFollow: ViewModifier {
    @ObservedObject var session: LyricsSession

    func body(content: Content) -> some View {
        content.simultaneousGesture(
            DragGesture(minimumDistance: 8)
                .onChanged { _ in
                    if session.isSynced && session.following {
                        session.following = false
                    }
                }
        )
    }
}

private struct LyricsBackdrop: View {
    let url: URL?
    var immersive = false
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @State private var drifting = false

    var body: some View {
        GeometryReader { geometry in
            ZStack {
                EmberTheme.background

                if let url {
                    AsyncImage(url: url) { phase in
                        switch phase {
                        case .success(let image):
                            image
                                .resizable()
                                .scaledToFill()
                        default:
                            Color.clear
                        }
                    }
                    .frame(width: geometry.size.width, height: geometry.size.height)
                    .clipped()
                    .scaleEffect((immersive ? 1.22 : 1.14) * (drifting ? 1.025 : 1))
                    .animation(
                        reduceMotion ? nil : .linear(duration: 12).repeatForever(autoreverses: true),
                        value: drifting
                    )
                    .onAppear { drifting = true }
                    .blur(radius: immersive ? 64 : 50)
                    .opacity(immersive ? 0.44 : 0.34)
                }

                RadialGradient(
                    colors: [
                        EmberTheme.pink.opacity(immersive ? 0.20 : 0.13),
                        .clear
                    ],
                    center: UnitPoint(x: 0.5, y: 0.12),
                    startRadius: 0,
                    endRadius: max(geometry.size.width, geometry.size.height) * 0.62
                )

                LinearGradient(
                    stops: [
                        .init(color: Color.black.opacity(0.30), location: 0),
                        .init(color: Color.black.opacity(0.10), location: 0.14),
                        .init(color: EmberTheme.background.opacity(0.70), location: 0.46),
                        .init(color: EmberTheme.background.opacity(0.95), location: 0.84),
                        .init(color: EmberTheme.background, location: 1)
                    ],
                    startPoint: .top,
                    endPoint: .bottom
                )

                if immersive {
                    RadialGradient(
                        colors: [.clear, Color.black.opacity(0.34)],
                        center: .center,
                        startRadius: min(geometry.size.width, geometry.size.height) * 0.28,
                        endRadius: max(geometry.size.width, geometry.size.height) * 0.72
                    )
                }
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity)
        }
        .ignoresSafeArea()
        .accessibilityHidden(true)
    }
}

private struct LyricsFadeMask: View {
    var body: some View {
        LinearGradient(
            stops: [
                .init(color: .clear, location: 0),
                .init(color: .black, location: 0.07),
                .init(color: .black, location: 0.9),
                .init(color: .clear, location: 1)
            ],
            startPoint: .top,
            endPoint: .bottom
        )
    }
}

private struct LyricsProgressBar: View {
    @ObservedObject var player: PlayerController

    var body: some View {
        GeometryReader { geometry in
            ZStack(alignment: .leading) {
                Rectangle().fill(EmberTheme.hairline)
                Rectangle()
                    .fill(EmberTheme.accentGradient)
                    .frame(width: geometry.size.width * progress)
                    .shadow(color: EmberTheme.pink.opacity(0.45), radius: 4)
            }
        }
        .frame(height: 2)
        .accessibilityHidden(true)
    }

    private var progress: CGFloat {
        guard player.duration > 0 else { return 0 }
        let fraction = min(max(player.currentTime / player.duration, 0), 1)
        return CGFloat(fraction)
    }
}

private struct LyricsTransportControls: View {
    @ObservedObject var player: PlayerController
    @EnvironmentObject private var model: AppModel
    var compact = false

    var body: some View {
        HStack(spacing: compact ? 18 : 24) {
            Button {
                model.playPreviousTrack()
            } label: {
                Image(systemName: "backward.fill")
                    .font(.system(size: 19, weight: .semibold))
                    .foregroundStyle(.white.opacity(0.82))
                    .frame(width: 40, height: 44)
            }
            .buttonStyle(.plain)
            .accessibilityLabel("Previous track")

            Button {
                player.togglePlayPause()
            } label: {
                ZStack {
                    Circle()
                        .fill(EmberTheme.accentGradient)
                        .frame(width: compact ? 46 : 52, height: compact ? 46 : 52)
                        .shadow(color: EmberTheme.pink.opacity(0.28), radius: 12, y: 4)
                    Image(systemName: model.isPlaybackActive ? "pause.fill" : "play.fill")
                        .font(.system(size: compact ? 18 : 20, weight: .bold))
                        .foregroundStyle(Color.black.opacity(0.8))
                        .offset(x: model.isPlaybackActive ? 0 : 1)
                }
            }
            .buttonStyle(.plain)
            .accessibilityLabel(model.isPlaybackActive ? "Pause" : "Play or retry selected track")

            Button {
                model.playNextTrack()
            } label: {
                Image(systemName: "forward.fill")
                    .font(.system(size: 19, weight: .semibold))
                    .foregroundStyle(.white.opacity(0.82))
                    .frame(width: 40, height: 44)
            }
            .buttonStyle(.plain)
            .accessibilityLabel("Next track")

            Spacer(minLength: 8)

            Text("\(Track.format(player.currentTime)) / \(Track.format(player.duration))")
                .font(.system(size: 11, weight: .medium, design: .monospaced))
                .foregroundStyle(EmberTheme.faintText)
                .lineLimit(1)
        }
        .accessibilityElement(children: .contain)
    }
}

private func scrollLyrics(_ proxy: ScrollViewProxy, to index: Int?, animated: Bool) {
    guard let index else { return }
    if animated {
        withAnimation(.easeInOut(duration: 0.42)) {
            proxy.scrollTo(index, anchor: .center)
        }
    } else {
        proxy.scrollTo(index, anchor: .center)
    }
}
