use crate::model::valid_track_id;
use serde::Deserialize;
use std::fmt;
use std::ops::Range;

pub const MAX_LYRIC_LINES: usize = 800;
pub const MAX_LYRIC_TEXT_CHARS: usize = 500;
pub const MAX_LYRIC_TIMESTAMP_MS: u64 = 24 * 60 * 60 * 1000;
pub const MAX_LYRIC_WORDS: usize = 500;
pub const MAX_LYRIC_WORD_CHARS: usize = 200;

/// How long a word takes to sink from the lead colour into the sung pink
/// after the fill has left it. The iOS lyrics use the same window so both
/// players settle a word the same way.
pub const KARAOKE_SETTLE_MS: u64 = 400;

#[derive(Clone, Copy, Debug, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum LyricsKind {
    Synced,
    Plain,
    Instrumental,
    Missing,
}

#[derive(Clone, Debug, PartialEq, Eq, Deserialize)]
pub struct LyricWord {
    pub text: String,
    #[serde(default)]
    pub start_ms: Option<u64>,
    #[serde(default)]
    pub end_ms: Option<u64>,
}

#[derive(Clone, Debug, PartialEq, Eq, Deserialize)]
pub struct LyricLine {
    pub text: String,
    #[serde(default)]
    pub start_ms: Option<u64>,
    #[serde(default)]
    pub end_ms: Option<u64>,
    #[serde(default)]
    pub words: Vec<LyricWord>,
}

#[derive(Clone, Debug, PartialEq, Eq, Deserialize)]
pub struct LyricsData {
    pub track_id: String,
    pub source: String,
    pub kind: LyricsKind,
    #[serde(default)]
    pub lines: Vec<LyricLine>,
    #[serde(default)]
    pub message: Option<String>,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct LyricsError(pub &'static str);

impl fmt::Display for LyricsError {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter.write_str(self.0)
    }
}

impl std::error::Error for LyricsError {}

impl LyricsData {
    pub fn validate(mut self) -> Result<Self, LyricsError> {
        if !valid_track_id(&self.track_id) {
            return Err(LyricsError("invalid lyric track"));
        }
        if self.source != "lrclib" {
            return Err(LyricsError("unsupported lyric source"));
        }
        if self.lines.len() > MAX_LYRIC_LINES {
            return Err(LyricsError("too many lyric lines"));
        }
        for line in &mut self.lines {
            line.text = line.text.trim().to_owned();
            if line.text.is_empty()
                || line.text.chars().count() > MAX_LYRIC_TEXT_CHARS
                || line.text.chars().any(char::is_control)
            {
                return Err(LyricsError("invalid lyric text"));
            }
            if let Some(start) = line.start_ms {
                if start > MAX_LYRIC_TIMESTAMP_MS {
                    return Err(LyricsError("invalid lyric timestamp"));
                }
                if let Some(end) = line.end_ms
                    && (end < start || end > MAX_LYRIC_TIMESTAMP_MS) {
                        return Err(LyricsError("invalid lyric interval"));
                    }
            } else if line.end_ms.is_some() {
                return Err(LyricsError("invalid lyric interval"));
            }
            if line.words.len() > MAX_LYRIC_WORDS {
                return Err(LyricsError("too many lyric words"));
            }
            // The provider separates words with whitespace; normalize it to
            // one space so the row lays out exactly as the trimmed line.
            for word in &mut line.words {
                let cleaned: String = word
                    .text
                    .chars()
                    .map(|character| if character.is_control() { ' ' } else { character })
                    .collect();
                word.text = cleaned.split_whitespace().collect::<Vec<_>>().join(" ");
                if word.text.is_empty() || word.text.chars().count() > MAX_LYRIC_WORD_CHARS {
                    return Err(LyricsError("invalid lyric word"));
                }
                match (word.start_ms, word.end_ms) {
                    (Some(start), Some(end)) => {
                        if start > MAX_LYRIC_TIMESTAMP_MS
                            || end > MAX_LYRIC_TIMESTAMP_MS
                            || end < start
                        {
                            return Err(LyricsError("invalid lyric word interval"));
                        }
                    }
                    (Some(start), None) => {
                        if start > MAX_LYRIC_TIMESTAMP_MS {
                            return Err(LyricsError("invalid lyric word timestamp"));
                        }
                    }
                    (None, _) => {
                        return Err(LyricsError("invalid lyric word timestamp"));
                    }
                }
            }
            let ordered = line
                .words
                .windows(2)
                .all(|pair| match (pair[0].start_ms, pair[1].start_ms) {
                    (Some(left), Some(right)) => left <= right,
                    _ => false,
                });
            if !ordered {
                line.words.clear();
            }
        }
        for line in &mut self.lines {
            if line.words.is_empty() {
                continue;
            }
            // Rebuild the exact line from the normalized words, single spaces
            // between them, so painting can walk the words in order.
            let joined = line
                .words
                .iter()
                .map(|word| word.text.as_str())
                .collect::<Vec<_>>()
                .join(" ");
            if joined != line.text {
                line.words.clear();
                continue;
            }
            for index in 0..line.words.len().saturating_sub(1) {
                line.words[index].text.push(' ');
            }
        }
        match self.kind {
            LyricsKind::Synced => {
                if self.lines.is_empty() || self.lines.iter().any(|line| line.start_ms.is_none()) {
                    return Err(LyricsError("invalid synchronized lyrics"));
                }
            }
            LyricsKind::Plain => {
                if self.lines.is_empty()
                    || self
                        .lines
                        .iter()
                        .any(|line| line.start_ms.is_some() || line.end_ms.is_some())
                {
                    return Err(LyricsError("invalid plain lyrics"));
                }
            }
            LyricsKind::Instrumental | LyricsKind::Missing => {
                if !self.lines.is_empty() {
                    return Err(LyricsError("invalid empty lyrics state"));
                }
            }
        }
        if let Some(message) = self.message.as_mut() {
            *message = message.trim().to_owned();
            if message.chars().count() > 240 || message.chars().any(char::is_control) {
                return Err(LyricsError("invalid lyric status"));
            }
        }
        Ok(self)
    }

