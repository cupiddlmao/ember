import Foundation

@main
struct LyricsTimingCheck {
    static func main() {
        check(LyricsTiming.stepped(0, by: 1) == 0.25, "one step later")
        check(LyricsTiming.stepped(0, by: -1) == -0.25, "one step earlier")

        check(
            LyricsTiming.lyricTime(forPlaybackTime: 10, offset: 0.25) == 9.75,
            "positive offset should delay lyric display by using an earlier effective time"
        )
        check(
            LyricsTiming.playbackTime(forLyricStart: 10, offset: 0.25) == 10.25,
            "positive offset should make a tapped line seek later"
        )
        check(
            LyricsTiming.lyricTime(forPlaybackTime: 10, offset: -0.25) == 10.25,
            "negative offset should advance lyric display by using a later effective time"
        )
        check(
            LyricsTiming.playbackTime(forLyricStart: 10, offset: -0.25) == 9.75,
            "negative offset should make a tapped line seek earlier"
        )

        check(
            LyricsTiming.lyricTime(forPlaybackTime: 0, offset: 5) == -5,
            "a delayed opening lyric must not highlight at playback zero"
        )
        check(
            LyricsTiming.lyricTime(forPlaybackTime: 4.75, offset: 5) == -0.25,
            "opening lyrics must remain pending until their delay elapses"
        )
        check(
            LyricsTiming.lyricTime(forPlaybackTime: 5, offset: 5) == 0,
            "a zero-timestamp lyric becomes due when its delay elapses"
        )

        for offset in [0.25, -0.25, 2.5, -2.5] {
            let playback = LyricsTiming.playbackTime(forLyricStart: 42.5, offset: offset)
            check(
                LyricsTiming.lyricTime(forPlaybackTime: playback, offset: offset) == 42.5,
                "tap-to-seek conversion should reverse at offset \(offset)"
            )
        }

        check(LyricsTiming.normalized(8) == 5, "upper bound")
        check(LyricsTiming.normalized(-8) == -5, "lower bound")
        check(LyricsTiming.stepped(5, by: 1) == 5, "upper bound step")
        check(LyricsTiming.stepped(-5, by: -1) == -5, "lower bound step")
        check(
            LyricsTiming.playbackTime(forLyricStart: 0.1, offset: -5) == 0,
            "tap-to-seek should not go before the start of the track"
        )

        check(LyricsTiming.offsetText(0.25) == "+0.25 s", "offset display")
        check(LyricsTiming.directionText(0.25) == "Lyrics appear later", "later direction")
        check(LyricsTiming.directionText(-0.25) == "Lyrics appear earlier", "earlier direction")
        check(LyricsTiming.directionText(0) == "Aligned with audio", "reset direction")

        let lines = [
            LyricsLine(text: "first", startMs: 1_000, endMs: 4_000, words: []),
            LyricsLine(text: "second", startMs: 5_000, endMs: nil, words: [])
        ]
        check(
            LyricsTiming.activeLineIndex(in: lines, playbackTime: 0.9, offset: 0) == nil,
            "a line must not activate before its timestamp"
        )
        check(
            LyricsTiming.activeLineIndex(in: lines, playbackTime: 1.0, offset: 0) == 0,
            "a line should activate at its timestamp"
        )
        check(
            LyricsTiming.activeLineIndex(in: lines, playbackTime: 5.0, offset: 0) == 1,
            "the latest due line should be active"
        )
        check(
            LyricsTiming.activeLineIndex(in: lines, playbackTime: 5.16, offset: 0.25) == 0,
            "a positive offset should delay the second line beyond the early-highlight window"
        )
        check(
            LyricsTiming.activeLineIndex(in: lines, playbackTime: 5.18, offset: 0.25) == 1,
            "the second line should activate inside the 80 ms early-highlight window"
        )
        check(
            LyricsTiming.activeLineIndex(in: lines, playbackTime: 5.2, offset: 0.25) == 1,
            "a positive offset retains the existing early-highlight allowance"
        )
        check(
            LyricsTiming.activeLineIndex(in: lines, playbackTime: 4.8, offset: -0.25) == 1,
            "a negative offset should advance the second line"
        )

        checkKaraoke()

        print("Lyrics timing offset, active-line, karaoke fill, bounds, and tap-to-seek checks passed")
    }

