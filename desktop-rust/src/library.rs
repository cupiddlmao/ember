use crate::artwork::{ArtworkLoader, ArtworkSlot, artwork_view};
use crate::model::Track;
use gtk4::{gdk, glib, prelude::*};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::{
    cell::{Cell, RefCell},
    collections::{HashMap, HashSet},
    rc::Rc,
    sync::mpsc,
    time::{Duration, Instant},
};

#[derive(Default)]
struct TypeJump {
    query: String,
    last_key: Option<Instant>,
    matched: Option<usize>,
}

impl TypeJump {
    fn find(&mut self, key: char, now: Instant, tracks: &[Track]) -> Option<usize> {
        if self
            .last_key
            .is_none_or(|last| now.duration_since(last) > Duration::from_secs(1))
        {
            self.query.clear();
            self.matched = None;
        }
        let key = key.to_lowercase().collect::<String>();
        let cycle = self.query == key;
        if !cycle && self.query.chars().count() < 120 {
            self.query.push_str(&key);
        }
        self.last_key = Some(now);
        let start = if cycle {
            self.matched.map_or(0, |i| i + 1)
        } else {
            0
        };
        // Prefer song-title prefixes, then words anywhere in the title or artist.
        let found = [true, false].into_iter().find_map(|prefix| {
            (0..tracks.len())
                .map(|offset| (start + offset) % tracks.len())
                .find(|&i| {
                    let title = tracks[i].name.to_lowercase();
                    if prefix {
                        title.starts_with(&self.query)
                    } else {
                        title.contains(&self.query)
                            || tracks[i].artist_line().to_lowercase().contains(&self.query)
                    }
                })
        });
        if found.is_some() {
            self.matched = found;
        }
        found
    }
}

const MAX_COVER_ART: usize = 4;
/// Rows built for the first frame. More arrive as the listener scrolls, so
/// opening a long playlist never builds a thousand rows in one main-loop turn.
const INITIAL_ROWS: usize = 40;
/// Rows appended per scroll trigger: small enough to fit inside one frame.
const MORE_ROWS: usize = 60;

#[derive(Clone, Debug, Default, Deserialize, PartialEq)]
pub struct LibraryState {
    pub playlists: Vec<Playlist>,
    pub detail: Option<Playlist>,
    pub pending: bool,
    pub online: bool,
    #[serde(default)]
    pub error: String,
    #[serde(default)]
    pub acknowledged: bool,
    #[serde(default)]
    pub recommendations: Vec<LibraryTrack>,
    #[serde(rename = "recommendationError", default)]
    pub recommendation_error: String,
    /// Opaque server change token captured with this snapshot. Saving it lets
    /// the poll skip the echo of our own edits.
    #[serde(default)]
    pub revision: String,
}

#[derive(Clone, Debug, Deserialize, PartialEq)]
pub struct Playlist {
    pub id: String,
    pub name: String,
    pub revision: u64,
    #[serde(rename = "trackCount")]
    pub track_count: usize,
    pub entries: Option<Vec<Entry>>,
    #[serde(rename = "coverUrl", default)]
    pub cover_url: Option<String>,
}

#[derive(Clone, Debug, Deserialize, PartialEq)]
pub struct Entry {
    pub id: String,
    pub track: LibraryTrack,
    #[serde(default)]
    pub unavailable: bool,
}

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq)]
#[serde(rename_all = "camelCase")]
pub struct LibraryTrack {
    pub id: String,
    pub title: String,
    pub artist: String,
    #[serde(default)]
    pub album: String,
    #[serde(default)]
    pub duration_ms: u64,
    pub artwork_url: Option<String>,
    #[serde(default = "local")]
    pub source: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub gain_db: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub peak: Option<f64>,
}
fn local() -> String {
    "local".into()
}
fn uuid(value: &str) -> bool {
    value.len() == 36
        && value.bytes().enumerate().all(|(i, b)| {
            if [8, 13, 18, 23].contains(&i) {
                b == b'-'
            } else {
                b.is_ascii_digit() || (b'a'..=b'f').contains(&b)
            }
        })
}
impl LibraryTrack {
    pub fn playable(&self) -> Result<Track, String> {
        if self.source != "local"
            || self.artist.chars().count() > 300
            || self.artist.chars().any(char::is_control)
        {
            return Err("Invalid library track".into());
        }
        Track {
            id: self.id.clone(),
            name: self.title.clone(),
            artists: vec![self.artist.chars().take(200).collect()],
            album: self.album.clone(),
            duration_ms: self.duration_ms,
            artwork_url: self.artwork_url.clone(),
            gain_db: self.gain_db,
            peak: self.peak,
        }
        .validate()
        .map_err(|_| "Invalid library track".into())
    }
    pub fn from_track(track: &Track) -> Self {
        Self {
            id: track.id.clone(),
            title: track.name.clone(),
            artist: track.artist_line().chars().take(300).collect(),
            album: track.album.clone(),
            duration_ms: track.duration_ms,
            artwork_url: track.artwork_url.clone(),
            source: local(),
            gain_db: track.gain_db,
            peak: track.peak,
        }
    }
}
impl LibraryState {
    pub fn validate(self) -> Result<Self, String> {
        if self.playlists.len() > 200
            || self.error.len() > 1000
            || self.recommendation_error.chars().count() > 1000
            || self.recommendations.len() > 15
            || self.revision.len() > 200
        {
            return Err("Invalid library".into());
        }
        let mut recommended = std::collections::HashSet::new();
        for track in &self.recommendations {
            if track.source == "remote" {
                // A not-yet-downloaded suggestion is metadata only: nothing
                // can queue it until the desktop has fetched the recording.
                // It names no id and carries bounded text only. The one
                // picture it may carry is the catalog's own cover, which the
                // title and artist looked up there.
                if !track.id.is_empty()
                    || track.title.trim().is_empty()
                    || track.artist.trim().is_empty()
                    || track.title.chars().count() > 300
                    || track.artist.chars().count() > 300
                    || track.title.chars().any(char::is_control)
                    || track.artist.chars().any(char::is_control)
                    || track
                        .artwork_url
                        .as_deref()
                        .is_some_and(|url| !crate::model::valid_catalog_artwork_url(url))
                {
                    return Err("Invalid recommendations".into());
                }
            } else {
                track.playable()?;
            }
            // A suggestion is unique by the recording it names, or - when it
            // names none yet - by the title and artist it will be fetched
            // under.
            let identity = if track.id.is_empty() {
                format!(
                    "{}\u{1}{}",
                    track.title.trim().to_lowercase(),
                    track.artist.trim().to_lowercase()
                )
            } else {
                track.id.clone()
            };
            if !recommended.insert(identity) {
                return Err("Invalid recommendations".into());
            }
        }
        let mut ids = std::collections::HashSet::new();
        for p in &self.playlists {
            if !ids.insert(&p.id) || p.entries.is_some() {
                return Err("Invalid summary".into());
            }
            validate_playlist(p)?;
        }
        if let Some(p) = &self.detail {
            validate_playlist(p)?;
            let entries = p.entries.as_ref().ok_or("Missing entries")?;
            if entries.len() != p.track_count {
                return Err("Invalid count".into());
            }
            let mut ids = std::collections::HashSet::new();
            for e in entries {
                if !uuid(&e.id) || !ids.insert(&e.id) {
                    return Err("Invalid occurrence".into());
                }
                if e.unavailable {
                    // An old provider row is kept visible and removable, never
                    // queued. Its metadata is display-only.
                    if e.track.title.trim().is_empty()
                        || e.track.title.chars().count() > 300
                        || e.track.artist.chars().count() > 300
                        || e.track.album.chars().count() > 300
                        || e.track.title.chars().any(char::is_control)
                        || e.track.artist.chars().any(char::is_control)
                        || e.track.album.chars().any(char::is_control)
                    {
                        return Err("Invalid unavailable track".into());
                    }
                } else {
                    e.track.playable()?;
                }
            }
        }
        Ok(self)
    }
}
fn validate_playlist(p: &Playlist) -> Result<(), String> {
    if !uuid(&p.id)
        || p.revision == 0
        || p.track_count > 5000
        || p.name.trim().is_empty()
        || p.name.chars().count() > 120
        || p.name.chars().any(char::is_control)
    {
        Err("Invalid playlist".into())
    } else {
        Ok(())
    }
}
fn valid_name(value: &str) -> bool {
    let value = value.trim();
    !value.is_empty() && value.chars().count() <= 120 && !value.chars().any(char::is_control)
}

/// Whether a library reply changes anything the pane's widgets are built
/// from.
///
/// The bridge answers with the whole library for every refresh, and routine
/// replies (window focus, returning to the Library tab, the follow-up refresh
/// after a save) usually describe exactly what is already on screen. Rebuilding
/// the hero, every visible row, the recommendation section, the sidebar and the
/// home rail for such a reply is pure main-thread work, so an unchanged reply
/// is skipped. `error` and `acknowledged` are receipts shown in labels and
/// dialogs; `online` and `pending` are included because the row menus bind
/// their sensitivity to them.
/// Whether a reply may replace what the pane is showing.
///
/// A background refresh is an optimization the user never asked for: if it
/// failed, the library on screen stays as it is and stays quiet. A refresh
/// the user asked for always applies, error or not.
fn should_apply(background: bool, state: &LibraryState) -> bool {
    !background || state.error.is_empty()
}

/// Whether an incoming library reply changes what the widgets draw.
///
/// The rows are reused when nothing visible changed: the playlists, the
/// open playlist's tracks, the recommendations and the pending save. A
/// reply that only carries the server's change token is not a change to
/// draw, so it must not rebuild the page.
fn needs_rebuild(shown: &LibraryState, incoming: &LibraryState) -> bool {
    shown.playlists != incoming.playlists
        || shown.detail != incoming.detail
        || shown.recommendations != incoming.recommendations
        || shown.recommendation_error != incoming.recommendation_error
        || shown.online != incoming.online
        || shown.pending != incoming.pending
}

/// Recommended songs that the playlist does not already hold.
///
/// Identity is the recording ID plus the casefolded title and artist a person
/// reads, so adding a suggestion makes its row disappear whether the server
/// deduplicated the new entry or not.
fn visible_recommendations(recommendations: &[LibraryTrack], entries: &[Entry]) -> Vec<LibraryTrack> {
    let mut seen = HashSet::new();
    recommendations
        .iter()
        .filter(|track| {
            let title = track.title.trim().to_lowercase();
            let artist = track.artist.trim().to_lowercase();
            let present = entries.iter().any(|entry| {
                (!track.id.is_empty() && entry.track.id == track.id)
                    || (entry.track.title.trim().to_lowercase() == title
                        && entry.track.artist.trim().to_lowercase() == artist)
            });
            // A not-yet-downloaded suggestion has no recording id; its
            // identity is the title and artist it will be fetched under.
            let identity = if track.id.is_empty() {
                format!("{title}\u{1}{artist}")
            } else {
                track.id.clone()
            };
            !present && seen.insert(identity)
        })
        .cloned()
        .collect()
}
fn count_label(count: usize) -> String {
    format!("{count} {}", if count == 1 { "song" } else { "songs" })
}
fn cover_urls(entries: &[Entry]) -> Vec<String> {
    let mut seen = HashSet::new();
    let mut urls = Vec::new();
    for entry in entries {
        if let Some(url) = entry
            .track
            .artwork_url
            .as_deref()
            .filter(|url| !url.is_empty())
            && seen.insert(url.to_owned())
        {
            urls.push(url.to_owned());
            if urls.len() == MAX_COVER_ART {
                break;
            }
        }
    }
    urls
}
/// How many duotone cover palettes exist. Keep `cover-palette-0..N-1` in
/// `style.css` in step with this constant.
pub const COVER_PALETTES: usize = 6;

/// Picks a stable cover palette for a name.
///
/// A playlist without artwork gets a duotone tile instead of a flat grey box,
/// and the same name must always land on the same palette: a card that changed
/// colour between renders would read as a bug rather than as a fallback.
/// The cover a playlist shows: its own chosen picture, else the collage
/// of the recordings it holds.
fn playlist_cover_urls(playlist: &Playlist, entries: &[Entry]) -> Vec<String> {
    match &playlist.cover_url {
        Some(url) => vec![url.clone()],
        None => cover_urls(entries),
    }
}

/// The remembered collage for a playlist, else its own cover. Playlists
/// never opened this session carry only the latter from their row.
fn playlist_cover(playlist: &Playlist, known: &HashMap<String, Vec<String>>) -> Vec<String> {
    match known.get(&playlist.id) {
        Some(urls) if !urls.is_empty() => urls.clone(),
        _ => playlist.cover_url.iter().cloned().collect(),
    }
}

pub fn cover_palette(name: &str) -> usize {
    let folded = name.trim().to_lowercase();
    let mut hash: u64 = 0xcbf2_9ce4_8422_2325;
    for byte in folded.as_bytes() {
        hash = (hash ^ u64::from(*byte)).wrapping_mul(0x1000_0000_01b3);
    }
    (hash % COVER_PALETTES as u64) as usize
}

fn playlist_initial(name: &str) -> String {
    name.trim()
        .chars()
        .next()
        .map(|character| {
            character
                .to_uppercase()
                .next()
                .unwrap_or(character)
                .to_string()
        })
        .unwrap_or_else(|| "?".into())
}
fn shuffled_tracks(tracks: &[Track]) -> Vec<Track> {
    let mut shuffled = tracks.to_vec();
    for index in (1..shuffled.len()).rev() {
        let other = glib::random_int_range(0, (index + 1) as i32) as usize;
        shuffled.swap(index, other);
    }
    shuffled
}

fn entry_playable(entry: &Entry) -> bool {
    !entry.unavailable && entry.track.playable().is_ok()
}

fn playlist_meta(entries: &[Entry]) -> String {
    if entries.is_empty() {
        return "Empty playlist".into();
    }
    let total: u64 = entries.iter().map(|entry| entry.track.duration_ms).sum();
    let unavailable = entries.iter().filter(|entry| entry.unavailable).count();
    let unavailable = if unavailable == 0 {
        String::new()
    } else {
        format!(" · {unavailable} unavailable")
    };
    format!("{} · {}{}", count_label(entries.len()), spoken_length(total), unavailable)
}

/// A length a listener can read off the hero. Minutes run into five digits on a
/// large playlist, where "43536 min" answers a question nobody asked; past a
/// hundred hours even the minutes remainder is noise.
fn spoken_length(total_ms: u64) -> String {
    let minutes = total_ms.div_ceil(60_000).max(1);
    if minutes < 60 {
        return format!("{minutes} min");
    }
    let (hours, rest) = (minutes / 60, minutes % 60);
    if hours >= 100 || rest == 0 {
        format!("{hours} hr")
    } else {
        format!("{hours} hr {rest} min")
    }
}

pub enum Action {
    Request(Value),
    /// Search the music store or download chosen hits to the shared library.
    Store(Value),
    /// Fetch suggestions for one playlist on the separate bridge worker.
    Recommendations(String),
    OpenPlaylist(String),
    Play(Vec<Track>, usize),
    Queue(Track, bool),
    Radio(Track),
    FocusSearch,
}

pub struct LibraryPane {
    pub page: gtk4::Box,
    pub busy: bool,
    /// A background poll keeps the widget text quiet instead of flashing
    /// "Loading shared library…" on every change.
    pub background_refresh: bool,
    pending: Option<Value>,
    state: LibraryState,
    tx: mpsc::Sender<Action>,
    parent: glib::WeakRef<gtk4::ApplicationWindow>,
    artwork_loader: Rc<RefCell<ArtworkLoader>>,
    status: gtk4::Label,
    page_title: gtk4::Label,
    sidebar_list: gtk4::Box,
    home_hero: gtk4::Box,
    home_header: gtk4::Box,
    home_flow: gtk4::FlowBox,
    home_count: gtk4::Label,
    songs: gtk4::Box,
    recommendations: gtk4::Box,
    recommendations_for: Option<String>,
    recommendations_pending: Option<String>,
    add: gtk4::Button,
    retry: gtk4::Button,
    discard: gtk4::Button,
    scroll: gtk4::ScrolledWindow,
    rows: gtk4::Box,
    rendered: usize,
    type_jump: TypeJump,
    playlist_tracks: Rc<Vec<Track>>,
    popup: Option<(gtk4::Window, gtk4::Label)>,
    import_dialog: Option<Rc<ImportDialogState>>,
    store_dialog: Option<Rc<StoreDialogState>>,
    cover_art: HashMap<String, Vec<String>>,
    /// What the sidebar rows were built from. A reply that only changes the
    /// open playlist can update the selected row instead of rebuilding them.
    sidebar_playlists: Vec<Playlist>,
    sidebar_selected: Option<String>,
    sidebar_built: bool,
    /// The Home page draws the open playlist as a lead hero plus a rail.
    /// Rebuilding that while the Library page is visible is wasted work.
    home_visible: bool,
    home_stale: bool,
    tint_token: u64,
    tint_provider: gtk4::CssProvider,
}

struct ImportDialogState {
    status: glib::WeakRef<gtk4::Label>,
    save: glib::WeakRef<gtk4::Button>,
    paths: Rc<RefCell<Option<String>>>,
}

#[derive(Clone, Copy, PartialEq)]
enum StoreMode {
    Catalog,
    Source,
}

struct StoreDialogState {
    status: glib::WeakRef<gtk4::Label>,
    rows: glib::WeakRef<gtk4::Box>,
    download: glib::WeakRef<gtk4::Button>,
    /// The catalog hits behind the check marks in the rows list.
    hits: Rc<RefCell<Vec<(crate::store::StoreHit, bool)>>>,
    /// The second source's answers, when the network was searched.
    source_hits: Rc<RefCell<Vec<(crate::store::StoreSourceHit, bool)>>>,
    /// The check buttons for those answers, so only one stays chosen.
    source_checks: Rc<RefCell<Vec<glib::WeakRef<gtk4::CheckButton>>>>,
    /// Which kind of answer the rows hold.
    mode: Cell<StoreMode>,
    /// The last download summary, kept through a library refresh.
    message: RefCell<String>,
}

/// One file dialog per import input. Picking a file records its full path
/// for the bridge and shows the file name in the dialog.
fn import_file_dialog(
    title: &str,
    patterns: &[&str],
    mime: &str,
) -> gtk4::FileDialog {
    let filter = gtk4::FileFilter::new();
    filter.set_name(Some(title));
    filter.add_mime_type(mime);
    for pattern in patterns {
        filter.add_pattern(pattern);
    }
    let filters = gtk4::gio::ListStore::new::<gtk4::FileFilter>();
    filters.append(&filter);
    gtk4::FileDialog::builder()
        .title(title)
        .modal(true)
        .filters(&filters)
        .default_filter(&filter)
        .build()
}

fn open_import_file(
    dialog: &gtk4::FileDialog,
    window: &gtk4::Window,
    name_label: &gtk4::Label,
    paths: &Rc<RefCell<Option<String>>>,
) {
    let name_label = name_label.downgrade();
    let paths = Rc::clone(paths);
    dialog.open(Some(window), gtk4::gio::Cancellable::NONE, move |result| {
        let Ok(file) = result else {
            return;
        };
        let Some(path) = file.path() else {
            return;
        };
        if let Some(label) = name_label.upgrade() {
            label.set_text(&path.file_name().map_or_else(
                || path.to_string_lossy().to_string(),
                |name| name.to_string_lossy().to_string(),
            ));
        }
        *paths.borrow_mut() = Some(path.to_string_lossy().to_string());
    });
}

fn button(text: &str) -> gtk4::Button {
    gtk4::Button::with_label(text)
}
fn action_button(icon: &str, accessible: &str) -> gtk4::Button {
    let button = gtk4::Button::new();
    let glyph = gtk4::Image::from_icon_name(icon);
    glyph.set_pixel_size(18);
    button.set_child(Some(&glyph));
    button.add_css_class("library-action");
    button.set_tooltip_text(Some(accessible));
    button.update_property(&[gtk4::accessible::Property::Label(accessible)]);
    button
}
fn label(text: &str, class: &str) -> gtk4::Label {
    let label = gtk4::Label::new(Some(text));
    label.set_xalign(0.0);
    if !class.is_empty() {
        label.add_css_class(class);
    }
    label
}
fn ellipsized(label: &gtk4::Label, width: i32) {
    label.set_ellipsize(gtk4::pango::EllipsizeMode::End);
    label.set_max_width_chars(width);
}
fn clear(container: &gtk4::Box) {
    while let Some(child) = container.first_child() {
        container.remove(&child);
    }
}
fn clear_flow(flow: &gtk4::FlowBox) {
    while let Some(child) = flow.first_child() {
        flow.remove(&child);
    }
}
fn close_on_escape(window: &gtk4::Window) {
    let controller = gtk4::EventControllerKey::new();
    let target = window.downgrade();
    controller.connect_key_pressed(move |_, key, _, _| {
        if key == gdk::Key::Escape
            && let Some(window) = target.upgrade() {
                if window.is_sensitive() {
                    window.close();
                }
                return glib::Propagation::Stop;
            }
        glib::Propagation::Proceed
    });
    window.add_controller(controller);
}
fn close_button<F>(text: &str, window: &gtk4::Window, on_close: F) -> gtk4::Button
where
    F: Fn() + 'static,
{
    let close = button(text);
    let target = window.downgrade();
    close.connect_clicked(move |_| {
        let Some(window) = target.upgrade() else {
            return;
        };
        on_close();
        window.close();
    });
    close
}
fn dialog_window(
    parent: &glib::WeakRef<gtk4::ApplicationWindow>,
    title: &str,
    width: i32,
) -> gtk4::Window {
    let window = gtk4::Window::builder()
        .title(title)
        .modal(true)
        .decorated(false)
        .deletable(false)
        .default_width(width)
        .resizable(false)
        .build();
    window.add_css_class("dialog-window");
    if let Some(parent) = parent.upgrade() {
        window.set_transient_for(Some(&parent));
    }
    window
}

fn confirm_window(
    parent: &glib::WeakRef<gtk4::ApplicationWindow>,
    title: &str,
    body: &str,
    confirm_label: &str,
    destructive: bool,
    on_confirm: impl Fn() + 'static,
) {
    let window = dialog_window(parent, title, 440);
    close_on_escape(&window);
    let content = gtk4::Box::new(gtk4::Orientation::Vertical, 14);
    content.set_margin_top(24);
    content.set_margin_bottom(20);
    content.set_margin_start(24);
    content.set_margin_end(24);
    content.append(&label(title, "dialog-title"));
    let copy = label(body, "dialog-body");
    copy.set_wrap(true);
    copy.set_max_width_chars(52);
    content.append(&copy);
    let footer = gtk4::Box::new(gtk4::Orientation::Horizontal, 8);
    footer.set_halign(gtk4::Align::End);
    let cancel = close_button("Cancel", &window, || {});
    cancel.add_css_class("dialog-secondary");
    let confirm = button(confirm_label);
    confirm.add_css_class("accent");
    confirm.add_css_class("dialog-primary");
    if destructive {
        confirm.add_css_class("destructive");
    }
    let on_confirm = Rc::new(on_confirm);
    let weak_window = window.downgrade();
    let callback = on_confirm.clone();
    confirm.connect_clicked(move |_| {
        callback();
        if let Some(window) = weak_window.upgrade() {
            window.close();
        }
    });
    footer.append(&cancel);
    footer.append(&confirm);
    content.append(&footer);
    window.set_child(Some(&content));
    window.set_default_widget(Some(&cancel));
    window.present();
    let focus = cancel.clone();
    glib::idle_add_local_once(move || {
        focus.grab_focus();
    });
}

