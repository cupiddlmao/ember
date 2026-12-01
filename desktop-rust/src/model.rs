use serde::{Deserialize, Serialize};
use std::fmt;

pub const MAX_SEARCH_TRACKS: usize = 20;
pub const TRACK_ID_CHARS: usize = 16;
pub const MAX_URL_CHARS: usize = 4096;

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Track {
    pub id: String,
    pub name: String,
    pub artists: Vec<String>,
    pub album: String,
    pub duration_ms: u64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub artwork_url: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub gain_db: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub peak: Option<f64>,
}

impl Track {
    pub fn validate(mut self) -> Result<Self, MetadataError> {
        if !valid_track_id(&self.id) {
            return Err(MetadataError("invalid recording identifier"));
        }
        self.name = clean_text(&self.name, 300)?;
        if self.artists.is_empty() || self.artists.len() > 8 {
            return Err(MetadataError("invalid recording artist"));
        }
        let mut artists = Vec::with_capacity(self.artists.len());
        for artist in self.artists {
            artists.push(clean_text(&artist, 200)?);
        }
        self.artists = artists;
        if self.album.chars().count() > 300 || self.album.chars().any(char::is_control) {
            return Err(MetadataError("invalid recording album"));
        }
        self.album = self.album.trim().to_owned();
        if self.duration_ms > 86_400_000 {
            return Err(MetadataError("invalid recording duration"));
        }
        if let Some(url) = self.artwork_url.take() {
            let url = url.trim();
            if !valid_artwork_url_for(url, &self.id) {
                return Err(MetadataError("invalid recording artwork"));
            }
            self.artwork_url = Some(url.to_owned());
        }
        if let Some(gain_db) = self.gain_db {
            if !gain_db.is_finite() || !(-60.0..=60.0).contains(&gain_db) {
                return Err(MetadataError("invalid recording gain"));
            }
        }
        if let Some(peak) = self.peak {
            if !peak.is_finite() || !(0.0..=4.0).contains(&peak) {
                return Err(MetadataError("invalid recording peak"));
            }
        }
        Ok(self)
    }

    /// The linear amplitude that brings this recording to the reference
    /// loudness. A positive gain is capped by the recording's own peak, so
    /// normalizing a quiet master can never clip it into a loud one.
    pub fn gain_multiplier(&self) -> f64 {
        let Some(gain_db) = self.gain_db else {
            return 1.0;
        };
        let mut multiplier = 10_f64.powf(gain_db / 20.0).clamp(0.0, 4.0);
        if let Some(peak) = self.peak {
            if peak > 0.0 {
                multiplier = multiplier.min(1.0 / peak);
            }
        }
        multiplier
    }

    pub fn artist_line(&self) -> String {
        self.artists.join(" · ")
    }

    pub fn duration_text(&self) -> String {
        let seconds = self.duration_ms.saturating_add(500) / 1000;
        format!("{}:{:02}", seconds / 60, seconds % 60)
    }
}

#[derive(Clone, PartialEq, Deserialize)]
pub struct ResolveData {
    pub track: Track,
    pub stream_url: String,
}

impl ResolveData {
    pub fn validate(mut self) -> Result<Self, MetadataError> {
        self.track = self.track.validate()?;
        if !valid_audio_url(&self.stream_url, &self.track.id)
            && !crate::cache::valid_local_uri(&self.stream_url)
        {
            return Err(MetadataError("invalid audio stream"));
        }
        Ok(self)
    }
}

