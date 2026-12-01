//! Spotify-Connect-style playback sync between Ember desktops.
//!
//! The backend owns the live device roster; each desktop heartbeats its own
//! transport every 1.5 s and receives commands in the reply, so polling and
//! control share one round trip. Requests go straight to the Ember server with
//! soup, following the Last.fm reporter's timeout and one-request-at-a-time
//! discipline. Nothing here blocks a GTK callback: callers spawn the async
//! helpers on the main context and apply the parsed result on the main loop.
//!
//! Wire keys are camelCase to match the rest of the backend API:
//!   heartbeat: device{id,name,kind}, track{id,title,artist}|null,
//!              positionMs, playing, volume, claim
//!   command:   action, target, value, trackId; a transfer also carries the
//!              server-derived positionMs handoff (absent when no source) and
//!              the source track{id,title,artist} summary, so a device that
//!              never had the recording queued can still start it
//!   devices:   id, name, kind, playing, track, positionMs, volume, active,
//!              lastSeenAgeMs
//!
//! `/v1/playback/heartbeat` takes an optional `wait_seconds` query (0-25) and
//! holds the reply until a command arrives. The client uses 20 s while things
//! are healthy; a failed long poll falls back to plain 1.5 s polling.

use gtk4::glib;
use gtk4::prelude::*;
use serde_json::{Value, json};
use soup::prelude::*;
use std::fs;
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};

use crate::model::{Track, valid_track_id};

pub const HEARTBEAT_INTERVAL: Duration = Duration::from_millis(1500);
/// The shortest a long poll may take for its reply to count as a hold.
pub const LONG_POLL_MIN_HOLD: Duration = Duration::from_millis(1000);
/// The server holds a heartbeat this long while the queue is empty.
pub const LONG_POLL_WAIT_SECS: u32 = 20;
// Longer than the server's own wait, so a held reply is not mistaken for an
// unreachable server and does not trip the plain-polling fallback.
const LONG_POLL_TIMEOUT_SECS: u32 = 30;
// After a failed long poll the client polls plainly, then tries a long poll
// again once about a minute of healthy polling has gone by.
const PLAIN_HEARTBEATS_BEFORE_LONG_POLL_RETRY: u32 = 40;
// Device discovery is only for showing the picker button, so it runs far less
// often than the 1 Hz heartbeat and leaves room under the server's rate limit.
pub const DEVICES_INTERVAL: Duration = Duration::from_secs(15);
pub const MAX_POSITION_MS: u64 = 86_400_000;
const DEVICE_KIND: &str = "desktop";
const REQUEST_TIMEOUT_SECS: u32 = 6;
const MAX_PLAY_TRACKS: usize = 2000;
const MAX_HEARTBEAT_BYTES: usize = 16 * 1024;
const MAX_DEVICES_BYTES: usize = 64 * 1024;

/// A client-chosen id that survives restarts, plus the name shown to others.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct DeviceIdentity {
    pub id: String,
    pub name: String,
}

impl DeviceIdentity {
    pub fn load() -> Self {
        Self::load_from(&device_path())
    }

    pub fn load_from(path: &Path) -> Self {
        let stored = fs::read(path)
            .ok()
            .and_then(|bytes| serde_json::from_slice::<Value>(&bytes).ok());
        let id = stored
            .as_ref()
            .and_then(|value| value.get("id"))
            .and_then(Value::as_str)
            .filter(|id| valid_device_id(id))
            .map(str::to_owned);
        let name = stored
            .as_ref()
            .and_then(|value| value.get("name"))
            .and_then(Value::as_str)
            .map(sanitize_name)
            .filter(|name| !name.is_empty());
        if let (Some(id), Some(name)) = (id.clone(), name.clone()) {
            return Self { id, name };
        }
        let identity = Self {
            id: id.unwrap_or_else(|| glib::uuid_string_random().to_string()),
            name: name.unwrap_or_else(default_name),
        };
        identity.save_to(path);
        identity
    }

    fn save_to(&self, path: &Path) {
        let Some(parent) = path.parent() else {
            return;
        };
        let Ok(()) = fs::create_dir_all(parent) else {
            return;
        };
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let _ = fs::set_permissions(parent, fs::Permissions::from_mode(0o700));
        }
        let temp = parent.join(format!("playback-device-{}.tmp", glib::uuid_string_random()));
        let bytes = json!({"id": self.id, "name": self.name}).to_string();
        if fs::write(&temp, bytes).is_err() {
            return;
        }
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let _ = fs::set_permissions(&temp, fs::Permissions::from_mode(0o600));
        }
        let _ = fs::rename(&temp, path);
    }
}

pub fn device_path() -> PathBuf {
    crate::library::data_root().join("playback-device.json")
}

pub fn valid_device_id(value: &str) -> bool {
    (8..=64).contains(&value.len())
        && value
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || matches!(byte, b'.' | b'_' | b':' | b'-'))
}

fn sanitize_name(value: &str) -> String {
    value
        .trim()
        .chars()
        .filter(|character| !character.is_control())
        .take(100)
        .collect::<String>()
        .trim()
        .to_owned()
}

fn default_name() -> String {
    let host = sanitize_name(&glib::host_name());
    if host.is_empty() {
        "Ember Desktop".to_owned()
    } else {
        host
    }
}

/// The source device's track, as a transfer command carries it.
///
/// A receiving device that never had this recording in its queue has no other
/// metadata for it, so this summary is what lets it start playback. It carries
/// no duration or artwork; those arrive when the resolver answers.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct TransferTrack {
    pub id: String,
    pub title: String,
    pub artist: String,
    /// Known to the sending device; absent on older wire shapes.
    pub duration_ms: Option<u64>,
}

impl TransferTrack {
    /// Parses a transfer command's optional summary. A malformed summary is
    /// ignored rather than dropping the command, so an older server and a
    /// newer one keep working.
    fn parse(row: &Value) -> Option<Self> {
        Self::parse_summary(row.get("track")?)
    }

    /// Parses one bare summary object, as play_track's queue sends them.
    fn parse_summary(value: &Value) -> Option<Self> {
        let value = value.as_object()?;
        let id = value.get("id")?.as_str().filter(|id| valid_track_id(id))?;
        Some(Self {
            id: id.to_owned(),
            title: summary_text(value.get("title"))?,
            artist: summary_text(value.get("artist"))?,
            duration_ms: value
                .get("durationMs")
                .and_then(Value::as_u64)
                .map(|duration| duration.min(MAX_POSITION_MS)),
        })
    }

    /// A playable track built only from the summary. Heartbeat sends the
    /// artist line (artists joined with " · "), so split it back apart.
    pub fn to_track(&self) -> Track {
        let mut artists: Vec<String> = self
            .artist
            .split(" · ")
            .map(str::trim)
            .filter(|artist| !artist.is_empty())
            .map(str::to_owned)
            .take(8)
            .collect();
        if artists.is_empty() {
            artists.push(self.artist.clone());
        }
        Track {
            id: self.id.clone(),
            name: self.title.clone(),
            artists,
            album: String::new(),
            duration_ms: self.duration_ms.unwrap_or(0),
            artwork_url: None,
            gain_db: None,
            peak: None,
        }
    }
}