/// A collage tile. Its resting child is empty space, not a disc glyph: a fetch
/// that fails leaves the cover's own duotone showing through, and four disc
/// glyphs in a 200 px hero read as four broken images rather than as artwork
/// that is simply not there.
fn cover_tile(url: &str, loader: &Rc<RefCell<ArtworkLoader>>) -> gtk4::Overlay {
    let overlay = gtk4::Overlay::new();
    overlay.add_css_class("cover-tile");
    overlay.set_hexpand(true);
    overlay.set_vexpand(true);
    let resting = gtk4::Box::new(gtk4::Orientation::Vertical, 0);
    resting.set_hexpand(true);
    resting.set_vexpand(true);
    overlay.set_child(Some(&resting));
    let picture = gtk4::Picture::new();
    picture.add_css_class("cover-picture");
    picture.set_can_shrink(true);
    picture.set_content_fit(gtk4::ContentFit::Cover);
    picture.set_hexpand(true);
    picture.set_vexpand(true);
    overlay.add_overlay(&picture);
    let slot = ArtworkSlot::new(&picture);
    ArtworkLoader::request(loader, url, slot);
    overlay
}
/// The duotone surface behind a cover, keyed to the playlist name so it is the
/// same surface on every render and on every device.
fn cover_surface(name: &str) -> gtk4::Box {
    let tile = gtk4::Box::new(gtk4::Orientation::Vertical, 0);
    tile.add_css_class("playlist-cover-fallback");
    tile.add_css_class(&format!("cover-palette-{}", cover_palette(name)));
    tile.set_hexpand(true);
    tile.set_vexpand(true);
    tile
}

fn cover_fallback(name: &str, large: bool) -> gtk4::Box {
    let tile = cover_surface(name);
    let initial = label(
        &playlist_initial(name),
        if large {
            "cover-initial"
        } else {
            "cover-initial small"
        },
    );
    initial.set_halign(gtk4::Align::Center);
    initial.set_valign(gtk4::Align::Center);
    initial.set_hexpand(true);
    initial.set_vexpand(true);
    tile.append(&initial);
    tile
}
fn cover_body(
    urls: &[String],
    name: &str,
    large: bool,
    loader: &Rc<RefCell<ArtworkLoader>>,
) -> gtk4::Grid {
    let grid = gtk4::Grid::new();
    grid.add_css_class("playlist-cover");
    // The duotone belongs to the whole cover, not to each tile. Repeating the
    // gradient per tile put a light corner against a dark one at every seam, so
    // an unreachable collage read as four unrelated squares; one surface behind
    // transparent tiles keeps it continuous and lets the 1 px grout tint too.
    grid.add_css_class(&format!("cover-palette-{}", cover_palette(name)));
    grid.set_hexpand(true);
    grid.set_vexpand(true);
    grid.set_column_homogeneous(true);
    grid.set_row_homogeneous(true);
    // Flush tiles: a spacing gutter painted the dark cover surface between
    // every tile, which read as four bordered squares instead of one collage.
    grid.set_column_spacing(0);
    grid.set_row_spacing(0);
    let urls: Vec<&String> = urls.iter().take(MAX_COVER_ART).collect();
    if urls.is_empty() {
        grid.attach(&cover_fallback(name, large), 0, 0, 2, 2);
        return grid;
    }
    let placements: Vec<(i32, i32, i32, i32)> = match urls.len() {
        1 => vec![(0, 0, 2, 2)],
        2 => vec![(0, 0, 2, 1), (0, 1, 2, 1)],
        3 => vec![(0, 0, 2, 1), (0, 1, 1, 1), (1, 1, 1, 1)],
        _ => vec![(0, 0, 1, 1), (1, 0, 1, 1), (0, 1, 1, 1), (1, 1, 1, 1)],
    };
    for (index, url) in urls.iter().enumerate() {
        let (left, top, width, height) = placements[index];
        grid.attach(&cover_tile(url, loader), left, top, width, height);
    }
    grid
}
/// The one-tile cover a sidebar row can actually read at 28 px.
///
/// A four-image collage is unreadable at this size, so a row shows the first
/// recording's artwork and falls back to the same duotone initial as the cards.
fn row_cover(
    urls: &[String],
    name: &str,
    loader: &Rc<RefCell<ArtworkLoader>>,
) -> gtk4::Widget {
        // artwork_view sizes correctly at this edge, but its placeholder glyph
    // expands, and GTK propagates that through a wrapper: every sidebar row
    // would stretch to the height of the list.
    let (frame, picture) = artwork_view(28, 10);
    // The duotone goes in whether or not there is a URL to try. A row that
    // asks for artwork and never gets it used to keep the placeholder disc,
    // so the same sidebar read two different ways depending on a fetch.
    let tile = cover_fallback(name, false);
    tile.set_hexpand(false);
    tile.set_vexpand(false);
    frame.set_child(Some(&tile));
    if let Some(url) = urls.first() {
        ArtworkLoader::request(loader, url, ArtworkSlot::new(&picture));
    }
    let mut child = frame.first_child();
    while let Some(widget) = child {
        widget.set_hexpand(false);
        widget.set_vexpand(false);
        child = widget.first_child();
    }
    frame.add_css_class("row-cover");
    frame.upcast::<gtk4::Widget>()
}

fn fixed_cover(
    urls: &[String],
    name: &str,
    size: i32,
    large: bool,
    loader: &Rc<RefCell<ArtworkLoader>>,
) -> gtk4::Box {
    let wrapper = gtk4::Box::new(gtk4::Orientation::Vertical, 0);
    wrapper.add_css_class("playlist-cover-wrap");
    wrapper.set_size_request(size, size);
    wrapper.set_hexpand(false);
    wrapper.set_vexpand(false);
    wrapper.set_halign(gtk4::Align::Start);
    wrapper.set_valign(gtk4::Align::Start);
    wrapper.append(&cover_body(urls, name, large, loader));
    wrapper
}

fn hero_cover(
    urls: &[String],
    name: &str,
    loader: &Rc<RefCell<ArtworkLoader>>,
) -> crate::artwork::SquareCover {
    let cover: crate::artwork::SquareCover = glib::Object::new();
    cover.add_css_class("hero-cover");
    cover.set_hexpand(false);
    cover.set_vexpand(false);
    cover.set_halign(gtk4::Align::Start);
    cover.set_valign(gtk4::Align::Start);
    // SquareCover clips its child, so the collage carries one radius on its
    // outer edge and every tile stays square; an AspectFrame scaled the child
    // instead of allocating it, which left the clip and the tile radii to
    // disagree at the corners.
    cover_body(urls, name, true, loader).set_parent(&cover);
    cover
}
fn card_cover(
    urls: &[String],
    name: &str,
    loader: &Rc<RefCell<ArtworkLoader>>,
) -> crate::artwork::SquareCover {
    let square: crate::artwork::SquareCover = glib::Object::new();
    square.add_css_class("playlist-card-cover");
    square.set_hexpand(true);
    square.set_halign(gtk4::Align::Fill);
    square.set_valign(gtk4::Align::Start);
    cover_body(urls, name, true, loader).set_parent(&square);
    square
}
fn playlist_count_label(count: usize) -> String {
    count_label(count)
}
fn playlist_card(
    playlist: &Playlist,
    urls: &[String],
    loader: &Rc<RefCell<ArtworkLoader>>,
    tx: &mpsc::Sender<Action>,
) -> gtk4::Button {
    let card = gtk4::Button::new();
    card.add_css_class("playlist-card");
    card.set_hexpand(true);
    card.set_halign(gtk4::Align::Fill);
    card.set_valign(gtk4::Align::Start);
    card.set_tooltip_text(Some(&playlist.name));
    let content = gtk4::Box::new(gtk4::Orientation::Vertical, 7);
    content.set_hexpand(true);
    content.set_halign(gtk4::Align::Fill);
    content.append(&card_cover(urls, &playlist.name, loader));
    let title = label(&playlist.name, "card-title");
    ellipsized(&title, 26);
    title.set_tooltip_text(Some(&playlist.name));
    let meta = label(&playlist_count_label(playlist.track_count), "card-artist");
    content.append(&title);
    content.append(&meta);
    card.set_child(Some(&content));
    card.update_property(&[gtk4::accessible::Property::Label(&format!(
        "Open playlist {}, {}",
        playlist.name,
        count_label(playlist.track_count)
    ))]);
    let id = playlist.id.clone();
    let tx = tx.clone();
    card.connect_clicked(move |_| {
        let _ = tx.send(Action::OpenPlaylist(id.clone()));
    });
    card
}

/// The honest first-run lead: a focused invitation into the catalog search.
fn home_invitation(tx: &mpsc::Sender<Action>) -> gtk4::Box {
    let invite = gtk4::Box::new(gtk4::Orientation::Vertical, 7);
    invite.add_css_class("home-invitation");
    invite.set_valign(gtk4::Align::Center);
    invite.append(&label("Find your next listen", "empty-title"));
    let copy = label(
        "Search the catalog to start this session. Your shared playlists collect here.",
        "empty-copy",
    );
    copy.set_wrap(true);
    copy.set_wrap_mode(gtk4::pango::WrapMode::WordChar);
    copy.set_max_width_chars(52);
    invite.append(&copy);
    let search = gtk4::Button::with_label("Search the catalog");
    search.add_css_class("accent");
    search.add_css_class("empty-action");
    search.set_halign(gtk4::Align::Start);
    let sender = tx.clone();
    search.connect_clicked(move |_| {
        let _ = sender.send(Action::FocusSearch);
    });
    invite.append(&search);
    invite
}

fn home_playlist_hero(
    detail: &Playlist,
    loader: &Rc<RefCell<ArtworkLoader>>,
    tx: &mpsc::Sender<Action>,
) -> gtk4::Box {
    let entries = detail.entries.as_deref().unwrap_or_default();
    let tracks: Rc<Vec<Track>> = Rc::new(
        entries
            .iter()
            .filter(|entry| entry_playable(entry))
            .filter_map(|entry| entry.track.playable().ok())
            .collect(),
    );
    let hero = gtk4::Box::new(gtk4::Orientation::Horizontal, 18);
    hero.add_css_class("home-hero");
    hero.append(&fixed_cover(
        &playlist_cover_urls(detail, entries),
        &detail.name,
        160,
        true,
        loader,
    ));
    let info = gtk4::Box::new(gtk4::Orientation::Vertical, 7);
    info.set_hexpand(true);
    info.set_valign(gtk4::Align::Center);
    let title = label(&detail.name, "home-hero-title");
    ellipsized(&title, 40);
    title.set_tooltip_text(Some(&detail.name));
    let meta = label(&playlist_meta(entries), "home-hero-meta");
    let actions = gtk4::Box::new(gtk4::Orientation::Horizontal, 7);
    actions.add_css_class("playlist-hero-actions");
    actions.set_margin_top(3);

    let play = gtk4::Button::new();
    play.add_css_class("accent");
    play.add_css_class("playlist-play");
    let play_content = gtk4::Box::new(gtk4::Orientation::Horizontal, 7);
    let play_icon = gtk4::Image::from_icon_name("media-playback-start-symbolic");
    play_icon.set_pixel_size(13);
    play_content.append(&play_icon);
    play_content.append(&label("Play", "playlist-play-label"));
    play.set_child(Some(&play_content));
    play.set_sensitive(!tracks.is_empty());
    play.set_tooltip_text(Some("Play this playlist"));
    play.update_property(&[gtk4::accessible::Property::Label("Play playlist")]);
    let play_tx = tx.clone();
    let play_tracks = tracks.clone();
    play.connect_clicked(move |_| {
        let _ = play_tx.send(Action::Play(play_tracks.as_ref().clone(), 0));
    });
    actions.append(&play);

    let shuffle = gtk4::Button::new();
    shuffle.add_css_class("playlist-play");
    shuffle.add_css_class("playlist-shuffle");
    let shuffle_content = gtk4::Box::new(gtk4::Orientation::Horizontal, 7);
    let shuffle_icon = gtk4::Image::from_icon_name("media-playlist-shuffle-symbolic");
    shuffle_icon.set_pixel_size(13);
    shuffle_content.append(&shuffle_icon);
    shuffle_content.append(&label("Shuffle", "playlist-play-label"));
    shuffle.set_child(Some(&shuffle_content));
    shuffle.set_sensitive(!tracks.is_empty());
    shuffle.set_tooltip_text(Some("Play this playlist in random order"));
    shuffle.update_property(&[gtk4::accessible::Property::Label("Shuffle playlist")]);
    let shuffle_tx = tx.clone();
    let shuffle_tracks = tracks.clone();
    shuffle.connect_clicked(move |_| {
        let _ = shuffle_tx.send(Action::Play(shuffled_tracks(shuffle_tracks.as_slice()), 0));
    });
    actions.append(&shuffle);

    info.append(&title);
    info.append(&meta);
    info.append(&actions);
    hero.append(&info);
    hero
}

fn sidebar_playlist_row(
    playlist: &Playlist,
    selected: bool,
    covers: &HashMap<String, Vec<String>>,
    loader: &Rc<RefCell<ArtworkLoader>>,
    tx: &mpsc::Sender<Action>,
) -> gtk4::Button {
    let row_button = gtk4::Button::new();
    row_button.add_css_class("playlist-nav-row");
    row_button.set_hexpand(true);
    row_button.set_halign(gtk4::Align::Fill);
    if selected {
        row_button.add_css_class("selected");
    }
    let row = gtk4::Box::new(gtk4::Orientation::Horizontal, 8);
    row.append(&row_cover(
        &playlist_cover(playlist, covers),
        &playlist.name,
        loader,
    ));
    let text = gtk4::Box::new(gtk4::Orientation::Vertical, 0);
    text.set_hexpand(true);
    let name = label(&playlist.name, "playlist-nav-name");
    name.set_hexpand(true);
    ellipsized(&name, 18);
    let meta = label(
        &playlist_count_label(playlist.track_count),
        "playlist-nav-meta",
    );
    text.append(&name);
    text.append(&meta);
    row.append(&text);
    row_button.set_child(Some(&row));
    row_button.update_property(&[gtk4::accessible::Property::Label(&format!(
        "Open playlist {}, {}",
        playlist.name,
        count_label(playlist.track_count)
    ))]);
    let id = playlist.id.clone();
    let tx = tx.clone();
    row_button.connect_clicked(move |_| {
        let _ = tx.send(Action::OpenPlaylist(id.clone()));
    });
    row_button
}

fn menu_is_open(widget: &gtk4::Widget) -> bool {
    if widget
        .downcast_ref::<gtk4::MenuButton>()
        .is_some_and(|button| button.is_active())
    {
        return true;
    }
    let mut child = widget.first_child();
    while let Some(current) = child {
        if menu_is_open(&current) {
            return true;
        }
        child = current.next_sibling();
    }
    false
}

fn close_popover(popover: &glib::WeakRef<gtk4::Popover>) {
    if let Some(popover) = popover.upgrade() {
        popover.popdown();
    }
}

#[allow(clippy::too_many_arguments)]
fn playlist_song_row(
    pane: &Rc<RefCell<LibraryPane>>,
    detail_id: &str,
    revision: u64,
    entry: &Entry,
    index: usize,
    total: usize,
    playable_index: Option<usize>,
    tracks: &Rc<Vec<Track>>,
    editable: bool,
    loader: &Rc<RefCell<ArtworkLoader>>,
    tx: &mpsc::Sender<Action>,
) -> gtk4::Box {
    let track = playable_index.and_then(|index| tracks.get(index)).cloned();
    let row = gtk4::Box::new(gtk4::Orientation::Horizontal, 4);
    row.add_css_class("library-song");
    row.set_valign(gtk4::Align::Start);
    row.set_vexpand(false);

    let play = gtk4::Button::new();
    play.add_css_class("song-row-main");
    play.set_hexpand(true);
    play.set_halign(gtk4::Align::Fill);
    play.set_valign(gtk4::Align::Center);
    play.set_vexpand(false);
    play.set_sensitive(track.is_some());
    let play_tooltip = if track.is_some() {
        format!("Play {}", entry.track.title)
    } else {
        "Unavailable in the local catalog".to_string()
    };
    play.set_tooltip_text(Some(&play_tooltip));
    let content = gtk4::Box::new(gtk4::Orientation::Horizontal, 10);
    content.set_valign(gtk4::Align::Center);
    let number = label(&(index + 1).to_string(), "song-index");
    number.set_valign(gtk4::Align::Center);
    number.set_width_chars(3);
    number.set_xalign(1.0);
    content.append(&number);
    let (artwork_frame, artwork_picture) = artwork_view(40, 14);
    artwork_frame.set_valign(gtk4::Align::Center);
    let slot = ArtworkSlot::new(&artwork_picture);
    if let Some(url) = entry.track.artwork_url.as_deref() {
        ArtworkLoader::request(loader, url, slot);
    }
    content.append(&artwork_frame);
    let text = gtk4::Box::new(gtk4::Orientation::Vertical, 1);
    text.set_hexpand(true);
    text.set_valign(gtk4::Align::Center);
    let title = label(&entry.track.title, "song-title");
    title.set_hexpand(true);
    ellipsized(&title, 54);
    let artist_text = if entry.unavailable {
        format!("{} · Unavailable", entry.track.artist)
    } else {
        entry.track.artist.clone()
    };
    let artist = label(&artist_text, "song-artist");
    artist.set_hexpand(true);
    ellipsized(&artist, 54);
    text.append(&title);
    text.append(&artist);
    content.append(&text);
    let duration = label(
        &track
            .as_ref()
            .map_or_else(|| "Unavailable".to_string(), |track| track.duration_text()),
        "song-duration",
    );
    duration.set_valign(gtk4::Align::Center);
    content.append(&duration);
    play.set_child(Some(&content));
    play.update_property(&[gtk4::accessible::Property::Label(&format!(
        "{} {} by {}",
        if track.is_some() { "Play" } else { "Unavailable" },
        entry.track.title, entry.track.artist
    ))]);
    if let Some(queue_index) = playable_index {
        let all = tracks.clone();
        let play_tx = tx.clone();
        play.connect_clicked(move |_| {
            let _ = play_tx.send(Action::Play(all.as_ref().clone(), queue_index));
        });
    }
    row.append(&play);

    let menu = gtk4::MenuButton::new();
    menu.add_css_class("row-menu");
    let glyph = gtk4::Image::from_icon_name("view-more-symbolic");
    glyph.add_css_class("row-menu-glyph");
    menu.set_child(Some(&glyph));
    menu.set_tooltip_text(Some("Song options"));
    menu.set_valign(gtk4::Align::Center);
    menu.update_property(&[gtk4::accessible::Property::Label("Song options")]);
    let popover = gtk4::Popover::new();
    popover.add_css_class("track-menu");
    popover.set_has_arrow(false);
    // Six menu buttons are most of a row's widget cost, and most rows never
    // open their menu. Build the choices on first show instead.
    let weak = Rc::downgrade(pane);
    let menu_track = track.clone();
    let menu_tx = tx.clone();
    let detail_id = detail_id.to_owned();
    let entry_id = entry.id.clone();
    let popover_weak = popover.downgrade();
    popover.connect_show(move |popover| {
        if popover.child().is_some() {
            return;
        }
        let choices = gtk4::Box::new(gtk4::Orientation::Vertical, 1);
        let next = button("Play next");
        next.add_css_class("menu-action");
        next.set_sensitive(menu_track.is_some());
        let add = button("Add to queue");
        add.add_css_class("menu-action");
        add.set_sensitive(menu_track.is_some());
        let radio = button("Song radio");
        radio.add_css_class("menu-action");
        radio.set_sensitive(menu_track.is_some());
        let up = button("Move up");
        up.add_css_class("menu-action");
        up.set_sensitive(editable && index > 0);
        let down = button("Move down");
        down.add_css_class("menu-action");
        down.set_sensitive(editable && index + 1 < total);
        let remove = button("Remove from playlist");
        remove.add_css_class("menu-action");
        remove.add_css_class("destructive");
        remove.set_sensitive(editable);
        for item in [&next, &add, &radio, &up, &down, &remove] {
            choices.append(item);
        }
        if let Some(track) = menu_track.clone() {
            let radio_tx = menu_tx.clone();
            let radio_track = track.clone();
            let radio_popover = popover_weak.clone();
            radio.connect_clicked(move |_| {
                let _ = radio_tx.send(Action::Radio(radio_track.clone()));
                close_popover(&radio_popover);
            });
            let next_tx = menu_tx.clone();
            let next_track = track.clone();
            let next_popover = popover_weak.clone();
            next.connect_clicked(move |_| {
                let _ = next_tx.send(Action::Queue(next_track.clone(), true));
                close_popover(&next_popover);
            });
            let add_tx = menu_tx.clone();
            let add_track = track;
            let add_popover = popover_weak.clone();
            add.connect_clicked(move |_| {
                let _ = add_tx.send(Action::Queue(add_track.clone(), false));
                close_popover(&add_popover);
            });
        }
        for (button, operation, delta) in [
            (&up, "move", -1),
            (&down, "move", 1),
            (&remove, "remove", 0),
        ] {
            let command = json!({
                "operation": operation,
                "id": detail_id.clone(),
                "revision": revision,
                "entry": entry_id.clone(),
                "delta": delta
            });
            let weak = weak.clone();
            let popover_weak = popover_weak.clone();
            button.connect_clicked(move |_| {
                if let Some(pane) = weak.upgrade() {
                    LibraryPane::request(&pane, command.clone());
                }
                close_popover(&popover_weak);
            });
        }
        popover.set_child(Some(&choices));
    });
    menu.set_popover(Some(&popover));
    row.append(&menu);
    row
}

fn recommendation_duration(duration_ms: u64) -> String {
    let seconds = duration_ms.saturating_add(500) / 1000;
    format!("{}:{:02}", seconds / 60, seconds % 60)
}

fn recommendation_row(
    pane: &Rc<RefCell<LibraryPane>>,
    detail: &Playlist,
    track: &LibraryTrack,
    editable: bool,
    loader: &Rc<RefCell<ArtworkLoader>>,
    tx: &mpsc::Sender<Action>,
) -> gtk4::Box {
    let row = gtk4::Box::new(gtk4::Orientation::Horizontal, 10);
    row.add_css_class("library-song");
    row.add_css_class("recommendation-row");
    row.set_valign(gtk4::Align::Center);
    let (artwork_frame, artwork_picture) = artwork_view(40, 14);
    artwork_frame.set_valign(gtk4::Align::Center);
    let slot = ArtworkSlot::new(&artwork_picture);
    if let Some(url) = track.artwork_url.as_deref() {
        ArtworkLoader::request(loader, url, slot);
    }
    row.append(&artwork_frame);
    let text = gtk4::Box::new(gtk4::Orientation::Vertical, 1);
    text.set_hexpand(true);
    text.set_valign(gtk4::Align::Center);
    let title = label(&track.title, "song-title");
    title.set_hexpand(true);
    ellipsized(&title, 54);
    let artist = label(&track.artist, "song-artist");
    artist.set_hexpand(true);
    ellipsized(&artist, 54);
    text.append(&title);
    text.append(&artist);
    row.append(&text);
    let remote = track.source == "remote";
    let duration = label(
        &if remote {
            // Nothing to play yet: say what the row is instead of a clock.
            "Not in your library".to_owned()
        } else {
            recommendation_duration(track.duration_ms)
        },
        "song-duration",
    );
    duration.set_valign(gtk4::Align::Center);
    row.append(&duration);
    // A suggestion is playable on its own; the row does not need to be in the
    // playlist first. Map it exactly like the add path maps it, so the queued
    // track has the same URI and validated metadata. A suggestion the library
    // does not hold yet has nothing to map: Play and Add fetch it first and
    // then go on with the click.
    let playable = if remote { None } else { track.playable().ok() };
    let play = button("Play");
    play.add_css_class("library-secondary");
    play.add_css_class("recommendation-play");
    play.set_valign(gtk4::Align::Center);
    play.set_sensitive(remote || playable.is_some());
    play.set_tooltip_text(Some(&if remote {
        format!("Download and play {}", track.title)
    } else {
        format!("Play {}", track.title)
    }));
    play.update_property(&[gtk4::accessible::Property::Label(&format!(
        "Play {} by {}",
        track.title, track.artist
    ))]);
    if remote {
        let play_tx = tx.clone();
        let command = fetch_command(track, None);
        play.connect_clicked(move |button| {
            // One click, one fetch: the row repaints when the download lands.
            button.set_sensitive(false);
            let _ = play_tx.send(Action::Store(command.clone()));
        });
    } else if let Some(playable) = playable {
        let play_tx = tx.clone();
        play.connect_clicked(move |_| {
            let _ = play_tx.send(Action::Play(vec![playable.clone()], 0));
        });
    }
    row.append(&play);
    let add = button("Add");
    add.add_css_class("library-secondary");
    add.add_css_class("recommendation-add");
    add.set_valign(gtk4::Align::Center);
    add.set_sensitive(editable);
    add.set_tooltip_text(Some(&if remote {
        format!("Download {} and add it to this playlist", track.title)
    } else {
        format!("Add {} to this playlist", track.title)
    }));
    add.update_property(&[gtk4::accessible::Property::Label(&format!(
        "Add {} by {} to this playlist",
        track.title, track.artist
    ))]);
    let weak = Rc::downgrade(pane);
    let added = track.clone();
    if remote {
        let command = fetch_command(track, Some(&detail.id));
        add.connect_clicked(move |button| {
            button.set_sensitive(false);
            if let Some(pane) = weak.upgrade() {
                LibraryPane::store_command(&pane, command.clone());
                LibraryPane::drop_recommendation(&pane, &added);
            }
        });
    } else {
        let command = json!({"operation": "add", "id": detail.id.clone(), "track": track});
        add.connect_clicked(move |button| {
            // One click, one append: a second click before the receipt arrives
            // would otherwise replay the queued command and add a duplicate.
            button.set_sensitive(false);
            if let Some(pane) = weak.upgrade() {
                LibraryPane::request(&pane, command.clone());
                LibraryPane::drop_recommendation(&pane, &added);
            }
        });
    }
    row.append(&add);
    row
}

