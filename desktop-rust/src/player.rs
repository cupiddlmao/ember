use gstreamer as gst;
use gstreamer::prelude::*;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::mpsc;
use std::{cell::Cell, rc::Rc};

static NEXT_PLAYER_ID: AtomicU64 = AtomicU64::new(1);

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum PlayerEventKind {
    Playing,
    Eos,
    Error,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct PlayerEvent {
    pub player_id: u64,
    pub kind: PlayerEventKind,
}

/// One playbin and its bus watch for one selected recording.
///
/// Creating a fresh player for each started stream lets the UI reject queued
/// StateChanged/EOS/Error messages by player ID instead of applying them to a
/// newer source on the same reusable pipeline. Child-element state changes are
/// ignored; only the playbin's own Playing state marks the stream ready.
pub struct Player {
    id: u64,
    buffering: Rc<Cell<bool>>,
    playbin: gst::Element,
    volume: Cell<f64>,
    gain: Cell<f64>,
    _bus_watch: gst::bus::BusWatchGuard,
}

impl Player {
    pub fn check_available() -> Result<(), String> {
        gst::init().map_err(|_| "GStreamer could not be initialized.".to_owned())?;
        for factory in ["playbin", "uridecodebin", "souphttpsrc", "autoaudiosink"] {
            if gst::ElementFactory::find(factory).is_none() {
                return Err(format!(
                    "GStreamer is missing the {factory} plugin. Install the base, good, and soup plugin packages."
                ));
            }
        }
        Ok(())
    }

    /// Creates a player. ``authorization`` is sent only to HTTP(S) sources,
    /// which are the local Ember server's authenticated audio route; a cached
    /// file URI never receives it.
    pub fn new(
        events: mpsc::Sender<PlayerEvent>,
        authorization: Option<String>,
    ) -> Result<Self, String> {
        Self::check_available()?;
        let playbin = gst::ElementFactory::make("playbin")
            .build()
            .map_err(|_| "GStreamer playbin could not be created.".to_owned())?;
        if let Some(authorization) = authorization {
            // playbin creates its source element per URI, so the header has
            // to be attached in source-setup rather than to the pipeline.
            playbin.connect("source-setup", false, move |values| {
                let Some(source) = values
                    .get(1)
                    .and_then(|value| value.get::<gst::Element>().ok())
                else {
                    return None;
                };
                if source
                    .factory()
                    .is_some_and(|factory| factory.name() == "souphttpsrc")
                {
                    // gstsouphttpsrc reads each field of the extra-headers
                    // structure as one header name and value.
                    let extra = gst::Structure::builder("extra-headers")
                        .field("Authorization", authorization.as_str())
                        .build();
                    source.set_property("extra-headers", extra);
                }
                None
            });
        }
        let id = NEXT_PLAYER_ID.fetch_add(1, Ordering::SeqCst);
        let bus = playbin
            .bus()
            .ok_or_else(|| "GStreamer playback status is unavailable.".to_owned())?;
        let buffering = Rc::new(Cell::new(false));
        let bus_buffering = buffering.clone();
        let source = playbin.clone().upcast::<gst::Object>();
        let _bus_watch = bus
            .add_watch_local(move |_, message| {
                let kind = match message.view() {
                    gst::MessageView::StateChanged(change)
                        if message.src() == Some(&source)
                            && change.current() == gst::State::Playing =>
                    {
                        Some(PlayerEventKind::Playing)
                    }
                    gst::MessageView::Buffering(change) => {
                        bus_buffering.set(change.percent() < 100);
                        None
                    }
                    gst::MessageView::Eos(..) => Some(PlayerEventKind::Eos),
                    gst::MessageView::Error(_) => Some(PlayerEventKind::Error),
                    _ => None,
                };
                if let Some(kind) = kind {
                    let _ = events.send(PlayerEvent {
                        player_id: id,
                        kind,
                    });
                }
                gst::glib::ControlFlow::Continue
            })
            .map_err(|_| "GStreamer playback status monitoring could not start.".to_owned())?;
        Ok(Self {
            id,
            buffering,
            playbin,
            volume: Cell::new(1.0),
            gain: Cell::new(1.0),
            _bus_watch,
        })
    }

    pub fn id(&self) -> u64 {
        self.id
    }

    /// Sets the volume from a 0–1 slider position.
    ///
    /// playbin's `volume` is a linear amplitude, so a linear slider makes the
    /// top half of its travel sound almost identical: half amplitude is only
    /// about −6 dB. Cubing the position gives equal slider steps roughly
    /// equal loudness steps. Every caller (the 0–100 scale, MPRIS and the
    /// default) keeps sending a plain position; this is the only place the
    /// perceptual curve is applied.
    pub fn set_volume(&self, position: f64) {
        self.volume.set(position);
        self.apply_volume();
    }

    /// Sets the ReplayGain normalization for the recording being played.
    ///
    /// A multiplier of 1.0 (no measurement) leaves the user's volume
    /// untouched; anything else scales it and is capped by the recording's
    /// own peak inside `Track::gain_multiplier`. The multiplier is clamped
    /// again here because the property is a plain amplitude.
    pub fn set_gain_multiplier(&self, multiplier: f64) {
        self.gain.set(multiplier.clamp(0.0, 4.0));
        self.apply_volume();
    }

    /// The effective level: the user's slider position through the
    /// perceptual curve, times the current recording's normalization.
    fn apply_volume(&self) {
        self.playbin.set_property(
            "volume",
            effective_volume(self.volume.get(), self.gain.get()),
        );
    }

    /// Sets the temporary stream URI and starts playback. The URI is never
    /// retained by this struct or shown in an error.
    pub fn play_uri(&self, uri: &str) -> Result<(), String> {
        self.playbin.set_property("uri", uri);
        self.playbin
            .set_state(gst::State::Playing)
            .map(|_| ())
            .map_err(|_| {
                "Playback could not start. Check the GStreamer plugins and try another recording."
                    .to_owned()
            })
    }

    pub fn play(&self) -> Result<(), String> {
        self.playbin
            .set_state(gst::State::Playing)
            .map(|_| ())
            .map_err(|_| "Playback could not resume. Check the GStreamer setup.".to_owned())
    }

    pub fn pause(&self) -> Result<(), String> {
        self.playbin
            .set_state(gst::State::Paused)
            .map(|_| ())
            .map_err(|_| "Playback could not be paused.".to_owned())
    }

    pub fn stop(&self) -> Result<(), String> {
        self.playbin
            .set_state(gst::State::Null)
            .map(|_| ())
            .map_err(|_| "Playback could not be stopped cleanly.".to_owned())
    }

    pub fn actually_playing(&self) -> bool {
        !self.buffering.get() && self.playbin.current_state() == gst::State::Playing
    }

    pub fn position_ms(&self) -> Option<u64> {
        self.playbin
            .query_position::<gst::ClockTime>()
            .map(|position| position.mseconds())
    }

    pub fn duration_ms(&self) -> Option<u64> {
        self.playbin
            .query_duration::<gst::ClockTime>()
            .map(|duration| duration.mseconds())
    }

    pub fn seek_to_ms(&self, position_ms: u64) -> Result<(), String> {
        self.playbin
            .seek_simple(
                gst::SeekFlags::FLUSH | gst::SeekFlags::ACCURATE,
                gst::ClockTime::from_nseconds(position_ms.saturating_mul(1_000_000)),
            )
            .map(|_| ())
            .map_err(|_| "This recording could not seek to that timestamp.".to_owned())
    }
}

/// Maps a 0–1 volume position to the linear amplitude playbin expects.
fn volume_amplitude(position: f64) -> f64 {
    let position = position.clamp(0.0, 1.0);
    position * position * position
}

/// The effective linear level: the slider position through the perceptual
/// curve, times the current recording's ReplayGain multiplier.
fn effective_volume(position: f64, gain: f64) -> f64 {
    volume_amplitude(position) * gain
}

impl Drop for Player {
    fn drop(&mut self) {
        let _ = self.playbin.set_state(gst::State::Null);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use gtk4::gio::prelude::FileExt;

    /// The bearer header reaches souphttpsrc as a structure, the only type
    /// the property accepts. Setting a SoupMessageHeaders here is exactly
    /// the crash that aborted playback at launch.
    #[test]
    fn soup_source_takes_the_bearer_header_as_a_structure() {
        gst::init().expect("gstreamer");
        let Some(source) = gst::ElementFactory::make("souphttpsrc").build().ok() else {
            return; // plugin not installed in this environment
        };
        let extra = gst::Structure::builder("extra-headers")
            .field("Authorization", "Bearer test-key-for-the-structure")
            .build();
        source.set_property("extra-headers", extra);
    }

    #[test]
    fn webm_audio_seeks_to_requested_time_without_resuming_paused_playback() {
        let context = gst::glib::MainContext::new();
        let _guard = context.acquire().expect("context");
        context
            .with_thread_default(|| {
                gst::init().expect("GStreamer");
                let temp = tempfile::tempdir().expect("tempdir");
                let path = temp.path().join("seek.webm");
                let encoded = std::process::Command::new("ffmpeg")
                    .args([
                        "-v",
                        "error",
                        "-f",
                        "lavfi",
                        "-i",
                        "sine=frequency=440:sample_rate=48000",
                        "-t",
                        "12",
                        "-c:a",
                        "libopus",
                        "-y",
                    ])
                    .arg(&path)
                    .status()
                    .expect("ffmpeg fixture encoder");
                assert!(encoded.success());
                let (tx, _) = mpsc::channel();
                let player = Player::new(tx, None).expect("player");
                let sink = gst::ElementFactory::make("fakesink")
                    .property("sync", true)
                    .build()
                    .expect("sink");
                player.playbin.set_property("audio-sink", &sink);
                player
                    .playbin
                    .set_property("uri", gtk4::gio::File::for_path(&path).uri().as_str());
                player.pause().expect("preroll");
                player
                    .playbin
                    .state(gst::ClockTime::from_seconds(5))
                    .0
                    .expect("ready");
                for target in [5000_u64, 8000, 2000] {
                    player.seek_to_ms(target).expect("seek");
                    player
                        .playbin
                        .state(gst::ClockTime::from_seconds(5))
                        .0
                        .expect("seek complete");
                    let actual = player.position_ms().expect("position");
                    assert!(
                        actual.abs_diff(target) <= 50,
                        "seek target {target} landed at {actual}"
                    );
                    assert_eq!(player.playbin.current_state(), gst::State::Paused);
                }
            })
            .expect("thread context");
    }

    #[test]
    fn volume_positions_follow_a_cubic_curve() {
        assert_eq!(volume_amplitude(0.0), 0.0);
        assert_eq!(volume_amplitude(1.0), 1.0);
        assert_eq!(volume_amplitude(0.5), 0.125);
        assert!((volume_amplitude(0.7) - 0.343).abs() < 1e-12);
        // Positions outside the scale are clamped rather than inverted.
        assert_eq!(volume_amplitude(-0.4), 0.0);
        assert_eq!(volume_amplitude(1.4), 1.0);
    }

    #[test]
    fn gain_scales_the_volume_curve() {
        assert_eq!(effective_volume(1.0, 1.0), 1.0);
        // Half slider travel is 0.125 amplitude; a ×2 normalization lifts
        // it to 0.25 without touching the user's position.
        assert!((effective_volume(0.5, 2.0) - 0.25).abs() < 1e-9);
    }

    #[test]
    fn child_errors_reach_the_player_event_channel() {
        let context = gst::glib::MainContext::new();
        let _guard = context.acquire().expect("main context");
        context
            .with_thread_default(|| {
                let (tx, rx) = mpsc::channel();
                let player = Player::new(tx, None).expect("player");
                let child = gst::ElementFactory::make("fakesrc")
                    .build()
                    .expect("source");
                let error =
                    gst::message::Error::builder(gst::ResourceError::NotFound, "fake source error")
                        .src(&child)
                        .build();
                player
                    .playbin
                    .bus()
                    .expect("bus")
                    .post(error)
                    .expect("post");
                for _ in 0..20 {
                    context.iteration(false);
                    if let Ok(event) = rx.try_recv() {
                        assert_eq!(event.player_id, player.id());
                        assert_eq!(event.kind, PlayerEventKind::Error);
                        return;
                    }
                }
                panic!("child error was dropped");
            })
            .expect("thread default");
    }
}
