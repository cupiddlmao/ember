import AVFoundation
import Combine
import MediaPlayer
import UIKit

@MainActor
final class PlayerController: NSObject, ObservableObject {
    enum PlaybackState: Equatable {
        case idle
        case loading
        case playing
        case paused
        case finished
        case failed
    }

    @Published private(set) var state: PlaybackState = .idle
    @Published private(set) var track: Track?
    @Published private(set) var currentTime: Double = 0
    @Published private(set) var duration: Double = 0
    @Published private(set) var errorMessage: String?

    var onTrackEnded: (() -> Void)?
    var onPlaybackFailed: ((String) -> Void)?
    var onNext: (() -> Void)?
    var onPrevious: (() -> Void)?
    var onPauseRequested: (() -> Void)?
    var onResumeRequested: (() -> Bool)?
    var isPreparingPlayback: (() -> Bool)?

    let lastFM = LastFMReporter()
    private let player = AVPlayer()
    private var timeObserver: Any?
    private var fallbackPump: AnyCancellable?
    private var lastTickAt = Date.distantPast
    private var endObserver: NSObjectProtocol?
    private var itemObservation: NSKeyValueObservation?
    private var playbackObservation: NSKeyValueObservation?
    private var sessionObservers: [NSObjectProtocol] = []
    private var resumeAfterInterruption = false
    private var playbackRequested = false
    private var artworkTask: Task<Void, Never>?
    private var artwork: MPMediaItemArtwork?
    private var baseVolume: Float = 1

    override init() {
        super.init()
        configureAudioSession()
        configureRemoteCommands()
        startObserving()
    }

    func play(track: Track, fileURL: URL) {
        lastFM.begin()
        resumeAfterInterruption = false
        self.track = track
        errorMessage = nil
        state = .loading
        currentTime = 0
        duration = track.duration
        artwork = nil
        artworkTask?.cancel()
        guard activateAudioSession() else { return }
        playbackRequested = true

        let item = AVPlayerItem(url: fileURL)
        itemObservation = item.observe(\.status, options: [.new]) { [weak self] observed, _ in
            guard observed.status == .failed else { return }
            Task { @MainActor [weak self] in
                guard let self, self.player.currentItem?.status == .failed else { return }
                self.errorMessage = "This audio could not be played."
                self.playbackRequested = false
                self.state = .failed
                self.updateNowPlayingElapsed()
                self.onPlaybackFailed?("This audio could not be played.")
            }
        }
        player.replaceCurrentItem(with: item)
        applyGainVolume()
        player.play()
        updateNowPlayingMetadata()
        loadArtwork(for: track)
    }

    func togglePlayPause() {
        // While another device plays, the press belongs to it (Spotify
        // Connect); the mirror shows the result.
        if PlaybackSyncService.shared.routeTransport(.toggle) { return }
        if isPreparingPlayback?() == true || state == .playing || state == .loading {
            pause()
        } else {
            resume()
        }
    }

    func pause() {
        lastFM.breakContinuity()
        onPauseRequested?()
        playbackRequested = false
        resumeAfterInterruption = false
        guard track != nil else { return }
        player.pause()
        state = .paused
        updateNowPlayingElapsed()
    }

    func resume() {
        if onResumeRequested?() == true { return }
        guard player.currentItem != nil, state != .failed else { return }
        if state == .finished {
            lastFM.begin()
            seekLocally(to: 0)
        }
        guard activateAudioSession() else { return }
        playbackRequested = true
        state = player.timeControlStatus == .playing ? .playing : .loading
        player.play()
        updateNowPlayingElapsed()
    }

    func seek(to seconds: Double) {
        // A scrub while another device plays seeks that device.
        if PlaybackSyncService.shared.routeTransport(.seek(Int((seconds * 1000).rounded()))) {
            return
        }
        seekLocally(to: seconds)
    }

    /// A seek that must never command another device: sync command
    /// application and handoff resume points.
    func seekLocally(to seconds: Double) {
        lastFM.breakContinuity()
        guard player.currentItem != nil else { return }
        let upperBound = duration > 0 ? duration : max(0, seconds)
        let bounded = max(0, min(upperBound, seconds))
        currentTime = bounded
        player.seek(
            to: CMTime(seconds: bounded, preferredTimescale: 600),
            toleranceBefore: .zero,
            toleranceAfter: .zero
        ) { [weak self] _ in
            Task { @MainActor [weak self] in
                guard let self else { return }
                if self.state == .finished, bounded < self.duration {
                    self.state = .paused
                }
                self.updateNowPlayingElapsed()
            }
        }
    }