/// The fetch-on-demand command behind Play and Add on a suggested recording
/// the library does not hold yet: download it, then go on with the click.
fn fetch_command(track: &LibraryTrack, playlist: Option<&str>) -> Value {
    let mut command = json!({"op": "fetch", "title": track.title, "artist": track.artist});
    if let Some(id) = playlist {
        command["playlist"] = json!(id);
    } else {
        command["play"] = json!(true);
    }
    command
}

/// The Home rail starts hidden so an empty "Shared playlists" header cannot
/// flash before the first render.
fn home_rail() -> (gtk4::Box, gtk4::FlowBox, gtk4::Label) {
    let header = gtk4::Box::new(gtk4::Orientation::Horizontal, 10);
    header.set_visible(false);
    header.append(&label("Shared playlists", "section-title"));
    let count = label("", "page-meta");
    count.set_hexpand(true);
    count.set_halign(gtk4::Align::End);
    header.append(&count);
    let flow = gtk4::FlowBox::new();
    flow.set_visible(false);
    flow.add_css_class("playlist-flow");
    flow.set_selection_mode(gtk4::SelectionMode::None);
    flow.set_homogeneous(true);
    flow.set_min_children_per_line(2);
    flow.set_max_children_per_line(4);
    flow.set_column_spacing(18);
    flow.set_row_spacing(22);
    flow.set_valign(gtk4::Align::Start);
    (header, flow, count)
}

/// Eases mouse-wheel detents into a short glide. Trackpads and touch keep GTK's
/// native scrolling, which is already continuous.
fn install_wheel_inertia(scroll: &gtk4::ScrolledWindow) {
    let controller = gtk4::EventControllerScroll::new(gtk4::EventControllerScrollFlags::VERTICAL);
    // Capture the wheel before the scrolled window's own bubble-phase controller.
    controller.set_propagation_phase(gtk4::PropagationPhase::Capture);
    let weak = scroll.downgrade();
    let target = Rc::new(Cell::new(0.0));
    let written = Rc::new(Cell::new(0.0));
    let running = Rc::new(Cell::new(false));

    controller.connect_scroll(move |controller, _, dy| {
        if dy == 0.0
            || controller.unit() != gdk::ScrollUnit::Wheel
            || !crate::app::animations_enabled()
        {
            return glib::Propagation::Proceed;
        }
        let Some(scroll) = weak.upgrade() else {
            return glib::Propagation::Proceed;
        };
        let adjustment = scroll.vadjustment();
        let lower = adjustment.lower();
        let upper = (adjustment.upper() - adjustment.page_size()).max(lower);
        if upper <= lower {
            return glib::Propagation::Proceed;
        }
        if !running.get() {
            // A jump-to-song or a scrollbar drag may have moved us since the last glide.
            target.set(adjustment.value());
        }
        target.set((target.get() + dy * crate::motion::WHEEL_STEP).clamp(lower, upper));
        if !running.get() {
            running.set(true);
            written.set(adjustment.value());
            let glide = Rc::clone(&target);
            let last = Rc::clone(&written);
            let active = Rc::clone(&running);
            scroll.add_tick_callback(move |scroll, _| {
                let adjustment = scroll.vadjustment();
                let lower = adjustment.lower();
                let upper = (adjustment.upper() - adjustment.page_size()).max(lower);
                let goal = glide.get().clamp(lower, upper);
                // Never fight a scrollbar drag or a jump-to-song that moved the adjustment.
                if (adjustment.value() - last.get()).abs() > 1.0 {
                    active.set(false);
                    return glib::ControlFlow::Break;
                }
                let next = if (goal - adjustment.value()).abs() < 0.5 {
                    goal
                } else {
                    crate::motion::wheel_step(adjustment.value(), goal)
                };
                last.set(next);
                adjustment.set_value(next);
                if next == goal {
                    active.set(false);
                    return glib::ControlFlow::Break;
                }
                glib::ControlFlow::Continue
            });
        }
        glib::Propagation::Stop
    });
    scroll.add_controller(controller);
}

impl LibraryPane {
    /// Whether an automatic revision check may safely refresh the pane.
    pub fn can_background_refresh(&self) -> bool {
        !self.busy
            && !self.state.pending
            && self.popup.is_none()
            && self.page.is_mapped()
            && !menu_is_open(self.page.upcast_ref())
    }

    pub fn new(
        parent: &gtk4::ApplicationWindow,
        tx: mpsc::Sender<Action>,
        artwork_loader: Rc<RefCell<ArtworkLoader>>,
        sidebar_slot: &gtk4::Box,
        home_slot: &gtk4::Box,
    ) -> Rc<RefCell<Self>> {
        let page = gtk4::Box::new(gtk4::Orientation::Vertical, 0);
        page.add_css_class("library-page");
        let toolbar = gtk4::Box::new(gtk4::Orientation::Horizontal, 8);
        toolbar.add_css_class("library-toolbar");
        toolbar.set_margin_start(26);
        toolbar.set_margin_end(26);
        toolbar.set_margin_top(18);
        toolbar.set_margin_bottom(2);
        let title = label("Library", "page-title");
        title.set_hexpand(true);
        let refresh = button("Refresh");
        refresh.add_css_class("library-secondary");
        refresh.set_tooltip_text(Some("Refresh library"));
        refresh.update_property(&[gtk4::accessible::Property::Label("Refresh library")]);
        refresh.set_hexpand(true);
        refresh.set_halign(gtk4::Align::End);
        refresh.set_valign(gtk4::Align::Center);
        toolbar.append(&title);
        toolbar.append(&refresh);
        page.append(&toolbar);

        let status = label(
            "Configure the server in Ember Settings, then refresh.",
            "library-status",
        );
        status.set_wrap(true);
        status.set_margin_start(26);
        status.set_margin_end(26);
        status.set_margin_bottom(5);
        page.append(&status);

        let recovery = gtk4::Box::new(gtk4::Orientation::Horizontal, 8);
        recovery.set_halign(gtk4::Align::Start);
        recovery.set_margin_start(26);
        recovery.set_margin_end(26);
        recovery.set_margin_bottom(6);
        let retry = button("Retry pending save");
        retry.add_css_class("library-secondary");
        retry.set_visible(false);
        let discard = button("Discard pending save");
        discard.add_css_class("library-secondary");
        discard.set_visible(false);
        recovery.append(&retry);
        recovery.append(&discard);
        page.append(&recovery);

        let scroll = gtk4::ScrolledWindow::new();
        scroll.set_vexpand(true);
        scroll.set_hscrollbar_policy(gtk4::PolicyType::Never);
        scroll.add_css_class("page-scroll");
        let songs = gtk4::Box::new(gtk4::Orientation::Vertical, 0);
        songs.add_css_class("library-content");
        songs.set_margin_start(26);
        songs.set_margin_end(26);
        songs.set_margin_bottom(26);
        scroll.set_child(Some(&songs));
        install_wheel_inertia(&scroll);
        page.append(&scroll);

        let sidebar = gtk4::Box::new(gtk4::Orientation::Vertical, 0);
        sidebar.add_css_class("sidebar-playlists");
        sidebar.set_vexpand(true);
        let sidebar_header = gtk4::Box::new(gtk4::Orientation::Horizontal, 6);
        sidebar_header.add_css_class("sidebar-playlists-header");
        sidebar_header.set_margin_start(18);
        sidebar_header.set_margin_end(9);
        sidebar_header.set_margin_top(12);
        sidebar_header.set_margin_bottom(5);
        let playlist_title = label("Playlists", "sidebar-section");
        playlist_title.set_hexpand(true);
        let import_button = action_button("document-open-symbolic", "Import from CSV");
        import_button.add_css_class("sidebar-add");
        import_button.set_valign(gtk4::Align::Center);
        let store_button = action_button("download-symbolic", "Get music");
        store_button.add_css_class("sidebar-add");
        store_button.set_valign(gtk4::Align::Center);
        let add = action_button("list-add-symbolic", "New playlist");
        add.add_css_class("sidebar-add");
        add.set_valign(gtk4::Align::Center);
        sidebar_header.append(&playlist_title);
        sidebar_header.append(&import_button);
        sidebar_header.append(&store_button);
        sidebar_header.append(&add);
        sidebar.append(&sidebar_header);
        let sidebar_scroll = gtk4::ScrolledWindow::new();
        sidebar_scroll.set_vexpand(true);
        sidebar_scroll.set_hscrollbar_policy(gtk4::PolicyType::Never);
        sidebar_scroll.add_css_class("sidebar-playlists-scroll");
        let sidebar_list = gtk4::Box::new(gtk4::Orientation::Vertical, 1);
        sidebar_list.add_css_class("sidebar-playlist-list");
        sidebar_list.set_margin_start(9);
        sidebar_list.set_margin_end(9);
        sidebar_list.set_margin_bottom(9);
        sidebar_scroll.set_child(Some(&sidebar_list));
        sidebar.append(&sidebar_scroll);
        sidebar_slot.append(&sidebar);

        let home_section = gtk4::Box::new(gtk4::Orientation::Vertical, 13);
        let home_hero = gtk4::Box::new(gtk4::Orientation::Horizontal, 18);
        home_hero.add_css_class("home-lead");
        home_hero.set_visible(false);
        home_section.append(&home_hero);
        let (home_header, home_flow, home_count) = home_rail();
        home_section.append(&home_header);
        home_section.append(&home_flow);
        home_slot.append(&home_section);

        // Class-scoped tint for the hero. GTK deprecated per-widget style
        // contexts in 4.10, so the provider lives on the display.
        let tint_provider = gtk4::CssProvider::new();
        if let Some(display) = gdk::Display::default() {
            gtk4::style_context_add_provider_for_display(
                &display,
                &tint_provider,
                gtk4::STYLE_PROVIDER_PRIORITY_APPLICATION + 1,
            );
        }
        let recommendations = gtk4::Box::new(gtk4::Orientation::Vertical, 2);
        recommendations.add_css_class("playlist-recommendations");
        recommendations.set_margin_top(26);
        recommendations.set_visible(false);
        let pane = Rc::new(RefCell::new(Self {
            page,
            busy: false,
            background_refresh: false,
            pending: None,
            state: LibraryState::default(),
            tx,
            parent: parent.downgrade(),
            artwork_loader,
            status,
            page_title: title,
            sidebar_list,
            home_hero,
            home_header: home_header.clone(),
            home_flow,
            home_count,
            songs,
            recommendations,
            recommendations_for: None,
            recommendations_pending: None,
            add: add.clone(),
            retry: retry.clone(),
            discard: discard.clone(),
            scroll: scroll.clone(),
            rows: gtk4::Box::new(gtk4::Orientation::Vertical, 0),
            rendered: 0,
            type_jump: TypeJump::default(),
            playlist_tracks: Rc::new(Vec::new()),
            popup: None,
            import_dialog: None,
            store_dialog: None,
            cover_art: HashMap::new(),
            sidebar_playlists: Vec::new(),
            sidebar_selected: None,
            sidebar_built: false,
            home_visible: true,
            home_stale: false,
            tint_token: 0,
            tint_provider,
        }));
        let keys = gtk4::EventControllerKey::new();
        keys.set_propagation_phase(gtk4::PropagationPhase::Capture);
        let weak = Rc::downgrade(&pane);
        keys.connect_key_pressed(move |_, key, _, modifiers| {
            let Some(pane) = weak.upgrade() else {
                return glib::Propagation::Proceed;
            };
            let mut p = pane.borrow_mut();
            if !p.page.is_mapped()
                || modifiers.intersects(
                    gdk::ModifierType::CONTROL_MASK
                        | gdk::ModifierType::ALT_MASK
                        | gdk::ModifierType::SUPER_MASK,
                )
                || menu_is_open(p.page.upcast_ref())
            {
                return glib::Propagation::Proceed;
            }
            if let Some(parent) = p.parent.upgrade()
                && gtk4::prelude::GtkWindowExt::focus(&parent)
                    .is_some_and(|focus| focus.is::<gtk4::Editable>())
                {
                    return glib::Propagation::Proceed;
                }
            if key == gdk::Key::Escape {
                p.type_jump = TypeJump::default();
                return glib::Propagation::Proceed;
            }
            let Some(ch) = key.to_unicode().filter(|ch| !ch.is_control()) else {
                return glib::Propagation::Proceed;
            };
            if p.playlist_tracks.is_empty()
                || (ch.is_whitespace()
                    && (p.type_jump.query.is_empty()
                        || p.type_jump
                            .last_key
                            .is_none_or(|last| last.elapsed() > Duration::from_secs(1))))
            {
                return glib::Propagation::Proceed;
            }
            p.jump_to_song(&pane, ch);
            glib::Propagation::Stop
        });
        parent.add_controller(keys);
        let weak = Rc::downgrade(&pane);
        refresh.connect_clicked(move |_| {
            if let Some(p) = weak.upgrade() {
                Self::request(&p, json!({"operation":"refresh"}));
            }
        });
        let weak = Rc::downgrade(&pane);
        add.connect_clicked(move |_| {
            if let Some(p) = weak.upgrade() {
                Self::open_create(&p);
            }
        });
        let weak = Rc::downgrade(&pane);
        import_button.connect_clicked(move |_| {
            if let Some(p) = weak.upgrade() {
                Self::open_import(&p);
            }
        });
        let weak = Rc::downgrade(&pane);
        store_button.connect_clicked(move |_| {
            if let Some(p) = weak.upgrade() {
                Self::open_store(&p, None);
            }
        });
        let weak = Rc::downgrade(&pane);
        retry.connect_clicked(move |_| {
            if let Some(p) = weak.upgrade() {
                Self::request(&p, json!({"operation":"retry"}));
            }
        });
        let weak = Rc::downgrade(&pane);
        discard.connect_clicked(move |_| {
            if let Some(p) = weak.upgrade() {
                Self::confirm_discard(&p);
            }
        });
        let weak = Rc::downgrade(&pane);
        scroll
            .vadjustment()
            .connect_value_changed(move |adjustment| {
                let Some(pane) = weak.upgrade() else {
                    return;
                };
                let Ok(mut p) = pane.try_borrow_mut() else {
                    return;
                };
                if p.busy
                    || adjustment.page_size() <= 0.0
                    || adjustment.value() + adjustment.page_size() + 400.0 < adjustment.upper()
                {
                    return;
                }
                let editable = p.state.online && !p.state.pending;
                if let Some(detail) = p.state.detail.take() {
                    p.append_rows(&pane, &detail, editable, MORE_ROWS);
                    p.state.detail = Some(detail);
                }
            });
        Self::render(&pane);
        pane
    }

    pub fn load(pane: &Rc<RefCell<Self>>, id: &str) {
        if let Ok(mut p) = pane.try_borrow_mut() {
            p.scroll.vadjustment().set_value(0.0);
            // An explicit open asks for fresh suggestions, even when the same
            // playlist is already on screen.
            p.recommendations_for = None;
        }
        Self::request(pane, json!({"operation":"load","id":id}));
    }

    pub fn refresh_on_focus(pane: &Rc<RefCell<Self>>) {
        let weak = Rc::downgrade(pane);
        // Let the activating click open its menu before deciding to refresh.
        glib::idle_add_local_once(move || {
            let Some(pane) = weak.upgrade() else {
                return;
            };
            let Ok(p) = pane.try_borrow() else {
                return;
            };
            if p.busy
                || p.popup.is_some()
                || !p.page.is_mapped()
                || !p.parent.upgrade().is_some_and(|window| window.is_active())
                || menu_is_open(p.page.upcast_ref())
            {
                return;
            }
            drop(p);
            Self::request(&pane, json!({"operation":"refresh"}));
        });
    }

    pub fn request(pane: &Rc<RefCell<Self>>, command: Value) {
        let Ok(mut p) = pane.try_borrow_mut() else {
            return;
        };
        if p.busy {
            // A refresh or save is in flight. Keep the latest command and run it when
            // that request finishes instead of dropping the click on the floor.
            p.pending = Some(command);
            return;
        }
        p.busy = true;
        let background = p.background_refresh;
        if !background {
            if let Some((window, status)) = &p.popup {
                window.set_sensitive(false);
                status.set_text("Saving…");
            }
            p.status.set_text("Loading shared library…");
        }
        if p.tx.send(Action::Request(command)).is_err() {
            p.busy = false;
            p.background_refresh = false;
            if let Some((window, _)) = &p.popup {
                window.set_sensitive(true);
            }
            p.status.set_text("Library worker unavailable.");
        }
    }

    pub fn apply(pane: &Rc<RefCell<Self>>, result: Result<LibraryState, String>) {
        let (queued, rebuild) = {
            let mut p = pane.borrow_mut();
            p.busy = false;
            let background = p.background_refresh;
            p.background_refresh = false;
            let rebuild = match result {
                Ok(mut state) => {
                    if should_apply(background, &state) {
                        let acknowledged = state.acknowledged;
                        // Routine library replies never carry suggestions. Keep
                        // the last manual fetch for this playlist instead of
                        // clearing the section on every focus or poll.
                        if p.state.detail.as_ref().map(|detail| detail.id.as_str())
                            == state.detail.as_ref().map(|detail| detail.id.as_str())
                        {
                            state.recommendations = p.state.recommendations.clone();
                            state.recommendation_error = p.state.recommendation_error.clone();
                        }
                        let rebuild = needs_rebuild(&p.state, &state);
                        p.state = state;
                        if acknowledged
                            && let Some((window, _)) = p.popup.take() {
                            window.close();
                        }
                        rebuild
                    } else {
                        // A background refresh is an optimization. If it
                        // failed, keep the library we already have: the
                        // page must not blank out and must not show an
                        // error the user did not ask for.
                        false
                    }
                }
                Err(_) => {
                    if background {
                        // Same here: keep what is on screen and stay quiet.
                        false
                    } else {
                        // Losing the connection has to re-disable the row menus;
                        // an already-offline pane only needs its status refreshed.
                        let rebuild = p.state.online;
                        p.state.online = false;
                        p.state.error =
                            "Library request interrupted. Refresh to recover any pending save before editing."
                                .into();
                        rebuild
                    }
                }
            };
            if let Some((window, status)) = &p.popup {
                window.set_sensitive(true);
                let message = if !p.state.error.is_empty() {
                    p.state.error.clone()
                } else if p.state.pending {
                    "Save is pending. Close this dialog, then retry or discard it in Library."
                        .into()
                } else if !p.state.online {
                    "Connection lost. Close and refresh Library.".into()
                } else {
                    "Saved.".into()
                };
                status.set_text(&message);
            }
            // The store dialog keeps its download summary through the
            // refresh that follows it.
            if let Some(dialog) = &p.store_dialog
                && let Some(status) = dialog.status.upgrade()
                && let Ok(message) = dialog.message.try_borrow()
                && !message.is_empty()
            {
                status.set_text(&message);
            }
            (p.pending.take(), rebuild)
        };
        if rebuild {
            Self::render(pane);
        } else {
            pane.borrow_mut().render_chrome();
        }
        if let Some(command) = queued {
            Self::request(pane, command);
        }
    }

    /// Hide a suggestion as soon as its Add click is accepted. The server
    /// receipt still decides whether the playlist actually changes.
    fn drop_recommendation(pane: &Rc<RefCell<Self>>, track: &LibraryTrack) {
        let track = track.clone();
        let weak = Rc::downgrade(pane);
        glib::idle_add_local_once(move || {
            let Some(pane) = weak.upgrade() else {
                return;
            };
            let Ok(mut p) = pane.try_borrow_mut() else {
                return;
            };
            p.state.recommendations.retain(|candidate| candidate != &track);
            let Some(detail) = p.state.detail.clone() else {
                return;
            };
            let editable = p.state.online && !p.state.pending;
            p.render_recommendations(&pane, &detail, editable);
        });
    }

    /// Apply a suggestions reply without going through the request gate.
    ///
    /// Only the two suggestion fields change, and only the section is rebuilt,
    /// so a slow Last.fm reply can never disturb the hero or the song rows.
    pub fn apply_recommendations(
        pane: &Rc<RefCell<Self>>,
        id: &str,
        result: Result<LibraryState, String>,
    ) {
        {
            let Ok(mut p) = pane.try_borrow_mut() else {
                return;
            };
            if p.recommendations_pending.as_deref() == Some(id) {
                p.recommendations_pending = None;
            }
            if p.state.detail.as_ref().map(|detail| detail.id.as_str()) != Some(id) {
                // Another playlist was opened while this fetch ran; its later
                // reply is the one that describes what is on screen.
                return;
            }
            match result {
                Ok(state) => {
                    p.state.recommendations = state.recommendations;
                    p.state.recommendation_error = state.recommendation_error;
                }
                Err(_) => {
                    p.state.recommendations = Vec::new();
                    p.state.recommendation_error =
                        "Recommended songs are unavailable right now. Refresh to try again."
                            .into();
                }
            }
        }
        let Ok(mut p) = pane.try_borrow_mut() else {
            return;
        };
        let Some(detail) = p.state.detail.clone() else {
            return;
        };
        let editable = p.state.online && !p.state.pending;
        p.render_recommendations(pane, &detail, editable);
    }

    /// Forget the current suggestions so the next library reply refetches
    /// them: a fetch-on-demand download changes what the section should show.
    pub fn invalidate_recommendations(pane: &Rc<RefCell<Self>>) {
        if let Ok(mut p) = pane.try_borrow_mut() {
            p.recommendations_for = None;
        }
    }

    /// Fetch suggestions for the open playlist once, when it is opened.
    ///
    /// Called after a library reply is applied, never from the click path, so
    /// opening a playlist costs one fast load and the suggestions arrive on
    /// their own worker afterwards.
    pub fn ensure_recommendations(pane: &Rc<RefCell<Self>>) {
        let fetch = {
            let Ok(p) = pane.try_borrow() else {
                return;
            };
            let Some(detail) = p.state.detail.as_ref() else {
                return;
            };
            if !p.state.online {
                return;
            }
            p.recommendations_for.as_deref() != Some(detail.id.as_str())
        };
        if fetch {
            Self::fetch_recommendations(pane);
        }
    }

    /// Ask for suggestions without touching `busy` or the pending command.
    ///
    /// This is a second bridge call on its own worker: the pane's request gate
    /// keeps carrying clicks while Last.fm answers. One request per playlist is
    /// in flight; a newer playlist replaces it and its stale reply is ignored.
    fn fetch_recommendations(pane: &Rc<RefCell<Self>>) -> bool {
        let id = {
            let Ok(p) = pane.try_borrow() else {
                return false;
            };
            let Some(detail) = p.state.detail.as_ref() else {
                return false;
            };
            if p.recommendations_pending.as_deref() == Some(detail.id.as_str()) {
                return false;
            }
            detail.id.clone()
        };
        let Ok(mut p) = pane.try_borrow_mut() else {
            return false;
        };
        p.recommendations_pending = Some(id.clone());
        p.recommendations_for = Some(id.clone());
        if p.tx.send(Action::Recommendations(id)).is_err() {
            p.recommendations_pending = None;
            p.recommendations_for = None;
            return false;
        }
        true
    }