fn summary_text(value: Option<&Value>) -> Option<String> {
    let text: String = value?
        .as_str()?
        .chars()
        .filter(|character| !character.is_control())
        .take(300)
        .collect();
    let text = text.trim().to_owned();
    (!text.is_empty()).then_some(text)
}

/// One transport instruction returned by a heartbeat.
#[derive(Clone, Debug, PartialEq)]
pub enum Command {
    Play,
    Pause,
    Next,
    Previous,
    Seek(u64),
    Volume(f64),
    Transfer {
        track_id: Option<String>,
        /// The source device's track, when the server knew it. Lets a
        /// receiver without the recording queued start it anyway.
        track: Option<TransferTrack>,
        /// The source device's playhead, plus the server's latency allowance.
        position_ms: Option<u64>,
    },
    PlayTrack {
        tracks: Vec<TransferTrack>,
        index: usize,
        position_ms: Option<u64>,
    },
}

impl Command {
    fn parse(row: &Value) -> Option<Self> {
        let track_id = row
            .get("trackId")
            .and_then(Value::as_str)
            .filter(|id| valid_track_id(id))
            .map(str::to_owned);
        Some(match row.get("action")?.as_str()? {
            "play" => Self::Play,
            "pause" => Self::Pause,
            "next" => Self::Next,
            "prev" => Self::Previous,
            "seek" => Self::Seek(row.get("value")?.as_u64()?.min(MAX_POSITION_MS)),
            "volume" => Self::Volume(row.get("value")?.as_f64()?.clamp(0.0, 1.0)),
            "transfer" => Self::Transfer {
                track_id,
                track: TransferTrack::parse(row),
                position_ms: row
                    .get("positionMs")
                    .and_then(Value::as_u64)
                    .map(|position| position.min(MAX_POSITION_MS)),
            },
            "play_track" => {
                let rows = row.get("tracks")?.as_array()?;
                if rows.is_empty() || rows.len() > MAX_PLAY_TRACKS {
                    return None;
                }
                let tracks: Vec<TransferTrack> = rows
                    .iter()
                    .filter_map(TransferTrack::parse_summary)
                    .collect();
                if tracks.len() != rows.len() {
                    return None;
                }
                let index = row.get("index")?.as_u64()? as usize;
                if index >= tracks.len() {
                    return None;
                }
                Self::PlayTrack {
                    tracks,
                    index,
                    position_ms: row
                        .get("positionMs")
                        .and_then(Value::as_u64)
                        .map(|position| position.min(MAX_POSITION_MS)),
                }
            }
            _ => return None,
        })
    }
}

#[derive(Clone, Debug, Default, PartialEq)]
pub struct Heartbeat {
    pub active: bool,
    /// Commands in ascending seq order, each with its queue seq.
    pub commands: Vec<(u64, Command)>,
    pub latest_seq: u64,
    /// The active device's live state, for a passive controller to mirror.
    pub listening: Option<ListeningSnapshot>,
}

/// The active device's live state as of one heartbeat reply.
#[derive(Clone, Debug, PartialEq)]
pub struct ListeningSnapshot {
    pub device_id: String,
    pub name: String,
    pub kind: String,
    pub track: Option<TransferTrack>,
    pub position_ms: u64,
    pub playing: bool,
    pub volume: f64,
    /// Milliseconds since that device's last heartbeat when the reply was
    /// built; the mirror advances the playhead by this before ticking on.
    pub age_ms: u64,
}

impl ListeningSnapshot {
    /// The mirrored playhead, ticking locally between heartbeat replies.
    ///
    /// `elapsed_ms` is the time since this reply arrived. A stopped remote
    /// does not drift forward; a playing one does.
    pub fn position(&self, elapsed_ms: u64) -> u64 {
        // Staleness only counts as drift while the remote plays: a paused
        // playhead stands still however old its last report is.
        let drift = if self.playing {
            self.age_ms.saturating_add(elapsed_ms)
        } else {
            0
        };
        self.position_ms
            .saturating_add(drift)
            .min(MAX_POSITION_MS)
    }
}

fn parse_listening(value: &Value) -> Option<ListeningSnapshot> {
    let row = value.get("listening")?;
    if row.is_null() {
        return None;
    }
    let row = row.as_object()?;
    let device_id = row.get("deviceId")?.as_str()?.to_owned();
    let name = summary_text(row.get("name"))?;
    let kind = row
        .get("kind")
        .and_then(Value::as_str)
        .unwrap_or("device")
        .to_owned();
    // A malformed summary degrades the mirror to no track rather than
    // dropping the reply.
    let track = match row.get("track") {
        Some(value) if !value.is_null() => TransferTrack::parse_summary(value),
        _ => None,
    };
    Some(ListeningSnapshot {
        device_id,
        name,
        kind,
        track,
        position_ms: row
            .get("positionMs")?
            .as_u64()
            .map(|position| position.min(MAX_POSITION_MS))?,
        playing: row.get("playing")?.as_bool()?,
        volume: row.get("volume")?.as_f64()?.clamp(0.0, 1.0),
        age_ms: row.get("ageMs")?.as_u64()?.min(MAX_POSITION_MS),
    })
}

/// Parses one heartbeat reply. Unknown actions and malformed rows are skipped
/// so a newer server cannot wedge an older client; seq order is restored.
pub fn parse_heartbeat(value: &Value) -> Result<Heartbeat, String> {
    let active = value
        .get("active")
        .and_then(Value::as_bool)
        .ok_or("Invalid playback heartbeat.")?;
    let rows = value
        .get("commands")
        .and_then(Value::as_array)
        .ok_or("Invalid playback heartbeat.")?;
    let mut parsed: Vec<(u64, Command)> = rows
        .iter()
        .filter_map(|row| {
            let seq = row.get("seq").and_then(Value::as_u64)?;
            if seq == 0 {
                return None;
            }
            Command::parse(row).map(|command| (seq, command))
        })
        .collect();
    parsed.sort_by_key(|(seq, _)| *seq);
    let mut commands = Vec::with_capacity(parsed.len());
    let mut latest_seq = 0;
    for (seq, command) in parsed {
        if seq <= latest_seq {
            continue;
        }
        latest_seq = seq;
        commands.push((seq, command));
    }
    Ok(Heartbeat {
        active,
        commands,
        latest_seq,
        listening: parse_listening(value),
    })
}

/// Builds the POST body for `/v1/playback/command` for a transport press.
///
/// A controller that is not the active device sends these instead of playing
/// locally; transport never claims the session. `value` is Null, a volume,
/// or a seek position in whole milliseconds (the server rejects floats).
pub fn command_body(action: &str, target: &str, value: Value) -> Value {
    json!({
        "action": action,
        "target": target,
        "value": value,
        "trackId": null,
    })
}

