import Foundation
import Combine
import QuartzCore

/// A word's sung interval in lyric time (seconds). The fill uses these
/// directly; a line-level fallback still works when the provider only gave
/// line timings.
struct KaraokeWord: Equatable {
    let text: String
    let start: Double
    let end: Double

    var duration: Double { max(0, end - start) }
}

struct KaraokeLine: Equatable {
    let text: String
    let start: Double
    let end: Double
    let words: [KaraokeWord]
    /// False when the provider only supplied line timing. The view keeps its
    /// normal line highlight in that case instead of sweeping the whole line.
    let hasWordTiming: Bool

    /// Fraction of the line's sung intervals that has elapsed at `time`
    /// (0...1). The fill is anchored to the words, not to the line's whole
    /// span, so gaps between words do not make it creep.
    func progress(at time: Double) -> Double {
        guard !words.isEmpty else { return time >= start ? 1 : 0 }
        var elapsed: Double = 0
        var total: Double = 0
        for word in words {
            total += word.duration
            if time >= word.end {
                elapsed += word.duration
            } else if time > word.start {
                elapsed += min(word.duration, time - word.start)
                break
            } else {
                break
            }
        }
        guard total > 0 else {
            return time >= end ? 1 : (time >= start ? 0 : 0)
        }
        return min(1, max(0, elapsed / total))
    }

    /// Build a karaoke line from a decoded lyrics line, using lyric-clock
    /// times (already shifted by the user's sync offset). Returns nil when the
    /// line has no timing at all.
    static func from(_ line: LyricsLine, offset: Double = 0) -> KaraokeLine? {
        guard let start = line.start else {
            return nil
        }
        let end = line.end ?? start
        let cleaned = line.words.map { word in
            (text: word.text.trimmingCharacters(in: .whitespacesAndNewlines), word: word)
        }
        let timed = cleaned.compactMap { entry -> KaraokeWord? in
            guard let wordStart = entry.word.start, !entry.text.isEmpty else { return nil }
            let wordEnd = entry.word.end ?? line.end ?? wordStart
            return KaraokeWord(
                text: entry.text,
                start: wordStart - offset,
                end: max(wordStart, wordEnd) - offset
            )
        }
        let rebuilt = timed.map(\.text).joined(separator: " ")
        let expected = line.text
            .components(separatedBy: .whitespacesAndNewlines)
            .filter { !$0.isEmpty }
            .joined(separator: " ")
        let words: [KaraokeWord]
        let hasWordTiming = !timed.isEmpty && timed.count == line.words.count && rebuilt == expected
        if hasWordTiming {
            // The provider separates words with spaces; hand the layout the
            // same spaces so the line reads exactly as written.
            words = timed.enumerated().map { index, word in
                var text = word.text
                if index < timed.count - 1 {
                    text += " "
                }
                return KaraokeWord(text: text, start: word.start, end: word.end)
            }
        } else {
            words = [KaraokeWord(text: line.text, start: start - offset, end: max(start, end) - offset)]
        }
        return KaraokeLine(
            text: line.text,
            start: start - offset,
            end: max(start, end) - offset,
            words: words,
            hasWordTiming: hasWordTiming
        )
    }
}

/// The lyrics surface's frame-rate playhead. AVPlayer republishes its time
/// twice a second, which is far too coarse for a karaoke fill, so the visible
/// lyric view interpolates between those samples with a display link. The
/// anchor is only moved when the player disagrees (a seek), so an ordinary
/// sample cannot make the fill stutter.
#if os(iOS)
@MainActor
final class LyricsPlayhead: ObservableObject {
    @Published private(set) var time: Double = 0

    private var anchorTime: Double = 0
    private var anchorDate = Date()
    private var running = false
    private var link: CADisplayLink?

    func sync(to time: Double, playing: Bool) {
        let now = Date()
        let target = max(0, time)
        if running, playing, abs(projectedTime(at: now) - target) < 0.35 {
            setRunning(true)
            return
        }
        anchorTime = target
        anchorDate = now
        self.time = target
        setRunning(playing)
    }

    func stop() {
        setRunning(false)
    }

    private func setRunning(_ value: Bool) {
        running = value
        if value {
            guard link == nil else {
                return
            }
            let link = CADisplayLink(target: self, selector: #selector(tick))
            link.preferredFrameRateRange = CAFrameRateRange(minimum: 30, maximum: 60, preferred: 60)
            link.add(to: .main, forMode: .common)
            self.link = link
        } else {
            link?.invalidate()
            link = nil
        }
    }

    private func projectedTime(at date: Date) -> Double {
        guard running else {
            return anchorTime
        }
        return anchorTime + date.timeIntervalSince(anchorDate)
    }

    @objc private func tick() {
        time = projectedTime(at: Date())
    }
}

#endif
