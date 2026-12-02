//! The music store: search hits from the public catalog and download
//! receipts from the shared library.
//!
//! Every field crossing the bridge is validated here before the UI sees it.
//! Store ids name the external catalog (digits); receipt rows are library
//! rows with the local content-hash ids.

use serde::Deserialize;

const MAX_HITS: usize = 25;
/// The second source's server caps its own answers at 30; a full page is
/// valid even though the catalog never sends more than MAX_HITS.
const MAX_SOURCE_HITS: usize = 30;
const MAX_ROWS: usize = 64;
const MAX_TEXT: usize = 300;
const MAX_MESSAGE: usize = 240;
const MAX_URL: usize = 2048;
const MAX_DURATION_MS: u64 = 24 * 60 * 60 * 1000;

/// The only image hosts a store hit may name. The catalog's images come
/// from both: older answers name the e-cdns one, current answers the cdn one.
pub const COVER_HOSTS: [&str; 2] = ["e-cdns-images.dzcdn.net", "cdn-images.dzcdn.net"];

#[derive(Clone, Copy, Debug, PartialEq)]
pub enum StoreKind {
    Track,
    Album,
}

impl StoreKind {
    fn parse(value: &str) -> Option<Self> {
        match value {
            "track" => Some(Self::Track),
            "album" => Some(Self::Album),
            _ => None,
        }
    }
}

#[derive(Clone, Debug, PartialEq)]
pub struct StoreHit {
    pub id: String,
    pub kind: StoreKind,
    pub title: String,
    pub artist: String,
    pub album: String,
    pub duration_ms: u64,
    pub artwork_url: Option<String>,
}

#[derive(Clone, Debug, Default, PartialEq)]
pub struct StoreSearchData {
    pub hits: Vec<StoreHit>,
}

#[derive(Clone, Debug, PartialEq)]
pub struct StoreFailure {
    pub item: String,
    pub message: String,
}

/// One missing playlist row and the catalog hit chosen for it, if any.
#[derive(Clone, Debug, PartialEq)]
pub struct StoreMatchRow {
    pub title: String,
    pub artist: String,
    pub hit: Option<StoreHit>,
}

#[derive(Clone, Debug, Default, PartialEq)]
pub struct StoreMatchData {
    pub matches: Vec<StoreMatchRow>,
}

/// One file a person may take from the second source.
#[derive(Clone, Debug, PartialEq)]
pub struct StoreSourceHit {
    pub id: String,
    pub title: String,
    pub artist: String,
    pub extension: String,
    pub size: u64,
    pub username: String,
    pub filename: String,
    pub free: bool,
    pub queue: u64,
}

#[derive(Clone, Debug, Default, PartialEq)]
pub struct StoreSourceData {
    pub hits: Vec<StoreSourceHit>,
}

#[derive(Clone, Debug, Default, PartialEq)]
pub struct StoreReceipt {
    pub added: Vec<crate::library::LibraryTrack>,
    pub existing: Vec<crate::library::LibraryTrack>,
    pub failed: Vec<StoreFailure>,
}

fn clean_text(value: &str, limit: usize) -> Result<String, ()> {
    let trimmed = value.trim();
    if trimmed.is_empty()
        || trimmed.chars().count() > limit
        || trimmed.chars().any(char::is_control)
    {
        return Err(());
    }
    Ok(trimmed.to_owned())
}

fn optional_text(value: &str, limit: usize) -> Result<String, ()> {
    if value.is_empty() {
        return Ok(String::new());
    }
    clean_text(value, limit)
}

fn digits(value: &str) -> bool {
    !value.is_empty() && value.len() <= 19 && value.bytes().all(|byte| byte.is_ascii_digit())
}

