use crate::model::valid_track_id;
use serde::Deserialize;
use std::fmt;

pub const MAX_LYRIC_LINES: usize = 800;
pub const MAX_LYRIC_TEXT_CHARS: usize = 500;
pub const MAX_LYRIC_TIMESTAMP_MS: u64 = 24 * 60 * 60 * 1000;
pub const MAX_LYRIC_WORDS: usize = 500;
pub const MAX_LYRIC_WORD_CHARS: usize = 200;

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

    /// The word a playback position is inside, as an index into the line's
    /// word list. A position in a gap stays on the previous word.
    pub fn karaoke_word_at(&self, line: usize, position_ms: u64) -> Option<usize> {
        let words = self.karaoke_words(line)?;
        let mut selected = None;
        for (index, word) in words.iter().enumerate() {
            let start = word.start_ms?;
            if start <= position_ms {
                selected = Some(index);
            } else {
                break;
            }
        }
        selected
    }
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

    #[test]
    fn keeps_word_timings_only_when_they_rebuild_the_line() {
        let data = LyricsData {
            track_id: "0123456789abcdef".to_owned(),
            source: "lrclib".to_owned(),
            kind: LyricsKind::Synced,
            lines: vec![karaoke_line()],
            message: None,
        }
        .validate()
        .expect("valid word timings");
        let words = data.karaoke_words(0).expect("words line up");
        assert_eq!(words.len(), 4);
        assert_eq!(words[0].text, "I ");
        assert_eq!(data.karaoke_word_at(0, 27_500), Some(0));
        assert_eq!(data.karaoke_word_at(0, 28_000), Some(2));
        assert_eq!(data.karaoke_word_at(0, 28_960), Some(3));
        assert_eq!(data.karaoke_word_at(0, 1_000), None);

        let mut mismatched = data;
        mismatched.lines[0].words[3].text = "called".to_owned();
        let mismatched = mismatched.validate().expect("valid line");
        assert!(mismatched.karaoke_words(0).is_none(), "must not paint a mismatched line");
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