    /// Applies a 0–1 volume position sent by another Ember device.
    ///
    /// iOS has no in-app volume slider; AVPlayer's item gain is the only level
    /// this app controls, so a remote volume command maps onto it here.
    func setVolume(_ position: Double) {
        baseVolume = Float(max(0, min(1, position)))
        applyGainVolume()
    }

    /// The user's level, times the current recording's ReplayGain
    /// normalization. AVPlayer clamps its volume at 1, so the multiplier
    /// only ever pulls loud recordings down or lifts quiet ones to unity.
    private func applyGainVolume() {
        let gain = Float(track?.gainMultiplier ?? 1)
        player.volume = min(1, baseVolume * gain)
    }

    func stop() {
        lastFM.breakContinuity()
        playbackRequested = false
        resumeAfterInterruption = false
        player.pause()
        player.replaceCurrentItem(with: nil)
        itemObservation = nil
        artworkTask?.cancel()
        artwork = nil
        track = nil
        state = .idle
        currentTime = 0
        duration = 0
        errorMessage = nil
        MPNowPlayingInfoCenter.default().nowPlayingInfo = nil
    }

    private func startObserving() {
        playbackObservation = player.observe(\.timeControlStatus, options: [.new]) { [weak self] _, _ in
            Task { @MainActor [weak self] in
                guard let self, self.track != nil,
                      self.state != .failed, self.state != .finished else { return }
                if self.player.timeControlStatus != .playing { self.lastFM.breakContinuity() }
                switch self.player.timeControlStatus {
                case .playing: self.state = .playing
                case .waitingToPlayAtSpecifiedRate: self.state = .loading
                case .paused: self.state = .paused
                @unknown default: break
                }
                self.updateNowPlayingElapsed()
            }
        }
        sessionObservers.append(NotificationCenter.default.addObserver(
            forName: AVAudioSession.interruptionNotification, object: nil, queue: .main
        ) { [weak self] notification in
            let type = notification.userInfo?[AVAudioSessionInterruptionTypeKey] as? UInt
            let options = notification.userInfo?[AVAudioSessionInterruptionOptionKey] as? UInt ?? 0
            Task { @MainActor [weak self] in
                self?.handleInterruption(type: type, options: options)
            }
        })
        sessionObservers.append(NotificationCenter.default.addObserver(
            forName: AVAudioSession.routeChangeNotification, object: nil, queue: .main
        ) { [weak self] notification in
            let reason = notification.userInfo?[AVAudioSessionRouteChangeReasonKey] as? UInt
            Task { @MainActor [weak self] in
                if reason == AVAudioSession.RouteChangeReason.oldDeviceUnavailable.rawValue {
                    self?.pause()
                }
            }
        })
        timeObserver = player.addPeriodicTimeObserver(
            forInterval: CMTime(seconds: 0.5, preferredTimescale: 600),
            queue: .main
        ) { [weak self] _ in
            Task { @MainActor [weak self] in
                self?.tick()
            }
        }
        // The periodic observer has been seen to stop delivering on-device
        // (offline playback froze the elapsed time while seek and end-of-track
        // kept working). Sample the live playhead on a wall-clock fallback so
        // the timestamp, duration, lyrics and Last.fm clock never depend on
        // observer delivery.
        fallbackPump = Timer.publish(every: 1, on: .main, in: .common)
            .autoconnect()
            .sink { [weak self] _ in
                Task { @MainActor [weak self] in
                    guard let self, self.track != nil,
                          Date().timeIntervalSince(self.lastTickAt) > 1.5 else { return }
                    self.tick()
                }
            }
        endObserver = NotificationCenter.default.addObserver(
            forName: .AVPlayerItemDidPlayToEndTime,
            object: nil,
            queue: .main
        ) { [weak self] notification in
            Task { @MainActor [weak self] in
                guard let self,
                      let item = notification.object as? AVPlayerItem,
                      item === self.player.currentItem else { return }
                self.handleEnd()
            }
        }
    }

    private func handleInterruption(type: UInt?, options: UInt) {
        if type == AVAudioSession.InterruptionType.began.rawValue {
            let wasPlaying = playbackRequested
            pause()
            resumeAfterInterruption = wasPlaying
        } else if type == AVAudioSession.InterruptionType.ended.rawValue {
            let shouldResume = resumeAfterInterruption &&
                AVAudioSession.InterruptionOptions(rawValue: options).contains(.shouldResume)
            resumeAfterInterruption = false
            if shouldResume { resume() }
        }
    }

    private func tick() {
        guard track != nil else { return }
        lastTickAt = Date()
        let seconds = player.currentTime().seconds
        if seconds.isFinite {
            let clamped = max(0, seconds)
            if clamped != currentTime { currentTime = clamped }
        }
        if let itemDuration = player.currentItem?.duration.seconds,
           itemDuration.isFinite,
           itemDuration > 0,
           itemDuration != duration {
            duration = itemDuration
        }
        lastFM.sample(track: track, position: currentTime, duration: duration, playing: state == .playing)
        updateNowPlayingElapsed()
    }