    pub fn active_index(&self, position_ms: u64) -> Option<usize> {
        if self.kind != LyricsKind::Synced {
            return None;
        }
        self.lines
            .iter()
            .rposition(|line| line.start_ms.is_some_and(|start| start <= position_ms))
    }

    pub fn attribution(&self) -> &'static str {
        "Lyrics provided by LRCLIB"
    }

    /// The line's word timings when they line up with the visible text.
    /// Validation only keeps words that rebuild the line, so this is the
    /// single place a renderer has to ask.
    pub fn karaoke_words(&self, index: usize) -> Option<&[LyricWord]> {
        let line = self.lines.get(index)?;
        if line.words.is_empty() {
            return None;
        }
        let joined: String = line.words.iter().map(|word| word.text.as_str()).collect();
        if joined == line.text {
            Some(&line.words)
        } else {
            None
        }
    }

    /// How many characters of each word are lit at `position_ms`.
    ///
    /// The fill is character-quantized: inside the word being sung, the lit
    /// part advances one character at a time. That is the finest resolution a
    /// text label can paint without moving anything, and it keeps the markup
    /// stable between characters so the caller can skip unchanged work.
    fn karaoke_lit_counts(&self, index: usize, position_ms: u64) -> Option<Vec<usize>> {
        let words = self.karaoke_words(index)?;
        let mut counts = Vec::with_capacity(words.len());
        for word in words {
            let start = word.start_ms?;
            let end = word.end_ms.unwrap_or(start);
            let characters = word.text.chars().count() as u64;
            let lit = if position_ms >= end {
                characters
            } else if position_ms < start {
                0
            } else if end > start {
                // Round up so a word is fully lit at its own end time, and at
                // least one character lights as soon as the word starts.
                let elapsed = position_ms - start;
                let span = end - start;
                (((characters * elapsed) + span - 1) / span).min(characters)
            } else {
                characters
            };
            counts.push(lit as usize);
        }
        Some(counts)
    }