    pub fn reset(pane: &Rc<RefCell<Self>>) {
        {
            let mut p = pane.borrow_mut();
            p.state = LibraryState::default();
            p.cover_art.clear();
            p.recommendations_for = None;
            p.recommendations_pending = None;
        }
        Self::render(pane);
        Self::request(pane, json!({"operation":"refresh"}));
    }

    /// The cheap part of a render: labels and sensitivity that can change
    /// without the widget structure changing.
    fn render_chrome(&mut self) {
        self.add
            .set_sensitive(self.state.online && !self.state.pending);
        self.retry.set_visible(self.state.pending);
        self.discard.set_visible(self.state.pending);
        if self.state.detail.is_none() {
            self.recommendations_for = None;
            self.recommendations_pending = None;
        }
        self.status.set_text(if !self.state.error.is_empty() {
            &self.state.error
        } else if self.state.pending {
            "A save is pending. Retry it before making another edit."
        } else if !self.state.online {
            "Cached library · read only. Refresh to reconnect."
        } else {
            ""
        });
        self.set_page_header(self.state.detail.is_none());
    }

    fn render(pane: &Rc<RefCell<Self>>) {
        let mut p = pane.borrow_mut();
        p.render_chrome();
        let editable = p.state.online && !p.state.pending;
        let detail = p.state.detail.take();
        let selected = detail.as_ref().map(|detail| detail.id.clone());
        let selected_cover = detail.as_ref().map(|detail| {
            (
                detail.id.clone(),
                playlist_cover_urls(detail, detail.entries.as_deref().unwrap_or_default()),
            )
        });
        Self::render_sidebar(&mut p, selected.as_deref(), selected_cover);
        if p.home_visible {
            Self::render_home(&mut p, detail.as_ref());
            p.home_stale = false;
        } else {
            p.home_stale = true;
        }
        Self::render_page(&mut p, pane, detail.as_ref(), editable);
        p.state.detail = detail;
    }

    fn render_sidebar(
        &mut self,
        selected: Option<&str>,
        selected_cover: Option<(String, Vec<String>)>,
    ) {
        self.cover_art.retain(|id, _| {
            self.state
                .playlists
                .iter()
                .any(|p| &p.id == id && p.track_count > 0)
        });
        let mut covers_changed = false;
        if let Some((id, urls)) = selected_cover {
            if urls.is_empty() {
                covers_changed = self.cover_art.remove(&id).is_some();
            } else {
                covers_changed = self.cover_art.get(&id) != Some(&urls);
                self.cover_art.insert(id, urls);
            }
        }
        let playlists_changed = self.sidebar_playlists != self.state.playlists;
        if self.sidebar_built && !playlists_changed && !covers_changed {
            if self.sidebar_selected.as_deref() != selected {
                Self::update_sidebar_selection(self, selected);
                self.sidebar_selected = selected.map(str::to_owned);
            }
            return;
        }
        clear(&self.sidebar_list);
        self.sidebar_playlists = self.state.playlists.clone();
        self.sidebar_selected = selected.map(str::to_owned);
        self.sidebar_built = true;
        if self.sidebar_playlists.is_empty() {
            self.sidebar_list
                .append(&label("No playlists yet", "sidebar-empty"));
            return;
        }
        for playlist in &self.sidebar_playlists {
            let row = sidebar_playlist_row(
                playlist,
                selected == Some(playlist.id.as_str()),
                &self.cover_art,
                &self.artwork_loader,
                &self.tx,
            );
            self.sidebar_list.append(&row);
        }
    }

    /// Repaints only the selection class when the rows themselves still match.
    fn update_sidebar_selection(&self, selected: Option<&str>) {
        let mut child = self.sidebar_list.first_child();
        for playlist in &self.state.playlists {
            let Some(widget) = child else {
                break;
            };
            child = widget.next_sibling();
            if let Some(row) = widget.downcast_ref::<gtk4::Button>() {
                if selected == Some(playlist.id.as_str()) {
                    row.add_css_class("selected");
                } else {
                    row.remove_css_class("selected");
                }
            }
        }
    }

    /// Tells the pane whether Home is the visible surface. While it is not,
    /// the lead hero and rail wait for the next visit instead of rebuilding.
    pub fn set_home_visible(pane: &Rc<RefCell<Self>>, visible: bool) {
        let Ok(mut p) = pane.try_borrow_mut() else {
            return;
        };
        p.home_visible = visible;
        if visible && p.home_stale {
            let detail = p.state.detail.take();
            Self::render_home(&mut p, detail.as_ref());
            p.state.detail = detail;
            p.home_stale = false;
        }
    }

    fn set_page_header(&self, visible: bool) {
        self.page_title.set_visible(visible);
        self.status
            .set_visible(visible || !self.state.error.is_empty() || self.state.pending);
    }

    fn render_home(&mut self, detail: Option<&Playlist>) {
        clear_flow(&self.home_flow);
        clear(&self.home_hero);
        self.home_hero.set_visible(true);
        let playlists = self.state.playlists.clone();
        // Lead surface: the playlist opened this run, else an honest invitation.
        if let Some(detail) = detail {
            self.home_hero
                .append(&home_playlist_hero(detail, &self.artwork_loader, &self.tx));
        } else {
            self.home_hero.append(&home_invitation(&self.tx));
        }
        let selected_covers = detail
            .map(|detail| playlist_cover_urls(detail, detail.entries.as_deref().unwrap_or_default()));
        let mut ordered = playlists;
        if let Some(detail) = detail
            && let Some(index) = ordered.iter().position(|playlist| playlist.id == detail.id)
        {
            let selected = ordered.remove(index);
            ordered.insert(0, selected);
        }
        // A lone playlist pairs with the lead instead of sitting alone in a rail.
        if ordered.len() == 1 {
            let playlist = &ordered[0];
            let urls = if detail.is_some_and(|detail| detail.id == playlist.id) {
                selected_covers.unwrap_or_default()
            } else {
                playlist_cover(playlist, &self.cover_art)
            };
            let card = playlist_card(playlist, &urls, &self.artwork_loader, &self.tx);
            self.home_hero.append(&card);
            self.home_header.set_visible(false);
            self.home_flow.set_visible(false);
            return;
        }
        let show_rail = !ordered.is_empty();
        self.home_header.set_visible(show_rail);
        self.home_flow.set_visible(show_rail);
        if show_rail {
            // A lone playlist pairs with the lead, so the rail is always plural.
            self.home_count
                .set_text(&format!("{} playlists", ordered.len()));
        }
        for playlist in &ordered {
            let urls = if detail.is_some_and(|detail| detail.id == playlist.id) {
                selected_covers.clone().unwrap_or_default()
            } else {
                playlist_cover(playlist, &self.cover_art)
            };
            let card = playlist_card(playlist, &urls, &self.artwork_loader, &self.tx);
            self.home_flow.insert(&card, -1);
        }
    }

    fn render_page(&mut self, pane: &Rc<RefCell<Self>>, detail: Option<&Playlist>, editable: bool) {
        ArtworkLoader::cancel_tint(&self.artwork_loader, self.tint_token);
        self.tint_token = 0;
        self.tint_provider.load_from_string("");
        clear(&self.songs);
        clear(&self.rows);
        clear(&self.recommendations);
        self.recommendations.set_visible(false);
        self.rendered = 0;
        self.type_jump = TypeJump::default();
        self.playlist_tracks = Rc::new(Vec::new());
        let Some(detail) = detail else {
            self.render_overview();
            return;
        };
        let entries = detail.entries.as_deref().unwrap_or_default();
        let urls = playlist_cover_urls(detail, entries);
        let hero = crate::responsive::ResponsiveBar::new(gtk4::Orientation::Horizontal);
        hero.add_css_class("playlist-hero");
        hero.set_hexpand(true);
        hero.set_valign(gtk4::Align::Start);
        hero.add_css_class("tint-hero");
        if let Some(url) = urls.first() {
            let provider = self.tint_provider.clone();
            self.tint_token = ArtworkLoader::request_tint(
                &self.artwork_loader,
                url,
                Rc::new(move |tint| provider.load_from_string(&crate::tint::hero_css(&tint))),
            );
        }
        let cover = hero_cover(&urls, &detail.name, &self.artwork_loader);
        hero.append(&cover);
        let info = gtk4::Box::new(gtk4::Orientation::Vertical, 8);
        info.add_css_class("playlist-hero-info");
        info.set_hexpand(true);
        info.set_valign(gtk4::Align::Center);
        let heading = label(&detail.name, "playlist-hero-title");
        heading.set_hexpand(true);
        heading.set_ellipsize(gtk4::pango::EllipsizeMode::End);
        heading.set_tooltip_text(Some(&detail.name));
        let cover_weak = cover.downgrade();
        let heading_weak = heading.downgrade();
        let window = self.parent.clone();
        hero.on_width(move |_| {
            let compact = window
                .upgrade()
                .is_some_and(|window| window.width() < crate::responsive::COMPACT_WIDTH);
            if let Some(cover) = cover_weak.upgrade() {
                if compact {
                    cover.add_css_class("compact");
                } else {
                    cover.remove_css_class("compact");
                }
            }
            if let Some(heading) = heading_weak.upgrade() {
                if compact {
                    heading.add_css_class("compact");
                } else {
                    heading.remove_css_class("compact");
                }
            }
        });
        let meta = label(&playlist_meta(entries), "playlist-hero-meta");
        info.append(&heading);
        info.append(&meta);
        let tracks: Rc<Vec<Track>> = Rc::new(
            entries
                .iter()
                .filter(|entry| entry_playable(entry))
                .filter_map(|entry| entry.track.playable().ok())
                .collect(),
        );
        let actions = gtk4::Box::new(gtk4::Orientation::Horizontal, 7);
        actions.add_css_class("playlist-hero-actions");
        let play = gtk4::Button::new();
        play.add_css_class("accent");
        play.add_css_class("playlist-play");
        let play_content = gtk4::Box::new(gtk4::Orientation::Horizontal, 7);
        let play_icon = gtk4::Image::from_icon_name("media-playback-start-symbolic");
        play_icon.set_pixel_size(13);
        play_content.append(&play_icon);
        play_content.append(&label("Play", "playlist-play-label"));
        play.set_child(Some(&play_content));
        play.set_sensitive(!tracks.is_empty());
        play.set_tooltip_text(Some("Play this playlist"));
        play.update_property(&[gtk4::accessible::Property::Label("Play playlist")]);
        let play_tx = self.tx.clone();
        let all_tracks = tracks.clone();
        play.connect_clicked(move |_| {
            let _ = play_tx.send(Action::Play(all_tracks.as_ref().clone(), 0));
        });
        actions.append(&play);
        let shuffle = gtk4::Button::new();
        shuffle.add_css_class("playlist-play");
        shuffle.add_css_class("playlist-shuffle");
        let shuffle_content = gtk4::Box::new(gtk4::Orientation::Horizontal, 7);
        let shuffle_icon = gtk4::Image::from_icon_name("media-playlist-shuffle-symbolic");
        shuffle_icon.set_pixel_size(13);
        shuffle_content.append(&shuffle_icon);
        shuffle_content.append(&label("Shuffle", "playlist-play-label"));
        shuffle.set_child(Some(&shuffle_content));
        shuffle.set_sensitive(!tracks.is_empty());
        shuffle.set_tooltip_text(Some("Play this playlist in random order"));
        shuffle.update_property(&[gtk4::accessible::Property::Label("Shuffle playlist")]);
        let shuffle_tx = self.tx.clone();
        let shuffle_tracks = tracks.clone();
        shuffle.connect_clicked(move |_| {
            let _ = shuffle_tx.send(Action::Play(shuffled_tracks(&shuffle_tracks), 0));
        });
        actions.append(&shuffle);

        let options = gtk4::MenuButton::new();
        options.add_css_class("library-action");
        options.add_css_class("playlist-options");
        options.set_child(Some(&gtk4::Image::from_icon_name("view-more-symbolic")));
        options.set_tooltip_text(Some("Playlist options"));
        options.update_property(&[gtk4::accessible::Property::Label("Playlist options")]);
        let options_popover = gtk4::Popover::new();
        options_popover.add_css_class("track-menu");
        options_popover.set_has_arrow(false);
        let choices = gtk4::Box::new(gtk4::Orientation::Vertical, 1);
        let missing: Vec<(String, String)> = entries
            .iter()
            .filter(|entry| entry.unavailable)
            .map(|entry| (entry.track.title.clone(), entry.track.artist.clone()))
            .filter(|(title, artist)| !title.is_empty() && !artist.is_empty())
            .collect();
        let fill = button("Fill gaps");
        fill.add_css_class("menu-action");
        fill.set_sensitive(!missing.is_empty());
        fill.set_tooltip_text(Some(
            "Find the songs missing from this playlist and add them to your library",
        ));
        let set_cover = button("Set cover…");
        set_cover.add_css_class("menu-action");
        set_cover.set_sensitive(editable);
        set_cover.set_tooltip_text(Some("Choose a picture for this playlist"));
        let drop_cover = button("Remove cover");
        drop_cover.add_css_class("menu-action");
        drop_cover.set_sensitive(editable && detail.cover_url.is_some());
        drop_cover.set_tooltip_text(Some("Show the recordings' artwork again"));
        let rename = button("Rename playlist");
        rename.add_css_class("menu-action");
        rename.set_sensitive(editable);
        let delete = button("Delete playlist");
        delete.add_css_class("menu-action");
        delete.add_css_class("destructive");
        delete.set_sensitive(editable);
        choices.append(&fill);
        choices.append(&set_cover);
        choices.append(&drop_cover);
        choices.append(&rename);
        choices.append(&delete);
        options_popover.set_child(Some(&choices));
        let popover_weak = options_popover.downgrade();
        let weak = Rc::downgrade(pane);
        fill.connect_clicked(move |_| {
            close_popover(&popover_weak);
            if let Some(p) = weak.upgrade() {
                Self::open_store(&p, Some(missing.clone()));
            }
        });
        let popover_weak = options_popover.downgrade();
        let weak = Rc::downgrade(pane);
        set_cover.connect_clicked(move |_| {
            close_popover(&popover_weak);
            if let Some(p) = weak.upgrade() {
                Self::open_cover(&p);
            }
        });
        let popover_weak = options_popover.downgrade();
        let weak = Rc::downgrade(pane);
        let drop_id = detail.id.clone();
        drop_cover.connect_clicked(move |_| {
            close_popover(&popover_weak);
            if let Some(p) = weak.upgrade() {
                Self::submit_remove_cover(&p, &drop_id);
            }
        });
        let popover_weak = options_popover.downgrade();
        let weak = Rc::downgrade(pane);
        rename.connect_clicked(move |_| {
            close_popover(&popover_weak);
            if let Some(p) = weak.upgrade() {
                Self::open_rename(&p);
            }
        });
        let popover_weak = options_popover.downgrade();
        let weak = Rc::downgrade(pane);
        delete.connect_clicked(move |_| {
            close_popover(&popover_weak);
            if let Some(p) = weak.upgrade() {
                Self::confirm_delete(&p);
            }
        });
        options.set_popover(Some(&options_popover));
        actions.append(&options);
        info.append(&actions);
        hero.append(&info);
        self.songs.append(&hero);

        let songs_header = gtk4::Box::new(gtk4::Orientation::Horizontal, 10);
        songs_header.add_css_class("playlist-songs-header");
        songs_header.set_margin_top(22);
        songs_header.set_margin_bottom(4);
        songs_header.append(&label("Songs", "section-title"));
        songs_header.set_tooltip_text(Some("Type a song title or artist to jump. Repeat a letter to cycle; pause for one second to start a new word."));
        self.songs.append(&songs_header);
        if entries.is_empty() {
            self.songs.append(&label(
                "No songs in this playlist yet. Add songs from Search or the player bar.",
                "playlist-empty",
            ));
            return;
        }
        self.playlist_tracks = tracks;
        self.songs.append(&self.rows);
        self.append_rows(pane, detail, editable, INITIAL_ROWS);
        Self::fill_viewport(pane);
        // The suggestions stay after the song list. The container is a stable
        // widget so a reply can repaint that section without touching the
        // hero or the rows the listener is looking at.
        self.songs.append(&self.recommendations);
        self.render_recommendations(pane, detail, editable);
    }

    fn jump_to_song(&mut self, pane: &Rc<RefCell<Self>>, ch: char) {
        let Some(index) = self
            .type_jump
            .find(ch, Instant::now(), &self.playlist_tracks)
        else {
            self.status
                .set_text(&format!("No song matches ‘{}’.", self.type_jump.query));
            return;
        };
        let Some(detail) = self.state.detail.clone() else {
            return;
        };
        while self.rendered <= index {
            let previous = self.rendered;
            self.append_rows(
                pane,
                &detail,
                self.state.online && !self.busy && !self.state.pending,
                MORE_ROWS,
            );
            if previous == self.rendered {
                return;
            }
        }
        let Some(row) = self.rows.first_child().and_then(|first| {
            let mut row = first;
            for _ in 0..index {
                row = row.next_sibling()?;
            }
            Some(row)
        }) else {
            return;
        };
        let title = &self.playlist_tracks[index].name;
        self.status
            .set_text(&format!("Jump: {} — {}", self.type_jump.query, title));
        let songs = self.songs.downgrade();
        let scroll = self.scroll.downgrade();
        // Let newly appended rows receive their layout before scrolling to the match.
        glib::timeout_add_local_once(Duration::from_millis(50), move || {
            if let (Some(songs), Some(scroll)) = (songs.upgrade(), scroll.upgrade())
                && let Some(bounds) = row.compute_bounds(&songs) {
                    if let Some(play) = row.first_child() {
                        play.grab_focus();
                    }
                    scroll
                        .vadjustment()
                        .clamp_page(bounds.y() as f64, (bounds.y() + bounds.height()) as f64);
                }
        });
    }

    /// The suggestion section, drawn only once there is something to show.
    ///
    /// It sits after the song list, and its Refresh starts the separate
    /// recommendations worker rather than the pane's request gate. Each Add
    /// reuses the ordinary shared-library append so the server receipt is
    /// verified exactly like every other mutation.
    fn render_recommendations(
        &mut self,
        pane: &Rc<RefCell<Self>>,
        detail: &Playlist,
        editable: bool,
    ) {
        clear(&self.recommendations);
        let entries = detail.entries.as_deref().unwrap_or_default();
        let tracks = visible_recommendations(&self.state.recommendations, entries);
        let error = self.state.recommendation_error.trim().to_owned();
        let loading = self.recommendations_pending.as_deref() == Some(detail.id.as_str());
        self.recommendations
            .set_visible(!tracks.is_empty() || !error.is_empty());
        if !self.recommendations.is_visible() {
            return;
        }
        let header = gtk4::Box::new(gtk4::Orientation::Horizontal, 10);
        header.add_css_class("playlist-songs-header");
        header.set_margin_bottom(4);
        // The titles keep their natural width so Refresh sits directly beside
        // them in this section instead of being pushed to the window edge.
        header.set_halign(gtk4::Align::Start);
        let titles = gtk4::Box::new(gtk4::Orientation::Vertical, 1);
        titles.append(&label("Recommended", "section-title"));
        titles.append(&label("Based on what's in this playlist", "page-meta"));
        header.append(&titles);
        let refresh = button(if loading { "Loading…" } else { "Refresh" });
        refresh.add_css_class("library-secondary");
        refresh.set_valign(gtk4::Align::Center);
        refresh.set_sensitive(!loading);
        refresh.set_tooltip_text(Some("Refresh recommended songs"));
        refresh.update_property(&[gtk4::accessible::Property::Label("Refresh recommended songs")]);
        let weak = Rc::downgrade(pane);
        refresh.connect_clicked(move |button| {
            // Immediate feedback: the reply repaints this section and the
            // button comes back enabled, so no click waits on Last.fm.
            button.set_sensitive(false);
            button.set_label("Loading…");
            if let Some(pane) = weak.upgrade() {
                Self::fetch_recommendations(&pane);
            }
        });
        header.append(&refresh);
        self.recommendations.append(&header);
        if !error.is_empty() {
            let line = label(&error, "library-status");
            line.set_wrap(true);
            self.recommendations.append(&line);
        }
        for track in &tracks {
            self.recommendations.append(&recommendation_row(
                pane,
                detail,
                track,
                editable,
                &self.artwork_loader,
                &self.tx,
            ));
        }
    }

    fn append_rows(
        &mut self,
        pane: &Rc<RefCell<Self>>,
        detail: &Playlist,
        editable: bool,
        limit: usize,
    ) {
        let entries = detail.entries.as_deref().unwrap_or_default();
        let end = (self.rendered + limit).min(entries.len());
        // The playable queue skips unavailable entries, so rows need their own
        // queue position; using the playlist position would play the wrong song.
        let mut playable_index = entries[..self.rendered]
            .iter()
            .filter(|entry| entry_playable(entry))
            .count();
        // shortcut: visited rows stay alive until the page refreshes; virtualize if 5000-song lists become costly.
        for (index, entry) in entries.iter().enumerate().take(end).skip(self.rendered) {
            let row = playlist_song_row(
                pane,
                &detail.id,
                detail.revision,
                entry,
                index,
                entries.len(),
                entry_playable(entry).then_some(playable_index),
                &self.playlist_tracks,
                editable,
                &self.artwork_loader,
                &self.tx,
            );
            if entry_playable(entry) {
                playable_index += 1;
            }
            self.rows.append(&row);
        }
        self.rendered = end;
    }

    /// Fills a window taller than the first row batch. Each turn appends one
    /// small batch after layout, so a tall display never shows empty space
    /// below the songs or builds the whole playlist in one frame.
    fn fill_viewport(pane: &Rc<RefCell<Self>>) {
        let weak = Rc::downgrade(pane);
        glib::timeout_add_local_once(Duration::from_millis(16), move || {
            let Some(pane) = weak.upgrade() else {
                return;
            };
            let Ok(mut p) = pane.try_borrow_mut() else {
                return;
            };
            if p.busy {
                return;
            }
            let adjustment = p.scroll.vadjustment();
            if adjustment.page_size() <= 0.0
                || adjustment.value() + adjustment.page_size() + 200.0 < adjustment.upper()
            {
                return;
            }
            let Some(detail) = p.state.detail.take() else {
                return;
            };
            let editable = p.state.online && !p.state.pending;
            let previous = p.rendered;
            p.append_rows(&pane, &detail, editable, MORE_ROWS);
            p.state.detail = Some(detail);
            if p.rendered > previous {
                Self::fill_viewport(&pane);
            }
        });
    }

