import Foundation

/// Where a karaoke fill stands: the word being sung and how far across it the
/// colour has travelled.
struct KaraokeFill: Equatable {
    let index: Int
    let fraction: Double
}

/// One word of a synchronized line, in lyric seconds.
struct KaraokeWord: Equatable {
    let text: String
    let start: Double
    let end: Double

    var duration: Double { max(0, end - start) }

    /// How far the word has sunk into the sung pink, 0..1. The word starts
    /// settling the moment the fill leaves it, so moving on to the next word
    /// is a fade and not a jump. A zero window settles at once, which is what
    /// reduced motion asks for.
    func settle(at time: Double, duration: Double) -> Double {
        guard time > end else { return 0 }
        guard duration > 0 else { return 1 }
        return min(1, (time - end) / duration)
    }
}

/// A synchronized line broken into the pieces a karaoke fill paints.
///
/// Providers either give real per-word timings or nothing at all. When there
/// are no word timings the line is split on its own spaces and the line's
/// duration is shared out by word length. That is a presentation choice, not
/// invented metadata: the words still begin and end inside the line the
/// provider timed, and it is what keeps a line-synced song sweeping instead of
/// blinking on whole.
struct KaraokeLine: Equatable {
    let text: String
    let start: Double
    let end: Double
    let words: [KaraokeWord]
    let hasWordTiming: Bool

    /// How long a word takes to sink into the sung pink once the fill has
    /// left it. The desktop lyrics use the same window.
    static let settleDuration: Double = 0.4

    /// Where the fill is at `time`: the index of the word being sung and how
    /// far across it the fill has travelled. Before the line the index is nil
    /// and nothing is lit; after it, every word is lit.
    func fill(at time: Double) -> KaraokeFill? {
        guard !words.isEmpty else { return nil }
        if time < words[0].start { return KaraokeFill(index: 0, fraction: 0) }
        for (index, word) in words.enumerated() {
            if time < word.end {
                guard word.duration > 0 else { return KaraokeFill(index: index, fraction: 1) }
                return KaraokeFill(
                    index: index,
                    fraction: min(1, max(0, (time - word.start) / word.duration))
                )
            }
        }
        return KaraokeFill(index: words.count - 1, fraction: 1)
    }

    /// Build a karaoke line from a decoded lyrics line. `offset` is the user's
    /// sync offset in seconds, already applied to the playback clock, so the
    /// word times are shifted the same way or the fill would run ahead of the
    /// audio. Returns nil when the line has no timing at all.
    static func from(_ line: LyricsLine, offset: Double = 0) -> KaraokeLine? {
        guard let lineStart = line.start else {
            return nil
        }
        let lineEnd = max(line.end ?? lineStart, lineStart)
        let start = lineStart - offset
        let end = max(lineEnd - offset, start)
        let expected = words(of: line.text)
        let provided = line.words.map { word in
            (text: words(of: word.text), word: word)
        }
        let flattened = provided.flatMap { $0.text }
        let usable = !expected.isEmpty
            && flattened.count == expected.count
            && flattened == expected
            && provided.allSatisfy { $0.word.start != nil }

        if usable {
            var cursor = start
            var built: [KaraokeWord] = []
            for (index, entry) in expected.enumerated() {
                let word = provided[index].word
                let wordStart = (word.start ?? lineStart) - offset
                let wordEnd = max((word.end ?? word.start ?? lineStart) - offset, wordStart)
                // Providers overlap or leave gaps between words; keep the fill
                // monotonic so it can never run backwards mid-line.
                let from = min(max(wordStart, cursor), end)
                let last = index == expected.count - 1
                let to = last ? end : min(max(wordEnd, from), end)
                built.append(KaraokeWord(text: spaced(entry, last: last), start: from, end: to))
                cursor = to
            }
            return KaraokeLine(text: line.text, start: start, end: end, words: built, hasWordTiming: true)
        }

        let pieces = expected
        guard !pieces.isEmpty else {
            return KaraokeLine(
                text: line.text,
                start: start,
                end: end,
                words: [KaraokeWord(text: line.text, start: start, end: end)],
                hasWordTiming: false
            )
        }
        let characters = max(pieces.reduce(0) { $0 + $1.count }, 1)
        let span = max(end - start, 0)
        var built: [KaraokeWord] = []
        var used = 0
        for (index, piece) in pieces.enumerated() {
            let from = start + span * Double(used) / Double(characters)
            used += piece.count
            let to = index == pieces.count - 1 ? end : start + span * Double(used) / Double(characters)
            built.append(KaraokeWord(text: spaced(piece, last: index == pieces.count - 1), start: from, end: max(to, from)))
        }
        return KaraokeLine(text: line.text, start: start, end: end, words: built, hasWordTiming: false)
    }

    private static func words(of text: String) -> [String] {
        text.components(separatedBy: .whitespacesAndNewlines).filter { !$0.isEmpty }
    }

    /// Hands the layout the spaces that separated the words, so the line reads
    /// exactly as written. The last word keeps none.
    private static func spaced(_ word: String, last: Bool) -> String {
        last ? word : word + " "
    }
}

/// Where the music is, between the player's samples.
///
/// `AVPlayer` republishes its time twice a second, which is far too coarse for
/// a karaoke fill, so the lyrics surface interpolates: the anchor moves only
/// when the player disagrees with the projection (a seek, a track change) and
/// otherwise the fill reads a display-rate time off the wall clock.
///
/// This is deliberately **not** an `ObservableObject`. The view that wants a
/// frame-rate time wraps itself in a `TimelineView` and asks this object on
/// every frame; publishing here would invalidate the whole lyric sheet 60
/// times a second, which is exactly how a lyrics screen starts dropping frames.
final class LyricsClock {
    private var anchorTime: Double = 0
    private var anchorDate = Date()
    private var rate: Double = 0

    var isRunning: Bool { rate > 0 }

    /// Re-anchor to a sample from the player. A sample that agrees with where
    /// the projection already is leaves the anchor alone, so ordinary samples
    /// cannot make the fill stutter.
    func sync(to time: Double, playing: Bool) {
        let now = Date()
        let target = max(0, time)
        if rate > 0, playing, abs(projected(at: now) - target) < 0.35 {
            return
        }
        anchorTime = target
        anchorDate = now
        rate = playing ? 1 : 0
    }

    func stop() {
        rate = 0
    }

    func time(at date: Date) -> Double {
        projected(at: date)
    }

    var now: Double {
        projected(at: Date())
    }

    private func projected(at date: Date) -> Double {
        guard rate > 0 else {
            return anchorTime
        }
        return anchorTime + date.timeIntervalSince(anchorDate) * rate
    }
}