    /// The line as Pango markup with a karaoke fill, or `None` when the line
    /// has no usable word timings and the caller should show plain text.
    ///
    /// A word the fill has left keeps the lead colour for a moment and then
    /// sinks into the sung pink, so moving from one word to the next is a
    /// fade rather than a jump. The character just ahead of the fill carries
    /// a little of the lead colour so the sweep has a soft edge.
    pub fn karaoke_markup(
        &self,
        index: usize,
        position_ms: u64,
        palette: &LyricPalette,
    ) -> Option<String> {
        let words = self.karaoke_words(index)?;
        let counts = self.karaoke_lit_counts(index, position_ms)?;

        // One colour per character: a word the fill has left settles into the
        // sung pink, the word being sung is the lead colour, and what is
        // still to come sits back in grey.
        let mut characters: Vec<(char, KaraokeInk)> = Vec::new();
        let mut settled: Vec<String> = Vec::new();
        let mut lit_until: Option<usize> = None;
        for (word, &lit) in words.iter().zip(&counts) {
            let end = word.end_ms.unwrap_or(word.start_ms?);
            let ink = if lit >= word.text.chars().count() {
                settled.push(mix_color(
                    palette.current,
                    palette.sung,
                    settle_amount(end, position_ms),
                ));
                KaraokeInk::Settled(settled.len() - 1)
            } else {
                KaraokeInk::Current
            };
            let start = characters.len();
            for (offset, character) in word.text.chars().enumerate() {
                let ink = if offset < lit { ink } else { KaraokeInk::Upcoming };
                characters.push((character, ink));
            }
            if lit > 0 {
                lit_until = Some(start + lit - 1);
            }
        }

        // The first character after the fill carries a little of the lead
        // colour, so the sweep ends on a soft edge instead of a hard cut.
        let edge = mix_color(palette.current, palette.upcoming, 0.65);
        if let Some(lit_until) = lit_until {
            for (character, ink) in characters.iter_mut().skip(lit_until + 1) {
                if character.is_whitespace() {
                    continue;
                }
                *ink = KaraokeInk::Edge;
                break;
            }
        }
        let colour = |ink: KaraokeInk| match ink {
            KaraokeInk::Current => palette.current,
            KaraokeInk::Upcoming => palette.upcoming,
            KaraokeInk::Edge => edge.as_str(),
            KaraokeInk::Settled(index) => settled[index].as_str(),
        };

        let mut markup = String::with_capacity(self.lines[index].text.len() + characters.len() * 24);
        let mut run: Option<(KaraokeInk, String)> = None;
        for (character, ink) in &characters {
            if run.as_ref().is_some_and(|(active, _)| *active == *ink) {
                if let Some((_, text)) = run.as_mut() {
                    text.push(*character);
                }
                continue;
            }
            if let Some((active, text)) = run.take() {
                push_span(&mut markup, colour(active), &text);
            }
            let mut text = String::new();
            text.push(*character);
            run = Some((*ink, text));
        }
        if let Some((active, text)) = run.take() {
            push_span(&mut markup, colour(active), &text);
        }
        Some(markup)
    }

    /// A stable fingerprint of what `karaoke_markup` would paint. Comparing it
    /// across ticks is how the renderer avoids re-parsing unchanged markup.
    pub fn karaoke_signature(&self, index: usize, position_ms: u64) -> Option<u64> {
        let words = self.karaoke_words(index)?;
        let counts = self.karaoke_lit_counts(index, position_ms)?;
        let mut signature: u64 = 0;
        for (word, &lit) in words.iter().zip(&counts) {
            let end = word.end_ms.unwrap_or(word.start_ms?);
            let elapsed = position_ms.saturating_sub(end).min(KARAOKE_SETTLE_MS);
            signature = signature.wrapping_mul(131).wrapping_add(lit as u64);
            signature = signature.wrapping_mul(131).wrapping_add(elapsed);
        }
        Some(signature)
    }
}

