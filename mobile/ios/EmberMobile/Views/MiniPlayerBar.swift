import SwiftUI

struct MiniPlayerBar: View {
    @EnvironmentObject private var model: AppModel
    @ObservedObject var player: PlayerController
    @ObservedObject private var sync = PlaybackSyncService.shared

    var body: some View {
        if let mirror = sync.mirror {
            // Another device plays: its track, its play state. The buttons
            // command it like every other transport press.
            bar(
                title: mirror.track?.title ?? "Nothing playing",
                subtitle: mirror.track.map { "\($0.artist) · Listening on \(mirror.name)" }
                    ?? "Listening on \(mirror.name)",
                playing: mirror.playing,
                artwork: nil
            )
        } else if let track = model.queue.current?.track {
            bar(
                title: track.title,
                subtitle: track.artist,
                playing: model.isPlaybackActive,
                artwork: track.artworkUrl
            )
        }
    }

    private func bar(title: String, subtitle: String, playing: Bool, artwork: URL?) -> some View {
        HStack(spacing: 12) {
            Button {
                model.activeSheet = .nowPlaying
            } label: {
                HStack(spacing: 12) {
                    ArtworkView(url: artwork, size: 46, corner: 9)
                    VStack(alignment: .leading, spacing: 2) {
                        Text(title)
                            .font(.system(size: 14, weight: .semibold))
                            .foregroundStyle(.white)
                            .lineLimit(1)
                        Text(subtitle)
                            .font(.system(size: 12))
                            .foregroundStyle(EmberTheme.secondaryText)
                            .lineLimit(1)
                    }
                    Spacer(minLength: 6)
                }
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)

            Button {
                player.togglePlayPause()
            } label: {
                Image(systemName: playing ? "pause.fill" : "play.fill")
                    .font(.system(size: 16, weight: .bold))
                    .foregroundStyle(.white)
                    .frame(width: 42, height: 42)
                    .background(EmberTheme.accentGradient)
                    .clipShape(Circle())
            }
            .buttonStyle(.plain)
            .accessibilityLabel(playing ? "Pause" : "Play or retry selected track")

            Button {
                model.playNextTrack()
            } label: {
                Image(systemName: "forward.fill")
                    .font(.system(size: 15, weight: .semibold))
                    .foregroundStyle(EmberTheme.secondaryText)
                    .frame(width: 34, height: 42)
            }
            .buttonStyle(.plain)
            .accessibilityLabel("Next track")
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 8)
        .background(EmberTheme.surface)
        .overlay(alignment: .top) {
            Rectangle()
                .fill(EmberTheme.pink.opacity(0.25))
                .frame(height: 1)
        }
    }
}