    fn render_overview(&mut self) {
        let playlists = self.state.playlists.clone();
        let header = gtk4::Box::new(gtk4::Orientation::Horizontal, 10);
        header.set_margin_top(8);
        header.set_margin_bottom(12);
        header.append(&label("Shared playlists", "section-title"));
        let count = label(
            &format!(
                "{0} {1}",
                playlists.len(),
                if playlists.len() == 1 {
                    "playlist"
                } else {
                    "playlists"
                }
            ),
            "page-meta",
        );
        count.set_hexpand(true);
        count.set_halign(gtk4::Align::End);
        header.append(&count);
        self.songs.append(&header);
        if playlists.is_empty() {
            self.songs.append(&label(
                "No shared playlists yet. Use the + beside Playlists in the sidebar to create one.",
                "playlist-empty",
            ));
            return;
        }
        let flow = gtk4::FlowBox::new();
        flow.add_css_class("playlist-flow");
        flow.set_selection_mode(gtk4::SelectionMode::None);
        flow.set_homogeneous(true);
        flow.set_min_children_per_line(2);
        flow.set_max_children_per_line(4);
        flow.set_column_spacing(18);
        flow.set_row_spacing(22);
        flow.set_valign(gtk4::Align::Start);
        for playlist in &playlists {
            let urls = playlist_cover(playlist, &self.cover_art);
            flow.insert(
                &playlist_card(playlist, &urls, &self.artwork_loader, &self.tx),
                -1,
            );
        }
        self.songs.append(&flow);
    }
    /// Opens the create dialog, or reports that the pane is not ready.
    fn open_create(pane: &Rc<RefCell<Self>>) -> bool {
        let mut p = pane.borrow_mut();
        if p.busy {
            return false;
        }
        if let Some((window, _)) = &p.popup {
            window.present();
            return true;
        }
        let window = dialog_window(&p.parent, "New playlist", 440);
        close_on_escape(&window);
        let content = gtk4::Box::new(gtk4::Orientation::Vertical, 12);
        content.set_margin_top(22);
        content.set_margin_bottom(18);
        content.set_margin_start(22);
        content.set_margin_end(22);
        content.append(&label("New playlist", "dialog-title"));
        let entry = gtk4::Entry::new();
        entry.set_placeholder_text(Some("Playlist name"));
        entry.set_max_length(120);
        entry.add_css_class("library-entry");
        content.append(&entry);
        let status = label("Names can be 1–120 characters.", "dialog-copy");
        status.set_wrap(true);
        content.append(&status);
        let footer = gtk4::Box::new(gtk4::Orientation::Horizontal, 8);
        footer.set_halign(gtk4::Align::End);
        let weak = Rc::downgrade(pane);
        let cancel = close_button("Cancel", &window, move || {
            if let Some(p) = weak.upgrade() {
                p.borrow_mut().popup = None;
            }
        });
        cancel.add_css_class("library-secondary");
        let create = button("Create");
        create.add_css_class("accent");
        create.add_css_class("library-play");
        create.set_sensitive(false);
        footer.append(&cancel);
        footer.append(&create);
        content.append(&footer);
        window.set_child(Some(&content));
        let entry_changed = entry.clone();
        let create_changed = create.downgrade();
        entry_changed.connect_changed(move |entry| {
            if let Some(button) = create_changed.upgrade() {
                button.set_sensitive(valid_name(&entry.text()));
            }
        });
        let weak = Rc::downgrade(pane);
        let e = entry.clone();
        let s = status.clone();
        create.connect_clicked(move |_| {
            if let Some(p) = weak.upgrade() {
                Self::submit_create(&p, &e, &s);
            }
        });
        let weak = Rc::downgrade(pane);
        let s = status.clone();
        entry.connect_activate(move |e| {
            if let Some(p) = weak.upgrade() {
                Self::submit_create(&p, e, &s);
            }
        });
        let weak = Rc::downgrade(pane);
        window.connect_close_request(move |_| {
            if let Some(p) = weak.upgrade()
                && let Ok(mut p) = p.try_borrow_mut() {
                    p.popup = None;
                }
            glib::Propagation::Proceed
        });
        p.popup = Some((window.clone(), status));
        drop(p);
        window.present();
        let focus = entry.clone();
        glib::idle_add_local_once(move || {
            focus.grab_focus();
        });
        true
    }

    fn submit_create(pane: &Rc<RefCell<Self>>, entry: &gtk4::Entry, status: &gtk4::Label) {
        let name = entry.text().trim().to_string();
        if !valid_name(&name) {
            status.set_text("Enter a playlist name of 1–120 characters.");
            return;
        }
        let p = pane.borrow();
        if p.busy {
            status.set_text("Wait for the current library request to finish.");
            return;
        }
        if p.state.pending {
            status.set_text(
                "A save is pending. Close this dialog, then retry or discard it in Library.",
            );
            return;
        }
        drop(p);
        Self::request(pane, json!({"operation":"create","name":name}));
    }

    /// Opens the rename dialog, or reports that the pane is not ready.
    fn open_rename(pane: &Rc<RefCell<Self>>) -> bool {
        let mut p = pane.borrow_mut();
        if p.busy {
            return false;
        }
        let Some(detail) = p.state.detail.clone() else {
            return false;
        };
        if let Some((window, _)) = &p.popup {
            window.present();
            return true;
        }
        let window = dialog_window(&p.parent, "Rename playlist", 440);
        close_on_escape(&window);
        let content = gtk4::Box::new(gtk4::Orientation::Vertical, 12);
        content.set_margin_top(22);
        content.set_margin_bottom(18);
        content.set_margin_start(22);
        content.set_margin_end(22);
        content.append(&label("Rename playlist", "dialog-title"));
        let entry = gtk4::Entry::new();
        entry.set_text(&detail.name);
        entry.set_max_length(120);
        entry.add_css_class("library-entry");
        content.append(&entry);
        let status = label("Names can be 1–120 characters.", "dialog-copy");
        status.set_wrap(true);
        content.append(&status);
        let footer = gtk4::Box::new(gtk4::Orientation::Horizontal, 8);
        footer.set_halign(gtk4::Align::End);
        let weak = Rc::downgrade(pane);
        let cancel = close_button("Cancel", &window, move || {
            if let Some(p) = weak.upgrade() {
                p.borrow_mut().popup = None;
            }
        });
        cancel.add_css_class("library-secondary");
        let rename = button("Rename");
        rename.add_css_class("accent");
        rename.add_css_class("library-play");
        rename.set_sensitive(valid_name(&detail.name));
        footer.append(&cancel);
        footer.append(&rename);
        content.append(&footer);
        window.set_child(Some(&content));
        let entry_changed = entry.clone();
        let rename_changed = rename.downgrade();
        entry_changed.connect_changed(move |entry| {
            if let Some(button) = rename_changed.upgrade() {
                button.set_sensitive(valid_name(&entry.text()));
            }
        });
        let weak = Rc::downgrade(pane);
        let e = entry.clone();
        let s = status.clone();
        let id = detail.id.clone();
        let revision = detail.revision;
        rename.connect_clicked(move |_| {
            if let Some(p) = weak.upgrade() {
                Self::submit_rename(&p, &e, &s, &id, revision);
            }
        });
        let weak = Rc::downgrade(pane);
        let s = status.clone();
        let id = detail.id.clone();
        let revision = detail.revision;
        entry.connect_activate(move |e| {
            if let Some(p) = weak.upgrade() {
                Self::submit_rename(&p, e, &s, &id, revision);
            }
        });
        let weak = Rc::downgrade(pane);
        window.connect_close_request(move |_| {
            if let Some(p) = weak.upgrade()
                && let Ok(mut p) = p.try_borrow_mut() {
                    p.popup = None;
                }
            glib::Propagation::Proceed
        });
        p.popup = Some((window.clone(), status));
        drop(p);
        window.present();
        let focus = entry.clone();
        glib::idle_add_local_once(move || {
            focus.grab_focus();
            focus.select_region(0, -1);
        });
        true
    }

    fn submit_rename(
        pane: &Rc<RefCell<Self>>,
        entry: &gtk4::Entry,
        status: &gtk4::Label,
        id: &str,
        revision: u64,
    ) {
        let name = entry.text().trim().to_string();
        if !valid_name(&name) {
            status.set_text("Enter a playlist name of 1–120 characters.");
            return;
        }
        let p = pane.borrow();
        if p.busy {
            status.set_text("Wait for the current library request to finish.");
            return;
        }
        if p.state.pending {
            status.set_text(
                "A save is pending. Close this dialog, then retry or discard it in Library.",
            );
            return;
        }
        drop(p);
        Self::request(
            pane,
            json!({"operation":"rename","id":id,"revision":revision,"name":name}),
        );
    }

    /// Opens a picture picker that uploads the chosen file as the cover.
    fn open_cover(pane: &Rc<RefCell<Self>>) -> bool {
        let p = pane.borrow_mut();
        if p.busy {
            return false;
        }
        let Some(detail) = p.state.detail.clone() else {
            return false;
        };
        let Some(window) = p.parent.upgrade() else {
            return false;
        };
        let dialog = import_file_dialog(
            "Choose a cover image",
            &["*.jpg", "*.jpeg", "*.png", "*.webp", "*.gif", "*.bmp"],
            "image/*",
        );
        let weak = Rc::downgrade(pane);
        dialog.open(
            Some(&window),
            gtk4::gio::Cancellable::NONE,
            move |result| {
                let Ok(file) = result else {
                    return;
                };
                let Some(path) = file.path() else {
                    return;
                };
                if let Some(p) = weak.upgrade() {
                    Self::request(
                        &p,
                        json!({"operation": "cover", "id": detail.id,
                               "file": path.to_string_lossy()}),
                    );
                }
            },
        );
        true
    }

    fn submit_remove_cover(pane: &Rc<RefCell<Self>>, id: &str) {
        let p = pane.borrow();
        if p.busy || p.state.pending {
            return;
        }
        drop(p);
        Self::request(pane, json!({"operation": "remove-cover", "id": id}));
    }

    /// Opens one of the library dialogs for a verification capture.
    ///
    /// `EMBER_UI_DIALOG` is the only path here; a normal launch never calls it.
    /// A capture asks for a dialog at launch, when the first refresh is still
    /// in flight and every dialog refuses to open over a busy pane, so this
    /// retries until one opens. Ten seconds is enough for a cold start on this
    /// machine, and giving up still leaves a capture of the app rather than a
    /// process that never exits.
    pub fn open_capture_dialog(pane: &Rc<RefCell<Self>>, which: String) {
        let mut attempts = 0;
        let timer_pane = pane.clone();
        glib::timeout_add_local(
            std::time::Duration::from_millis(250),
            move || {
                attempts += 1;
                if !Self::capture_ready(&timer_pane, &which) {
                    return if attempts >= 40 {
                        glib::ControlFlow::Break
                    } else {
                        glib::ControlFlow::Continue
                    };
                }
                let opened = match which.as_str() {
                    "create" => Self::open_create(&timer_pane),
                    "rename" => Self::open_rename(&timer_pane),
                    "delete" => Self::confirm_delete(&timer_pane),
                    _ => true,
                };
                if opened || attempts >= 40 {
                    glib::ControlFlow::Break
                } else {
                    glib::ControlFlow::Continue
                }
            },
        );
    }

    /// Whether a capture dialog can be opened yet.
    ///
    /// The first library response can land either side of the retry tick, and
    /// an offline run leaves the cached detail cleared. Opening then would
    /// photograph a half-filled dialog, so a rename or delete waits for a
    /// playlist that is actually there.
    fn capture_ready(pane: &Rc<RefCell<Self>>, which: &str) -> bool {
        let p = pane.borrow();
        if p.busy {
            return false;
        }
        which == "create"
            || p.state
                .detail
                .as_ref()
                .is_some_and(|detail| !detail.name.is_empty())
    }

    fn confirm_discard(pane: &Rc<RefCell<Self>>) {
        let parent = pane.borrow().parent.clone();
        let weak = Rc::downgrade(pane);
        confirm_window(
            &parent,
            "Discard the unconfirmed save?",
            "The server may already have applied it. Refresh after discarding to see the current playlists.",
            "Discard",
            true,
            move || {
                if let Some(p) = weak.upgrade() {
                    Self::request(&p, json!({"operation":"discard"}));
                }
            },
        );
    }

    /// Asks for confirmation, or reports that no playlist is loaded.
    fn confirm_delete(pane: &Rc<RefCell<Self>>) -> bool {
        let (parent, title, command) = {
            let p = pane.borrow();
            let Some(detail) = &p.state.detail else {
                return false;
            };
            (
                p.parent.clone(),
                format!("Delete “{}” from all devices?", detail.name),
                json!({"operation":"delete","id":detail.id,"revision":detail.revision}),
            )
        };
        let weak = Rc::downgrade(pane);
        confirm_window(
            &parent,
            &title,
            "The songs themselves will remain available in search.",
            "Delete",
            true,
            move || {
                if let Some(p) = weak.upgrade() {
                    Self::request(&p, command.clone());
                }
            },
        );
        true
    }

    pub fn add_dialog(pane: &Rc<RefCell<Self>>, track: &Track) {
        let mut p = pane.borrow_mut();
        if p.busy {
            return;
        }
        if let Some((window, _)) = &p.popup {
            window.present();
            return;
        }
        let window = dialog_window(&p.parent, "Add to playlist", 440);
        close_on_escape(&window);
        let content = gtk4::Box::new(gtk4::Orientation::Vertical, 10);
        content.set_margin_top(20);
        content.set_margin_bottom(18);
        content.set_margin_start(20);
        content.set_margin_end(20);
        content.append(&label("Add to playlist", "dialog-title"));
        let song = label(&track.name, "dialog-song-title");
        song.set_hexpand(true);
        ellipsized(&song, 48);
        content.append(&song);
        let artist = label(&track.artist_line(), "dialog-copy");
        artist.set_hexpand(true);
        ellipsized(&artist, 48);
        content.append(&artist);
        let status = label(
            if !p.state.online {
                "Library is read-only. Refresh after reconnecting."
            } else if p.state.pending {
                "A save is pending. Retry or discard it in Library first."
            } else if p.state.playlists.is_empty() {
                "No playlists yet. Create one in Library first."
            } else {
                "Choose a playlist for this song."
            },
            "dialog-copy",
        );
        status.set_wrap(true);
        content.append(&status);
        let scroll = gtk4::ScrolledWindow::new();
        scroll.set_vexpand(true);
        scroll.set_hscrollbar_policy(gtk4::PolicyType::Never);
        let visible_rows = p.state.playlists.len().min(3) as i32;
        scroll.set_min_content_height(if visible_rows == 0 {
            0
        } else {
            visible_rows * 48 - 4
        });
        scroll.set_max_content_height(220);
        let lists = gtk4::Box::new(gtk4::Orientation::Vertical, 4);
        for playlist in &p.state.playlists {
            let b = gtk4::Button::new();
            b.add_css_class("dialog-playlist-row");
            b.set_hexpand(true);
            b.set_halign(gtk4::Align::Fill);
            b.set_sensitive(p.state.online && !p.state.pending && playlist.track_count < 5000);
            let row = gtk4::Box::new(gtk4::Orientation::Horizontal, 8);
            let icon = gtk4::Image::from_icon_name("folder-music-symbolic");
            icon.set_pixel_size(14);
            let name = label(&playlist.name, "playlist-name");
            name.set_hexpand(true);
            ellipsized(&name, 32);
            let count = label(&count_label(playlist.track_count), "playlist-count");
            row.append(&icon);
            row.append(&name);
            row.append(&count);
            b.set_child(Some(&row));
            b.update_property(&[gtk4::accessible::Property::Label(&format!(
                "Add to {}, {}",
                playlist.name,
                count_label(playlist.track_count)
            ))]);
            let command =
                json!({"operation":"add","id":playlist.id,"track":LibraryTrack::from_track(track)});
            let weak = Rc::downgrade(pane);
            b.connect_clicked(move |_| {
                if let Some(p) = weak.upgrade() {
                    Self::request(&p, command.clone());
                }
            });
            lists.append(&b);
        }
        scroll.set_child(Some(&lists));
        content.append(&scroll);
        let footer = gtk4::Box::new(gtk4::Orientation::Horizontal, 8);
        footer.set_halign(gtk4::Align::End);
        let weak = Rc::downgrade(pane);
        let refresh = close_button("Refresh list", &window, move || {
            if let Some(p) = weak.upgrade() {
                p.borrow_mut().popup = None;
                Self::request(&p, json!({"operation":"refresh"}));
            }
        });
        refresh.add_css_class("library-secondary");
        let weak = Rc::downgrade(pane);
        let close = close_button("Close", &window, move || {
            if let Some(p) = weak.upgrade() {
                p.borrow_mut().popup = None;
            }
        });
        close.add_css_class("library-secondary");
        footer.append(&refresh);
        footer.append(&close);
        content.append(&footer);
        window.set_child(Some(&content));
        let weak = Rc::downgrade(pane);
        window.connect_close_request(move |_| {
            if let Some(p) = weak.upgrade()
                && let Ok(mut p) = p.try_borrow_mut() {
                    p.popup = None;
                }
            glib::Propagation::Proceed
        });
        p.popup = Some((window.clone(), status));
        drop(p);
        window.present();
    }

    /// Sends one store command to the app's bridge routing.
    fn store_command(pane: &Rc<RefCell<Self>>, command: Value) {
        if let Ok(p) = pane.try_borrow() {
            let _ = p.tx.send(Action::Store(command));
        }
    }

    fn open_store(pane: &Rc<RefCell<Self>>, fill: Option<Vec<(String, String)>>) -> bool {
        let mut p = pane.borrow_mut();
        if let Some((window, _)) = &p.popup {
            window.present();
            return true;
        }
        let filling = fill.is_some();
        let window = dialog_window(
            &p.parent,
            if filling { "Fill gaps" } else { "Get music" },
            560,
        );
        close_on_escape(&window);
        let content = gtk4::Box::new(gtk4::Orientation::Vertical, 12);
        content.set_margin_top(22);
        content.set_margin_bottom(18);
        content.set_margin_start(22);
        content.set_margin_end(22);
        content.append(&label(
            if filling { "Fill gaps" } else { "Get music" },
            "dialog-title",
        ));
        let intro = label(
            if filling {
                "These songs are missing from your library. Check the matches, then add them."
            } else {
                "Search for a song or album, then add it to your shared library."
            },
            "dialog-copy",
        );
        intro.set_wrap(true);
        content.append(&intro);

        let entry = gtk4::Entry::new();
        entry.set_placeholder_text(Some("Song or artist"));
        entry.set_max_length(200);
        entry.add_css_class("library-entry");
        let search = button("Search");
        search.add_css_class("accent");
        search.add_css_class("library-play");
        let source_search = button("Search network");
        source_search.add_css_class("library-secondary");
        source_search.set_tooltip_text(Some(
            "Ask the second source (Soulseek) for this recording",
        ));
        let search_row = gtk4::Box::new(gtk4::Orientation::Horizontal, 8);
        entry.set_hexpand(true);
        search_row.append(&entry);
        search_row.append(&search);
        search_row.append(&source_search);
        search_row.set_visible(!filling);
        content.append(&search_row);

        let rows = gtk4::Box::new(gtk4::Orientation::Vertical, 4);
        let scroll = gtk4::ScrolledWindow::new();
        scroll.set_min_content_height(220);
        scroll.set_max_content_height(320);
        scroll.set_policy(gtk4::PolicyType::Never, gtk4::PolicyType::Automatic);
        scroll.set_child(Some(&rows));
        content.append(&scroll);

        let status = label(
            if filling {
                "Looking up the missing songs\u{2026}"
            } else {
                ""
            },
            "dialog-copy",
        );
        status.set_wrap(true);
        content.append(&status);

        let footer = gtk4::Box::new(gtk4::Orientation::Horizontal, 8);
        footer.set_halign(gtk4::Align::End);
        let weak = Rc::downgrade(pane);
        let cancel = close_button("Cancel", &window, move || {
            if let Some(p) = weak.upgrade()
                && let Ok(mut p) = p.try_borrow_mut()
            {
                p.popup = None;
                p.store_dialog = None;
            }
        });
        cancel.add_css_class("library-secondary");
        let download = button("Add to Library");
        download.add_css_class("accent");
        download.add_css_class("library-play");
        download.set_sensitive(false);
        footer.append(&cancel);
        footer.append(&download);
        content.append(&footer);
        window.set_child(Some(&content));

        let state = Rc::new(StoreDialogState {
            status: status.downgrade(),
            rows: rows.downgrade(),
            download: download.downgrade(),
            hits: Rc::new(RefCell::new(Vec::new())),
            source_hits: Rc::new(RefCell::new(Vec::new())),
            source_checks: Rc::new(RefCell::new(Vec::new())),
            mode: Cell::new(StoreMode::Catalog),
            message: RefCell::new(String::new()),
        });

        let weak = Rc::downgrade(pane);
        let entry_search = entry.clone();
        search.connect_clicked(move |_| {
            if let Some(p) = weak.upgrade() {
                Self::store_search(&p, &entry_search);
            }
        });

        let weak = Rc::downgrade(pane);
        let entry_source_search = entry.clone();
        source_search.connect_clicked(move |_| {
            if let Some(p) = weak.upgrade() {
                Self::store_source_search(&p, &entry_source_search);
            }
        });
        let weak = Rc::downgrade(pane);
        let entry_enter = entry.clone();
        entry.connect_activate(move |_| {
            if let Some(p) = weak.upgrade() {
                Self::store_search(&p, &entry_enter);
            }
        });
        let weak = Rc::downgrade(pane);
        let dialog_ref = Rc::clone(&state);
        download.connect_clicked(move |_| {
            if let Some(p) = weak.upgrade() {
                Self::store_submit_download(&p, &dialog_ref);
            }
        });

        let weak = Rc::downgrade(pane);
        window.connect_close_request(move |_| {
            if let Some(p) = weak.upgrade()
                && let Ok(mut p) = p.try_borrow_mut()
            {
                p.popup = None;
                p.store_dialog = None;
            }
            glib::Propagation::Proceed
        });
        p.popup = Some((window.clone(), status));
        p.store_dialog = Some(state);
        drop(p);
        window.present();
        if let Some(missing) = fill {
            let items: Vec<Value> = missing
                .iter()
                .map(|(title, artist)| json!({"title": title, "artist": artist}))
                .collect();
            Self::store_command(pane, json!({"op": "fill", "items": items}));
        }
        true
    }

    fn store_search(pane: &Rc<RefCell<Self>>, entry: &gtk4::Entry) {
        let query = entry.text().trim().to_string();
        if query.is_empty() {
            return;
        }
        if let Some(dialog) = pane.borrow().store_dialog.clone() {
            dialog.mode.set(StoreMode::Catalog);
            if let Some(status) = dialog.status.upgrade() {
                status.set_text("Searching the music catalog…");
            }
        }
        Self::store_command(pane, json!({"op": "search", "query": query}));
    }

    fn store_source_search(pane: &Rc<RefCell<Self>>, entry: &gtk4::Entry) {
        let query = entry.text().trim().to_string();
        if query.is_empty() {
            return;
        }
        if let Some(dialog) = pane.borrow().store_dialog.clone() {
            dialog.mode.set(StoreMode::Source);
            if let Some(status) = dialog.status.upgrade() {
                status.set_text("Searching the network for that recording…");
            }
        }
        Self::store_command(pane, json!({"op": "source_search", "query": query}));
    }

    /// Renders the second source's answers as checkable files.
    pub fn store_source_search_result(
        pane: &Rc<RefCell<Self>>,
        result: Result<crate::store::StoreSourceData, String>,
    ) {
        let Some(dialog) = pane.borrow().store_dialog.clone() else {
            return;
        };
        dialog.mode.set(StoreMode::Source);
        if let Some(rows) = dialog.rows.upgrade() {
            clear(&rows);
        }
        let hits = match result {
            Ok(data) => data.hits,
            Err(message) => {
                *dialog.source_hits.borrow_mut() = Vec::new();
                dialog.source_checks.borrow_mut().clear();
                if let Some(status) = dialog.status.upgrade() {
                    status.set_text(&message);
                }
                if let Some(download) = dialog.download.upgrade() {
                    download.set_sensitive(false);
                }
                return;
            }
        };
        *dialog.source_hits.borrow_mut() =
            hits.iter().cloned().map(|hit| (hit, false)).collect();
        dialog.source_checks.borrow_mut().clear();
        if let Some(rows) = dialog.rows.upgrade() {
            for (index, hit) in hits.iter().enumerate() {
                rows.append(&Self::source_hit_row(&dialog, hit, index));
            }
        }
        if let Some(status) = dialog.status.upgrade() {
            status.set_text(&if hits.is_empty() {
                "The network had no files for that search.".to_owned()
            } else {
                format!(
                    "{} file(s) from the network. Pick one to add.",
                    hits.len()
                )
            });
        }
        *dialog.message.borrow_mut() = String::new();
    }