    private static func checkKaraoke() {
        let line = KaraokeLine(
            text: "I been tryna call",
            start: 27.395,
            end: 28.960,
            words: [
                KaraokeWord(text: "I ", start: 27.395, end: 27.549),
                KaraokeWord(text: "been ", start: 27.549, end: 27.740),
                KaraokeWord(text: "tryna ", start: 27.740, end: 28.077),
                KaraokeWord(text: "call", start: 28.077, end: 28.960),
            ],
            hasWordTiming: true
        )

        check(line.fill(at: 20)?.index == 0, "the fill waits on the first word")
        check(line.fill(at: 20)?.fraction == 0, "nothing is lit before the line starts")
        let opening = line.fill(at: 27.472)
        check(opening?.index == 0, "the first word is the one being sung")
        check((opening?.fraction ?? 0) > 0.4, "the first word fills while it is sung")
        check((opening?.fraction ?? 0) < 0.6, "and no further")
        let held = line.fill(at: 28.5)
        check(held?.index == 3, "the fill advances word by word")
        check(held?.fraction ?? 0 > 0.4 && (held?.fraction ?? 0) < 0.6, "the last word sweeps across itself")
        check(line.fill(at: 30)?.index == 3, "the fill ends on the last word")
        check(line.fill(at: 30)?.fraction == 1, "and stays finished")
        let boundary = line.fill(at: 28.077)
        check(boundary?.index == 3, "a word boundary moves the fill once")
        check(line.fill(at: 28.077) == boundary, "word boundaries are stable")
        check(line.fill(at: 27.74) == KaraokeFill(index: 2, fraction: 0), "gaps do not move the fill backwards")

        // A word the fill has left sinks from the lead colour into the sung
        // pink instead of snapping when the fill moves on.
        let leaving = line.words[1]
        check(
            leaving.settle(at: 27.740, duration: KaraokeLine.settleDuration) == 0,
            "a word is still bright when the fill leaves it"
        )
        check(
            abs(leaving.settle(at: 27.740 + KaraokeLine.settleDuration, duration: KaraokeLine.settleDuration) - 1) < 0.0001,
            "and has sunk into the sung pink once the settle has run"
        )
        check(
            leaving.settle(at: 27.741, duration: 0) == 1,
            "reduced motion settles a word at once"
        )
        check(
            leaving.settle(at: 27.0, duration: KaraokeLine.settleDuration) == 0,
            "a word that has not been sung has not settled"
        )

        // A line the provider only timed as a whole is still swept, word by
        // word, across the line's own span.
        let lineOnly = KaraokeLine.from(
            LyricsLine(text: "two words here", startMs: 1_000, endMs: 5_000, words: []),
            offset: 0
        )
        check(lineOnly?.hasWordTiming == false, "a line-synced row reports no word timing")
        check(lineOnly?.words.count == 3, "the line is split on its own spaces")
        check(
            lineOnly?.words.map(\.text).joined() == "two words here",
            "the pieces rebuild the line exactly"
        )
        check(lineOnly?.fill(at: 0.5)?.fraction == 0, "the interpolated fill waits for the line")
        let mid = lineOnly?.fill(at: 3.0)
        check(mid?.index == 1, "the interpolated fill advances")
        check((mid?.fraction ?? 0) > 0 && (mid?.fraction ?? 0) < 1, "and lands inside a word")
        check(lineOnly?.fill(at: 9)?.fraction == 1, "the interpolated fill finishes with the line")

        // Real provider words win, and they rebuild the line they belong to.
        let built = KaraokeLine.from(
            LyricsLine(
                text: "I been tryna call",
                startMs: 27_395,
                endMs: 28_960,
                words: [
                    LyricsWord(text: "I ", startMs: 27_395, endMs: 27_549),
                    LyricsWord(text: "been ", startMs: 27_549, endMs: 27_740),
                    LyricsWord(text: "tryna ", startMs: 27_740, endMs: 28_077),
                    LyricsWord(text: "call ", startMs: 28_077, endMs: 28_960),
                ]
            ),
            offset: 0.25
        )
        check(built?.hasWordTiming == true, "word timings are used when present")
        check(
            abs((built?.words.first?.start ?? 0) - 27.145) < 0.0001,
            "the sync offset shifts the fill"
        )
        check(
            built?.words.map(\.text).joined() == "I been tryna call",
            "provider words rebuild the line"
        )

        // Words that do not add up to the line are not painted over: the row
        // falls back to its own spaces instead.
        let mismatched = KaraokeLine.from(
            LyricsLine(
                text: "I been tryna call",
                startMs: 27_395,
                endMs: 28_960,
                words: [
                    LyricsWord(text: "I ", startMs: 27_395, endMs: 27_549),
                    LyricsWord(text: "been ", startMs: 27_549, endMs: 27_740),
                ]
            ),
            offset: 0
        )
        check(mismatched?.hasWordTiming == false, "mismatched word data falls back to the line")
        check(mismatched?.words.count == 4, "and the fallback still covers the whole line")

        // An untimed line has nothing to paint.
        check(
            KaraokeLine.from(LyricsLine(text: "plain", startMs: nil, endMs: nil, words: [])) == nil,
            "a line without timing has no karaoke"
        )
    }

    private static func check(_ condition: @autoclosure () -> Bool, _ message: String) {
        precondition(condition(), "Lyrics timing check failed: \(message)")
    }
}