impl fmt::Debug for ResolveData {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter
            .debug_struct("ResolveData")
            .field("track", &self.track)
            .field("stream_url", &"[redacted]")
            .finish()
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct MetadataError(pub &'static str);

impl fmt::Display for MetadataError {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter.write_str(self.0)
    }
}

impl std::error::Error for MetadataError {}

fn clean_text(value: &str, limit: usize) -> Result<String, MetadataError> {
    let trimmed = value.trim();
    if trimmed.is_empty()
        || trimmed.chars().count() > limit
        || trimmed.chars().any(char::is_control)
    {
        return Err(MetadataError("invalid recording text"));
    }
    Ok(trimmed.to_owned())
}

/// A local catalog ID: sixteen lowercase hex characters.
pub fn valid_track_id(value: &str) -> bool {
    value.len() == TRACK_ID_CHARS
        && value
            .bytes()
            .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
}

fn is_loopback(host: &str) -> bool {
    matches!(host, "localhost" | "127.0.0.1" | "::1")
}

/// Splits an absolute HTTP(S) URL into its host and path.
///
/// HTTPS is required everywhere except loopback, where development servers
/// run over plain HTTP. Credentials and fragments are refused, and ports are
/// allowed because the configured server may not use 443.
fn server_url(value: &str) -> Option<(&str, &str)> {
    if value.is_empty()
        || value.len() > MAX_URL_CHARS
        || value
            .chars()
            .any(|character| character.is_control() || character.is_whitespace())
        || value.contains('#')
        || value.contains('?')
    {
        return None;
    }
    let (scheme, rest) = if let Some(rest) = value.strip_prefix("https://") {
        ("https", rest)
    } else if let Some(rest) = value.strip_prefix("http://") {
        ("http", rest)
    } else {
        return None;
    };
    let authority = rest.split('/').next().unwrap_or_default();
    if authority.is_empty() || authority.contains('@') {
        return None;
    }
    let host = if authority.starts_with('[') {
        authority.split(']').next()?.trim_start_matches('[')
    } else {
        authority.split(':').next().unwrap_or_default()
    };
    if host.is_empty() || (scheme == "http" && !is_loopback(host)) {
        return None;
    }
    let path = &rest[authority.len()..];
    if !path.starts_with('/') {
        return None;
    }
    Some((host, path))
}

/// Matches `.../v1/tracks/<id>/<leaf>` and, when given, the exact track ID.
fn track_route(path: &str, leaf: &str, wanted: Option<&str>) -> bool {
    let parts: Vec<&str> = path.split('/').collect();
    if parts.len() < 5 {
        return false;
    }
    let count = parts.len();
    if !(count == 5 || (count == 6 && parts[1] == "ember"))
        || parts[count - 1] != leaf
        || parts[count - 3] != "tracks"
        || parts[count - 4] != "v1"
        || !valid_track_id(parts[count - 2])
    {
        return false;
    }
    wanted.is_none_or(|id| id == parts[count - 2])
}

pub fn valid_artwork_url(value: &str) -> bool {
    let Some((_host, path)) = server_url(value) else {
        return false;
    };
    track_route(path, "artwork", None)
}

/// The music catalog's own cover for a recording the library does not hold.
///
/// A suggestion the library has never downloaded has no artwork of its own.
/// The catalog knows the picture the store shows for that song, on the
/// catalog's own image host, and the suggestion borrows it.
pub fn valid_catalog_artwork_url(value: &str) -> bool {
    // The catalog's images come from both image hosts: older answers name
    // the e-cdns one, current answers the cdn one.
    const CATALOG_ARTWORK_HOSTS: [&str; 2] = ["e-cdns-images.dzcdn.net", "cdn-images.dzcdn.net"];
    let Some((host, path)) = server_url(value) else {
        return false;
    };
    CATALOG_ARTWORK_HOSTS.contains(&host) && path.starts_with('/')
}

/// A playlist's own cover picture: `.../v1/library/playlists/<id>/cover`.
///
/// The mtime version parameter the server mints is not part of the shape.
pub fn valid_cover_url(value: &str) -> bool {
    let value = value.split('?').next().unwrap_or_default();
    let Some((_host, path)) = server_url(value) else {
        return false;
    };
    let parts: Vec<&str> = path.split('/').collect();
    let count = parts.len();
    (count == 6 || (count == 7 && parts[1] == "ember"))
        && parts[count - 1] == "cover"
        && parts[count - 2].len() == 36
        && parts[count - 3] == "playlists"
        && parts[count - 4] == "library"
        && parts[count - 5] == "v1"
}

fn valid_artwork_url_for(value: &str, id: &str) -> bool {
    let Some((_host, path)) = server_url(value) else {
        return false;
    };
    track_route(path, "artwork", Some(id))
}

/// The local server's authenticated audio route for exactly this track.
fn valid_audio_url(value: &str, id: &str) -> bool {
    let Some((_host, path)) = server_url(value) else {
        return false;
    };
    track_route(path, "audio", Some(id))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn track() -> Track {
        Track {
            id: "0123456789abcdef".to_owned(),
            name: "Awake".to_owned(),
            artists: vec!["Tycho".to_owned()],
            album: "Awake".to_owned(),
            duration_ms: 284_000,
            artwork_url: None,
            gain_db: None,
            peak: None,
        }
    }

    #[test]
    fn validates_a_canonical_track_and_duration() {
        let track = track().validate().expect("valid track");
        assert_eq!(track.artist_line(), "Tycho");
        assert_eq!(track.duration_text(), "4:44");
    }

    #[test]
    fn validates_cover_urls_with_their_version_parameter() {
        assert!(valid_cover_url(
            "https://host/v1/library/playlists/01234567-89ab-cdef-0123-456789abcdef/cover"
        ));
        assert!(valid_cover_url(
            "https://host/ember/v1/library/playlists/01234567-89ab-cdef-0123-456789abcdef/cover?v=17"
        ));
        assert!(!valid_cover_url(
            "https://host/v1/library/playlists/01234567-89ab-cdef-0123-456789abcdef/artwork"
        ));
        assert!(!valid_cover_url(
            "http://host/v1/library/playlists/01234567-89ab-cdef-0123-456789abcdef/cover"
        ));
        assert!(!valid_cover_url("https://host/v1/tracks/0123456789abcdef/artwork"));
    }

    #[test]
    fn validates_catalog_cover_urls_for_suggestions_the_library_lacks() {
        // A suggestion the library does not hold shows the catalog's cover:
        // its own image host, over HTTPS, and nothing else.
        assert!(valid_catalog_artwork_url(
            "https://e-cdns-images.dzcdn.net/images/cover/abc/250x250-000000-80-0-0.jpg"
        ));
        assert!(valid_catalog_artwork_url(
            "https://cdn-images.dzcdn.net/images/cover/abc/250x250-000000-80-0-0.jpg"
        ));
        for bad in [
            "http://e-cdns-images.dzcdn.net/images/cover/abc/250x250.jpg",
            "https://evil.test/images/cover/abc/250x250.jpg",
            "https://user@e-cdns-images.dzcdn.net/images/cover/abc/250x250.jpg",
            "https://e-cdns-images.dzcdn.net.evil.test/cover.jpg",
            "https://e-cdns-images.dzcdn.net/cover.jpg?x=1",
            "not a url",
        ] {
            assert!(!valid_catalog_artwork_url(bad), "{bad} must not pass");
        }
    }

    #[test]
    fn normalizes_with_the_gain_and_never_clips_the_peak() {
        let plain = track().validate().expect("valid track");
        assert_eq!(plain.gain_multiplier(), 1.0);
        let quiet = Track {
            gain_db: Some(6.0),
            ..track()
        }
        .validate()
        .expect("valid track");
        assert!((quiet.gain_multiplier() - 10_f64.powf(6.0 / 20.0)).abs() < 1e-9);
        // +6 dB would clip a recording peaking at 0.9; its own peak caps it.
        let loud = Track {
            gain_db: Some(6.0),
            peak: Some(0.9),
            ..track()
        }
        .validate()
        .expect("valid track");
        assert!((loud.gain_multiplier() - 1.0 / 0.9).abs() < 1e-9);
    }

    #[test]
    fn rejects_impossible_gain_measurements() {
        for (gain_db, peak) in [
            (Some(90.0), None),
            (Some(f64::NAN), None),
            (None, Some(-1.0)),
            (None, Some(12.0)),
        ] {
            assert!(Track {
                gain_db,
                peak,
                ..track()
            }
            .validate()
            .is_err());
        }
    }

    #[test]
    fn reads_the_bridge_gain_fields_by_name() {
        let track: Track = serde_json::from_str(
            r#"{"id":"0123456789abcdef","name":"Awake","artists":["Tycho"],"album":"Awake","duration_ms":284000,"gain_db":-6.5,"peak":0.82}"#,
        )
        .expect("bridge shape");
        assert_eq!(track.gain_db, Some(-6.5));
        assert_eq!(track.peak, Some(0.82));
    }

    #[test]
    fn rejects_non_local_ids_and_youtube_links() {
        let mut youtube = track();
        youtube.id = "dm4tkSNKfFI".to_owned();
        assert!(youtube.validate().is_err());

        let mut uppercase = track();
        uppercase.id = "0123456789ABCDEF".to_owned();
        assert!(uppercase.validate().is_err());

        assert!(valid_track_id("0123456789abcdef"));
        assert!(!valid_track_id("0123456789abcde"));
        assert!(!valid_track_id("0123456789abcdeg"));
    }

    #[test]
    fn rejects_foreign_and_cross_track_audio_urls() {
        for url in [
            "https://evil.test/audio",
            "https://music.example/v1/tracks/aaaaaaaaaaaaaaaa/audio",
            "https://music.example/elsewhere/v1/tracks/0123456789abcdef/audio",
            "http://music.example/v1/tracks/0123456789abcdef/audio",
            "https://user@music.example/v1/tracks/0123456789abcdef/audio",
        ] {
            let value = ResolveData {
                track: track(),
                stream_url: url.to_owned(),
            };
            assert!(value.validate().is_err(), "{url}");
        }
        for url in [
            "https://music.example/v1/tracks/0123456789abcdef/audio",
            "https://music.example/ember/v1/tracks/0123456789abcdef/audio",
            "http://127.0.0.1:18080/v1/tracks/0123456789abcdef/audio",
        ] {
            let value = ResolveData {
                track: track(),
                stream_url: url.to_owned(),
            };
            assert!(value.validate().is_ok(), "{url}");
        }
    }

    #[test]
    fn resolve_debug_never_prints_the_stream_url() {
        let value = ResolveData {
            track: track(),
            stream_url: "https://music.example/v1/tracks/0123456789abcdef/audio".to_owned(),
        };
        let debug = format!("{value:?}");
        assert!(debug.contains("[redacted]"));
        assert!(!debug.contains("music.example"));
    }

    #[test]
    fn validates_only_this_tracks_https_artwork_route() {
        for url in [
            "https://music.example/v1/tracks/0123456789abcdef/artwork",
            "https://music.example/ember/v1/tracks/0123456789abcdef/artwork",
            "http://localhost:18080/v1/tracks/0123456789abcdef/artwork",
        ] {
            assert!(valid_artwork_url(url), "{url}");
        }
        for url in [
            "http://music.example/v1/tracks/0123456789abcdef/artwork",
            "https://i.ytimg.com/vi/0123456789abcdef/default.jpg",
            "https://music.example/v1/tracks/0123456789abcdef/artwork/",
            "https://music.example/elsewhere/v1/tracks/0123456789abcdef/artwork",
            "https://user@music.example/v1/tracks/0123456789abcdef/artwork",
            "https://music.example/v1/tracks/0123456789abcdef/audio",
        ] {
            assert!(!valid_artwork_url(url), "{url}");
        }
        let mut valid = track();
        valid.artwork_url =
            Some("https://music.example/v1/tracks/0123456789abcdef/artwork".into());
        assert!(valid.validate().is_ok());
        let mut cross = track();
        cross.artwork_url =
            Some("https://music.example/v1/tracks/aaaaaaaaaaaaaaaa/artwork".into());
        assert!(cross.validate().is_err());
        let mut youtube = track();
        youtube.artwork_url = Some("https://i.ytimg.com/vi/0123456789abcdef/default.jpg".into());
        assert!(youtube.validate().is_err());
    }
}