    /// One checkable file from the second source.
    fn source_hit_row(
        dialog: &Rc<StoreDialogState>,
        hit: &crate::store::StoreSourceHit,
        hit_index: usize,
    ) -> gtk4::Box {
        let row = gtk4::Box::new(gtk4::Orientation::Horizontal, 8);
        row.add_css_class("library-row");
        let check = gtk4::CheckButton::new();
        row.append(&check);
        dialog.source_checks.borrow_mut().push(check.downgrade());
        let text = gtk4::Box::new(gtk4::Orientation::Vertical, 2);
        text.set_hexpand(true);
        let title = if hit.title.is_empty() {
            hit.filename.clone()
        } else if hit.artist.is_empty() {
            hit.title.clone()
        } else {
            format!("{} — {}", hit.artist, hit.title)
        };
        let title = label(&title, "dialog-copy");
        ellipsized(&title, 52);
        text.append(&title);
        let mut detail = hit.extension.to_uppercase();
        if hit.size > 0 {
            detail.push_str(&format!(" • {:.1} MB", hit.size as f64 / 1_048_576.0));
        }
        if !hit.username.is_empty() {
            detail.push_str(&format!(" • {}", hit.username));
        }
        if !hit.free {
            detail.push_str(" • queued");
        }
        let sub = label(&detail, "dialog-copy");
        ellipsized(&sub, 52);
        text.append(&sub);
        row.append(&text);
        let dialog_ref = Rc::clone(dialog);
        let download_ref = dialog.download.clone();
        let check_buttons = Rc::clone(&dialog.source_checks);
        check.connect_toggled(move |button| {
            let any = {
                let mut hits = dialog_ref.source_hits.borrow_mut();
                if let Some(entry) = hits.get_mut(hit_index) {
                    entry.1 = button.is_active();
                }
                // One file at a time: choosing another replaces the
                // earlier mark, so the user knows what will be fetched.
                if button.is_active() {
                    for (index, entry) in hits.iter_mut().enumerate() {
                        if index != hit_index {
                            entry.1 = false;
                        }
                    }
                }
                hits.iter().any(|(_, chosen)| *chosen)
            };
            if button.is_active() {
                // Collect first: changing another check button runs its
                // own toggle handler, which reads this same list.
                let others: Vec<gtk4::CheckButton> = check_buttons
                    .borrow()
                    .iter()
                    .enumerate()
                    .filter(|(index, _)| *index != hit_index)
                    .filter_map(|(_, other)| other.upgrade())
                    .collect();
                for other in others {
                    other.set_active(false);
                }
            }
            if let Some(download) = download_ref.upgrade() {
                download.set_sensitive(any);
            }
        });
        row
    }

    /// Renders catalog hits as checkable rows; an error becomes the status.
    pub fn store_search_result(
        pane: &Rc<RefCell<Self>>,
        result: Result<crate::store::StoreSearchData, String>,
    ) {
        let Some(dialog) = pane.borrow().store_dialog.clone() else {
            return;
        };
        dialog.mode.set(StoreMode::Catalog);
        if let Some(rows) = dialog.rows.upgrade() {
            clear(&rows);
        }
        let hits = match result {
            Ok(data) => data.hits,
            Err(message) => {
                *dialog.hits.borrow_mut() = Vec::new();
                if let Some(status) = dialog.status.upgrade() {
                    status.set_text(&message);
                }
                if let Some(download) = dialog.download.upgrade() {
                    download.set_sensitive(false);
                }
                return;
            }
        };
        *dialog.hits.borrow_mut() =
            hits.iter().cloned().map(|hit| (hit, false)).collect();
        if let Some(rows) = dialog.rows.upgrade() {
            for (index, hit) in hits.iter().enumerate() {
                rows.append(&Self::store_hit_row(&dialog, hit, index, false, ""));
            }
        }
        if let Some(status) = dialog.status.upgrade() {
            status.set_text(&if hits.is_empty() {
                "No matches. Try another search.".to_owned()
            } else {
                format!("{} result(s). Choose what to add.", hits.len())
            });
        }
        *dialog.message.borrow_mut() = String::new();
    }

    /// One checkable hit row; the check marks `hits[hit_index]`.
    fn store_hit_row(
        dialog: &Rc<StoreDialogState>,
        hit: &crate::store::StoreHit,
        hit_index: usize,
        checked: bool,
        note: &str,
    ) -> gtk4::Box {
        let row = gtk4::Box::new(gtk4::Orientation::Horizontal, 10);
        let check = gtk4::CheckButton::new();
        check.set_valign(gtk4::Align::Center);
        check.set_active(checked);
        row.append(&check);
        let text = gtk4::Box::new(gtk4::Orientation::Vertical, 2);
        text.set_hexpand(true);
        let title = label(&hit.title, "");
        ellipsized(&title, 42);
        text.append(&title);
        let mut subtitle = hit.artist.clone();
        if !hit.album.is_empty() {
            subtitle.push_str(" \u{2022} ");
            subtitle.push_str(&hit.album);
        }
        if hit.kind == crate::store::StoreKind::Album {
            subtitle.push_str(" \u{2022} Album");
        }
        if !note.is_empty() {
            subtitle.push_str(" \u{2022} ");
            subtitle.push_str(note);
        }
        let sub = label(&subtitle, "dialog-copy");
        ellipsized(&sub, 52);
        text.append(&sub);
        row.append(&text);
        if hit.duration_ms > 0 {
            let seconds = hit.duration_ms / 1000;
            let duration = label(
                &format!("{}:{:02}", seconds / 60, seconds % 60),
                "dialog-copy",
            );
            duration.set_valign(gtk4::Align::Center);
            row.append(&duration);
        }
        let dialog_ref = Rc::clone(dialog);
        let download_ref = dialog.download.clone();
        check.connect_toggled(move |button| {
            let any = {
                let mut hits = dialog_ref.hits.borrow_mut();
                if let Some(entry) = hits.get_mut(hit_index) {
                    entry.1 = button.is_active();
                }
                hits.iter().any(|(_, chosen)| *chosen)
            };
            if let Some(download) = download_ref.upgrade() {
                download.set_sensitive(any);
            }
        });
        row
    }

    /// Renders the chosen match for each missing song, pre-checked. Songs the
    /// catalog cannot name stay as plain lines: nothing wrong is downloaded.
    pub fn store_fill_result(
        pane: &Rc<RefCell<Self>>,
        result: Result<crate::store::StoreMatchData, String>,
    ) {
        let Some(dialog) = pane.borrow().store_dialog.clone() else {
            return;
        };
        dialog.mode.set(StoreMode::Catalog);
        if let Some(rows) = dialog.rows.upgrade() {
            clear(&rows);
        }
        let data = match result {
            Ok(data) => data,
            Err(message) => {
                *dialog.hits.borrow_mut() = Vec::new();
                if let Some(status) = dialog.status.upgrade() {
                    status.set_text(&message);
                }
                if let Some(download) = dialog.download.upgrade() {
                    download.set_sensitive(false);
                }
                return;
            }
        };
        let mut hits = Vec::new();
        if let Some(rows) = dialog.rows.upgrade() {
            for row in &data.matches {
                match &row.hit {
                    Some(hit) => {
                        let note = format!("for {} \u{2014} {}", row.artist, row.title);
                        rows.append(&Self::store_hit_row(
                            &dialog,
                            hit,
                            hits.len(),
                            true,
                            &note,
                        ));
                        hits.push((hit.clone(), true));
                    }
                    None => {
                        rows.append(&label(
                            &format!("Not in the catalog: {} \u{2014} {}", row.artist, row.title),
                            "dialog-copy",
                        ));
                    }
                }
            }
        }
        let matched = hits.len();
        let total = data.matches.len();
        *dialog.hits.borrow_mut() = hits;
        if let Some(download) = dialog.download.upgrade() {
            download.set_sensitive(matched > 0);
        }
        if let Some(status) = dialog.status.upgrade() {
            status.set_text(&if matched == 0 {
                "None of these songs are in the music catalog.".to_owned()
            } else {
                format!(
                    "Matched {} of {}. Check the list, then add them to your library.",
                    matched, total
                )
            });
        }
        *dialog.message.borrow_mut() = String::new();
    }

    fn store_submit_download(pane: &Rc<RefCell<Self>>, dialog: &Rc<StoreDialogState>) {
        if dialog.mode.get() == StoreMode::Source {
            let chosen: Vec<String> = dialog
                .source_hits
                .borrow()
                .iter()
                .filter(|(_, chosen)| *chosen)
                .map(|(hit, _)| hit.id.clone())
                .collect();
            if chosen.is_empty() {
                return;
            }
            *dialog.message.borrow_mut() = String::new();
            if let Some(status) = dialog.status.upgrade() {
                status.set_text("Fetching the file from the network…");
            }
            if let Some(download) = dialog.download.upgrade() {
                download.set_sensitive(false);
            }
            // One file at a time: each is a separate transfer from a peer.
            Self::store_command(pane, json!({"op": "source_download", "id": chosen[0]}));
            return;
        }
        let items: Vec<Value> = dialog
            .hits
            .borrow()
            .iter()
            .filter_map(|(hit, chosen)| {
                chosen.then(|| {
                    json!({
                        "kind": match hit.kind {
                            crate::store::StoreKind::Track => "track",
                            crate::store::StoreKind::Album => "album",
                        },
                        "id": hit.id.clone(),
                        "title": hit.title.clone(),
                        "artist": hit.artist.clone(),
                    })
                })
            })
            .collect();
        if items.is_empty() {
            return;
        }
        *dialog.message.borrow_mut() = String::new();
        if let Some(status) = dialog.status.upgrade() {
            status.set_text(&format!("Adding {} item(s) to your library\u{2026}", items.len()));
        }
        if let Some(download) = dialog.download.upgrade() {
            download.set_sensitive(false);
        }
        Self::store_command(pane, json!({"op": "download", "items": items}));
    }

    /// One progress line while a download queue runs.
    pub fn store_progress(pane: &Rc<RefCell<Self>>, message: &str) {
        if let Some(dialog) = pane.borrow().store_dialog.clone()
            && let Some(status) = dialog.status.upgrade()
        {
            status.set_text(message);
        }
    }

    /// Shows the download summary and refreshes the library so the new
    /// recordings appear in playlists and suggestions.
    pub fn store_download_result(
        pane: &Rc<RefCell<Self>>,
        receipt: crate::store::StoreReceipt,
    ) {
        let mut parts = Vec::new();
        if !receipt.added.is_empty() {
            parts.push(format!("Added {} to your library.", receipt.added.len()));
        }
        if !receipt.existing.is_empty() {
            parts.push(format!(
                "{} already in your library.",
                receipt.existing.len()
            ));
        }
        if let Some(failure) = receipt.failed.first() {
            let who = if failure.item.is_empty() {
                "One item"
            } else {
                failure.item.as_str()
            };
            let mut message = format!("{}: {}", who, failure.message);
            if receipt.failed.len() > 1 {
                message.push_str(&format!(" (and {} more)", receipt.failed.len() - 1));
            }
            parts.push(message);
        }
        let message = if parts.is_empty() {
            "Nothing was added.".to_owned()
        } else {
            parts.join("  ")
        };
        Self::request(pane, json!({"operation": "refresh"}));
        if let Some(dialog) = pane.borrow().store_dialog.clone() {
            *dialog.message.borrow_mut() = message.clone();
            let any = match dialog.mode.get() {
                StoreMode::Catalog => dialog.hits.borrow().iter().any(|(_, chosen)| *chosen),
                StoreMode::Source => dialog
                    .source_hits
                    .borrow()
                    .iter()
                    .any(|(_, chosen)| *chosen),
            };
            if let Some(download) = dialog.download.upgrade() {
                download.set_sensitive(any);
            }
        }
        Self::store_progress(pane, &message);
    }

    fn open_import(pane: &Rc<RefCell<Self>>) -> bool {
        let mut p = pane.borrow_mut();
        if p.busy {
            return false;
        }
        if let Some((window, _)) = &p.popup {
            window.present();
            return true;
        }
        let window = dialog_window(&p.parent, "Import from CSV", 480);
        close_on_escape(&window);
        let content = gtk4::Box::new(gtk4::Orientation::Vertical, 12);
        content.set_margin_top(22);
        content.set_margin_bottom(18);
        content.set_margin_start(22);
        content.set_margin_end(22);
        content.append(&label("Import from CSV", "dialog-title"));
        let intro = label(
            "Pick the Spotify CSV. Songs are matched against the files in your music library.",
            "dialog-copy",
        );
        intro.set_wrap(true);
        content.append(&intro);

        let paths: Rc<RefCell<Option<String>>> = Rc::new(RefCell::new(None));
        let csv_name = label("", "dialog-copy");
        let csv_button = button("Choose CSV…");
        let csv_dialog = import_file_dialog("Choose CSV", &["*.csv"], "text/csv");
        let csv_dialog_ref = Rc::new(csv_dialog);
        let csv_window = window.clone();
        let csv_label = csv_name.clone();
        let csv_paths = Rc::clone(&paths);
        csv_button.connect_clicked(move |_| {
            open_import_file(&csv_dialog_ref, &csv_window, &csv_label, &csv_paths);
        });
        {
            let row = gtk4::Box::new(gtk4::Orientation::Horizontal, 10);
            row.append(&csv_button);
            csv_name.set_hexpand(true);
            csv_name.set_xalign(0.0);
            row.append(&csv_name);
            content.append(&row);
        }

        let entry = gtk4::Entry::new();
        entry.set_placeholder_text(Some("Playlist title"));
        entry.set_max_length(120);
        entry.add_css_class("library-entry");
        content.append(&entry);

        let modes = gtk4::StringList::new(&[
            "Import as a new playlist",
            "Add missing songs to an existing playlist",
            "Repair album names on an existing import",
        ]);
        let mode_picker = gtk4::DropDown::new(Some(modes), None::<gtk4::Expression>);
        mode_picker.add_css_class("library-entry");
        content.append(&mode_picker);

        let status = label("", "dialog-copy");
        status.set_wrap(true);
        content.append(&status);

        let footer = gtk4::Box::new(gtk4::Orientation::Horizontal, 8);
        footer.set_halign(gtk4::Align::End);
        let weak = Rc::downgrade(pane);
        let cancel = close_button("Cancel", &window, move || {
            if let Some(p) = weak.upgrade()
                && let Ok(mut p) = p.try_borrow_mut()
            {
                p.popup = None;
                p.import_dialog = None;
            }
        });
        cancel.add_css_class("library-secondary");
        let preview = button("Preview");
        preview.add_css_class("accent");
        preview.add_css_class("library-play");
        preview.set_sensitive(false);
        let save = button("Save to Library");
        save.add_css_class("accent");
        save.add_css_class("library-play");
        save.set_visible(false);
        footer.append(&cancel);
        footer.append(&preview);
        footer.append(&save);
        content.append(&footer);
        window.set_child(Some(&content));

        let gate = {
            let paths = Rc::clone(&paths);
            let entry = entry.clone();
            let preview = preview.downgrade();
            move || {
                let Some(preview) = preview.upgrade() else {
                    return;
                };
                let ready = paths.borrow().is_some() && valid_name(&entry.text());
                preview.set_sensitive(ready);
            }
        };
        let entry_changed = entry.clone();
        let gate_changed = gate.clone();
        entry_changed.connect_changed(move |_| gate_changed());
        let gate_picker = gate.clone();
        mode_picker.connect_selected_notify(move |_| gate_picker());

        let state = Rc::new(ImportDialogState {
            status: status.downgrade(),
            save: save.downgrade(),
            paths: Rc::clone(&paths),
        });

        let weak = Rc::downgrade(pane);
        let dialog = Rc::clone(&state);
        let entry_ref = entry.clone();
        let picker_ref = mode_picker.clone();
        preview.connect_clicked(move |_| {
            if let Some(p) = weak.upgrade() {
                Self::submit_import(&p, &dialog, &entry_ref, &picker_ref, false);
            }
        });
        let weak = Rc::downgrade(pane);
        let dialog = Rc::clone(&state);
        let entry_ref = entry.clone();
        let picker_ref = mode_picker.clone();
        save.connect_clicked(move |_| {
            if let Some(p) = weak.upgrade() {
                Self::submit_import(&p, &dialog, &entry_ref, &picker_ref, true);
            }
        });

        let weak = Rc::downgrade(pane);
        window.connect_close_request(move |_| {
            if let Some(p) = weak.upgrade()
                && let Ok(mut p) = p.try_borrow_mut()
            {
                p.popup = None;
                p.import_dialog = None;
            }
            glib::Propagation::Proceed
        });
        p.popup = Some((window.clone(), status));
        p.import_dialog = Some(state);
        drop(p);
        window.present();
        true
    }

    fn submit_import(
        pane: &Rc<RefCell<Self>>,
        dialog: &Rc<ImportDialogState>,
        entry: &gtk4::Entry,
        picker: &gtk4::DropDown,
        apply: bool,
    ) {
        let title = entry.text().trim().to_string();
        if !valid_name(&title) {
            return;
        }
        let mode = match picker.selected() {
            0 => "import",
            1 => "add",
            2 => "repair",
            _ => return,
        };
        let Some(source) = dialog.paths.borrow().clone() else {
            return;
        };
        Self::request(
            pane,
            json!({
                "operation": "csv_import",
                "source": source,
                "title": title,
                "mode": mode,
                "apply": apply,
            }),
        );
    }

    /// Routes one CSV import result back into the import dialog. A preview
    /// (no playlist) shows the summary and reveals Save; an applied import
    /// closes the dialog and refreshes the library.
    pub fn import_result(
        pane: &Rc<RefCell<Self>>,
        result: Result<(Vec<String>, Option<Value>), String>,
    ) {
        let dialog = pane.borrow().import_dialog.clone();
        // (applied, preview-succeeded, user-facing message)
        let (applied, previewed, message) = match result {
            Ok((lines, playlist)) => {
                let summary = if lines.is_empty() {
                    "No approved matches to import.".to_owned()
                } else {
                    lines.join("\n")
                };
                if playlist.is_some() {
                    (
                        true,
                        false,
                        "Saved to the shared library. Refreshing…".to_owned(),
                    )
                } else {
                    (false, true, summary)
                }
            }
            Err(error) => (false, false, error),
        };
        {
            let mut p = pane.borrow_mut();
            p.busy = false;
            if let Some((window, _)) = &p.popup {
                window.set_sensitive(true);
            }
            let shown = dialog.is_none();
            if let Some(dialog) = &dialog
                && let Some(status) = dialog.status.upgrade()
            {
                status.set_text(&message);
            }
            if let Some(dialog) = &dialog
                && let Some(save) = dialog.save.upgrade()
            {
                save.set_visible(previewed);
            }
            if shown && !previewed {
                p.status.set_text(&message);
            }
        }
        if applied {
            if let Some((window, _)) = pane.borrow_mut().popup.take() {
                window.close();
            }
            pane.borrow_mut().import_dialog = None;
            Self::request(pane, json!({"operation":"refresh"}));
        }
    }
}

pub fn data_root() -> std::path::PathBuf {
    glib::user_data_dir().join("ember-player/rust-library")
}

pub fn connection_fields() -> (String, String) {
    let value = std::fs::read(data_root().join("connection.json"))
        .ok()
        .and_then(|b| serde_json::from_slice::<Value>(&b).ok())
        .unwrap_or(Value::Null);
    (
        value["server"].as_str().unwrap_or("").into(),
        value["key"].as_str().unwrap_or("").into(),
    )
}

pub fn save_connection(server: &str, key: &str) -> Result<(), String> {
    use std::io::Write;
    use std::os::unix::fs::{OpenOptionsExt, PermissionsExt};
    if server.len() > 2048
        || key.is_empty()
        || key.len() > 4096
        || key.chars().any(char::is_control)
    {
        return Err("Enter a server address and valid access key.".into());
    }
    let root = data_root();
    std::fs::create_dir_all(&root).map_err(|_| "Cannot create private settings")?;
    std::fs::set_permissions(&root, std::fs::Permissions::from_mode(0o700))
        .map_err(|_| "Cannot protect settings directory")?;
    let temp = root.join(format!("connection-{}.tmp", glib::uuid_string_random()));
    let result = (|| -> std::io::Result<()> {
        let mut file = std::fs::OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(&temp)?;
        file.write_all(&serde_json::to_vec(
            &json!({"server":server.trim().trim_end_matches('/'),"key":key.trim()}),
        )?)?;
        file.sync_all()?;
        std::fs::rename(&temp, root.join("connection.json"))?;
        std::fs::File::open(&root)?.sync_all()
    })();
    let _ = std::fs::remove_file(temp);
    result.map_err(|_| "Could not save private server settings.".into())
}

#[cfg(test)]
mod tests {
    use super::*;
    fn state() -> LibraryState {
        serde_json::from_value(json!({"playlists":[
            {"id":"11111111-1111-4111-8111-111111111111","name":"GG","revision":1,"trackCount":2},
            {"id":"44444444-4444-4444-8444-444444444444","name":"Other","revision":1,"trackCount":0}
        ],
          "detail":{"id":"11111111-1111-4111-8111-111111111111","name":"GG","revision":1,"trackCount":2,"entries":[
            {"id":"22222222-2222-4222-8222-222222222222","track":{"id":"0123456789abcdef","title":"Awake","artist":"Tycho","durationMs":284000}},
            {"id":"33333333-3333-4333-8333-333333333333","track":{"id":"0123456789abcdef","title":"Awake","artist":"Tycho","durationMs":284000}}]},
          "online":true,"pending":false})).unwrap()
    }
    #[test]
    fn library_rows_carry_the_gain_fields() {
        let row: LibraryTrack = serde_json::from_value(json!({
            "id": "0123456789abcdef",
            "title": "Awake",
            "artist": "Tycho",
            "album": "Awake",
            "durationMs": 284000,
            "artworkUrl": null,
            "source": "local",
            "gainDb": -6.5,
            "peak": 0.82
        }))
        .expect("row shape");
        assert_eq!(row.gain_db, Some(-6.5));
        assert_eq!(row.peak, Some(0.82));
        let playable = row.playable().expect("playable");
        assert_eq!(playable.gain_db, Some(-6.5));
        assert_eq!(playable.peak, Some(0.82));
        assert!(
            (playable.gain_multiplier() - 10_f64.powf(-6.5 / 20.0)).abs() < 1e-9
        );
    }
    #[test]
    fn cover_palette_is_stable_case_insensitive_and_in_range() {
        assert_eq!(cover_palette("Late night drive"), cover_palette("late NIGHT drive"));
        assert_eq!(cover_palette("Late night drive"), cover_palette("Late night drive"));
        for name in ["", "?", "GG", "things", "emo rap n stuff", "東京", "🎵 mix"] {
            assert!(cover_palette(name) < COVER_PALETTES);
        }
        // A fallback that maps every name to one palette would look broken.
        let spread: HashSet<usize> = (0..80)
            .map(|index| cover_palette(&format!("playlist {index}")))
            .collect();
        assert_eq!(spread.len(), COVER_PALETTES);
    }

    #[test]
    fn playlist_initial_handles_wide_and_emoji_names() {
        assert_eq!(playlist_initial("東京"), "東");
        assert_eq!(playlist_initial("🎵 mix"), "🎵");
        assert_eq!(playlist_initial("things"), "T");
        assert_eq!(playlist_initial(""), "?");
    }

    #[test]
    fn type_jump_matches_words_cycles_and_resets() {
        let template = state().detail.unwrap().entries.unwrap()[0]
            .track
            .playable()
            .unwrap();
        let tracks: Vec<Track> = ["Other Zebra", "Seven Years", "Saosin Song", "Élan"]
            .into_iter()
            .map(|name| Track {
                name: name.into(),
                ..template.clone()
            })
            .collect();
        let now = Instant::now();
        let mut jump = TypeJump::default();
        assert_eq!(jump.find('S', now, &tracks), Some(1));
        assert_eq!(jump.find('s', now, &tracks), Some(2));
        assert_eq!(jump.find('s', now, &tracks), Some(1));
        assert_eq!(jump.find('e', now, &tracks), Some(1));
        assert_eq!(jump.query, "se");
        assert_eq!(
            jump.find('z', now + Duration::from_secs(2), &tracks),
            Some(0)
        );
        assert_eq!(
            jump.find('é', now + Duration::from_secs(4), &tracks),
            Some(3)
        );
        assert_eq!(jump.find('x', now + Duration::from_secs(6), &tracks), None);
        assert_eq!(TypeJump::default().find('a', now, &[]), None);
        assert_eq!(TypeJump::default().find('t', now, &tracks), Some(0)); // artist Tycho
    }

    #[test]
    fn validates_occurrences_and_maps_mobile_tracks_without_audio_urls() {
        let state = state().validate().unwrap();
        let entries = state.detail.unwrap().entries.unwrap();
        let track = entries[0].track.playable().unwrap();
        assert_eq!(track.name, "Awake");
        assert_eq!(track.artists, ["Tycho"]);
        let body = serde_json::to_value(LibraryTrack::from_track(&track)).unwrap();
        assert_eq!(body["durationMs"], 284000);
        assert!(body.get("uri").is_none());
        assert_ne!(entries[0].id, entries[1].id);
    }
    #[test]
    fn an_unavailable_legacy_entry_is_visible_but_never_playable() {
        let mut legacy = state();
        let entries = legacy.detail.as_mut().unwrap().entries.as_mut().unwrap();
        entries[0].unavailable = true;
        entries[0].track.id = "dQw4w9WgXcQ".into();
        entries[0].track.source = "legacy".into();
        entries[0].track.artwork_url = None;
        let validated = legacy.validate().unwrap();
        let entries = validated.detail.as_ref().unwrap().entries.as_ref().unwrap();
        assert!(entries[0].track.playable().is_err());
        assert_eq!(entries.iter().filter(|entry| entry_playable(entry)).count(), 1);
        assert!(playlist_meta(entries).contains("1 unavailable"));
    }