/// Builds the POST body for a `play_track` command: the queue a local play
/// would have started, delivered to the active device instead.
pub fn play_track_body(
    target: &str,
    tracks: &[Track],
    index: usize,
    position_ms: Option<u64>,
) -> Result<Value, String> {
    if tracks.is_empty() || tracks.len() > MAX_PLAY_TRACKS {
        return Err("That queue is too large to send to another device.".to_owned());
    }
    if index >= tracks.len() {
        return Err("No recording was selected.".to_owned());
    }
    let summaries: Vec<Value> = tracks
        .iter()
        .filter(|track| valid_track_id(&track.id))
        .map(|track| {
            let mut summary = json!({
                "id": track.id,
                "title": track.name,
                "artist": track.artist_line(),
            });
            // A receiver's mirror needs a real seek bar, so the summary
            // carries the duration whenever this device knows it.
            if track.duration_ms > 0 {
                summary["durationMs"] = json!(track.duration_ms);
            }
            summary
        })
        .collect();
    if summaries.len() != tracks.len() {
        return Err("That queue holds a recording another device cannot play.".to_owned());
    }
    Ok(json!({
        "action": "play_track",
        "target": target,
        "tracks": summaries,
        "index": index,
        "positionMs": position_ms,
    }))
}

/// Builds the POST body for `/v1/playback/heartbeat`.
///
/// `claim` is true only while this device is producing audio without being
/// the active one (a network blip lost the session); the server honours it
/// only while the holder is idle. Transport presses never claim.
pub fn heartbeat_body(
    identity: &DeviceIdentity,
    track: Option<&Track>,
    position_ms: u64,
    playing: bool,
    volume: f64,
    claim: bool,
) -> Value {
    let track = track
        .filter(|track| valid_track_id(&track.id))
        .map(|track| {
            let mut summary = json!({
                "id": track.id,
                "title": track.name,
                "artist": track.artist_line(),
            });
            // A mirror needs a real seek bar, so the summary carries the
            // duration whenever this device knows it.
            if track.duration_ms > 0 {
                summary["durationMs"] = json!(track.duration_ms);
            }
            summary
        });
    json!({
        "device": {
            "id": identity.id,
            "name": identity.name,
            "kind": DEVICE_KIND,
        },
        "track": track,
        "positionMs": position_ms.min(MAX_POSITION_MS),
        "playing": playing,
        "volume": volume.clamp(0.0, 1.0),
        "claim": claim,
    })
}

/// A device as listed by `GET /v1/playback/devices`.
#[derive(Clone, Debug, PartialEq)]
pub struct DeviceRow {
    pub id: String,
    pub name: String,
    pub kind: String,
    pub playing: bool,
    pub active: bool,
    pub track_title: Option<String>,
    pub position_ms: u64,
}