fn cover_url(value: &Option<String>) -> Result<Option<String>, ()> {
    let Some(value) = value else {
        return Ok(None);
    };
    if value.is_empty() {
        return Ok(None);
    }
    if value.len() > MAX_URL || value.chars().any(char::is_control) {
        return Err(());
    }
    let (scheme, rest) = value.split_once("://").ok_or(())?;
    if scheme != "https" {
        return Err(());
    }
    let authority = rest.split(['/', '?', '#']).next().unwrap_or("");
    if authority.contains('@') || !COVER_HOSTS.iter().any(|host| authority.eq_ignore_ascii_case(host)) {
        return Err(());
    }
    Ok(Some(value.clone()))
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
struct RawHit {
    #[serde(default)]
    id: String,
    #[serde(default)]
    kind: String,
    #[serde(default)]
    title: String,
    #[serde(default)]
    artist: String,
    #[serde(default)]
    album: String,
    #[serde(default)]
    duration_ms: u64,
    #[serde(default)]
    artwork_url: Option<String>,
}

impl TryFrom<RawHit> for StoreHit {
    type Error = ();

    fn try_from(raw: RawHit) -> Result<Self, ()> {
        if !digits(&raw.id) {
            return Err(());
        }
        let kind = StoreKind::parse(&raw.kind).ok_or(())?;
        let duration_ms = if kind == StoreKind::Track {
            if raw.duration_ms > MAX_DURATION_MS {
                return Err(());
            }
            raw.duration_ms
        } else {
            0
        };
        Ok(StoreHit {
            id: raw.id,
            kind,
            title: clean_text(&raw.title, MAX_TEXT)?,
            artist: clean_text(&raw.artist, MAX_TEXT)?,
            album: optional_text(&raw.album, MAX_TEXT)?,
            duration_ms,
            artwork_url: cover_url(&raw.artwork_url)?,
        })
    }
}

#[derive(Deserialize)]
struct RawSearch {
    #[serde(default)]
    hits: Vec<RawHit>,
}

#[derive(Deserialize)]
struct RawFailure {
    #[serde(default)]
    item: String,
    #[serde(default)]
    message: String,
}

#[derive(Deserialize)]
struct RawReceipt {
    #[serde(default)]
    added: Vec<crate::library::LibraryTrack>,
    #[serde(default)]
    existing: Vec<crate::library::LibraryTrack>,
    #[serde(default)]
    failed: Vec<RawFailure>,
}

#[derive(Default, Deserialize)]
struct RawMatchItem {
    #[serde(default)]
    title: String,
    #[serde(default)]
    artist: String,
}

#[derive(Deserialize)]
struct RawMatch {
    #[serde(default)]
    item: RawMatchItem,
    #[serde(default)]
    hit: Option<RawHit>,
}

#[derive(Deserialize)]
struct RawMatchData {
    #[serde(default)]
    matches: Vec<RawMatch>,
}

fn library_row(row: &crate::library::LibraryTrack) -> bool {
    !row.id.is_empty()
        && row.id.len() <= 64
        && row.id.bytes().all(|byte| byte.is_ascii_hexdigit())
        && !row.title.trim().is_empty()
        && row.title.chars().count() <= MAX_TEXT
        && !row.title.chars().any(char::is_control)
        && row.artist.chars().count() <= MAX_TEXT
        && !row.artist.chars().any(char::is_control)
        && row.duration_ms <= MAX_DURATION_MS
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
struct RawSourceHit {
    #[serde(default)]
    id: String,
    #[serde(default)]
    title: String,
    #[serde(default)]
    artist: String,
    #[serde(default)]
    extension: String,
    #[serde(default)]
    size: u64,
    #[serde(default)]
    username: String,
    #[serde(default)]
    filename: String,
    #[serde(default)]
    free: bool,
    #[serde(default)]
    queue: u64,
}

#[derive(Deserialize)]
struct RawSourceSearch {
    #[serde(default)]
    hits: Vec<RawSourceHit>,
}

impl StoreSourceData {
    pub fn parse(value: serde_json::Value) -> Result<Self, ()> {
        let raw: RawSourceSearch = serde_json::from_value(value).map_err(|_| ())?;
        if raw.hits.len() > MAX_SOURCE_HITS {
            return Err(());
        }
        let mut hits = Vec::with_capacity(raw.hits.len());
        for hit in raw.hits {
            if hit.id.is_empty()
                || hit.id.len() > 4096
                || hit.id.chars().any(char::is_control)
                || hit.extension.len() > 12
                || hit.size > 4 * 1024 * 1024 * 1024
                || hit.queue > 1_000_000
            {
                return Err(());
            }
            hits.push(StoreSourceHit {
                id: hit.id,
                title: optional_text(&hit.title, MAX_TEXT)?,
                artist: optional_text(&hit.artist, MAX_TEXT)?,
                extension: hit.extension,
                size: hit.size,
                username: optional_text(&hit.username, MAX_TEXT)?,
                filename: optional_text(&hit.filename, 4096)?,
                free: hit.free,
                queue: hit.queue,
            });
        }
        Ok(Self { hits })
    }
}

impl StoreSearchData {
    pub fn parse(value: serde_json::Value) -> Result<Self, ()> {
        let raw: RawSearch = serde_json::from_value(value).map_err(|_| ())?;
        if raw.hits.len() > MAX_HITS {
            return Err(());
        }
        let mut hits = Vec::with_capacity(raw.hits.len());
        for hit in raw.hits {
            hits.push(StoreHit::try_from(hit)?);
        }
        Ok(Self { hits })
    }
}

impl StoreMatchData {
    pub fn parse(value: serde_json::Value) -> Result<Self, ()> {
        let raw: RawMatchData = serde_json::from_value(value).map_err(|_| ())?;
        if raw.matches.len() > MAX_ROWS {
            return Err(());
        }
        let mut matches = Vec::with_capacity(raw.matches.len());
        for row in raw.matches {
            matches.push(StoreMatchRow {
                title: clean_text(&row.item.title, MAX_TEXT)?,
                artist: clean_text(&row.item.artist, MAX_TEXT)?,
                hit: match row.hit {
                    Some(hit) => Some(StoreHit::try_from(hit)?),
                    None => None,
                },
            });
        }
        Ok(Self { matches })
    }
}

impl StoreReceipt {
    /// Folds one downloaded item's result into the running summary.
    pub fn absorb(&mut self, other: Self) {
        self.added.extend(other.added);
        self.existing.extend(other.existing);
        self.failed.extend(other.failed);
    }

    pub fn parse(value: serde_json::Value) -> Result<Self, ()> {
        let raw: RawReceipt = serde_json::from_value(value).map_err(|_| ())?;
        if raw.added.len() + raw.existing.len() > MAX_ROWS || raw.failed.len() > MAX_ROWS {
            return Err(());
        }
        for row in raw.added.iter().chain(&raw.existing) {
            if !library_row(row) {
                return Err(());
            }
        }
        let mut failed = Vec::with_capacity(raw.failed.len());
        for failure in raw.failed {
            failed.push(StoreFailure {
                item: optional_text(&failure.item, MAX_TEXT)?,
                message: clean_text(&failure.message, MAX_MESSAGE).unwrap_or_else(|_| {
                    "This item could not be added to your library.".to_owned()
                }),
            });
        }
        Ok(Self {
            added: raw.added,
            existing: raw.existing,
            failed,
        })
    }
}

/// What to do with a recording once its fetch-on-demand download lands.
#[derive(Clone, Debug, PartialEq)]
pub enum SuggestIntent {
    /// Append the downloaded recording to this playlist.
    Add(String),
    /// Play the downloaded recording right away.
    Play,
}

/// One queued fetch-on-demand download: its intent and a name for messages.
#[derive(Clone, Debug, PartialEq)]
pub struct SuggestFetch {
    pub intent: SuggestIntent,
    /// "Artist - Title", for status messages.
    pub label: String,
    /// The recording to look for in the catalog.
    pub title: String,
    pub artist: String,
}

/// The queue of fetch-on-demand downloads.
///
/// The bridge's fetch worker runs one job at a time and a new job replaces
/// the one it is running, so a second click must not become a second
/// submission. Downloads wait here instead: one runs, the rest follow.
#[derive(Default)]
pub struct SuggestQueue {
    pending: std::collections::VecDeque<SuggestFetch>,
    running: Option<SuggestFetch>,
}

impl SuggestQueue {
    /// A click asked for this download.
    pub fn push(&mut self, fetch: SuggestFetch) {
        self.pending.push_back(fetch);
    }

    /// The next download to start, when nothing is running yet.
    pub fn start_next(&mut self) -> Option<SuggestFetch> {
        if self.running.is_some() {
            return None;
        }
        let fetch = self.pending.pop_front()?;
        self.running = Some(fetch.clone());
        Some(fetch)
    }

    /// The download that just landed.
    pub fn finish(&mut self) -> Option<SuggestFetch> {
        self.running.take()
    }

    /// Downloads asked for and not finished yet.
    pub fn waiting(&self) -> usize {
        self.pending.len()
    }
}

/// One suggested recording resolved to a catalog hit and downloaded.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct StoreFetchData {
    /// False when the catalog cannot produce the suggestion at all.
    pub matched: bool,
    pub receipt: StoreReceipt,
}

impl StoreFetchData {
    pub fn parse(value: serde_json::Value) -> Result<Self, ()> {
        let matched = value
            .get("matched")
            .and_then(serde_json::Value::as_bool)
            .unwrap_or(false);
        Ok(Self {
            matched,
            receipt: StoreReceipt::parse(value)?,
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn parses_shaped_hits() {
        let data = StoreSearchData::parse(json!({"hits": [
            {"id": "3135556", "kind": "track", "title": "Awake", "artist": "Tycho",
             "album": "Awake", "durationMs": 284000,
             "artworkUrl": "https://e-cdns-images.dzcdn.net/images/cover/x/250x250.jpg"},
            {"id": "99", "kind": "album", "title": "Dive", "artist": "Tycho",
             "durationMs": 500000, "artworkUrl": null}
        ]}))
        .expect("valid hits");
        assert_eq!(data.hits.len(), 2);
        assert_eq!(data.hits[0].duration_ms, 284000);
        assert!(data.hits[0].artwork_url.is_some());
        // An album carries no track duration; the bridge sends no cover when
        // the catalog named a foreign host.
        assert_eq!(data.hits[1].duration_ms, 0);
        assert!(data.hits[1].artwork_url.is_none());
    }

    #[test]
    fn parses_second_source_hits() {
        let data = StoreSourceData::parse(json!({"hits": [
            {"id": "{\"u\":\"peer\",\"f\":\"Artist - Song.flac\",\"s\":123}",
             "title": "Song", "artist": "Artist", "extension": "flac",
             "size": 123, "username": "peer", "filename": "Artist - Song.flac",
             "free": true, "queue": 0}
        ]}))
        .expect("valid source hits");
        assert_eq!(data.hits.len(), 1);
        assert_eq!(data.hits[0].title, "Song");
        assert_eq!(data.hits[0].extension, "flac");
        assert!(data.hits[0].free);
        // An unknown shape fails closed instead of reaching the UI.
        assert!(StoreSourceData::parse(json!({"hits": [
            {"id": "", "title": "Song"}
        ]}))
        .is_err());
    }

    #[test]
    fn accepts_a_full_second_source_page() {
        // The source's server answers with up to 30 files; a full page used
        // to be rejected as an invalid bridge response.
        let hits: Vec<_> = (0..30)
            .map(|_| {
                json!({"id": "{\"u\":\"peer\",\"f\":\"Artist - Song.flac\",\"s\":123}",
                       "title": "Song", "artist": "Artist", "extension": "flac",
                       "size": 123, "username": "peer",
                       "filename": "Artist - Song.flac", "free": true, "queue": 0})
            })
            .collect();
        let data = StoreSourceData::parse(json!({"hits": hits})).expect("a full page is valid");
        assert_eq!(data.hits.len(), 30);
    }

    #[test]
    fn fetch_downloads_wait_for_their_turn() {
        // Two clicks must not become two submissions: the bridge's fetch
        // worker replaces the job it is running, so the second download has
        // to wait for the first to land.
        let mut queue = SuggestQueue::default();
        let fetch = |title: &str| SuggestFetch {
            intent: SuggestIntent::Add("playlist".into()),
            label: format!("Artist - {title}"),
            title: title.into(),
            artist: "Artist".into(),
        };
        queue.push(fetch("One"));
        queue.push(fetch("Two"));
        let first = queue.start_next().expect("the first download starts");
        assert_eq!(first.title, "One");
        // A second click while the first runs waits instead of replacing it.
        assert!(queue.start_next().is_none());
        assert_eq!(queue.waiting(), 1);
        // The first lands, then the second starts.
        assert_eq!(queue.finish().map(|done| done.title), Some("One".into()));
        let second = queue.start_next().expect("the second download starts");
        assert_eq!(second.title, "Two");
        assert_eq!(queue.finish().map(|done| done.title), Some("Two".into()));
        assert!(queue.start_next().is_none());
        assert_eq!(queue.waiting(), 0);
    }

    #[test]
    fn parses_fetch_receipts() {
        let data = StoreFetchData::parse(json!({
            "matched": true,
            "added": [{"id": "0123456789abcdef", "title": "Awake", "artist": "Tycho",
                        "album": "", "durationMs": 284000, "artworkUrl": null}],
            "existing": [], "failed": []
        }))
        .expect("valid fetch receipt");
        assert!(data.matched);
        assert_eq!(data.receipt.added.len(), 1);
        assert_eq!(data.receipt.added[0].title, "Awake");
        // A catalog miss is not a failure: "matched" simply reports it.
        let miss = StoreFetchData::parse(json!(
            {"matched": false, "added": [], "existing": [], "failed": []}
        ))
        .expect("valid miss");
        assert!(!miss.matched);
    }

    #[test]
    fn catalog_covers_on_both_image_hosts_parse() {
        // The catalog names both image hosts: older answers the e-cdns one,
        // current answers the cdn one. A hit from either host keeps its
        // cover; a hit must never fail the whole search result over which
        // of the catalog's own hosts served the picture.
        for host in ["e-cdns-images.dzcdn.net", "cdn-images.dzcdn.net"] {
            let cover = format!(
                "https://{host}/images/cover/fce954dac566cb454df6d8d3b94f37ba/250x250-000000-80-0-0.jpg"
            );
            let parsed = StoreSearchData::parse(json!({"hits": [{
                "id": "2348877875", "kind": "track", "title": "No Bap",
                "artist": "LUCKI", "album": "", "durationMs": 120000,
                "artworkUrl": cover,
            }]}))
            .expect("a catalog cover parses");
            assert_eq!(parsed.hits[0].artwork_url.as_deref(), Some(cover.as_str()));
        }
    }

    #[test]
    fn rejects_hostile_hits() {
        for hit in [
            json!({"id": "../etc", "kind": "track", "title": "A", "artist": "B"}),
            json!({"id": "5", "kind": "podcast", "title": "A", "artist": "B"}),
            json!({"id": "5", "kind": "track", "title": "bad\u{0001}", "artist": "B"}),
            json!({"id": "5", "kind": "track", "title": "", "artist": "B"}),
            json!({"id": "5", "kind": "track", "title": "A", "artist": "B",
                   "artworkUrl": "http://e-cdns-images.dzcdn.net/x.jpg"}),
            json!({"id": "5", "kind": "track", "title": "A", "artist": "B",
                   "artworkUrl": "https://user@e-cdns-images.dzcdn.net/x.jpg"}),
            json!({"id": "5", "kind": "track", "title": "A", "artist": "B",
                   "artworkUrl": "https://evil.example/x.jpg"}),
        ] {
            assert!(StoreSearchData::parse(json!({"hits": [hit]})).is_err());
        }
        let mut many = Vec::new();
        for _ in 0..=MAX_HITS {
            many.push(json!({"id": "5", "kind": "track", "title": "A", "artist": "B"}));
        }
        assert!(StoreSearchData::parse(json!({"hits": many})).is_err());
    }

    #[test]
    fn parses_match_rows_and_rejects_hostile_ones() {
        let data = StoreMatchData::parse(json!({"matches": [
            {"item": {"title": "Fall For You", "artist": "Secondhand Serenade"},
             "hit": {"id": "3", "kind": "track", "title": "Fall For You",
                     "artist": "Secondhand Serenade", "durationMs": 211000}},
            {"item": {"title": "Dumb Summer", "artist": "Helen 55"}, "hit": null}
        ]}))
        .expect("valid matches");
        assert_eq!(data.matches.len(), 2);
        assert_eq!(data.matches[0].hit.as_ref().unwrap().id, "3");
        assert!(data.matches[1].hit.is_none());
        // A hit that fails validation rejects the whole reply, and an item
        // without its names is not a row.
        assert!(StoreMatchData::parse(json!({"matches": [
            {"item": {"title": "A", "artist": "B"},
             "hit": {"id": "../x", "kind": "track", "title": "A", "artist": "B"}}
        ]}))
        .is_err());
        assert!(StoreMatchData::parse(json!({"matches": [
            {"item": {"title": "A"}, "hit": null}
        ]}))
        .is_err());
    }

    #[test]
    fn parses_receipts_and_bounds_failures() {
        let receipt = StoreReceipt::parse(json!({
            "added": [{"id": "0123456789abcdef", "title": "A", "artist": "B", "durationMs": 1000}],
            "existing": [],
            "failed": [{"item": "C - D", "message": "streamrip could not download this item."}]
        }))
        .expect("valid receipt");
        assert_eq!(receipt.added.len(), 1);
        assert_eq!(receipt.failed[0].item, "C - D");
        assert!(StoreReceipt::parse(json!({
            "added": [{"id": "zz", "title": "A", "artist": "B"}],
            "existing": [], "failed": []
        }))
        .is_err());
    }
}