    #[test]
    fn rejects_duplicate_occurrences_and_unsafe_metadata() {
        let mut duplicate = state();
        let entries = duplicate.detail.as_mut().unwrap().entries.as_mut().unwrap();
        entries[1].id = entries[0].id.clone();
        assert!(duplicate.validate().is_err());
        let mut unsafe_state = state();
        unsafe_state
            .detail
            .as_mut()
            .unwrap()
            .entries
            .as_mut()
            .unwrap()[0]
            .track
            .artwork_url = Some("https://evil.test/art".into());
        assert!(unsafe_state.validate().is_err());
    }
    #[test]
    fn unchanged_library_replies_do_not_force_a_rebuild() {
        let shown = state();
        assert!(!needs_rebuild(&shown, &shown.clone()));

        // A background refresh that failed keeps the library on screen and
        // stays quiet; a refresh the user asked for always applies.
        let mut failed = shown.clone();
        failed.error = "The library server is busy right now.".into();
        assert!(!should_apply(true, &failed));
        assert!(should_apply(false, &failed));
        assert!(should_apply(true, &shown));

        // Receipts and status lines only touch labels and dialogs.
        let mut receipt = shown.clone();
        receipt.acknowledged = true;
        assert!(!needs_rebuild(&shown, &receipt));
        let mut status = shown.clone();
        status.error = "Library request failed.".into();
        assert!(!needs_rebuild(&shown, &status));
        let mut revision = shown.clone();
        revision.revision = "server-change-token".into();
        assert!(!needs_rebuild(&shown, &revision));

        // Anything the widgets draw from must rebuild.
        let mut renamed = shown.clone();
        renamed.playlists[0].name = "GG nights".into();
        assert!(needs_rebuild(&shown, &renamed));
        let mut recommended = shown.clone();
        recommended.recommendations = vec![LibraryTrack {
            id: "aaaaaaaaaaaaaaaa".into(),
            title: "Suggested".into(),
            artist: "Someone".into(),
            album: String::new(),
            duration_ms: 180_000,
            artwork_url: None,
            source: local(),
            gain_db: None,
            peak: None,
        }];
        assert!(needs_rebuild(&shown, &recommended));
        let mut pending = shown.clone();
        pending.pending = true;
        assert!(needs_rebuild(&shown, &pending));
        let mut offline = shown.clone();
        offline.online = false;
        assert!(needs_rebuild(&shown, &offline));
    }

    #[test]
    #[ignore = "requires a native GTK display; run with --ignored --test-threads=1"]
    fn identical_library_replies_reuse_the_rendered_rows() {
        gtk4::init().expect("GTK display");
        let application = gtk4::Application::new(None::<&str>, Default::default());
        application
            .register(None::<&gtk4::gio::Cancellable>)
            .unwrap();
        let parent = gtk4::ApplicationWindow::new(&application);
        let (tx, _rx) = mpsc::channel();
        let pane = LibraryPane::new(
            &parent,
            tx,
            Rc::new(RefCell::new(ArtworkLoader::default())),
            &gtk4::Box::new(gtk4::Orientation::Vertical, 0),
            &gtk4::Box::new(gtk4::Orientation::Vertical, 0),
        );
        LibraryPane::apply(&pane, Ok(state()));
        assert_eq!(pane.borrow().rendered, 2);
        let first = pane.borrow().rows.first_child().expect("rendered rows");
        // A refresh sets this before its reply arrives.
        pane.borrow().status.set_text("Loading shared library…");
        LibraryPane::apply(&pane, Ok(state()));
        assert_eq!(
            pane.borrow().rows.first_child().unwrap(),
            first,
            "an unchanged reply must keep the existing row widgets"
        );
        assert_eq!(
            pane.borrow().status.text(),
            "",
            "the status line must still clear"
        );
        parent.close();
    }

    #[test]
    fn recommendations_are_bounded_valid_and_filter_against_the_playlist() {
        let mut recommended = state().validate().unwrap();
        let template = LibraryTrack {
            id: "aaaaaaaaaaaaaaaa".into(),
            title: "Suggested".into(),
            artist: "Someone".into(),
            album: String::new(),
            duration_ms: 180000,
            artwork_url: None,
            source: local(),
            gain_db: None,
            peak: None,
        };
        recommended.recommendations = vec![template.clone()];
        assert!(recommended.clone().validate().is_ok());
        let entries = recommended
            .detail
            .as_ref()
            .unwrap()
            .entries
            .clone()
            .unwrap();
        let existing = entries[0].track.clone();
        let visible = visible_recommendations(&[existing, template.clone()], &entries);
        assert_eq!(
            visible.iter().map(|track| track.id.as_str()).collect::<Vec<_>>(),
            vec!["aaaaaaaaaaaaaaaa"]
        );
        assert_eq!(
            visible_recommendations(&[template.clone(), template.clone()], &entries).len(),
            1,
            "the same recording must not appear twice"
        );
        let mut unsafe_artwork = recommended.clone();
        unsafe_artwork.recommendations[0].artwork_url = Some("https://evil.test/a.jpg".into());
        assert!(unsafe_artwork.validate().is_err());
        let mut too_many = recommended.clone();
        while too_many.recommendations.len() < 16 {
            let mut extra = template.clone();
            extra.id = format!("{:011}", too_many.recommendations.len());
            too_many.recommendations.push(extra);
        }
        assert!(too_many.validate().is_err());
        let mut too_long = recommended;
        too_long.recommendation_error = "x".repeat(1001);
        assert!(too_long.validate().is_err());
    }

    #[test]
    fn remote_recommendations_are_metadata_only_until_they_are_fetched() {
        let mut state = state().validate().unwrap();
        let remote = LibraryTrack {
            id: String::new(),
            title: "Sunset".into(),
            artist: "Lucki".into(),
            album: String::new(),
            duration_ms: 0,
            artwork_url: None,
            source: "remote".into(),
            gain_db: None,
            peak: None,
        };
        state.recommendations = vec![remote.clone()];
        let state = state.validate().expect("a text-only remote row is valid");
        let mut claims_id = state.clone();
        claims_id.recommendations[0].id = "aaaaaaaaaaaaaaaa".into();
        assert!(
            claims_id.validate().is_err(),
            "a remote row must not name a recording before it is downloaded"
        );
        let mut claims_artwork = state.clone();
        claims_artwork.recommendations[0].artwork_url = Some("https://evil.test/a.jpg".into());
        assert!(claims_artwork.validate().is_err());
        // The catalog's own cover is the one picture a not-yet-downloaded
        // suggestion may show.
        let mut with_cover = state.clone();
        with_cover.recommendations[0].artwork_url = Some(
            "https://e-cdns-images.dzcdn.net/images/cover/abc/250x250-000000-80-0-0.jpg".into(),
        );
        assert!(with_cover.validate().is_ok());
        // Two suggestions of the same song under no id collide by name; two
        // different songs stand side by side.
        let mut twice = state.clone();
        twice.recommendations = vec![remote.clone(), remote.clone()];
        assert!(twice.validate().is_err());
        let mut other = remote.clone();
        other.title = "Self Care".into();
        let mut side_by_side = state.clone();
        side_by_side.recommendations = vec![remote.clone(), other.clone()];
        assert!(side_by_side.validate().is_ok());
        // A remote row stays in the section until the playlist holds its
        // title and artist, whatever the download is later called.
        let entries = state.detail.as_ref().unwrap().entries.clone().unwrap();
        assert_eq!(visible_recommendations(&[remote.clone(), other.clone()], &entries).len(), 2);
        let mut held = entries[0].clone();
        held.track.title = "Sunset".into();
        held.track.artist = "Lucki".into();
        assert_eq!(
            visible_recommendations(&[remote.clone(), other.clone()], std::slice::from_ref(&held))
                .iter()
                .map(|track| track.title.as_str())
                .collect::<Vec<_>>(),
            vec!["Self Care"],
            "a downloaded suggestion drops out of the section by name"
        );
    }

    #[test]
    #[ignore = "requires a native GTK display; run with --ignored --test-threads=1"]
    fn recommendation_play_queues_the_suggestion() {
        gtk4::init().expect("GTK display");
        let application = gtk4::Application::new(None::<&str>, Default::default());
        application
            .register(None::<&gtk4::gio::Cancellable>)
            .unwrap();
        let parent = gtk4::ApplicationWindow::new(&application);
        let (tx, rx) = mpsc::channel();
        let pane = LibraryPane::new(
            &parent,
            tx,
            Rc::new(RefCell::new(ArtworkLoader::default())),
            &gtk4::Box::new(gtk4::Orientation::Vertical, 0),
            &gtk4::Box::new(gtk4::Orientation::Vertical, 0),
        );
        let mut populated = state();
        populated.recommendations = vec![LibraryTrack {
            id: "aaaaaaaaaaaaaaaa".into(),
            title: "Suggested".into(),
            artist: "Someone".into(),
            album: String::new(),
            duration_ms: 180_000,
            artwork_url: None,
            source: local(),
            gain_db: None,
            peak: None,
        }];
        LibraryPane::apply(&pane, Ok(populated));
        fn find(widget: &gtk4::Widget, class: &str) -> Option<gtk4::Widget> {
            if widget.has_css_class(class) {
                return Some(widget.clone());
            }
            let mut child = widget.first_child();
            while let Some(current) = child {
                if let Some(found) = find(&current, class) {
                    return Some(found);
                }
                child = current.next_sibling();
            }
            None
        }
        let play = find(pane.borrow().page.upcast_ref(), "recommendation-play")
            .expect("the suggestion row offers Play")
            .downcast::<gtk4::Button>()
            .unwrap();
        assert!(play.is_sensitive());
        play.emit_clicked();
        let Action::Play(tracks, index) = rx.try_recv().unwrap() else {
            panic!("expected the suggestion to play");
        };
        assert_eq!(index, 0);
        assert_eq!(tracks.len(), 1);
        assert_eq!(tracks[0].name, "Suggested");
        assert_eq!(tracks[0].id, "aaaaaaaaaaaaaaaa");
        parent.close();
    }

    #[test]
    #[ignore = "requires a native GTK display; run with --ignored --test-threads=1"]
    fn recommendation_add_hides_the_row_immediately() {
        gtk4::init().expect("GTK display");
        let application = gtk4::Application::new(None::<&str>, Default::default());
        application
            .register(None::<&gtk4::gio::Cancellable>)
            .unwrap();
        let parent = gtk4::ApplicationWindow::new(&application);
        let (tx, rx) = mpsc::channel();
        let pane = LibraryPane::new(
            &parent,
            tx,
            Rc::new(RefCell::new(ArtworkLoader::default())),
            &gtk4::Box::new(gtk4::Orientation::Vertical, 0),
            &gtk4::Box::new(gtk4::Orientation::Vertical, 0),
        );
        let mut populated = state();
        populated.recommendations = vec![LibraryTrack {
            id: "aaaaaaaaaaaaaaaa".into(),
            title: "Suggested".into(),
            artist: "Someone".into(),
            album: String::new(),
            duration_ms: 180_000,
            artwork_url: None,
            source: local(),
            gain_db: None,
            peak: None,
        }];
        LibraryPane::apply(&pane, Ok(populated));
        fn find(widget: &gtk4::Widget, class: &str) -> Option<gtk4::Widget> {
            if widget.has_css_class(class) {
                return Some(widget.clone());
            }
            let mut child = widget.first_child();
            while let Some(current) = child {
                if let Some(found) = find(&current, class) {
                    return Some(found);
                }
                child = current.next_sibling();
            }
            None
        }
        let add = find(pane.borrow().page.upcast_ref(), "recommendation-add")
            .expect("the suggestion row offers Add")
            .downcast::<gtk4::Button>()
            .unwrap();
        assert!(add.is_sensitive());
        add.emit_clicked();
        let Action::Request(command) = rx.try_recv().unwrap() else {
            panic!("expected the suggestion to be added");
        };
        assert_eq!(command["operation"], "add");
        while glib::MainContext::default().pending() {
            glib::MainContext::default().iteration(false);
        }
        assert!(
            find(pane.borrow().page.upcast_ref(), "recommendation-add").is_none(),
            "the added suggestion must disappear from Recommended"
        );
        assert!(pane.borrow().state.recommendations.is_empty());
        parent.close();
    }

    #[test]
    #[ignore = "requires a native GTK display; run with --ignored --test-threads=1"]
    fn hero_collage_is_flush_and_recommendations_stay_in_their_section() {
        gtk4::init().expect("GTK display");
        let application = gtk4::Application::new(None::<&str>, Default::default());
        application
            .register(None::<&gtk4::gio::Cancellable>)
            .unwrap();
        let parent = gtk4::ApplicationWindow::new(&application);
        let (tx, _rx) = mpsc::channel();
        let pane = LibraryPane::new(
            &parent,
            tx,
            Rc::new(RefCell::new(ArtworkLoader::default())),
            &gtk4::Box::new(gtk4::Orientation::Vertical, 0),
            &gtk4::Box::new(gtk4::Orientation::Vertical, 0),
        );
        let mut populated = state();
        populated.recommendations = vec![LibraryTrack {
            id: "aaaaaaaaaaaaaaaa".into(),
            title: "Suggested".into(),
            artist: "Someone".into(),
            album: String::new(),
            duration_ms: 180_000,
            artwork_url: None,
            source: local(),
            gain_db: None,
            peak: None,
        }];
        {
            // Four distinct covers, so the hero is a real 2x2 collage.
            let detail = populated.detail.as_mut().unwrap();
            let entries = detail.entries.as_mut().unwrap();
            let template = entries[0].clone();
            *entries = (0..4)
                .map(|index| {
                    let mut entry = template.clone();
                    entry.id = format!("{index:08x}-2222-4222-8222-222222222222");
                    entry.track.artwork_url =
                        Some(format!("https://music.example/v1/tracks/{index:016x}/artwork"));
                    entry
                })
                .collect();
            detail.track_count = 4;
        }
        LibraryPane::apply(&pane, Ok(populated));
        fn find(widget: &gtk4::Widget, class: &str) -> Option<gtk4::Widget> {
            if widget.has_css_class(class) {
                return Some(widget.clone());
            }
            let mut child = widget.first_child();
            while let Some(current) = child {
                if let Some(found) = find(&current, class) {
                    return Some(found);
                }
                child = current.next_sibling();
            }
            None
        }
        let provider = gtk4::CssProvider::new();
        provider.load_from_string(include_str!("style.css"));
        gtk4::style_context_add_provider_for_display(
            &gdk::Display::default().unwrap(),
            &provider,
            gtk4::STYLE_PROVIDER_PRIORITY_APPLICATION,
        );
        let page = pane.borrow().page.clone();
        parent.set_child(Some(&page));
        parent.set_default_size(1180, 760);
        parent.present();
        let until = std::time::Instant::now() + std::time::Duration::from_millis(200);
        while std::time::Instant::now() < until {
            while glib::MainContext::default().pending() {
                glib::MainContext::default().iteration(false);
            }
            std::thread::sleep(std::time::Duration::from_millis(5));
        }
        let cover = find(page.upcast_ref(), "hero-cover").expect("hero cover");
        assert!(
            cover.is::<crate::artwork::SquareCover>(),
            "the hero must clip one shared radius around the whole collage"
        );
        let collage = find(page.upcast_ref(), "playlist-cover")
            .expect("hero collage")
            .downcast::<gtk4::Grid>()
            .unwrap();
        assert!(collage.is_column_homogeneous() && collage.is_row_homogeneous());
        assert_eq!(collage.column_spacing(), 0, "tile gutters must be gone");
        assert_eq!(collage.row_spacing(), 0, "tile gutters must be gone");
        let mut tiles = Vec::new();
        let mut child = collage.first_child();
        while let Some(current) = child {
            tiles.push(current.width());
            child = current.next_sibling();
        }
        assert_eq!(tiles.len(), 4, "four equal covers make the square");
        assert!(
            cover.width() >= 200 && cover.width() == cover.height(),
            "hero collapsed to {}x{}",
            cover.width(),
            cover.height()
        );
        assert_eq!(collage.width(), cover.width());
        assert!(
            tiles
                .iter()
                .all(|width| (*width - collage.width() / 2).abs() <= 1),
            "collage tiles are not flush halves: {tiles:?} in {} px",
            collage.width()
        );

        let section = find(page.upcast_ref(), "playlist-recommendations")
            .expect("recommended section");
        assert!(section.is_visible());
        assert!(
            section.next_sibling().is_none(),
            "Recommended must be the last section on the page"
        );
        assert_eq!(
            section.prev_sibling().unwrap(),
            pane.borrow().rows.clone().upcast::<gtk4::Widget>(),
            "Recommended must sit below the song rows"
        );
        let header = section.first_child().expect("section header");
        assert!(header.has_css_class("playlist-songs-header"));
        let titles = header.first_child().expect("section titles");
        let refresh = titles
            .next_sibling()
            .expect("Refresh sits directly right of the titles")
            .downcast::<gtk4::Button>()
            .unwrap();
        assert_eq!(refresh.label().as_deref(), Some("Refresh"));
        assert_eq!(refresh.parent().unwrap(), header);
        parent.close();
    }

    #[test]
    #[ignore = "requires a native GTK display; run with --ignored --test-threads=1"]
    fn opening_a_playlist_requests_recommendations_once() {
        gtk4::init().expect("GTK display");
        let application = gtk4::Application::new(None::<&str>, Default::default());
        application
            .register(None::<&gtk4::gio::Cancellable>)
            .unwrap();
        let parent = gtk4::ApplicationWindow::new(&application);
        let (tx, rx) = mpsc::channel();
        let pane = LibraryPane::new(
            &parent,
            tx,
            Rc::new(RefCell::new(ArtworkLoader::default())),
            &gtk4::Box::new(gtk4::Orientation::Vertical, 0),
            &gtk4::Box::new(gtk4::Orientation::Vertical, 0),
        );
        // A library reply carries no suggestions. Without a fetch the section
        // stays hidden, taking its only Refresh button with it.
        LibraryPane::apply(&pane, Ok(state()));
        LibraryPane::ensure_recommendations(&pane);
        let Action::Recommendations(id) = rx.try_recv().unwrap() else {
            panic!("opening a playlist must request suggestions");
        };
        assert_eq!(id, state().detail.unwrap().id);
        // Focus refreshes and polls must not refetch the same playlist.
        LibraryPane::apply(&pane, Ok(state()));
        LibraryPane::ensure_recommendations(&pane);
        assert!(rx.try_recv().is_err(), "a poll must not refetch suggestions");
        // A downloaded recording changes what should be suggested.
        LibraryPane::invalidate_recommendations(&pane);
        LibraryPane::ensure_recommendations(&pane);
        assert!(
            rx.try_recv().is_ok(),
            "a new recording must refresh suggestions"
        );
        parent.close();
    }

    #[test]
    #[ignore = "requires a native GTK display; run with --ignored --test-threads=1"]
    fn recommendation_replies_repaint_only_their_section() {
        gtk4::init().expect("GTK display");
        let application = gtk4::Application::new(None::<&str>, Default::default());
        application
            .register(None::<&gtk4::gio::Cancellable>)
            .unwrap();
        let parent = gtk4::ApplicationWindow::new(&application);
        let (tx, rx) = mpsc::channel();
        let pane = LibraryPane::new(
            &parent,
            tx,
            Rc::new(RefCell::new(ArtworkLoader::default())),
            &gtk4::Box::new(gtk4::Orientation::Vertical, 0),
            &gtk4::Box::new(gtk4::Orientation::Vertical, 0),
        );
        let mut initial = state();
        initial.recommendations = vec![LibraryTrack {
            id: "bbbbbbbbbbbbbbbb".into(),
            title: "Earlier".into(),
            artist: "Someone".into(),
            album: String::new(),
            duration_ms: 180_000,
            artwork_url: None,
            source: local(),
            gain_db: None,
            peak: None,
        }];
        LibraryPane::apply(&pane, Ok(initial));
        assert!(
            rx.try_recv().is_err(),
            "applying a load reply must not queue work in the pane"
        );
        let first_row = pane.borrow().rows.first_child().expect("rendered rows");
        fn find_button(widget: &gtk4::Widget, text: &str) -> Option<gtk4::Button> {
            if let Some(button) = widget.downcast_ref::<gtk4::Button>()
                && button.label().as_deref() == Some(text)
            {
                return Some(button.clone());
            }
            let mut child = widget.first_child();
            while let Some(current) = child {
                if let Some(found) = find_button(&current, text) {
                    return Some(found);
                }
                child = current.next_sibling();
            }
            None
        }
        find_button(pane.borrow().page.upcast_ref(), "Refresh")
            .expect("Refresh in the Recommended header")
            .emit_clicked();
        let Action::Recommendations(id) = rx.try_recv().unwrap() else {
            panic!("expected a suggestions request");
        };
        assert_eq!(id, "11111111-1111-4111-8111-111111111111");
        assert!(
            !pane.borrow().busy,
            "suggestions must never occupy the request gate"
        );
        let mut reply = state();
        reply.recommendations = vec![LibraryTrack {
            id: "aaaaaaaaaaaaaaaa".into(),
            title: "Suggested".into(),
            artist: "Someone".into(),
            album: String::new(),
            duration_ms: 180_000,
            artwork_url: None,
            source: local(),
            gain_db: None,
            peak: None,
        }];
        LibraryPane::apply_recommendations(&pane, &id, Ok(reply));
        assert_eq!(pane.borrow().state.recommendations.len(), 1);
        assert_eq!(
            pane.borrow().rows.first_child().unwrap(),
            first_row,
            "a suggestions reply must not rebuild the song rows"
        );
        assert!(pane.borrow().recommendations_pending.is_none());
        // A routine library reply keeps the manual result and fetches nothing.
        LibraryPane::apply(&pane, Ok(state()));
        assert_eq!(pane.borrow().state.recommendations.len(), 1);
        assert!(
            rx.try_recv().is_err(),
            "a library reply must not refetch recommendations"
        );
        // A reply for a playlist that is no longer open is ignored.
        let before = pane.borrow().state.recommendations.clone();
        LibraryPane::apply_recommendations(
            &pane,
            "44444444-4444-4444-8444-444444444444",
            Ok(state()),
        );
        assert_eq!(pane.borrow().state.recommendations, before);
        parent.close();
    }

    #[test]
    fn shuffle_preserves_recordings_duplicates_and_original_order() {
        assert!(shuffled_tracks(&[]).is_empty());
        let base = state().detail.unwrap().entries.unwrap()[0]
            .track
            .playable()
            .unwrap();
        assert_eq!(
            shuffled_tracks(std::slice::from_ref(&base)),
            vec![base.clone()]
        );
        let mut tracks: Vec<Track> = (0..20)
            .map(|index| {
                let mut track = base.clone();
                track.name = format!("Song {}", index / 2);
                track
            })
            .collect();
        let original = tracks.clone();
        let mut shuffled = shuffled_tracks(&tracks);
        assert_eq!(tracks, original);
        tracks.sort_by(|a, b| a.name.cmp(&b.name));
        shuffled.sort_by(|a, b| a.name.cmp(&b.name));
        assert_eq!(shuffled, tracks);
    }

    #[test]
    fn spoken_length_stays_readable_at_every_size() {
        assert_eq!(spoken_length(0), "1 min");
        assert_eq!(spoken_length(44_000), "1 min");
        assert_eq!(spoken_length(59 * 60_000 + 1), "1 hr");
        assert_eq!(spoken_length(101 * 60_000), "1 hr 41 min");
        assert_eq!(spoken_length(120 * 60_000), "2 hr");
        // The 5,000-row playlist that made this a defect: 43,536 minutes.
        assert_eq!(spoken_length(43_536 * 60_000), "725 hr");
    }