/// Colours a karaoke line is painted with. Pango markup needs literal values,
/// so these mirror the `@text`, `@accent` and `@text-3` entries in
/// `style.css`; the CSS keeps the same numbers for the surrounding chrome.
/// The three states of a karaoke line. The trail is the Ember accent, the
/// leading edge is a lighter pink so the sweep has a visible head, and what
/// has not been sung yet sits back in grey. These are the `@accent`,
/// `@accent-hover`-adjacent and `@text-3` values from `style.css`; Pango
/// markup needs literals, so the numbers are repeated here on purpose.
pub const LYRIC_PALETTE: LyricPalette = LyricPalette {
    sung: "#ef5367",
    current: "#ff8fa6",
    upcoming: "#8a8a94",
};

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct LyricPalette {
    pub sung: &'static str,
    pub current: &'static str,
    pub upcoming: &'static str,
}

/// The colour a character of a karaoke line is painted with.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum KaraokeInk {
    /// The word being sung.
    Current,
    /// What has not been sung yet.
    Upcoming,
    /// The character just ahead of the fill, softened towards the lead.
    Edge,
    /// A word the fill has left, sinking into the sung pink.
    Settled(usize),
}

/// How far a word the fill has left has sunk into the sung pink, 0..1.
fn settle_amount(word_end: u64, position_ms: u64) -> f64 {
    let elapsed = position_ms.saturating_sub(word_end).min(KARAOKE_SETTLE_MS);
    elapsed as f64 / KARAOKE_SETTLE_MS as f64
}

/// Blend two `#rrggbb` colours. `amount` is clamped to 0..1.
fn mix_color(from: &str, to: &str, amount: f64) -> String {
    let (from, to) = (parse_color(from), parse_color(to));
    let amount = amount.clamp(0.0, 1.0);
    let channel = |a: u8, b: u8| (a as f64 + (b as f64 - a as f64) * amount).round() as u8;
    format!(
        "#{:02x}{:02x}{:02x}",
        channel(from.0, to.0),
        channel(from.1, to.1),
        channel(from.2, to.2)
    )
}

fn parse_color(value: &str) -> (u8, u8, u8) {
    let hex = value.trim_start_matches('#');
    let channel = |range: Range<usize>| {
        hex.get(range)
            .and_then(|part| u8::from_str_radix(part, 16).ok())
            .unwrap_or(0)
    };
    (channel(0..2), channel(2..4), channel(4..6))
}

fn push_span(markup: &mut String, color: &str, text: &str) {
    if text.is_empty() {
        return;
    }
    markup.push_str("<span color=\"");
    markup.push_str(color);
    markup.push_str("\">");
    markup.push_str(&escape_pango(text));
    markup.push_str("</span>");
}

fn escape_pango(text: &str) -> String {
    let mut escaped = String::with_capacity(text.len());
    for character in text.chars() {
        match character {
            '&' => escaped.push_str("&amp;"),
            '<' => escaped.push_str("&lt;"),
            '>' => escaped.push_str("&gt;"),
            other => escaped.push(other),
        }
    }
    escaped
}

#[cfg(test)]
mod tests {
    use super::*;

    fn line(text: &str, start: Option<u64>, end: Option<u64>) -> LyricLine {
        LyricLine {
            text: text.to_owned(),
            start_ms: start,
            end_ms: end,
            words: Vec::new(),
        }
    }

    fn karaoke_line() -> LyricLine {
        LyricLine {
            text: "I been tryna call".to_owned(),
            start_ms: Some(27_395),
            end_ms: Some(28_960),
            words: vec![
                LyricWord { text: "I ".to_owned(), start_ms: Some(27_395), end_ms: Some(27_549) },
                LyricWord { text: "been ".to_owned(), start_ms: Some(27_549), end_ms: Some(27_740) },
                LyricWord { text: "tryna ".to_owned(), start_ms: Some(27_740), end_ms: Some(28_077) },
                LyricWord { text: "call".to_owned(), start_ms: Some(28_077), end_ms: Some(28_960) },
            ],
        }
    }

    fn strip_markup(markup: &str) -> String {
        let mut text = String::new();
        let mut inside_tag = false;
        for character in markup.chars() {
            match character {
                '<' => inside_tag = true,
                '>' => inside_tag = false,
                _ if inside_tag => {}
                other => text.push(other),
            }
        }
        text.replace("&amp;", "&")
            .replace("&lt;", "<")
            .replace("&gt;", ">")
    }