pub fn parse_devices(value: &Value) -> Result<Vec<DeviceRow>, String> {
    let rows = value
        .get("devices")
        .and_then(Value::as_array)
        .ok_or("Invalid devices response.")?;
    Ok(rows
        .iter()
        .filter_map(|row| {
            let id = row.get("id").and_then(Value::as_str)?;
            if !valid_device_id(id) {
                return None;
            }
            Some(DeviceRow {
                id: id.to_owned(),
                name: row
                    .get("name")
                    .and_then(Value::as_str)
                    .map(sanitize_name)
                    .filter(|name| !name.is_empty())
                    .unwrap_or_else(|| "Ember device".to_owned()),
                kind: row
                    .get("kind")
                    .and_then(Value::as_str)
                    .map(sanitize_name)
                    .filter(|kind| !kind.is_empty())
                    .unwrap_or_else(|| "device".to_owned()),
                playing: row.get("playing").and_then(Value::as_bool).unwrap_or(false),
                active: row.get("active").and_then(Value::as_bool).unwrap_or(false),
                track_title: row
                    .get("track")
                    .and_then(|track| track.get("title"))
                    .and_then(Value::as_str)
                    .map(str::to_owned),
                position_ms: row
                    .get("positionMs")
                    .and_then(Value::as_u64)
                    .unwrap_or(0)
                    .min(MAX_POSITION_MS),
            })
        })
        .collect())
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum ActiveChange {
    #[default]
    Unchanged,
    Gained,
    Lost,
}

#[derive(Clone, Debug, Default, PartialEq)]
pub struct HeartbeatUpdate {
    pub commands: Vec<Command>,
    pub change: ActiveChange,
}

/// Client-side bookkeeping: who is active, which seqs were already applied,
/// the mirrored remote session, and the poll cadence.
pub struct PlaybackSync {
    identity: DeviceIdentity,
    pub active: bool,
    pub reachable: bool,
    pub inflight: bool,
    pub devices_inflight: bool,
    pub devices: Vec<DeviceRow>,
    /// The active device's live state when this device is not the active one.
    pub listening: Option<ListeningSnapshot>,
    /// When the current `listening` snapshot arrived, for local ticking.
    listening_at: Option<Instant>,
    last_seq: u64,
    last_heartbeat: Option<Instant>,
    last_devices: Option<Instant>,
    /// How long the last completed heartbeat request took. A reply that
    /// came straight back was not a hold: the server had something to say
    /// already, so this device must not ask again at once.
    last_hold: Duration,
    long_poll: bool,
    plain_heartbeats: u32,
}

impl PlaybackSync {
    pub fn new() -> Self {
        Self::with_identity(DeviceIdentity::load())
    }

    pub fn with_identity(identity: DeviceIdentity) -> Self {
        Self {
            identity,
            active: false,
            reachable: false,
            inflight: false,
            devices_inflight: false,
            devices: Vec::new(),
            listening: None,
            listening_at: None,
            last_seq: 0,
            last_heartbeat: None,
            last_devices: None,
            last_hold: Duration::ZERO,
            long_poll: true,
            plain_heartbeats: 0,
        }
    }

    /// Zero in the fallback cadence, otherwise the long-poll hold.
    pub fn wait_seconds(&self) -> u32 {
        if self.long_poll {
            LONG_POLL_WAIT_SECS
        } else {
            0
        }
    }

    pub fn identity(&self) -> &DeviceIdentity {
        &self.identity
    }

    /// The claim-recovery flag: this device is producing audio but a blip
    /// lost it the active slot. The server takes it back only while the
    /// holder is idle, so a controller can never steal a session.
    pub fn claim_recovery(&self, playing: bool) -> bool {
        playing && !self.active
    }

    /// The remote session this device mirrors, if another device is active.
    pub fn mirrored(&self) -> Option<&ListeningSnapshot> {
        if self.active {
            return None;
        }
        self.listening.as_ref()
    }

    /// The mirrored playhead right now, ticking between heartbeat replies.
    pub fn mirror_position(&self, now: Instant) -> Option<u64> {
        let snapshot = self.mirrored()?;
        let elapsed = self
            .listening_at
            .map(|at| now.duration_since(at).as_millis() as u64)
            .unwrap_or(0);
        Some(snapshot.position(elapsed))
    }

    pub fn heartbeat_due(&self, now: Instant) -> bool {
        if self.inflight {
            return false;
        }
        // A long poll the server actually held returns exactly when
        // something happened, so the next poll starts immediately. A reply
        // that came straight back was not a hold - the server had a queue to
        // report already - and polling again at once would spin: replies
        // would follow replies, trip the server's rate limit, and starve
        // every other call. Those fall back to the normal cadence.
        let interval = if self.long_poll && self.last_hold >= LONG_POLL_MIN_HOLD {
            Duration::ZERO
        } else {
            HEARTBEAT_INTERVAL
        };
        self.last_heartbeat
            .is_none_or(|last| now.duration_since(last) >= interval)
    }

    pub fn begin_heartbeat(&mut self, now: Instant) {
        self.last_heartbeat = Some(now);
        self.inflight = true;
    }

    /// Finish a heartbeat request. `now` is when the reply (or the failure)
    /// arrived: the gap since the request started says whether the server
    /// held it.
    pub fn finish_heartbeat(&mut self, reachable: bool, now: Instant) {
        self.inflight = false;
        self.last_hold = self
            .last_heartbeat
            .map(|last| now.saturating_duration_since(last))
            .unwrap_or(Duration::ZERO);
        self.reachable = reachable;
        if reachable {
            if !self.long_poll {
                self.plain_heartbeats = self.plain_heartbeats.saturating_add(1);
                if self.plain_heartbeats >= PLAIN_HEARTBEATS_BEFORE_LONG_POLL_RETRY {
                    self.long_poll = true;
                    self.plain_heartbeats = 0;
                }
            }
        } else if self.long_poll {
            // A long poll that could not complete would leave controls waiting
            // up to twenty seconds for a reply, so fall back to plain polling.
            self.long_poll = false;
            self.plain_heartbeats = 0;
        }
    }

    pub fn devices_due(&self, now: Instant) -> bool {
        !self.devices_inflight
            && self
                .last_devices
                .is_none_or(|last| now.duration_since(last) >= DEVICES_INTERVAL)
    }

    pub fn begin_devices(&mut self, now: Instant) {
        self.last_devices = Some(now);
        self.devices_inflight = true;
    }

    pub fn finish_devices(&mut self, reachable: bool) {
        self.devices_inflight = false;
        self.reachable = reachable;
        if !reachable {
            self.devices.clear();
        }
    }

    /// Applies a heartbeat reply's active flag, mirror snapshot and
    /// already-seen commands.
    pub fn observe_heartbeat(&mut self, heartbeat: Heartbeat) -> HeartbeatUpdate {
        let was_active = self.active;
        self.active = heartbeat.active;
        self.listening = if self.active {
            // A device mirrors only while it is not the one playing.
            None
        } else {
            heartbeat.listening
        };
        self.listening_at = self.listening.as_ref().map(|_| Instant::now());
        let change = match (was_active, self.active) {
            (false, true) => ActiveChange::Gained,
            (true, false) => ActiveChange::Lost,
            _ => ActiveChange::Unchanged,
        };
        // The server drains commands on read, so every returned command is new.
        // Do not filter by the previous seq: a device that timed out starts a
        // fresh queue at seq 1 again, and those commands must still apply.
        let commands = heartbeat
            .commands
            .into_iter()
            .map(|(_, command)| command)
            .collect();
        self.last_seq = self.last_seq.max(heartbeat.latest_seq);
        HeartbeatUpdate { commands, change }
    }

    pub fn mark_transferred(&mut self) {
        self.active = false;
        self.listening = None;
        self.listening_at = None;
    }

    pub fn other_devices(&self) -> impl Iterator<Item = &DeviceRow> {
        self.devices
            .iter()
            .filter(|device| device.id != self.identity.id)
    }

    pub fn has_other_devices(&self) -> bool {
        self.other_devices().next().is_some()
    }

    pub fn set_devices(&mut self, devices: Vec<DeviceRow>) {
        self.devices = devices;
    }
}

/// The pieces of the player a command touches. The real implementation lives
/// in `app.rs`; tests use a plain fake so command semantics stay pure.
pub trait Transport {
    fn is_playing(&self) -> bool;
    fn play(&mut self);
    fn pause(&mut self);
    fn next(&mut self);
    fn previous(&mut self);
    fn seek(&mut self, position_ms: u64);
    fn set_volume(&mut self, position: f64);
    fn transfer(
        &mut self,
        track_id: Option<&str>,
        track: Option<&TransferTrack>,
        position_ms: Option<u64>,
    );
    fn play_track(
        &mut self,
        tracks: &[TransferTrack],
        index: usize,
        position_ms: Option<u64>,
    );
}

/// Applies one command idempotently: replaying play/pause must not toggle.
pub fn apply(command: &Command, transport: &mut impl Transport) {
    match command {
        Command::Play => {
            if !transport.is_playing() {
                transport.play();
            }
        }
        Command::Pause => {
            if transport.is_playing() {
                transport.pause();
            }
        }
        Command::Next => transport.next(),
        Command::Previous => transport.previous(),
        Command::Seek(position) => transport.seek((*position).min(MAX_POSITION_MS)),
        Command::Volume(position) => transport.set_volume(position.clamp(0.0, 1.0)),
        Command::Transfer {
            track_id,
            track,
            position_ms,
        } => transport.transfer(
            track_id.as_deref(),
            track.as_ref(),
            position_ms.map(|position| position.min(MAX_POSITION_MS)),
        ),
        Command::PlayTrack {
            tracks,
            index,
            position_ms,
        } => transport.play_track(
            tracks,
            *index,
            position_ms.map(|position| position.min(MAX_POSITION_MS)),
        ),
    }
}

// -- networking ---------------------------------------------------------

fn connection() -> Result<(String, String), String> {
    let (server, key) = crate::library::connection_fields();
    let uri = glib::Uri::parse(&server, glib::UriFlags::NONE)
        .map_err(|_| "Save your Ember server connection first.")?;
    let local = matches!(
        uri.host().as_deref(),
        Some("localhost" | "127.0.0.1" | "::1")
    );
    if key.is_empty()
        || uri.userinfo().is_some()
        || uri.query().is_some()
        || uri.fragment().is_some()
        || !(uri.scheme() == "https" || (uri.scheme() == "http" && local))
    {
        return Err("Use HTTPS for the Ember server connection.".into());
    }
    Ok((server.trim_end_matches('/').to_owned(), key))
}

pub fn configured() -> bool {
    connection().is_ok()
}

async fn request(
    method: &str,
    path: &str,
    body: Option<&Value>,
    limit: usize,
    timeout_secs: u32,
) -> Result<Value, String> {
    let (server, key) = connection()?;
    let session = soup::Session::new();
    session.set_timeout(timeout_secs);
    let message = soup::Message::new(method, &format!("{server}{path}"))
        .map_err(|_| "Invalid server address.")?;
    message.set_flags(soup::MessageFlags::NO_REDIRECT);
    message
        .request_headers()
        .ok_or("Invalid request.")?
        .append("Authorization", &format!("Bearer {key}"));
    if let Some(body) = body {
        let bytes = glib::Bytes::from_owned(
            serde_json::to_vec(body).map_err(|_| "Invalid request.")?,
        );
        message.set_request_body_from_bytes(Some("application/json"), Some(&bytes));
    }
    let stream = session
        .send_future(&message, glib::Priority::DEFAULT)
        .await
        .map_err(|_| "Ember server is unavailable.")?;
    let mut data = Vec::new();
    loop {
        let chunk = stream
            .read_bytes_future(4096, glib::Priority::DEFAULT)
            .await
            .map_err(|_| "Could not read server response.")?;
        if chunk.is_empty() {
            break;
        }
        data.extend_from_slice(chunk.as_ref());
        if data.len() > limit {
            return Err("Server response is too large.".into());
        }
    }
    let value: Value = serde_json::from_slice(&data).map_err(|_| "Invalid server response.")?;
    if message.status() != soup::Status::Ok {
        return Err(format!(
            "Playback sync failed: {}",
            value["error"]["message"]
                .as_str()
                .unwrap_or("the Ember server refused the request.")
                .chars()
                .take(300)
                .collect::<String>()
        ));
    }
    Ok(value)
}

pub async fn heartbeat(body: &Value, wait_seconds: u32) -> Result<Value, String> {
    let wait_seconds = wait_seconds.min(25);
    request(
        "POST",
        &format!("/v1/playback/heartbeat?wait_seconds={wait_seconds}"),
        Some(body),
        MAX_HEARTBEAT_BYTES,
        LONG_POLL_TIMEOUT_SECS,
    )
    .await
}

pub async fn devices() -> Result<Value, String> {
    request(
        "GET",
        "/v1/playback/devices",
        None,
        MAX_DEVICES_BYTES,
        REQUEST_TIMEOUT_SECS,
    )
    .await
}

pub async fn transfer_to(device_id: &str, track_id: Option<&str>) -> Result<Value, String> {
    let body = json!({
        "action": "transfer",
        "target": device_id,
        "value": null,
        "trackId": track_id,
    });
    request(
        "POST",
        "/v1/playback/command",
        Some(&body),
        16 * 1024,
        REQUEST_TIMEOUT_SECS,
    )
    .await
}

/// Sends one command (transport or play_track, as its body was built) to
/// the target device.
pub async fn send_command(body: &Value) -> Result<Value, String> {
    request(
        "POST",
        "/v1/playback/command",
        Some(body),
        16 * 1024,
        REQUEST_TIMEOUT_SECS,
    )
    .await
}

// -- device picker widget ----------------------------------------------

/// The contents of one picker row; `app.rs` wraps it in a clickable button.
pub fn device_row_content(device: &DeviceRow, is_self: bool) -> gtk4::Box {
    let row = gtk4::Box::new(gtk4::Orientation::Horizontal, 10);
    row.set_margin_top(6);
    row.set_margin_bottom(6);
    row.set_margin_start(8);
    row.set_margin_end(8);
    let icon = gtk4::Image::from_icon_name(if device.kind == "desktop" {
        "computer-symbolic"
    } else {
        "phone-symbolic"
    });
    icon.set_pixel_size(16);
    icon.add_css_class("device-icon");
    let text = gtk4::Box::new(gtk4::Orientation::Vertical, 1);
    text.set_hexpand(true);
    let name = gtk4::Label::new(Some(&device.name));
    name.set_xalign(0.0);
    name.add_css_class("device-name");
    let state = if device.playing { "Playing" } else { "Paused" };
    // The local row is the "listen here" target: tapping it brings playback
    // back to this device.
    let owner = if is_self { "This device" } else { &device.kind };
    let status = gtk4::Label::new(Some(&format!("{owner} · {state}")));
    status.set_xalign(0.0);
    status.add_css_class("device-status");
    text.append(&name);
    text.append(&status);
    row.append(&icon);
    row.append(&text);
    if device.active {
        let check = gtk4::Image::from_icon_name("object-select-symbolic");
        check.set_pixel_size(14);
        check.add_css_class("device-active");
        row.append(&check);
    }
    row
}

#[cfg(test)]
mod tests {
    use super::*;

    fn track(id: &str, name: &str) -> Track {
        Track {
            id: id.to_owned(),
            name: name.to_owned(),
            artists: vec!["Test Artist".to_owned()],
            album: String::new(),
            duration_ms: 180_000,
            artwork_url: None,
            gain_db: None,
            peak: None,
        }
    }

    fn identity() -> DeviceIdentity {
        DeviceIdentity {
            id: "desktop-one".to_owned(),
            name: "Studio".to_owned(),
        }
    }

    #[derive(Default)]
    struct FakeTransport {
        playing: bool,
        position: u64,
        volume: f64,
        queue: Vec<&'static str>,
        index: usize,
        transferred: Option<(Option<String>, Option<TransferTrack>, Option<u64>)>,
        played: Option<(Vec<TransferTrack>, usize, Option<u64>)>,
        plays: u32,
        pauses: u32,
    }

    impl Transport for FakeTransport {
        fn is_playing(&self) -> bool {
            self.playing
        }
        fn play(&mut self) {
            self.plays += 1;
            self.playing = true;
        }
        fn pause(&mut self) {
            self.pauses += 1;
            self.playing = false;
        }
        fn next(&mut self) {
            if self.index + 1 < self.queue.len() {
                self.index += 1;
            }
        }
        fn previous(&mut self) {
            self.index = self.index.saturating_sub(1);
        }
        fn seek(&mut self, position_ms: u64) {
            self.position = position_ms;
        }
        fn set_volume(&mut self, position: f64) {
            self.volume = position;
        }
        fn transfer(
            &mut self,
            track_id: Option<&str>,
            track: Option<&TransferTrack>,
            position_ms: Option<u64>,
        ) {
            self.transferred = Some((
                track_id.map(str::to_owned),
                track.cloned(),
                position_ms,
            ));
            self.playing = true;
            if let Some(position) = position_ms {
                self.position = position.min(MAX_POSITION_MS);
            }
        }
        fn play_track(
            &mut self,
            tracks: &[TransferTrack],
            index: usize,
            position_ms: Option<u64>,
        ) {
            self.played = Some((tracks.to_vec(), index, position_ms));
            self.playing = true;
            if let Some(position) = position_ms {
                self.position = position.min(MAX_POSITION_MS);
            }
        }
    }

    #[test]
    fn heartbeat_payload_carries_the_current_transport_state() {
        let body = heartbeat_body(
            &identity(),
            Some(&track("0123456789abcdef", "Test Song")),
            1234,
            true,
            0.7,
            false,
        );
        assert_eq!(
            body,
            json!({
                "device": {"id": "desktop-one", "name": "Studio", "kind": "desktop"},
                "track": {"id": "0123456789abcdef", "title": "Test Song", "artist": "Test Artist", "durationMs": 180000},
                "positionMs": 1234,
                "playing": true,
                "volume": 0.7,
                "claim": false,
            })
        );

        // A track with a non-canonical id is omitted rather than rejected.
        let empty = heartbeat_body(&identity(), Some(&track("bad", "Bad")), 0, false, 1.4, true);
        assert_eq!(empty["track"], Value::Null);
        assert_eq!(empty["volume"], 1.0);
        assert_eq!(empty["claim"], true);
    }

    #[test]
    fn heartbeat_parses_seq_order_and_skips_unknown_actions() {
        let value = json!({
            "active": true,
            "commands": [
                {"seq": 3, "action": "seek", "value": 5000, "trackId": null},
                {"seq": 1, "action": "play", "value": null, "trackId": null},
                {"seq": 2, "action": "volume", "value": 0.25, "trackId": null},
                {"seq": 2, "action": "pause", "value": null, "trackId": null},
                {"seq": 4, "action": "warp", "value": null, "trackId": null},
                {"seq": 5, "action": "transfer", "value": null, "trackId": "0123456789abcdef",
                 "positionMs": 12_500},
                {"seq": 6, "action": "transfer", "value": null, "trackId": null},
            ],
        });
        let heartbeat = parse_heartbeat(&value).expect("heartbeat");
        assert!(heartbeat.active);
        assert_eq!(heartbeat.latest_seq, 6);
        assert_eq!(
            heartbeat.commands,
            vec![
                (1, Command::Play),
                (2, Command::Volume(0.25)),
                (3, Command::Seek(5000)),
                (5, Command::Transfer {
                    track_id: Some("0123456789abcdef".to_owned()),
                    track: None,
                    position_ms: Some(12_500),
                }),
                (6, Command::Transfer {
                    track_id: None,
                    track: None,
                    position_ms: None,
                }),
            ]
        );

        assert!(parse_heartbeat(&json!({"commands": []})).is_err());
    }

    #[test]
    fn commands_drive_a_fake_player_and_queue_idempotently() {
        let mut player = FakeTransport {
            playing: false,
            position: 0,
            volume: 0.7,
            queue: vec!["A", "B", "C"],
            index: 0,
            ..FakeTransport::default()
        };
        apply(&Command::Play, &mut player);
        assert!(player.playing);
        assert_eq!(player.plays, 1);
        // A replayed play must not restart or toggle the stream.
        apply(&Command::Play, &mut player);
        assert_eq!(player.plays, 1);

        apply(&Command::Next, &mut player);
        assert_eq!(player.queue[player.index], "B");
        apply(&Command::Next, &mut player);
        apply(&Command::Next, &mut player);
        assert_eq!(player.queue[player.index], "C", "next stops at the end");

        apply(&Command::Previous, &mut player);
        assert_eq!(player.queue[player.index], "B");

        apply(&Command::Seek(9_000), &mut player);
        assert_eq!(player.position, 9_000);
        // Seek is bounded by the wire contract.
        apply(&Command::Seek(u64::MAX), &mut player);
        assert_eq!(player.position, MAX_POSITION_MS);

        // Volume is a slider position, never a pre-cubed amplitude.
        apply(&Command::Volume(0.5), &mut player);
        assert_eq!(player.volume, 0.5);

        apply(&Command::Pause, &mut player);
        assert!(!player.playing);
        assert_eq!(player.pauses, 1);
        apply(&Command::Pause, &mut player);
        assert_eq!(player.pauses, 1);

        apply(
            &Command::Transfer {
                track_id: Some("0123456789abcdef".to_owned()),
                track: None,
                position_ms: None,
            },
            &mut player,
        );
        assert_eq!(
            player.transferred,
            Some((Some("0123456789abcdef".to_owned()), None, None))
        );
    }

    #[test]
    fn transfer_seeks_to_the_handoff_position_and_only_then() {
        let mut player = FakeTransport {
            playing: false,
            position: 4_200,
            ..FakeTransport::default()
        };

        // A phase-1 server (or a transfer with no live source) carries no
        // position: the receiving track starts where it always did.
        apply(
            &Command::Transfer {
                track_id: Some("0123456789abcdef".to_owned()),
                track: None,
                position_ms: None,
            },
            &mut player,
        );
        assert_eq!(player.position, 4_200);
        assert!(player.playing);

        apply(
            &Command::Transfer {
                track_id: Some("0123456789abcdef".to_owned()),
                track: None,
                position_ms: Some(61_300),
            },
            &mut player,
        );
        assert_eq!(player.position, 61_300);
        assert_eq!(
            player.transferred,
            Some((Some("0123456789abcdef".to_owned()), None, Some(61_300)))
        );

        // The handoff position is bounded like every other wire position.
        apply(
            &Command::Transfer {
                track_id: None,
                track: None,
                position_ms: Some(u64::MAX),
            },
            &mut player,
        );
        assert_eq!(player.position, MAX_POSITION_MS);
    }

    #[test]
    fn transfer_commands_carry_the_source_track_summary() {
        let summary = TransferTrack {
            id: "0123456789abcdef".to_owned(),
            title: "Source Song".to_owned(),
            artist: "One · Two".to_owned(),
            duration_ms: Some(212_000),
        };
        let value = json!({
            "active": false,
            "commands": [
                {"seq": 1, "action": "transfer", "value": null,
                 "trackId": "0123456789abcdef", "positionMs": 12_500,
                 "track": {"id": "0123456789abcdef", "title": "Source Song",
                           "artist": "One · Two", "durationMs": 212_000}},
                // A malformed summary is ignored; the command still parses.
                {"seq": 2, "action": "transfer", "value": null,
                 "trackId": "0123456789abcdef",
                 "track": {"id": "short", "title": "Nope", "artist": "Nope"}},
                {"seq": 3, "action": "transfer", "value": null,
                 "trackId": "0123456789abcdef",
                 "track": {"id": "0123456789abcdef", "title": "", "artist": "One"}},
                {"seq": 4, "action": "transfer", "value": null,
                 "trackId": "0123456789abcdef", "track": "not-an-object"},
            ],
        });
        let heartbeat = parse_heartbeat(&value).expect("heartbeat");
        assert_eq!(
            heartbeat.commands,
            vec![
                (1, Command::Transfer {
                    track_id: Some("0123456789abcdef".to_owned()),
                    track: Some(summary.clone()),
                    position_ms: Some(12_500),
                }),
                (2, Command::Transfer {
                    track_id: Some("0123456789abcdef".to_owned()),
                    track: None,
                    position_ms: None,
                }),
                (3, Command::Transfer {
                    track_id: Some("0123456789abcdef".to_owned()),
                    track: None,
                    position_ms: None,
                }),
                (4, Command::Transfer {
                    track_id: Some("0123456789abcdef".to_owned()),
                    track: None,
                    position_ms: None,
                }),
            ]
        );

        // The summary becomes a playable track without inventing metadata
        // beyond what the source reported (its duration, in particular).
        let track = summary.to_track();
        assert_eq!(track.id, "0123456789abcdef");
        assert_eq!(track.name, "Source Song");
        assert_eq!(track.artist_line(), "One · Two");
        assert_eq!(track.duration_ms, 212_000);
        assert!(track.validate().is_ok());

        let mut player = FakeTransport::default();
        apply(
            &Command::Transfer {
                track_id: Some("0123456789abcdef".to_owned()),
                track: Some(summary.clone()),
                position_ms: Some(9_000),
            },
            &mut player,
        );
        assert_eq!(
            player.transferred,
            Some((Some("0123456789abcdef".to_owned()), Some(summary), Some(9_000)))
        );
    }

    #[test]
    fn play_track_commands_carry_a_queue_and_its_index() {
        let value = json!({
            "active": false,
            "commands": [
                {"seq": 1, "action": "play_track", "value": null,
                 "tracks": [{"id": "0123456789abcdef", "title": "One", "artist": "A"},
                            {"id": "fedcba9876543210", "title": "Two", "artist": "B",
                             "durationMs": 60_000}],
                 "index": 1, "positionMs": 4_000},
                // A track with a bad id drops the command, not the heartbeat.
                {"seq": 2, "action": "play_track", "value": null,
                 "tracks": [{"id": "nope", "title": "One", "artist": "A"}],
                 "index": 0},
                // The index must name a track.
                {"seq": 3, "action": "play_track", "value": null,
                 "tracks": [{"id": "0123456789abcdef", "title": "One", "artist": "A"}],
                 "index": 3},
            ],
        });
        let heartbeat = parse_heartbeat(&value).unwrap();
        assert_eq!(heartbeat.commands.len(), 1);
        let (seq, command) = &heartbeat.commands[0];
        assert_eq!(*seq, 1);
        let Command::PlayTrack {
            tracks,
            index,
            position_ms,
        } = command
        else {
            panic!("expected a play_track command");
        };
        assert_eq!(*index, 1);
        assert_eq!(*position_ms, Some(4_000));
        assert_eq!(tracks.len(), 2);
        assert_eq!(tracks[1].duration_ms, Some(60_000));

        let mut player = FakeTransport::default();
        apply(command, &mut player);
        assert_eq!(player.played.as_ref().map(|(_, index, _)| *index), Some(1));
        assert_eq!(player.position, 4_000);
    }

    #[test]
    fn play_track_bodies_carry_the_duration_for_mirrors() {
        let body = play_track_body("desktop-one", &[track("0123456789abcdef", "One")], 0, None)
            .expect("play_track body");
        assert_eq!(
            body,
            json!({
                "action": "play_track",
                "target": "desktop-one",
                "tracks": [{"id": "0123456789abcdef", "title": "One",
                            "artist": "Test Artist", "durationMs": 180_000}],
                "index": 0,
                "positionMs": null,
            })
        );
    }

    #[test]
    fn a_mirror_follows_the_active_devices_playhead() {
        let mut sync = PlaybackSync::with_identity(identity());
        let now = Instant::now();
        // No active device: this one plays locally.
        assert!(sync.mirrored().is_none());
        assert!(sync.claim_recovery(true));

        sync.observe_heartbeat(Heartbeat {
            active: false,
            commands: Vec::new(),
            latest_seq: 0,
            listening: Some(ListeningSnapshot {
                device_id: "iphone".to_owned(),
                name: "iPhone".to_owned(),
                kind: "iphone".to_owned(),
                track: Some(TransferTrack {
                    id: "0123456789abcdef".to_owned(),
                    title: "Source Song".to_owned(),
                    artist: "One".to_owned(),
                    duration_ms: Some(212_000),
                }),
                position_ms: 10_000,
                playing: true,
                volume: 0.5,
                age_ms: 800,
            }),
        });
        let snapshot = sync.mirrored().expect("mirroring the active device");
        assert_eq!(snapshot.device_id, "iphone");
        // A mirror is silent: its presses claim nothing.
        assert!(!sync.claim_recovery(false));
        // The mirror's playhead keeps ticking between heartbeats.
        assert_eq!(sync.mirror_position(now), Some(10_800));

        // Taking the session here ends the mirror.
        sync.mark_transferred();
        assert!(sync.mirrored().is_none());
        assert_eq!(sync.mirror_position(now), None);
    }

    #[test]
    fn a_mirrors_playhead_is_bounded_by_the_stream() {
        let mut at = ListeningSnapshot {
            device_id: "iphone".to_owned(),
            name: "iPhone".to_owned(),
            kind: "iphone".to_owned(),
            track: None,
            position_ms: 0,
            playing: true,
            volume: 0.5,
            age_ms: 0,
        };
        // A jittered heartbeat can only move the playhead forward a little;
        // clamped at zero when the source reports a fresh start.
        assert_eq!(at.position(0), 0);
        at.position_ms = 50;
        at.age_ms = 1_000;
        at.playing = true;
        assert_eq!(at.position(500), 1_550);
        at.playing = false;
        assert_eq!(at.position(9_999), 50);
    }

    #[test]
    fn active_bookkeeping_reports_gain_and_loss() {
        let mut sync = PlaybackSync::with_identity(identity());
        let heartbeat = |active| Heartbeat {
            active,
            ..Heartbeat::default()
        };
        assert_eq!(
            sync.observe_heartbeat(heartbeat(false)).change,
            ActiveChange::Unchanged
        );
        assert_eq!(
            sync.observe_heartbeat(heartbeat(true)).change,
            ActiveChange::Gained
        );
        assert_eq!(
            sync.observe_heartbeat(heartbeat(true)).change,
            ActiveChange::Unchanged
        );
        assert_eq!(
            sync.observe_heartbeat(heartbeat(false)).change,
            ActiveChange::Lost
        );
        assert!(!sync.active);
        sync.mark_transferred();
        assert!(!sync.active);
    }

    #[test]
    fn each_drained_response_applies_its_commands_once() {
        let mut sync = PlaybackSync::with_identity(identity());
        let update = sync.observe_heartbeat(Heartbeat {
            active: true,
            commands: vec![(1, Command::Play), (2, Command::Next)],
            latest_seq: 2,
            listening: None,
        });
        assert_eq!(update.commands, vec![Command::Play, Command::Next]);
        assert_eq!(sync.last_seq, 2);

        let later = sync.observe_heartbeat(Heartbeat {
            active: true,
            commands: vec![(3, Command::Pause)],
            latest_seq: 3,
            listening: None,
        });
        assert_eq!(later.commands, vec![Command::Pause]);

        // A device that expired on the server starts a new queue at seq 1;
        // those commands are not stale just because this client saw seq 3.
        let restarted = sync.observe_heartbeat(Heartbeat {
            active: true,
            commands: vec![(1, Command::Play)],
            latest_seq: 1,
            listening: None,
        });
        assert_eq!(restarted.commands, vec![Command::Play]);
    }

    #[test]
    fn a_device_only_recovers_a_session_that_is_idle() {
        let mut sync = PlaybackSync::with_identity(identity());
        // Nothing claims on a mere transport press; playing in the dark does.
        assert!(!sync.claim_recovery(false));
        assert!(sync.claim_recovery(true));
        // The active device never recovers: it already owns the session.
        sync.observe_heartbeat(Heartbeat {
            active: true,
            commands: Vec::new(),
            latest_seq: 0,
            listening: None,
        });
        assert!(!sync.claim_recovery(true));

        let body = heartbeat_body(sync.identity(), None, 0, true, 0.5, sync.claim_recovery(true));
        assert_eq!(body["claim"], false);
    }

    #[test]
    fn long_poll_cadence_falls_back_to_plain_polling_and_recovers() {
        let mut sync = PlaybackSync::with_identity(identity());
        let start = Instant::now();
        assert_eq!(sync.wait_seconds(), LONG_POLL_WAIT_SECS);

        // A long poll the server actually held means the queue was empty:
        // poll again at once instead of waiting out the old heartbeat
        // interval.
        sync.begin_heartbeat(start);
        let held = start + Duration::from_secs(LONG_POLL_WAIT_SECS as u64);
        sync.finish_heartbeat(true, held);
        assert!(sync.heartbeat_due(held));
        assert_eq!(sync.wait_seconds(), LONG_POLL_WAIT_SECS);

        // A reply that came straight back was not a hold: the server had a
        // queue to report already. Asking again at once would spin, so the
        // normal cadence applies.
        sync.begin_heartbeat(start);
        sync.finish_heartbeat(true, start);
        assert!(!sync.heartbeat_due(start));
        assert!(sync.heartbeat_due(start + HEARTBEAT_INTERVAL));

        // A long poll that failed (timeout, unreachable server) must not make
        // every control wait 20 s again: fall back to plain polling.
        sync.begin_heartbeat(start);
        sync.finish_heartbeat(false, start);
        assert_eq!(sync.wait_seconds(), 0);
        assert!(!sync.heartbeat_due(start));
        assert!(sync.heartbeat_due(start + HEARTBEAT_INTERVAL));

        for _ in 0..PLAIN_HEARTBEATS_BEFORE_LONG_POLL_RETRY {
            sync.begin_heartbeat(start);
            sync.finish_heartbeat(true, start + HEARTBEAT_INTERVAL);
        }
        assert_eq!(sync.wait_seconds(), LONG_POLL_WAIT_SECS);
    }

    #[test]
    fn instant_replies_cannot_turn_the_heartbeat_into_a_spin() {
        // The server answers a long poll straight away whenever a playback
        // queue exists. Treating that reply as a hold made the device ask
        // again and again, hundreds of times a minute, until the server's
        // rate limit refused every call the owner made.
        let mut sync = PlaybackSync::with_identity(identity());
        let start = Instant::now();
        for step in 0..10 {
            let now = start + HEARTBEAT_INTERVAL * step;
            assert!(sync.heartbeat_due(now));
            sync.begin_heartbeat(now);
            sync.finish_heartbeat(true, now);
            // The next request waits the normal cadence, however often the
            // server replies at once.
            assert!(!sync.heartbeat_due(now));
            assert!(sync.heartbeat_due(now + HEARTBEAT_INTERVAL));
        }
    }

    #[test]
    fn polls_respect_their_intervals_and_inflight_requests() {
        let mut sync = PlaybackSync::with_identity(identity());
        let start = Instant::now();
        assert!(sync.heartbeat_due(start));
        sync.begin_heartbeat(start);
        assert!(!sync.heartbeat_due(start));
        assert!(!sync.heartbeat_due(start + HEARTBEAT_INTERVAL));
        sync.finish_heartbeat(false, start);
        assert!(!sync.reachable);
        // The failure switched to the plain 1.5 s cadence.
        assert_eq!(sync.wait_seconds(), 0);
        assert!(sync.heartbeat_due(start + HEARTBEAT_INTERVAL));

        assert!(sync.devices_due(start));
        sync.begin_devices(start);
        assert!(!sync.devices_due(start));
        assert!(!sync.devices_due(start + DEVICES_INTERVAL));
        sync.finish_devices(false);
        assert!(sync.devices.is_empty());
        assert!(sync.devices_due(start + DEVICES_INTERVAL));
    }

    #[test]
    fn device_rows_parse_and_the_local_device_is_not_offered() {
        let value = json!({
            "devices": [
                {"id": "desktop-one", "name": "Studio", "kind": "desktop",
                 "playing": true, "track": {"title": "Local"}, "positionMs": 10,
                 "volume": 0.5, "active": true, "lastSeenAgeMs": 5},
                {"id": "desktop-two", "name": "Living Room", "kind": "desktop",
                 "playing": false, "track": null, "positionMs": 0,
                 "volume": 0.5, "active": false, "lastSeenAgeMs": 20},
            ]
        });
        let rows = parse_devices(&value).expect("devices");
        assert_eq!(rows.len(), 2);
        assert_eq!(rows[1].name, "Living Room");
        assert_eq!(rows[1].kind, "desktop");
        assert!(!rows[1].playing);
        assert_eq!(rows[1].track_title, None);

        let mut sync = PlaybackSync::with_identity(identity());
        sync.set_devices(rows);
        assert!(sync.has_other_devices());
        assert_eq!(
            sync.other_devices().map(|device| device.id.as_str()).collect::<Vec<_>>(),
            ["desktop-two"]
        );

        // A malformed row is skipped instead of blanking the whole picker.
        let partial = parse_devices(&json!({
            "devices": [
                {"id": "tiny", "name": "Nope"},
                {"id": "desktop-three", "name": "Kitchen", "kind": "desktop",
                 "playing": false, "positionMs": 0, "volume": 0.2, "active": false},
            ]
        }))
        .expect("devices");
        assert_eq!(partial.len(), 1);
        assert!(parse_devices(&json!({})).is_err());
    }

    #[test]
    fn device_identity_is_stable_across_restarts() {
        let directory = tempfile::tempdir().expect("tempdir");
        let path = directory.path().join("playback-device.json");
        let first = DeviceIdentity::load_from(&path);
        assert!(valid_device_id(&first.id));
        assert!(!first.name.is_empty());
        let second = DeviceIdentity::load_from(&path);
        assert_eq!(second, first);

        fs::write(&path, b"{not json").expect("corrupt identity");
        let recovered = DeviceIdentity::load_from(&path);
        assert!(valid_device_id(&recovered.id));
        assert_ne!(recovered.id, first.id);
    }

    #[test]
    fn device_ids_match_the_backend_contract() {
        assert!(valid_device_id("desktop-one"));
        assert!(valid_device_id(&"a".repeat(64)));
        assert!(!valid_device_id("short"));
        assert!(!valid_device_id(&"a".repeat(65)));
        assert!(!valid_device_id("desktop one"));
    }
}