    private func handleEnd() {
        playbackRequested = false
        state = .finished
        currentTime = duration
        player.pause()
        updateNowPlayingElapsed()
        onTrackEnded?()
    }

    private func configureAudioSession() {
        do {
            try AVAudioSession.sharedInstance().setCategory(.playback, mode: .default, options: [])
        } catch {
            errorMessage = "Could not configure background audio."
        }
    }

    @discardableResult
    private func activateAudioSession() -> Bool {
        do {
            try AVAudioSession.sharedInstance().setCategory(.playback, mode: .default, options: [])
            try AVAudioSession.sharedInstance().setActive(true)
            return true
        } catch {
            errorMessage = "Could not activate audio playback."
            state = .failed
            return false
        }
    }

    private func updateNowPlayingMetadata() {
        guard let track else {
            MPNowPlayingInfoCenter.default().nowPlayingInfo = nil
            return
        }
        var information: [String: Any] = [
            MPMediaItemPropertyTitle: track.title,
            MPMediaItemPropertyArtist: track.artist,
            MPMediaItemPropertyAlbumTitle: track.album,
            MPMediaItemPropertyPlaybackDuration: max(duration, track.duration),
            MPNowPlayingInfoPropertyElapsedPlaybackTime: currentTime,
            MPNowPlayingInfoPropertyPlaybackRate: state == .playing ? 1.0 : 0.0
        ]
        if let artwork {
            information[MPMediaItemPropertyArtwork] = artwork
        }
        MPNowPlayingInfoCenter.default().nowPlayingInfo = information
        UIApplication.shared.beginReceivingRemoteControlEvents()
    }

    private func updateNowPlayingElapsed() {
        guard track != nil else { return }
        var information = MPNowPlayingInfoCenter.default().nowPlayingInfo ?? [:]
        information[MPNowPlayingInfoPropertyElapsedPlaybackTime] = currentTime
        information[MPNowPlayingInfoPropertyPlaybackRate] = state == .playing ? 1.0 : 0.0
        information[MPMediaItemPropertyPlaybackDuration] = max(duration, 0)
        MPNowPlayingInfoCenter.default().nowPlayingInfo = information
    }

    private func loadArtwork(for track: Track) {
        guard let url = track.artworkUrl else { return }
        artworkTask = Task { [weak self] in
            guard let result = try? await URLSession.shared.data(from: url) else { return }
            guard let image = UIImage(data: result.0), image.size.width > 0 else { return }
            guard !Task.isCancelled, let self, self.track?.id == track.id else { return }
            let artwork = MPMediaItemArtwork(boundsSize: image.size) { _ in image }
            self.artwork = artwork
            if var information = MPNowPlayingInfoCenter.default().nowPlayingInfo {
                information[MPMediaItemPropertyArtwork] = artwork
                MPNowPlayingInfoCenter.default().nowPlayingInfo = information
            }
        }
    }

    private func configureRemoteCommands() {
        let center = MPRemoteCommandCenter.shared()
        center.playCommand.isEnabled = true
        center.pauseCommand.isEnabled = true
        center.togglePlayPauseCommand.isEnabled = true
        center.changePlaybackPositionCommand.isEnabled = true
        center.nextTrackCommand.isEnabled = true
        center.previousTrackCommand.isEnabled = true

        center.playCommand.addTarget { [weak self] _ in
            Task { @MainActor [weak self] in
                // The lock screen is the user's hand: its transport presses
                // command the active device like the in-app ones.
                if PlaybackSyncService.shared.routeTransport(.play) { return }
                self?.resume()
            }
            return .success
        }
        center.pauseCommand.addTarget { [weak self] _ in
            Task { @MainActor [weak self] in
                if PlaybackSyncService.shared.routeTransport(.pause) { return }
                self?.pause()
            }
            return .success
        }
        center.togglePlayPauseCommand.addTarget { [weak self] _ in
            Task { @MainActor [weak self] in
                self?.togglePlayPause()
            }
            return .success
        }
        center.changePlaybackPositionCommand.addTarget { [weak self] event in
            guard let event = event as? MPChangePlaybackPositionCommandEvent else {
                return .commandFailed
            }
            Task { @MainActor [weak self] in
                self?.seek(to: event.positionTime)
            }
            return .success
        }
        center.nextTrackCommand.addTarget { [weak self] _ in
            Task { @MainActor [weak self] in
                self?.onNext?()
            }
            return .success
        }
        center.previousTrackCommand.addTarget { [weak self] _ in
            Task { @MainActor [weak self] in
                self?.onPrevious?()
            }
            return .success
        }
    }
}