    fn synced() -> LyricsData {
        LyricsData {
            track_id: "0123456789abcdef".to_owned(),
            source: "lrclib".to_owned(),
            kind: LyricsKind::Synced,
            lines: vec![
                line("One", Some(0), Some(1000)),
                line("Two", Some(1000), None),
            ],
            message: None,
        }
    }

    #[test]
    fn validates_and_finds_the_current_timed_line() {
        let lyrics = synced().validate().expect("valid lyrics");
        assert_eq!(lyrics.active_index(0), Some(0));
        assert_eq!(lyrics.active_index(999), Some(0));
        assert_eq!(lyrics.active_index(1000), Some(1));
        assert_eq!(lyrics.active_index(5000), Some(1));
        assert_eq!(lyrics.attribution(), "Lyrics provided by LRCLIB");
    }

    #[test]
    fn rejects_invalid_intervals_and_text() {
        let mut invalid = synced();
        invalid.lines[0].start_ms = Some(2000);
        invalid.lines[0].end_ms = Some(1000);
        assert!(invalid.validate().is_err());

        let mut control = synced();
        control.lines[0].text = "bad\nline".to_owned();
        assert!(control.validate().is_err());

        let mut too_long = synced();
        too_long.lines[0].text = "x".repeat(MAX_LYRIC_TEXT_CHARS + 1);
        assert!(too_long.validate().is_err());
    }

    #[test]
    fn plain_lines_are_not_seekable_and_empty_states_are_explicit() {
        let plain = LyricsData {
            track_id: "0123456789abcdef".to_owned(),
            source: "lrclib".to_owned(),
            kind: LyricsKind::Plain,
            lines: vec![line("Words", None, None)],
            message: Some("No timestamps.".to_owned()),
        };
        let plain = plain.validate().expect("plain lyrics");
        assert_eq!(plain.active_index(10), None);

        for kind in [LyricsKind::Instrumental, LyricsKind::Missing] {
            let value = LyricsData {
                track_id: "0123456789abcdef".to_owned(),
                source: "lrclib".to_owned(),
                kind,
                lines: Vec::new(),
                message: None,
            };
            assert!(value.validate().is_ok());
        }
    }

    #[test]
    fn timestamps_are_bounded() {
        let mut invalid = synced();
        invalid.lines[0].start_ms = Some(MAX_LYRIC_TIMESTAMP_MS + 1);
        assert!(invalid.validate().is_err());
    }

    fn karaoke() -> LyricsData {
        LyricsData {
            track_id: "0123456789abcdef".to_owned(),
            source: "lrclib".to_owned(),
            kind: LyricsKind::Synced,
            lines: vec![karaoke_line()],
            message: None,
        }
        .validate()
        .expect("valid word timings")
    }

    #[test]
    fn keeps_word_timings_only_when_they_rebuild_the_line() {
        let data = karaoke();
        let words = data.karaoke_words(0).expect("words line up");
        assert_eq!(words.len(), 4);
        assert_eq!(words[0].text, "I ");
        assert_eq!(
            words.iter().map(|word| word.text.as_str()).collect::<String>(),
            "I been tryna call"
        );

        let mut mismatched = data;
        mismatched.lines[0].words[3].text = "called".to_owned();
        let mismatched = mismatched.validate().expect("valid line");
        assert!(mismatched.karaoke_words(0).is_none(), "must not paint a mismatched line");
        assert!(mismatched.karaoke_markup(0, 28_000, &LYRIC_PALETTE).is_none());
        assert!(mismatched.karaoke_signature(0, 28_000).is_none());
    }

    #[test]
    fn karaoke_markup_rebuilds_the_line_and_tracks_the_fill() {
        let data = karaoke();
        let palette = LYRIC_PALETTE;

        // Before the line: nothing is lit, and the markup still reads exactly
        // as the provider wrote it.
        let plain = data.karaoke_markup(0, 1_000, &palette).expect("karaoke markup");
        assert!(plain.starts_with("<span color=\""));
        assert_eq!(strip_markup(&plain), "I been tryna call");
        assert!(!plain.contains(palette.current));
        assert!(!plain.contains(palette.sung));

        // Mid-word: the word being sung splits at a character boundary, so the
        // fill sweeps across it instead of blinking on whole.
        let mid = data.karaoke_markup(0, 28_500, &palette).expect("mid-word markup");
        assert_eq!(strip_markup(&mid), "I been tryna call");
        assert!(mid.contains(&format!("<span color=\"{}\">ca</span>", palette.current)));
        assert!(mid.contains(&format!("<span color=\"{}\">l</span>", palette.upcoming)));
        assert!(
            mid.contains(palette.sung),
            "the words behind the fill have sunk into the sung pink"
        );

        // Past the line: everything is sung.
        let done = data.karaoke_markup(0, 30_000, &palette).expect("finished markup");
        assert!(done.contains(palette.sung));
        assert!(!done.contains(palette.upcoming));
    }