    #[test]
    fn playlist_names_are_trimmed_and_bounded() {
        assert!(valid_name("  Night drive  "));
        assert!(!valid_name("   "));
        assert!(!valid_name(&"x".repeat(121)));
        assert!(!valid_name("bad\nname"));
    }
    #[test]
    fn cover_art_is_deduplicated_and_bounded() {
        let mut entries = state().validate().unwrap().detail.unwrap().entries.unwrap();
        for index in 0..6 {
            entries[0].track.artwork_url =
                Some(format!("https://music.example/v1/tracks/{index:016x}/artwork"));
            entries.push(entries[0].clone());
        }
        let urls = cover_urls(&entries);
        assert_eq!(urls.len(), MAX_COVER_ART);
        assert_eq!(urls.iter().collect::<HashSet<_>>().len(), MAX_COVER_ART);
    }
    #[test]
    fn a_chosen_cover_replaces_the_recording_collage() {
        let mut playlist = state().validate().unwrap().detail.unwrap();
        let entries = playlist.entries.clone().unwrap_or_default();
        let chosen = "https://music.example/v1/library/playlists/\
                      01234567-89ab-cdef-0123-456789abcdef/cover?v=1";
        playlist.cover_url = Some(chosen.to_owned());
        assert_eq!(playlist_cover_urls(&playlist, &entries), vec![chosen.to_owned()]);
        playlist.cover_url = None;
        assert_eq!(playlist_cover_urls(&playlist, &entries), cover_urls(&entries));
        // Playlists never opened this session still show their own cover.
        assert_eq!(
            playlist_cover(&playlist, &HashMap::new()),
            Vec::<String>::new()
        );
        playlist.cover_url = Some(chosen.to_owned());
        assert_eq!(
            playlist_cover(&playlist, &HashMap::new()),
            vec![chosen.to_owned()]
        );
    }
    #[test]
    #[ignore = "requires a native GTK display; run with --ignored --test-threads=1"]
    fn focus_refresh_does_not_interrupt_playlist_menu() {
        gtk4::init().expect("GTK display");
        let provider = gtk4::CssProvider::new();
        provider.load_from_string(include_str!("style.css"));
        gtk4::style_context_add_provider_for_display(
            &gdk::Display::default().unwrap(),
            &provider,
            gtk4::STYLE_PROVIDER_PRIORITY_APPLICATION,
        );
        let application = gtk4::Application::new(None::<&str>, Default::default());
        application
            .register(None::<&gtk4::gio::Cancellable>)
            .unwrap();
        let parent = gtk4::ApplicationWindow::new(&application);
        parent.set_default_size(1180, 760);
        let (tx, rx) = mpsc::channel();
        let pane = LibraryPane::new(
            &parent,
            tx,
            Rc::new(RefCell::new(ArtworkLoader::default())),
            &gtk4::Box::new(gtk4::Orientation::Vertical, 0),
            &gtk4::Box::new(gtk4::Orientation::Vertical, 0),
        );
        parent.set_child(Some(&pane.borrow().page));
        LibraryPane::apply(&pane, Ok(state()));
        parent.present();
        fn settle() {
            let until = std::time::Instant::now() + std::time::Duration::from_millis(200);
            while std::time::Instant::now() < until {
                while glib::MainContext::default().pending() {
                    glib::MainContext::default().iteration(false);
                }
                std::thread::sleep(std::time::Duration::from_millis(5));
            }
        }
        fn options(widget: &gtk4::Widget) -> Option<gtk4::MenuButton> {
            if widget.has_css_class("playlist-options") {
                return widget.clone().downcast().ok();
            }
            let mut child = widget.first_child();
            while let Some(current) = child {
                if let Some(found) = options(&current) {
                    return Some(found);
                }
                child = current.next_sibling();
            }
            None
        }
        settle();
        assert!(parent.is_active(), "native test window did not gain focus");
        let menu = options(pane.borrow().page.upcast_ref()).unwrap();
        // An activating mouse click schedules refresh before GTK opens the menu.
        LibraryPane::refresh_on_focus(&pane);
        menu.popup();
        settle();
        assert!(menu.is_active());
        assert!(!pane.borrow().busy);
        assert!(rx.try_recv().is_err(), "opening the menu must not refresh");
        let choices = menu.popover().unwrap().child().unwrap();
        // The surface carries GTK's shadow margin; the menu itself is what must
        // stay compact: five 30 px rows (fill gaps, set cover, remove cover,
        // rename, delete) plus the popover's 6 px padding.
        assert!(
            choices.width() <= 160 && choices.height() <= 210,
            "playlist menu is oversized: {}x{}",
            choices.width(),
            choices.height()
        );
        let fill = choices
            .first_child()
            .unwrap()
            .downcast::<gtk4::Button>()
            .unwrap();
        assert_eq!(fill.label().as_deref(), Some("Fill gaps"));
        let set_cover = fill.next_sibling().unwrap().downcast::<gtk4::Button>().unwrap();
        assert_eq!(set_cover.label().as_deref(), Some("Set cover…"));
        let drop_cover = set_cover
            .next_sibling()
            .unwrap()
            .downcast::<gtk4::Button>()
            .unwrap();
        assert_eq!(drop_cover.label().as_deref(), Some("Remove cover"));
        let rename = drop_cover
            .next_sibling()
            .unwrap()
            .downcast::<gtk4::Button>()
            .unwrap();
        assert_eq!(rename.label().as_deref(), Some("Rename playlist"));
        let delete = rename
            .next_sibling()
            .unwrap()
            .downcast::<gtk4::Button>()
            .unwrap();
        assert_eq!(delete.label().as_deref(), Some("Delete playlist"));
        rename.emit_clicked();
        settle();
        let window = pane.borrow().popup.as_ref().unwrap().0.clone();
        assert_eq!(window.title().as_deref(), Some("Rename playlist"));
        LibraryPane::refresh_on_focus(&pane);
        settle();
        assert!(rx.try_recv().is_err(), "dialog must not trigger refresh");
        window.close();
        parent.present();
        settle();
        LibraryPane::refresh_on_focus(&pane);
        settle();
        let Action::Request(command) = rx.try_recv().unwrap() else {
            panic!("expected refresh");
        };
        assert_eq!(command["operation"], "refresh");
        parent.close();
    }

    #[test]
    #[ignore = "requires a native GTK display; run with --ignored --test-threads=1"]
    fn import_dialog_previews_then_closes_on_save() {
        gtk4::init().expect("GTK display");
        let application = gtk4::Application::new(None::<&str>, Default::default());
        application
            .register(None::<&gtk4::gio::Cancellable>)
            .unwrap();
        let parent = gtk4::ApplicationWindow::new(&application);
        parent.set_default_size(1180, 760);
        let (tx, rx) = mpsc::channel();
        let pane = LibraryPane::new(
            &parent,
            tx,
            Rc::new(RefCell::new(ArtworkLoader::default())),
            &gtk4::Box::new(gtk4::Orientation::Vertical, 0),
            &gtk4::Box::new(gtk4::Orientation::Vertical, 0),
        );
        LibraryPane::apply(&pane, Ok(state()));
        parent.present();
        fn settle() {
            let until = std::time::Instant::now() + std::time::Duration::from_millis(120);
            while std::time::Instant::now() < until {
                while glib::MainContext::default().pending() {
                    glib::MainContext::default().iteration(false);
                }
                std::thread::sleep(std::time::Duration::from_millis(5));
            }
        }
        settle();
        fn find_button(widget: &gtk4::Widget, text: &str) -> Option<gtk4::Button> {
            if let Some(button) = widget.downcast_ref::<gtk4::Button>()
                && button.label().as_deref() == Some(text)
            {
                return Some(button.clone());
            }
            let mut child = widget.first_child();
            while let Some(current) = child {
                if let Some(found) = find_button(&current, text) {
                    return Some(found);
                }
                child = current.next_sibling();
            }
            None
        }

        assert!(LibraryPane::open_import(&pane));
        settle();
        let (window, status) = pane.borrow().popup.clone().unwrap();
        assert_eq!(window.title().as_deref(), Some("Import from CSV"));
        let preview = find_button(window.upcast_ref(), "Preview").expect("preview button");
        assert!(!preview.is_sensitive(), "preview must wait for files and title");
        assert!(rx.try_recv().is_err(), "opening the import dialog must not refresh");

        LibraryPane::import_result(
            &pane,
            Ok((
                vec!["GG: 2 approved occurrences.".to_owned()],
                None,
            )),
        );
        settle();
        assert!(status.text().contains("GG: 2 approved occurrences."));
        let save = find_button(window.upcast_ref(), "Save to Library").expect("save button");
        assert!(save.is_visible(), "a preview must reveal Save");
        assert!(!pane.borrow().busy, "a preview result must clear busy");

        LibraryPane::import_result(
            &pane,
            Ok((
                vec!["GG: 2 approved occurrences.".to_owned()],
                Some(json!({"id": "pid", "revision": 1})),
            )),
        );
        settle();
        assert!(pane.borrow().popup.is_none(), "a saved import must close its dialog");
        assert!(pane.borrow().import_dialog.is_none());
        let Action::Request(command) = rx.recv_timeout(std::time::Duration::from_secs(2)).unwrap()
        else {
            panic!("expected the post-import refresh");
        };
        assert_eq!(command["operation"], "refresh");
        window.close();
        parent.close();
    }

    #[test]
    #[ignore = "requires a native GTK display; run with --ignored --test-threads=1"]
    fn scrolling_appends_batches_without_replacing_rows() {
        gtk4::init().expect("GTK display");
        let application = gtk4::Application::new(None::<&str>, Default::default());
        application
            .register(None::<&gtk4::gio::Cancellable>)
            .unwrap();
        let parent = gtk4::ApplicationWindow::new(&application);
        parent.set_default_size(1180, 760);
        let (tx, rx) = mpsc::channel();
        let pane = LibraryPane::new(
            &parent,
            tx,
            Rc::new(RefCell::new(ArtworkLoader::default())),
            &gtk4::Box::new(gtk4::Orientation::Vertical, 0),
            &gtk4::Box::new(gtk4::Orientation::Vertical, 0),
        );
        parent.set_child(Some(&pane.borrow().page));
        let mut large = state();
        let template = large.detail.as_ref().unwrap().entries.as_ref().unwrap()[0].clone();
        let entries: Vec<Entry> = (0..205)
            .map(|index| Entry {
                id: format!("{index:08x}-2222-4222-8222-222222222222"),
                track: template.track.clone(),
                unavailable: false,
            })
            .collect();
        large.detail.as_mut().unwrap().entries = Some(entries);
        large.detail.as_mut().unwrap().track_count = 205;
        large.playlists[0].track_count = 205;
        LibraryPane::apply(&pane, Ok(large.validate().unwrap()));
        parent.present();
        fn settle() {
            let until = std::time::Instant::now() + std::time::Duration::from_millis(150);
            while std::time::Instant::now() < until {
                while glib::MainContext::default().pending() {
                    glib::MainContext::default().iteration(false);
                }
                std::thread::sleep(std::time::Duration::from_millis(5));
            }
        }
        settle();
        assert_eq!(pane.borrow().rendered, INITIAL_ROWS);
        fn find_shuffle(widget: &gtk4::Widget) -> Option<gtk4::Button> {
            if widget.has_css_class("playlist-shuffle") {
                return widget.clone().downcast().ok();
            }
            let mut child = widget.first_child();
            while let Some(current) = child {
                if let Some(button) = find_shuffle(&current) {
                    return Some(button);
                }
                child = current.next_sibling();
            }
            None
        }
        let shuffle = find_shuffle(pane.borrow().page.upcast_ref()).unwrap();
        shuffle.emit_clicked();
        let Action::Play(tracks, index) = rx.try_recv().unwrap() else {
            panic!("expected shuffled Play");
        };
        assert_eq!((tracks.len(), index), (205, 0));
        let first = pane.borrow().rows.first_child().unwrap();
        let adjustment = pane.borrow().scroll.vadjustment();
        for expected in [100, 160, 205] {
            adjustment.set_value(adjustment.upper() - adjustment.page_size() - 200.0);
            let position = adjustment.value();
            settle();
            assert_eq!(pane.borrow().rendered, expected);
            assert_eq!(pane.borrow().rows.first_child().unwrap(), first);
            assert!(
                (adjustment.value() - position).abs() < 1.0,
                "scroll position jumped"
            );
        }
        let mut row = first.clone();
        for _ in 0..100 {
            row = row.next_sibling().unwrap();
        }
        row.first_child()
            .unwrap()
            .downcast::<gtk4::Button>()
            .unwrap()
            .emit_clicked();
        let Action::Play(tracks, index) = rx.try_recv().unwrap() else {
            panic!("expected Play");
        };
        assert_eq!((tracks.len(), index), (205, 100));
        adjustment.set_value(adjustment.upper());
        settle();
        assert_eq!(pane.borrow().rendered, 205);
        LibraryPane::apply(&pane, Ok(state()));
        settle();
        assert_eq!(pane.borrow().rendered, 2);
        let mut large = state();
        let template = large.detail.as_ref().unwrap().entries.as_ref().unwrap()[0].clone();
        let entries: Vec<Entry> = (0..205)
            .map(|index| {
                let mut entry = template.clone();
                entry.id = format!("{index:08x}-2222-4222-8222-222222222222");
                if index == 150 {
                    entry.track.title = "Zebra".into();
                }
                entry
            })
            .collect();
        large.detail.as_mut().unwrap().entries = Some(entries);
        large.detail.as_mut().unwrap().track_count = 205;
        large.playlists[0].track_count = 205;
        LibraryPane::apply(&pane, Ok(large.validate().unwrap()));
        settle();
        assert_eq!(pane.borrow().rendered, INITIAL_ROWS);
        let controllers = parent.observe_controllers();
        let keys = (0..controllers.n_items())
            .find_map(|i| {
                controllers
                    .item(i)?
                    .downcast::<gtk4::EventControllerKey>()
                    .ok()
            })
            .unwrap();
        let handled = keys.emit_by_name::<bool>(
            "key-pressed",
            &[&gdk::Key::z, &0u32, &gdk::ModifierType::empty()],
        );
        assert!(handled);
        settle();
        assert!(pane.borrow().rendered >= 151);
        assert!(pane.borrow().scroll.vadjustment().value() > 0.0);
        let focus = gtk4::prelude::GtkWindowExt::focus(&parent).unwrap();
        assert_eq!(focus.tooltip_text().as_deref(), Some("Play Zebra"));
        assert!(rx.try_recv().is_err(), "jump must not start playback");
        parent.close();
    }

    #[test]
    #[ignore = "requires a native GTK display; run with --ignored --test-threads=1"]
    fn closed_dialog_callbacks_release_window() {
        gtk4::init().expect("GTK display");
        let window = dialog_window(&glib::WeakRef::new(), "Lifecycle test", 240);
        let weak = window.downgrade();
        close_on_escape(&window);
        let close = close_button("Close", &window, || {});
        window.set_child(Some(&close));
        window.present();
        let context = glib::MainContext::default();
        for _ in 0..5 {
            while context.pending() {
                context.iteration(false);
            }
            std::thread::sleep(std::time::Duration::from_millis(10));
        }
        close.emit_by_name::<()>("clicked", &[]);
        while context.pending() {
            context.iteration(false);
        }
        drop(close);
        drop(window);
        assert!(
            weak.upgrade().is_none(),
            "closed dialog remained retained by its callbacks"
        );
        let application = gtk4::Application::new(None::<&str>, Default::default());
        application
            .register(None::<&gtk4::gio::Cancellable>)
            .unwrap();
        let parent = gtk4::ApplicationWindow::new(&application);
        let (tx, _rx) = mpsc::channel();
        let pane = LibraryPane::new(
            &parent,
            tx,
            Rc::new(RefCell::new(ArtworkLoader::default())),
            &gtk4::Box::new(gtk4::Orientation::Vertical, 0),
            &gtk4::Box::new(gtk4::Orientation::Vertical, 0),
        );
        LibraryPane::apply(&pane, Ok(state()));
        fn descendants(widget: &gtk4::Widget, refs: &mut Vec<glib::WeakRef<gtk4::Widget>>) {
            refs.push(widget.downgrade());
            let mut child = widget.first_child();
            while let Some(current) = child {
                descendants(&current, refs);
                child = current.next_sibling();
            }
        }
        for dialog in 0..3 {
            // The openers report whether the pane was ready; this test only
            // cares that a window appeared.
            match dialog {
                0 => {
                    LibraryPane::open_create(&pane);
                }
                1 => {
                    LibraryPane::open_rename(&pane);
                }
                _ => LibraryPane::add_dialog(
                    &pane,
                    &state().detail.unwrap().entries.unwrap()[0]
                        .track
                        .playable()
                        .unwrap(),
                ),
            }
            while context.pending() {
                context.iteration(false);
            }
            let window = pane.borrow().popup.as_ref().unwrap().0.clone();
            let mut refs = Vec::new();
            descendants(window.upcast_ref(), &mut refs);
            window.close();
            drop(window);
            while context.pending() {
                context.iteration(false);
            }
            assert!(
                refs.iter().all(|r| r.upgrade().is_none()),
                "dialog {dialog} retained controls"
            );
        }
        let mut populated = state();
        populated.detail.as_mut().unwrap().entries.as_mut().unwrap()[0]
            .track
            .artwork_url = Some("https://music.example/v1/tracks/0123456789abcdef/artwork".into());
        let id = populated.detail.as_ref().unwrap().id.clone();
        LibraryPane::apply(&pane, Ok(populated.clone()));
        assert!(pane.borrow().cover_art.contains_key(&id));
        let mut empty = populated.clone();
        empty.detail.as_mut().unwrap().entries = Some(vec![]);
        empty.detail.as_mut().unwrap().track_count = 0;
        empty.playlists[0].track_count = 0;
        LibraryPane::apply(&pane, Ok(empty));
        assert!(!pane.borrow().cover_art.contains_key(&id));
        LibraryPane::apply(&pane, Ok(populated.clone()));
        let mut deleted = state();
        deleted.detail = None;
        deleted.playlists.remove(0);
        LibraryPane::apply(&pane, Ok(deleted));
        assert!(!pane.borrow().cover_art.contains_key(&id));
        LibraryPane::apply(&pane, Ok(populated));
        LibraryPane::reset(&pane);
        assert!(pane.borrow().cover_art.is_empty());
    }

    #[test]
    #[ignore = "requires a native GTK display; run with --ignored --test-threads=1"]
    fn confirm_dialog_cancel_does_not_confirm() {
        gtk4::init().expect("GTK display");
        let application = gtk4::Application::builder()
            .application_id("io.ember.DialogTest")
            .build();
        application
            .register(None::<&gtk4::gio::Cancellable>)
            .expect("register");
        let parent = gtk4::ApplicationWindow::new(&application);
        let called = Rc::new(std::cell::Cell::new(false));
        let flag = called.clone();
        confirm_window(
            &parent.downgrade(),
            "Delete playlist",
            "This affects all devices.",
            "Delete",
            true,
            move || flag.set(true),
        );
        let dialog = gtk4::Window::list_toplevels()
            .into_iter()
            .find_map(|widget| {
                let window = widget.downcast::<gtk4::Window>().ok()?;
                (window.title().as_deref() == Some("Delete playlist")).then_some(window)
            })
            .expect("confirm window");
        dialog.close();
        let context = glib::MainContext::default();
        while context.pending() {
            context.iteration(false);
        }
        assert!(!called.get(), "closing the confirm dialog must not confirm");
        parent.close();
    }

    #[test]
    #[ignore = "requires a native GTK display; run with --ignored --test-threads=1"]
    fn home_lead_pairs_a_lone_playlist_and_hides_the_rail() {
        gtk4::init().expect("GTK display");
        let application = gtk4::Application::builder()
            .application_id("io.ember.HomePairingTest")
            .build();
        application
            .register(None::<&gtk4::gio::Cancellable>)
            .expect("register");
        let parent = gtk4::ApplicationWindow::new(&application);
        let (tx, _rx) = mpsc::channel();
        let loader = Rc::new(RefCell::new(ArtworkLoader::default()));
        let sidebar = gtk4::Box::new(gtk4::Orientation::Vertical, 0);
        let home = gtk4::Box::new(gtk4::Orientation::Vertical, 0);
        let (fresh_header, fresh_flow, _count) = home_rail();
        assert!(
            !fresh_header.get_visible(),
            "an empty rail header must not paint before the first render"
        );
        assert!(
            !fresh_flow.get_visible(),
            "an empty rail must not paint before the first render"
        );
        let pane = LibraryPane::new(&parent, tx, loader, &sidebar, &home);
        {
            let built = pane.borrow();
            assert!(
                !built.home_header.get_visible(),
                "the built pane starts with its rail header hidden"
            );
            assert!(
                !built.home_flow.get_visible(),
                "the built pane starts with its rail hidden"
            );
        }
        pane.borrow_mut().state.playlists = vec![Playlist {
            id: "11111111-1111-4111-8111-111111111111".into(),
            name: "Only".into(),
            revision: 1,
            track_count: 3,
            entries: None,
            cover_url: None,
        }];
        pane.borrow_mut().render_home(None);

        let pane = pane.borrow();
        let invite = pane
            .home_hero
            .first_child()
            .expect("the lead starts with an invitation");
        assert!(invite.has_css_class("home-invitation"));
        let card = invite
            .next_sibling()
            .expect("the lone playlist pairs with the lead");
        let card = card
            .downcast_ref::<gtk4::Button>()
            .expect("the pair is a playlist card");
        assert_eq!(card.tooltip_text().as_deref(), Some("Only"));
        assert!(
            !pane.home_header.get_visible(),
            "the rail header hides when the lead is paired"
        );
        assert!(
            !pane.home_flow.get_visible(),
            "the rail hides when the lead is paired"
        );
        assert!(
            pane.home_flow.first_child().is_none(),
            "the paired card sits in the lead, not the rail"
        );
    }

    #[test]
    #[ignore = "requires a native GTK display; run with --ignored --test-threads=1"]
    fn hero_text_starts_clear_of_the_cover() {
        gtk4::init().expect("GTK display");
        let provider = gtk4::CssProvider::new();
        provider.load_from_string(include_str!("style.css"));
        gtk4::style_context_add_provider_for_display(
            &gdk::Display::default().unwrap(),
            &provider,
            gtk4::STYLE_PROVIDER_PRIORITY_APPLICATION,
        );
        let application = gtk4::Application::new(None::<&str>, Default::default());
        application
            .register(None::<&gtk4::gio::Cancellable>)
            .unwrap();
        let parent = gtk4::ApplicationWindow::new(&application);
        parent.set_default_size(1180, 760);
        let (tx, _rx) = mpsc::channel();
        let pane = LibraryPane::new(
            &parent,
            tx,
            Rc::new(RefCell::new(ArtworkLoader::default())),
            &gtk4::Box::new(gtk4::Orientation::Vertical, 0),
            &gtk4::Box::new(gtk4::Orientation::Vertical, 0),
        );
        parent.set_child(Some(&pane.borrow().page));
        LibraryPane::apply(&pane, Ok(state().validate().unwrap()));
        parent.present();
        let until = std::time::Instant::now() + std::time::Duration::from_millis(200);
        while std::time::Instant::now() < until {
            while glib::MainContext::default().pending() {
                glib::MainContext::default().iteration(false);
            }
            std::thread::sleep(std::time::Duration::from_millis(5));
        }
        fn find(widget: &gtk4::Widget, class: &str) -> Option<gtk4::Widget> {
            if widget.has_css_class(class) {
                return Some(widget.clone());
            }
            let mut child = widget.first_child();
            while let Some(current) = child {
                if let Some(found) = find(&current, class) {
                    return Some(found);
                }
                child = current.next_sibling();
            }
            None
        }
        let page = pane.borrow().page.clone();
        let hero = find(page.upcast_ref(), "playlist-hero")
            .expect("the playlist page renders a hero");
        let cover = find(&hero, "hero-cover").expect("the hero renders its cover");
        let title = find(&hero, "playlist-hero-title").expect("the hero renders its title");
        let cover_box = cover
            .compute_bounds(&hero)
            .expect("the cover is laid out");
        let title_box = title
            .compute_bounds(&hero)
            .expect("the title is laid out");
        let gap = title_box.x() - (cover_box.x() + cover_box.width());
        assert!(
            gap >= 18.0,
            "the title must start clear of the artwork, but the gap is {gap}px"
        );
    }
}