    #[test]
    fn karaoke_markup_is_escaped_and_the_signature_only_moves_with_the_fill() {
        let mut data = karaoke();
        data.lines[0].text = "A & B <3>".to_owned();
        data.lines[0].words = vec![
            LyricWord { text: "A ".to_owned(), start_ms: Some(0), end_ms: Some(100) },
            LyricWord { text: "&".to_owned(), start_ms: Some(100), end_ms: Some(200) },
            LyricWord { text: "B ".to_owned(), start_ms: Some(200), end_ms: Some(300) },
            LyricWord { text: "<3>".to_owned(), start_ms: Some(300), end_ms: Some(400) },
        ];
        let data = data.validate().expect("escaped line");
        let markup = data.karaoke_markup(0, 400, &LYRIC_PALETTE).expect("markup");
        assert!(markup.contains("&amp;"));
        assert!(markup.contains("&lt;3&gt;"));
        assert_eq!(strip_markup(&markup), "A & B <3>");

        // The signature is what lets the renderer skip unchanged markup: it
        // holds still once the line has settled and moves while a word is
        // settling into the sung pink or when the fill advances.
        let data = karaoke();
        assert_ne!(
            data.karaoke_signature(0, 27_740),
            data.karaoke_signature(0, 27_800)
        );
        assert_ne!(
            data.karaoke_signature(0, 28_100),
            data.karaoke_signature(0, 28_900)
        );
        assert_eq!(data.karaoke_signature(0, 30_000), data.karaoke_signature(0, 40_000));
    }

    #[test]
    fn a_word_settles_from_the_lead_colour_into_the_sung_pink() {
        let data = LyricsData {
            track_id: "0123456789abcdef".to_owned(),
            source: "lrclib".to_owned(),
            kind: LyricsKind::Synced,
            lines: vec![LyricLine {
                text: "call".to_owned(),
                start_ms: Some(28_077),
                end_ms: Some(28_960),
                words: vec![LyricWord {
                    text: "call".to_owned(),
                    start_ms: Some(28_077),
                    end_ms: Some(28_960),
                }],
            }],
            message: None,
        }
        .validate()
        .expect("valid word timings");
        let palette = LYRIC_PALETTE;

        // The moment the fill leaves a word it is still bright, so the move
        // to the next word is a fade and not a jump.
        let leaving = data.karaoke_markup(0, 28_960, &palette).expect("markup");
        assert_eq!(
            leaving,
            format!("<span color=\"{}\">call</span>", palette.current)
        );

        // A moment later the word has sunk into the sung pink.
        let settled = data
            .karaoke_markup(0, 28_960 + KARAOKE_SETTLE_MS, &palette)
            .expect("markup");
        assert_eq!(
            settled,
            format!("<span color=\"{}\">call</span>", palette.sung)
        );
    }

    #[test]
    fn rejects_bad_word_intervals_and_control_characters() {
        let mut invalid = synced();
        invalid.lines[0].words = vec![LyricWord {
            text: "One".to_owned(),
            start_ms: Some(2_000),
            end_ms: Some(1_000),
        }];
        assert!(invalid.validate().is_err());

        let mut control = synced();
        control.lines[0].words = vec![LyricWord {
            text: "bad\nword".to_owned(),
            start_ms: Some(0),
            end_ms: Some(10),
        }];
        // Control characters become separators; the mismatch then drops the
        // words rather than rejecting the whole line.
        let cleaned = control.validate().expect("line stays valid");
        assert!(cleaned.lines[0].words.is_empty());
    }
}
