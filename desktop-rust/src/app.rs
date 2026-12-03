use crate::artwork::{artwork_view, ArtworkLoader, ArtworkSlot};
use crate::bridge::{normalize_query, BridgePayload, BridgeService, JobKind, JobResult};
use crate::config::BridgeConfig;
use crate::home::{SessionGroup, group_session};
use crate::lastfm::LastFmReporter;
use crate::lyrics::{LyricsData, LyricsKind, LYRIC_PALETTE};
use crate::model::{ResolveData, Track};
use crate::mpris::{
    Command as MprisCommand, Mpris, Playback as MprisPlayback, State as MprisState,
    TrackInfo as MprisTrack,
};
use crate::playback::{PauseAction, PlayAction, PlaybackState, ResolveDisposition};
use crate::playback_sync::MAX_POSITION_MS;
use crate::player::{Player, PlayerEvent, PlayerEventKind};
use crate::queue::{EntryId, Queue, QueueEntry};
use gtk4::gio::prelude::ApplicationExt as _;
use gtk4::prelude::*;
use gtk4::{gdk, glib, pango};
use serde_json::{json, Value};
use std::cell::{Cell, RefCell};
use std::rc::{Rc, Weak};
use std::sync::mpsc;
use std::time::{Duration, Instant};

const DEFAULT_VOLUME: f64 = 0.7;
const SIDEBAR_WIDTH: i32 = 232;
const SIDE_PANEL_WIDTH: i32 = 360;
const HOME_CARD_GAP: u32 = 18;
const HOME_CARD_MIN_WIDTH: i32 = 150;
const PROGRESS_MAX: f64 = 1000.0;
const SCRUB_DEBOUNCE_MS: u64 = 60;

/// The corrective action for a missing music bridge. This one message names the
/// variable and the restart because for a setup failure, that *is* the fix; the
/// brief asks setup alerts to carry the corrective action. Every surface that
/// hits the same root cause says it the same way.
const BRIDGE_NOT_CONFIGURED: &str =
    "Ember's music bridge isn't set up. Set EMBER_CHECKOUT_ROOT and restart Ember.";

mod square_artwork {
    use gtk4::subclass::prelude::*;
    use gtk4::{glib, prelude::*};

    #[derive(Default)]
    pub struct SquareArtwork;

    #[glib::object_subclass]
    impl ObjectSubclass for SquareArtwork {
        const NAME: &'static str = "EmberSquareArtwork";
        type Type = super::SquareArtwork;
        type ParentType = gtk4::Widget;
    }
    impl ObjectImpl for SquareArtwork {
        fn dispose(&self) {
            while let Some(child) = self.obj().first_child() {
                child.unparent();
            }
        }
    }
    impl WidgetImpl for SquareArtwork {
        fn request_mode(&self) -> gtk4::SizeRequestMode {
            gtk4::SizeRequestMode::HeightForWidth
        }
        fn measure(&self, orientation: gtk4::Orientation, for_size: i32) -> (i32, i32, i32, i32) {
            if orientation == gtk4::Orientation::Vertical && for_size >= 0 {
                (for_size, for_size, -1, -1)
            } else {
                (
                    super::HOME_CARD_MIN_WIDTH,
                    super::HOME_CARD_MIN_WIDTH,
                    -1,
                    -1,
                )
            }
        }
        fn size_allocate(&self, width: i32, _height: i32, baseline: i32) {
            if let Some(child) = self.obj().first_child() {
                child.allocate(width, width, baseline, None);
            }
        }
        fn snapshot(&self, snapshot: &gtk4::Snapshot) {
            if let Some(child) = self.obj().first_child() {
                self.obj().snapshot_child(&child, snapshot);
            }
        }
    }
}

glib::wrapper! {
    pub struct SquareArtwork(ObjectSubclass<square_artwork::SquareArtwork>)
        @extends gtk4::Widget,
        @implements gtk4::Accessible, gtk4::Buildable, gtk4::ConstraintTarget;
}

pub fn run() -> glib::ExitCode {
    glib::set_application_name("Ember");
    // Matches the installed io.ember.Player.desktop entry, which is what
    // desktop notification servers use to name and icon the notification.
    let mut builder = gtk4::Application::builder().application_id("io.ember.Player");
    if crate::viewport::capture_size().is_some() {
        // A sized capture must not be forwarded to an already-running Ember.
        builder = builder.flags(gtk4::gio::ApplicationFlags::NON_UNIQUE);
    }
    let application = builder.build();
    application.connect_activate(activate);
    application.run()
}

fn activate(application: &gtk4::Application) {
    install_css();
    if let Some(display) = gdk::Display::default() {
        crate::icons::install(&display);
    }
    // The taskbar asks the desktop entry for an icon, but only once something
    // has installed one under this app's name. Setting the window icon from the
    // theme the binary carries itself means `bash run.sh` from a bare checkout
    // shows Ember in the taskbar, not the generic player icon the entry fell
    // back to.
    gtk4::Window::set_default_icon_name("ember-mark");

    let (default_width, default_height) = crate::viewport::capture_size()
        .unwrap_or((crate::viewport::DEFAULT_WIDTH, crate::viewport::DEFAULT_HEIGHT));
    let window = gtk4::ApplicationWindow::builder()
        .application(application)
        .title("Ember")
        .default_width(default_width)
        .default_height(default_height)
        .build();
    window.set_size_request(crate::viewport::MIN_WIDTH, crate::viewport::MIN_HEIGHT);

    let sidebar = build_sidebar();
    let home = build_home_page();
    let settings = build_settings_window(&window);
    let lastfm = LastFmReporter::load();
    let lastfm_label = settings.7.clone();
    let lastfm_connect = settings.8.clone();
    let lastfm_finish = settings.9.clone();
    let lastfm_disconnect = settings.10.clone();
    let settings_window = settings.0.clone();
    sidebar.settings_button.connect_clicked(move |_| {
        settings_window.present();
    });
    let (library_tx, library_rx) = mpsc::channel();
    let artwork_loader = Rc::new(RefCell::new(ArtworkLoader::default()));
    let library = crate::library::LibraryPane::new(
        &window,
        library_tx,
        artwork_loader.clone(),
        &sidebar.playlists_slot,
        &home.playlists_slot,
    );
    let search = build_search_page();
    let player = build_player_bar();
    let add_playing = icon_button("list-add-symbolic", "Add current song to playlist");
    add_playing.add_css_class("top-action");
    add_playing.set_sensitive(false);
    player.header.pack_end(&add_playing);

    let setup_label = label("", "setup-banner");
    setup_label.set_wrap(true);
    setup_label.set_wrap_mode(pango::WrapMode::WordChar);
    setup_label.set_visible(false);
    setup_label.set_selectable(true);
    setup_label.set_margin_top(12);
    setup_label.set_margin_start(24);
    setup_label.set_margin_end(24);

    let main_stack = gtk4::Stack::new();
    main_stack.set_hexpand(true);
    main_stack.set_vexpand(true);
    main_stack.set_transition_type(gtk4::StackTransitionType::Crossfade);
    main_stack.set_transition_duration(crate::motion::PAGE.as_millis() as u32);
    main_stack.add_named(&home.page, Some("home"));
    main_stack.add_named(&library.borrow().page, Some("library"));
    main_stack.add_named(&search.page, Some("search"));
    main_stack.set_visible_child_name(&crate::viewport::capture_page());

    let notice = crate::notice::Notice::new();

    let main = gtk4::Box::new(gtk4::Orientation::Vertical, 0);
    main.add_css_class("main-view");
    main.set_hexpand(true);
    main.set_vexpand(true);
    main.append(&setup_label);
    main.append(&main_stack);

    let body = gtk4::Box::new(gtk4::Orientation::Horizontal, 0);
    body.set_hexpand(true);
    body.set_vexpand(true);
    body.append(&sidebar.container);
    body.append(&main);

    let body_overlay = gtk4::Overlay::new();
    body_overlay.set_child(Some(&body));
    let side_panel = build_side_panel();
    side_panel.container.set_halign(gtk4::Align::Fill);
    side_panel.container.set_valign(gtk4::Align::Fill);
    side_panel.container.set_margin_top(10);
    side_panel.container.set_margin_bottom(10);
    side_panel.container.set_margin_end(10);
    let side_revealer = gtk4::Revealer::new();
    side_revealer.set_transition_type(gtk4::RevealerTransitionType::SlideRight);
    side_revealer.set_transition_duration(crate::motion::PAGE.as_millis() as u32);
    side_revealer.set_halign(gtk4::Align::End);
    side_revealer.set_valign(gtk4::Align::Fill);
    side_revealer.set_child(Some(&side_panel.container));
    body_overlay.add_overlay(&side_revealer);
    body_overlay.add_overlay(&notice.widget);
    window.set_child(Some(&body_overlay));
    window.set_titlebar(Some(&player.titlebar));

    let (tx, rx) = mpsc::channel();
    let (player_tx, player_rx) = mpsc::channel();
    let (mpris_tx, mpris_rx) = mpsc::channel();
    let mpris = Mpris::start(mpris_tx);
    let mut setup_messages = Vec::new();
    let bridge = match BridgeConfig::discover() {
        Ok(config) => match BridgeService::new(config, tx) {
            Ok(service) => Some(service),
            Err(error) => {
                setup_messages.push(error.message().to_owned());
                None
            }
        },
        Err(error) => {
            setup_messages.push(error.to_string());
            None
        }
    };
    let player_ready = match Player::check_available() {
        Ok(()) => true,
        Err(error) => {
            setup_messages.push(error);
            false
        }
    };

    let setup_failed = !setup_messages.is_empty();
    if setup_failed {
        setup_label.set_text(&setup_messages.join("\n\n"));
        setup_label.set_visible(true);
        notice.show("Setup needs attention.", true);
    }
    sidebar.search_entry.set_sensitive(bridge.is_some());
    sidebar.search_button.set_sensitive(bridge.is_some());
    player.play_button.set_sensitive(false);
    player.stop_button.set_sensitive(false);
    player.previous_button.set_sensitive(false);
    player.next_button.set_sensitive(false);
    player.queue_toggle.set_sensitive(true);
    player.lyrics_toggle.set_sensitive(true);
    player.volume_scale.set_sensitive(player_ready);
    player.progress_scale.set_sensitive(false);

    let progress_suppress = Rc::new(Cell::new(false));
    let volume_suppress = Rc::new(Cell::new(false));
    let ui = Rc::new(RefCell::new(AppUi {
        window: window.clone(),
        search_entry: sidebar.search_entry,
        search_button: sidebar.search_button,
        notice,
        main_stack,
        library: library.clone(),
        library_seq: 0,
        library_revision_seq: 0,
        library_revision: None,
        library_revision_pending: false,
        library_revision_inflight: false,
        library_background_load: false,
        library_retry_after: None,
        csv_import_seq: 0,
        store_queue: Vec::new(),
        store_receipt: crate::store::StoreReceipt::default(),
        store_total: 0,
        store_current_label: String::new(),
        store_fetch_queue: crate::store::SuggestQueue::default(),
        recommendations_seq: 0,
        recommendations_id: String::new(),
        last_started_track: None,
        nav_library: sidebar.library_button,
        nav_home: sidebar.home_button,
        nav_search: sidebar.search_button_nav,
        session_section: home.session_section,
        recent_flow: home.recent_flow,
        recent_count: home.recent_count,
        empty_label: search.empty_label,
        results_hint: search.results_hint,
        results_stack: search.results_stack,
        results_list: search.results_list,
        title_label: player.title,
        artist_label: player.artist,
        play_icon: player.play_icon,
        play_button: player.play_button,
        stop_button: player.stop_button,
        add_playing: add_playing.clone(),
        previous_button: player.previous_button,
        next_button: player.next_button,
        volume_scale: player.volume_scale,
        volume: DEFAULT_VOLUME * 100.0,
        volume_suppress,
        progress_scale: player.progress_scale,
        progress_time: player.progress_time,
        now_playing: player.now_playing,
        volume_box: player.volume_box,
        devices_button: player.devices_button,
        devices_popover: player.devices_popover,
        devices_list: player.devices_list,
        playback_sync: crate::playback_sync::PlaybackSync::new(),
        sync_remote: false,
        pending_transfer_seek: None,
        titlebar: player.titlebar,
        compact: Cell::new(false),
        progress_suppress,
        scrub: ScrubState::default(),
        scrub_commit_source: None,
        player_art: player.artwork,
        artwork_loader,
        tracks: Vec::new(),
        recent_tracks: Vec::new(),
        bridge,
        player_tx,
        player: None,
        player_ready,
        mpris: Some(mpris),
        queue: Queue::default(),
        lastfm,
        lastfm_label,
        lastfm_connect,
        lastfm_finish,
        lastfm_disconnect,
        playback: PlaybackState::default(),
        prepared: None,
        cached_playback: None,
        search_seq: 0,
        radio_task: None,
        radio_generation: 0,
        resolve_seq: 0,
        side_panel: side_revealer,
        panel_open: Cell::new(false),
        side_close: side_panel.close,
        side_fullscreen: side_panel.fullscreen,
        side_title: side_panel.title,
        side_stack: side_panel.stack,
        queue_toggle: player.queue_toggle,
        lyrics_toggle: player.lyrics_toggle,
        queue_current_title: side_panel.queue_current_title,
        queue_current_artist: side_panel.queue_current_artist,
        queue_current_duration: side_panel.queue_current_duration,
        queue_list: side_panel.queue_list,
        queue_stack: side_panel.queue_stack,
        queue_count: side_panel.queue_count,
        queue_clear: side_panel.queue_clear,
        lyrics_stack: side_panel.lyrics_stack,
        lyrics_spinner: side_panel.lyrics_spinner,
        lyrics_message: side_panel.lyrics_message,
        lyrics_retry: side_panel.lyrics_retry,
        lyrics_scroll: side_panel.lyrics_scroll,
        lyrics_lines: side_panel.lyrics_lines,
        lyrics_follow: side_panel.lyrics_follow,
        lyrics_attribution: side_panel.lyrics_attribution,
        lyrics_data: None,
        lyrics_loading: false,
        lyrics_seq: 0,
        lyrics_track_id: None,
        lyrics_following: true,
        lyrics_active: None,
        lyrics_fill: None,
        lyrics_past: 0,
        lyrics_line_labels: Vec::new(),
        lyrics_line_widgets: Vec::new(),
        lyrics_suppress_scroll: Rc::new(Cell::new(false)),
        lyrics_scroll_animation: None,
        lyrics_fullscreen: None,
        self_weak: Weak::new(),
        closing: false,
    }));
    ui.borrow_mut().self_weak = Rc::downgrade(&ui);
    ui.borrow_mut().refresh_home();
    ui.borrow_mut().refresh_queue_view();
    ui.borrow_mut().show_lyrics_idle();
    ui.borrow_mut().sync_nav();
    ui.borrow_mut().refresh_transport();
    ui.borrow_mut().refresh_progress();
    ui.borrow_mut().refresh_lastfm_label();

    let weak_ui = Rc::downgrade(&ui);
    ui.borrow().titlebar.on_width(move |width| {
        if let Some(ui) = weak_ui.upgrade() {
            ui.borrow_mut()
                .set_compact_player(crate::responsive::compact_player(width));
        }
    });

    let weak_ui = Rc::downgrade(&ui);
    settings.1.connect_toggled(move |toggle| {
        let Some(ui) = weak_ui.upgrade() else {
            return;
        };
        let mut ui = ui.borrow_mut();
        if crate::cache::set_enabled(toggle.is_active()).is_err() {
            ui.set_status(
                "Could not save cache settings. Check disk space and permissions.",
                true,
            );
            return;
        }
        if !toggle.is_active()
            && let Some(bridge) = &ui.bridge {
                bridge.cancel_cache();
            }
    });
    let weak_ui = Rc::downgrade(&ui);
    settings.2.connect_clicked(move |_| {
        let Some(ui) = weak_ui.upgrade() else {
            return;
        };
        let mut ui = ui.borrow_mut();
        if let Some(bridge) = &ui.bridge {
            bridge.clear_cache();
            ui.set_status("Clearing audio cache…", false);
        }
    });
    let weak_ui = Rc::downgrade(&ui);
    add_playing.connect_clicked(move |_| {
        if let Some(ui) = weak_ui.upgrade() {
            let ui = ui.borrow();
            if let Some(entry) = ui.queue.current() {
                crate::library::LibraryPane::add_dialog(&ui.library, &entry.track);
            }
        }
    });
    let (server, key) = crate::library::connection_fields();
    settings.3.set_text(&server);
    settings.4.set_text(&key);
    let server_field = settings.3.clone();
    let key_field = settings.4.clone();
    let feedback = settings.6.clone();
    let pane = library.clone();
    settings.5.connect_clicked(move |_| {
        if pane.borrow().busy {
            feedback.set_text("Wait for the current library request to finish.");
            return;
        }
        match crate::library::save_connection(&server_field.text(), &key_field.text()) {
            Ok(()) => {
                feedback.set_text("Saved privately. Connecting to shared playlists…");
                crate::library::LibraryPane::reset(&pane);
            }
            Err(message) => feedback.set_text(&message),
        }
    });
    install_callbacks(&ui, rx, player_rx, library_rx, mpris_rx);
    crate::library::LibraryPane::request(&library, serde_json::json!({"operation":"refresh"}));
    ui.borrow().window.present();

    // Verification-matrix entry points. These surfaces sit behind a click and
    // nothing here can move a real pointer, so a capture asks for them at
    // launch. Unset, they do nothing at all.
    match crate::viewport::capture_panel().as_deref() {
        Some("queue") => ui.borrow_mut().show_queue_panel(),
        Some("lyrics") => ui.borrow_mut().show_lyrics_panel(),
        Some("lyrics-fullscreen") => ui.borrow_mut().open_lyrics_fullscreen(),
        _ => {}
    }
    if let Some(dialog) = crate::viewport::capture_dialog() {
        if dialog == "settings" {
            settings.0.present();
        } else {
            crate::library::LibraryPane::open_capture_dialog(&library, dialog);
        }
    }
}

fn settings_help(text: &str) -> gtk4::Label {
    let help = label(text, "settings-help");
    help.set_wrap(true);
    help.set_max_width_chars(56);
    help
}

fn settings_divider() -> gtk4::Separator {
    let divider = gtk4::Separator::new(gtk4::Orientation::Horizontal);
    divider.add_css_class("settings-divider");
    divider
}

fn build_settings_window(
    parent: &gtk4::ApplicationWindow,
) -> (
    gtk4::Window,
    gtk4::CheckButton,
    gtk4::Button,
    gtk4::Entry,
    gtk4::PasswordEntry,
    gtk4::Button,
    gtk4::Label,
    gtk4::Label,
    gtk4::Button,
    gtk4::Button,
    gtk4::Button,
) {
    let window = gtk4::Window::builder()
        .title("Ember Settings")
        .transient_for(parent)
        .modal(true)
        .hide_on_close(true)
        .default_width(480)
        .default_height(640)
        .resizable(true)
        .build();
    window.add_css_class("settings-window");

    let scroll = gtk4::ScrolledWindow::builder()
        .hscrollbar_policy(gtk4::PolicyType::Never)
        .vscrollbar_policy(gtk4::PolicyType::Automatic)
        .has_frame(false)
        .vexpand(true)
        .build();
    scroll.add_css_class("settings-scroll");
    let content = gtk4::Box::new(gtk4::Orientation::Vertical, 18);
    content.add_css_class("settings-content");
    content.set_margin_top(28);
    content.set_margin_bottom(24);
    content.set_margin_start(28);
    content.set_margin_end(28);
    scroll.set_child(Some(&content));

    content.append(&label("Settings", "settings-title"));

    let playback = gtk4::Box::new(gtk4::Orientation::Vertical, 10);
    playback.add_css_class("settings-section");
    playback.append(&label("Playback", "settings-heading"));
    let enabled = gtk4::CheckButton::with_label("Automatically cache played songs");
    enabled.set_active(crate::cache::enabled());
    enabled.add_css_class("settings-check");
    playback.append(&enabled);
    playback.append(&settings_help(
        "Played songs stay available for repeat listening. After 2 GiB, Ember removes the least recently used downloads.",
    ));
    let clear = gtk4::Button::with_label("Clear audio cache");
    clear.add_css_class("settings-secondary");
    clear.set_halign(gtk4::Align::Start);
    playback.append(&clear);
    content.append(&playback);

    content.append(&settings_divider());

    let shared = gtk4::Box::new(gtk4::Orientation::Vertical, 10);
    shared.add_css_class("settings-section");
    shared.append(&label("Shared library", "settings-heading"));
    shared.append(&settings_help(
        "Use the same Ember server as your phone. The access key stays on this PC in an owner-only file.",
    ));
    shared.append(&label("Server", "settings-label"));
    let server = gtk4::Entry::new();
    server.set_placeholder_text(Some("https://your-server/ember"));
    server.set_max_length(2048);
    server.set_tooltip_text(Some("Same Ember server address as your iPhone"));
    server.add_css_class("settings-entry");
    shared.append(&server);
    shared.append(&label("Access key", "settings-label"));
    let key = gtk4::PasswordEntry::new();
    key.set_placeholder_text(Some("Ember access key"));
    key.set_show_peek_icon(true);
    key.add_css_class("settings-entry");
    shared.append(&key);
    let save = gtk4::Button::with_label("Save connection");
    save.add_css_class("accent");
    save.add_css_class("settings-save");
    save.set_halign(gtk4::Align::Start);
    shared.append(&save);
    let feedback =
        settings_help("Connecting lets Ember load the playlists you share with your phone.");
    shared.append(&feedback);
    let lastfm = gtk4::Box::new(gtk4::Orientation::Vertical, 10);
    lastfm.add_css_class("settings-lastfm");
    lastfm.append(&label("Last.fm", "settings-heading"));
    let lastfm_status = settings_help("Checking Last.fm…");
    lastfm.append(&lastfm_status);
    let lastfm_connect = gtk4::Button::with_label("Connect Last.fm");
    let lastfm_finish = gtk4::Button::with_label("Finish browser authorization");
    let lastfm_disconnect = gtk4::Button::with_label("Disconnect Last.fm");
    for button in [&lastfm_connect, &lastfm_finish, &lastfm_disconnect] {
        button.add_css_class("settings-secondary");
        button.set_halign(gtk4::Align::Start);
        lastfm.append(button);
    }
    lastfm.append(&settings_help(
        "Last.fm connects once on your Ember server and reports from both this PC and your phone.",
    ));
    shared.append(&lastfm);
    content.append(&shared);

    content.append(&settings_divider());

    let about = gtk4::Box::new(gtk4::Orientation::Vertical, 8);
    about.add_css_class("settings-section");
    about.append(&label("About", "settings-heading"));
    about.append(&label("Ember for desktop", "settings-about-title"));
    about.append(&label(
        &format!("Version {} · native desktop", env!("CARGO_PKG_VERSION")),
        "settings-label",
    ));
    about.append(&settings_help(
        "Your playlists live on your Ember server. Preferences and cached audio stay on this PC.",
    ));
    content.append(&about);

    let close = gtk4::Button::with_label("Done");
    close.add_css_class("settings-secondary");
    close.set_halign(gtk4::Align::End);
    let weak_window = window.downgrade();
    close.connect_clicked(move |_| {
        if let Some(window) = weak_window.upgrade() {
            window.close();
        }
    });
    content.append(&close);

    window.set_child(Some(&scroll));
    (
        window,
        enabled,
        clear,
        server,
        key,
        save,
        feedback,
        lastfm_status,
        lastfm_connect,
        lastfm_finish,
        lastfm_disconnect,
    )
}

struct SidebarParts {
    settings_button: gtk4::Button,
    library_button: gtk4::Button,
    container: gtk4::Box,
    search_entry: gtk4::Entry,
    search_button: gtk4::Button,
    home_button: gtk4::Button,
    search_button_nav: gtk4::Button,
    playlists_slot: gtk4::Box,
}

fn build_sidebar() -> SidebarParts {
    let container = gtk4::Box::new(gtk4::Orientation::Vertical, 0);
    container.add_css_class("sidebar");
    container.set_size_request(SIDEBAR_WIDTH, -1);
    container.set_hexpand(false);
    container.set_halign(gtk4::Align::Start);
    container.set_vexpand(true);

    let brand_row = gtk4::Box::new(gtk4::Orientation::Horizontal, 8);
    brand_row.add_css_class("brand-row");
    let brand_mark = gtk4::Image::from_icon_name("ember-mark");
    brand_mark.set_pixel_size(17);
    brand_mark.add_css_class("brand-mark");
    brand_row.append(&brand_mark);
    brand_row.append(&label("Ember", "brand"));
    let settings_button = gtk4::Button::new();
    settings_button.add_css_class("brand-button");
    settings_button.set_child(Some(&brand_row));
    settings_button.set_tooltip_text(Some("Open Ember settings"));
    settings_button.update_property(&[gtk4::accessible::Property::Label("Open Ember settings")]);
    container.append(&settings_button);

    let search_row = gtk4::Box::new(gtk4::Orientation::Horizontal, 5);
    search_row.add_css_class("sidebar-search");
    search_row.set_margin_start(12);
    search_row.set_margin_end(12);
    search_row.set_margin_top(2);
    search_row.set_margin_bottom(8);
    let search_button = icon_button("system-search-symbolic", "Search music");
    search_button.add_css_class("search-submit");
    let search_entry = gtk4::Entry::new();
    search_entry.set_placeholder_text(Some("Search music"));
    search_entry.set_hexpand(true);
    search_entry.set_width_chars(10);
    search_entry.add_css_class("sidebar-entry");
    search_entry.set_tooltip_text(Some("Search the local music library"));
    search_row.append(&search_button);
    search_row.append(&search_entry);
    container.append(&search_row);

    let nav = gtk4::Box::new(gtk4::Orientation::Vertical, 1);
    nav.set_margin_start(9);
    nav.set_margin_end(9);
    let home_button = nav_row("go-home-symbolic", "Home");
    let search_button_nav = nav_row("system-search-symbolic", "Search");
    let library_button = nav_row("folder-music-symbolic", "Library");
    nav.append(&home_button);
    nav.append(&search_button_nav);
    nav.append(&library_button);
    container.append(&nav);

    let playlists_slot = gtk4::Box::new(gtk4::Orientation::Vertical, 0);
    playlists_slot.set_vexpand(true);
    container.append(&playlists_slot);

    SidebarParts {
        settings_button,
        library_button,
        container,
        search_entry,
        search_button,
        home_button,
        search_button_nav,
        playlists_slot,
    }
}

struct HomeParts {
    page: gtk4::Box,
    playlists_slot: gtk4::Box,
    session_section: gtk4::Box,
    recent_flow: gtk4::FlowBox,
    recent_count: gtk4::Label,
}

fn build_home_page() -> HomeParts {
    let page = gtk4::Box::new(gtk4::Orientation::Vertical, 0);
    page.add_css_class("page");
    let header = gtk4::Box::new(gtk4::Orientation::Horizontal, 0);
    header.add_css_class("page-header");
    header.set_margin_start(26);
    header.set_margin_end(26);
    header.set_margin_top(20);
    header.set_margin_bottom(12);
    header.append(&label("Home", "page-title"));
    page.append(&header);

    let scroll = gtk4::ScrolledWindow::builder()
        .hscrollbar_policy(gtk4::PolicyType::Never)
        .vscrollbar_policy(gtk4::PolicyType::Automatic)
        .vexpand(true)
        .build();
    scroll.add_css_class("page-scroll");
    let content = gtk4::Box::new(gtk4::Orientation::Vertical, 18);
    content.set_margin_start(26);
    content.set_margin_end(26);
    content.set_margin_bottom(26);

    let playlists_slot = gtk4::Box::new(gtk4::Orientation::Vertical, 0);
    content.append(&playlists_slot);

    let session_section = gtk4::Box::new(gtk4::Orientation::Vertical, 18);
    session_section.set_visible(false);
    let section = gtk4::Box::new(gtk4::Orientation::Horizontal, 10);
    section.append(&label("This session", "section-title"));
    let recent_count = label("", "page-meta");
    recent_count.set_hexpand(true);
    recent_count.set_halign(gtk4::Align::End);
    section.append(&recent_count);
    session_section.append(&section);

    let recent_flow = gtk4::FlowBox::new();
    recent_flow.add_css_class("recent-flow");
    recent_flow.set_selection_mode(gtk4::SelectionMode::None);
    recent_flow.set_homogeneous(true);
    recent_flow.set_min_children_per_line(2);
    recent_flow.set_max_children_per_line(4);
    recent_flow.set_column_spacing(HOME_CARD_GAP);
    recent_flow.set_row_spacing(22);
    recent_flow.set_valign(gtk4::Align::Start);
    session_section.append(&recent_flow);
    content.append(&session_section);

    scroll.set_child(Some(&content));
    page.append(&scroll);

    HomeParts {
        page,
        playlists_slot,
        session_section,
        recent_flow,
        recent_count,
    }
}

struct SearchParts {
    page: gtk4::Box,
    empty_label: gtk4::Label,
    results_stack: gtk4::Stack,
    results_list: gtk4::ListBox,
    results_hint: gtk4::Label,
}

fn build_search_page() -> SearchParts {
    let page = gtk4::Box::new(gtk4::Orientation::Vertical, 0);
    page.add_css_class("page");
    let header = gtk4::Box::new(gtk4::Orientation::Horizontal, 0);
    header.add_css_class("page-header");
    header.set_margin_start(26);
    header.set_margin_end(26);
    header.set_margin_top(20);
    header.set_margin_bottom(12);
    header.append(&label("Search", "page-title"));
    page.append(&header);

    let result_header = gtk4::Box::new(gtk4::Orientation::Horizontal, 10);
    result_header.add_css_class("results-heading");
    result_header.set_margin_start(26);
    result_header.set_margin_end(26);
    result_header.set_margin_bottom(6);
    result_header.append(&label("Songs", "section-title"));
    let results_hint = label("Search the catalog from the sidebar", "page-meta");
    results_hint.set_hexpand(true);
    results_hint.set_halign(gtk4::Align::End);
    result_header.append(&results_hint);
    page.append(&result_header);

    let results_stack = gtk4::Stack::new();
    results_stack.set_vexpand(true);
    results_stack.set_transition_type(gtk4::StackTransitionType::Crossfade);
    results_stack.set_transition_duration(crate::motion::STATE.as_millis() as u32);

    let empty = gtk4::Box::new(gtk4::Orientation::Vertical, 5);
    empty.add_css_class("search-empty");
    empty.set_halign(gtk4::Align::Start);
    empty.set_valign(gtk4::Align::Start);
    empty.set_margin_start(26);
    empty.set_margin_end(26);
    empty.set_margin_top(4);
    empty.set_margin_bottom(20);
    let empty_label = label("Find a song or artist to begin", "empty-title");
    empty_label.set_wrap(true);
    empty_label.set_wrap_mode(pango::WrapMode::WordChar);
    empty_label.set_max_width_chars(46);
    empty.append(&empty_label);
    results_stack.add_named(&empty, Some("empty"));

    let results_list = gtk4::ListBox::new();
    results_list.add_css_class("results-list");
    results_list.set_selection_mode(gtk4::SelectionMode::Single);
    let results_scroll = gtk4::ScrolledWindow::builder()
        .hscrollbar_policy(gtk4::PolicyType::Never)
        .vscrollbar_policy(gtk4::PolicyType::Automatic)
        .vexpand(true)
        .child(&results_list)
        .build();
    results_scroll.add_css_class("results-scroll");
    results_stack.add_named(&results_scroll, Some("list"));
    results_stack.set_visible_child_name("empty");
    page.append(&results_stack);

    // The heading carries the result count, so it belongs to the list and
    // nothing else: over an empty state it repeated, twice, the sentence the
    // empty page already says. The notify only fires on a change and the stack
    // starts on "empty", so the initial state is set here as well.
    result_header.set_visible(false);
    {
        let heading = result_header.clone();
        results_stack.connect_visible_child_notify(move |stack| {
            heading.set_visible(stack.visible_child_name().as_deref() == Some("list"));
        });
    }

    SearchParts {
        page,
        empty_label,
        results_stack,
        results_list,
        results_hint,
    }
}

struct PlayerParts {
    header: gtk4::HeaderBar,
    titlebar: crate::responsive::ResponsiveBar,
    volume_box: gtk4::Box,
    now_playing: gtk4::Box,
    title: gtk4::Label,
    artist: gtk4::Label,
    play_icon: gtk4::Image,
    play_button: gtk4::Button,
    stop_button: gtk4::Button,
    previous_button: gtk4::Button,
    next_button: gtk4::Button,
    volume_scale: gtk4::Scale,
    devices_button: gtk4::MenuButton,
    devices_popover: gtk4::Popover,
    devices_list: gtk4::Box,
    queue_toggle: gtk4::Button,
    lyrics_toggle: gtk4::Button,
    artwork: ArtworkSlot,
    progress_scale: gtk4::Scale,
    progress_time: gtk4::Label,
}

fn build_player_bar() -> PlayerParts {
    let header = gtk4::HeaderBar::new();
    header.add_css_class("top-player");
    header.set_show_title_buttons(true);
    header.set_decoration_layout(Some(":close"));

    let transport = gtk4::Box::new(gtk4::Orientation::Horizontal, 1);
    transport.add_css_class("transport");
    transport.set_valign(gtk4::Align::Center);
    let previous_button = transport_icon_button("media-skip-backward-symbolic", "Previous");
    let next_button = transport_icon_button("media-skip-forward-symbolic", "Next");
    let play_icon = gtk4::Image::from_icon_name("media-playback-start-symbolic");
    play_icon.set_pixel_size(16);
    let play_button = gtk4::Button::new();
    play_button.set_child(Some(&play_icon));
    play_button.add_css_class("play-button");
    set_accessible_label(&play_button, "Play");
    let stop_button = transport_icon_button("media-playback-stop-symbolic", "Stop");
    transport.append(&previous_button);
    transport.append(&play_button);
    transport.append(&next_button);
    transport.append(&stop_button);
    header.pack_start(&transport);

    let (artwork_frame, artwork_picture) = artwork_view(36, 16);
    let now = gtk4::Box::new(gtk4::Orientation::Vertical, 2);
    now.add_css_class("now-playing");
    now.set_size_request(380, -1);
    now.set_hexpand(false);
    let line = gtk4::Box::new(gtk4::Orientation::Horizontal, 8);
    line.set_valign(gtk4::Align::Center);
    let meta = gtk4::Box::new(gtk4::Orientation::Vertical, 0);
    meta.set_hexpand(true);
    meta.set_valign(gtk4::Align::Center);
    let title = label("Nothing playing", "player-title");
    title.set_ellipsize(pango::EllipsizeMode::End);
    title.set_max_width_chars(36);
    let artist = label("Search to start listening", "player-artist");
    artist.set_ellipsize(pango::EllipsizeMode::End);
    artist.set_max_width_chars(44);
    meta.append(&title);
    meta.append(&artist);
    let progress_time = label("0:00 / 0:00", "player-time");
    progress_time.set_valign(gtk4::Align::Center);
    line.append(&artwork_frame);
    line.append(&meta);
    line.append(&progress_time);
    now.append(&line);
    header.set_title_widget(Some(&now));

    let utility = gtk4::Box::new(gtk4::Orientation::Horizontal, 3);
    utility.set_valign(gtk4::Align::Center);
    utility.add_css_class("utility");
    let volume_icon = gtk4::Image::from_icon_name("audio-volume-high-symbolic");
    volume_icon.set_pixel_size(15);
    volume_icon.add_css_class("player-icon");
    let volume_scale = gtk4::Scale::with_range(gtk4::Orientation::Horizontal, 0.0, 100.0, 1.0);
    volume_scale.set_draw_value(false);
    volume_scale.set_value(DEFAULT_VOLUME * 100.0);
    volume_scale.set_size_request(64, -1);
    volume_scale.add_css_class("volume");
    volume_scale.set_tooltip_text(Some("Volume"));
    let volume_box = gtk4::Box::new(gtk4::Orientation::Horizontal, 3);
    volume_box.set_valign(gtk4::Align::Center);
    volume_box.append(&volume_icon);
    volume_box.append(&volume_scale);
    let devices_list = gtk4::Box::new(gtk4::Orientation::Vertical, 0);
    devices_list.set_size_request(240, -1);
    let devices_popover = gtk4::Popover::new();
    devices_popover.set_has_arrow(false);
    devices_popover.set_child(Some(&devices_list));
    let devices_button = gtk4::MenuButton::new();
    let devices_icon = gtk4::Image::from_icon_name("computer-symbolic");
    devices_icon.set_pixel_size(15);
    devices_icon.add_css_class("player-icon");
    devices_button.set_child(Some(&devices_icon));
    devices_button.set_popover(Some(&devices_popover));
    devices_button.add_css_class("icon-button");
    devices_button.set_tooltip_text(Some("Play on another device"));
    set_accessible_label(&devices_button, "Play on another device");
    devices_button.set_visible(false);
    let lyrics_toggle = icon_button("lyrics-symbolic", "Lyrics");
    lyrics_toggle.add_css_class("top-action");
    let queue_toggle = icon_button("view-list-symbolic", "Queue");
    queue_toggle.add_css_class("top-action");
    utility.append(&volume_box);
    utility.append(&devices_button);
    let utility_gap = gtk4::Box::new(gtk4::Orientation::Horizontal, 0);
    utility_gap.set_size_request(3, -1);
    utility.append(&utility_gap);
    utility.append(&lyrics_toggle);
    utility.append(&queue_toggle);
    header.pack_end(&utility);

    let progress_scale =
        gtk4::Scale::with_range(gtk4::Orientation::Horizontal, 0.0, PROGRESS_MAX, 1.0);
    progress_scale.set_draw_value(false);
    progress_scale.set_hexpand(true);
    progress_scale.set_valign(gtk4::Align::Center);
    progress_scale.add_css_class("progress-scale");
    progress_scale.set_tooltip_text(Some("Seek through the current recording"));
    let strip = gtk4::Box::new(gtk4::Orientation::Horizontal, 0);
    strip.add_css_class("player-strip");
    strip.append(&progress_scale);

    let titlebar = crate::responsive::ResponsiveBar::new(gtk4::Orientation::Vertical);
    titlebar.add_css_class("player-titlebar");
    titlebar.append(&header);
    titlebar.append(&strip);

    let artwork = ArtworkSlot::new(&artwork_picture);

    PlayerParts {
        header,
        titlebar,
        volume_box,
        now_playing: now,
        title,
        artist,
        play_icon,
        play_button,
        stop_button,
        previous_button,
        next_button,
        volume_scale,
        devices_button,
        devices_popover,
        devices_list,
        queue_toggle,
        lyrics_toggle,
        artwork,
        progress_scale,
        progress_time,
    }
}

fn nav_row(icon: &str, text: &str) -> gtk4::Button {
    let button = gtk4::Button::new();
    button.add_css_class("nav-row");
    button.set_hexpand(true);
    let row = gtk4::Box::new(gtk4::Orientation::Horizontal, 9);
    let image = gtk4::Image::from_icon_name(icon);
    image.set_pixel_size(15);
    image.add_css_class("nav-icon");
    let name = label(text, "nav-label");
    name.set_hexpand(true);
    row.append(&image);
    row.append(&name);
    button.set_child(Some(&row));
    button.set_tooltip_text(Some(text));
    set_accessible_label(&button, text);
    button
}

fn icon_button(icon: &str, tooltip: &str) -> gtk4::Button {
    let button = gtk4::Button::new();
    let image = gtk4::Image::from_icon_name(icon);
    image.set_pixel_size(15);
    button.set_child(Some(&image));
    button.add_css_class("icon-button");
    button.set_tooltip_text(Some(tooltip));
    set_accessible_label(&button, tooltip);
    button
}

fn set_accessible_label(widget: &impl IsA<gtk4::Accessible>, label: &str) {
    widget.update_property(&[gtk4::accessible::Property::Label(label)]);
}
fn install_css() {
    let provider = gtk4::CssProvider::new();
    provider.load_from_string(include_str!("style.css"));
    if let Some(display) = gdk::Display::default() {
        gtk4::style_context_add_provider_for_display(
            &display,
            &provider,
            gtk4::STYLE_PROVIDER_PRIORITY_APPLICATION,
        );
    }
}

struct SidePanel {
    container: gtk4::Box,
    close: gtk4::Button,
    fullscreen: gtk4::Button,
    title: gtk4::Label,
    stack: gtk4::Stack,
    queue_current_title: gtk4::Label,
    queue_current_artist: gtk4::Label,
    queue_current_duration: gtk4::Label,
    queue_list: gtk4::ListBox,
    queue_stack: gtk4::Stack,
    queue_count: gtk4::Label,
    queue_clear: gtk4::Button,
    lyrics_stack: gtk4::Stack,
    lyrics_spinner: gtk4::Spinner,
    lyrics_message: gtk4::Label,
    lyrics_retry: gtk4::Button,
    lyrics_scroll: gtk4::ScrolledWindow,
    lyrics_lines: gtk4::Box,
    lyrics_follow: gtk4::Button,
    lyrics_attribution: gtk4::Label,
}

fn build_side_panel() -> SidePanel {
    let container = gtk4::Box::new(gtk4::Orientation::Vertical, 0);
    container.add_css_class("side-panel");
    container.set_size_request(SIDE_PANEL_WIDTH, -1);

    let side_header = gtk4::Box::new(gtk4::Orientation::Horizontal, 8);
    side_header.add_css_class("side-header");
    let title = label("Queue", "side-title");
    title.set_hexpand(true);
    let fullscreen = icon_button("view-fullscreen-symbolic", "Open fullscreen lyrics");
    fullscreen.add_css_class("panel-action");
    fullscreen.set_visible(false);
    let close = transport_icon_button("window-close-symbolic", "Close panel");
    close.add_css_class("panel-close");
    set_accessible_label(&close, "Close panel");
    side_header.append(&title);
    side_header.append(&fullscreen);
    side_header.append(&close);
    container.append(&side_header);

    let stack = gtk4::Stack::new();
    stack.set_vexpand(true);
    stack.set_transition_type(gtk4::StackTransitionType::Crossfade);

    let queue_page = gtk4::Box::new(gtk4::Orientation::Vertical, 10);
    queue_page.add_css_class("side-page");
    queue_page.set_vexpand(true);

    queue_page.append(&label("Now playing", "side-section"));
    let queue_current = gtk4::Box::new(gtk4::Orientation::Vertical, 2);
    queue_current.add_css_class("queue-current");
    let queue_current_title = label("Nothing playing", "queue-current-title");
    queue_current_title.set_ellipsize(pango::EllipsizeMode::End);
    queue_current_title.set_max_width_chars(36);
    let queue_current_artist = label("Add a recording to begin.", "queue-current-artist");
    queue_current_artist.set_ellipsize(pango::EllipsizeMode::End);
    queue_current_artist.set_max_width_chars(38);
    let queue_current_duration = label("", "queue-current-duration");
    queue_current.append(&queue_current_title);
    queue_current.append(&queue_current_artist);
    queue_current.append(&queue_current_duration);
    queue_page.append(&queue_current);

    let upcoming_heading = gtk4::Box::new(gtk4::Orientation::Horizontal, 7);
    upcoming_heading.append(&label("Up next", "side-section"));
    let queue_count = label("0 up next", "muted");
    queue_count.set_hexpand(true);
    upcoming_heading.append(&queue_count);
    let queue_clear = gtk4::Button::with_label("Clear");
    queue_clear.add_css_class("text-button");
    queue_clear.set_tooltip_text(Some("Clear upcoming entries without stopping playback"));
    queue_clear.set_sensitive(false);
    upcoming_heading.append(&queue_clear);
    queue_page.append(&upcoming_heading);

    let queue_stack = gtk4::Stack::new();
    queue_stack.set_vexpand(true);
    let queue_list = gtk4::ListBox::new();
    queue_list.add_css_class("queue-list");
    queue_list.set_selection_mode(gtk4::SelectionMode::Single);
    queue_list.set_activate_on_single_click(true);
    let queue_scroll = gtk4::ScrolledWindow::builder()
        .hscrollbar_policy(gtk4::PolicyType::Never)
        .vscrollbar_policy(gtk4::PolicyType::Automatic)
        .vexpand(true)
        .child(&queue_list)
        .build();
    queue_scroll.add_css_class("queue-scroll");
    let queue_empty = label(
        "No upcoming recordings.\nAdd one from a search result.",
        "queue-empty",
    );
    queue_empty.set_justify(gtk4::Justification::Center);
    queue_empty.set_halign(gtk4::Align::Center);
    queue_empty.set_valign(gtk4::Align::Center);
    queue_empty.set_wrap(true);
    queue_empty.set_wrap_mode(pango::WrapMode::WordChar);
    queue_stack.add_named(&queue_scroll, Some("list"));
    queue_stack.add_named(&queue_empty, Some("empty"));
    queue_stack.set_visible_child_name("empty");
    queue_page.append(&queue_stack);
    stack.add_named(&queue_page, Some("queue"));

    let lyrics_page = gtk4::Box::new(gtk4::Orientation::Vertical, 0);
    lyrics_page.add_css_class("lyrics-page");
    lyrics_page.set_vexpand(true);
    let follow_row = gtk4::Box::new(gtk4::Orientation::Horizontal, 0);
    follow_row.add_css_class("lyrics-follow-row");
    let lyrics_follow = gtk4::Button::with_label("Resume following");
    lyrics_follow.add_css_class("lyrics-follow");
    lyrics_follow.set_tooltip_text(Some("Follow the current lyric line again"));
    lyrics_follow.set_visible(false);
    follow_row.append(&lyrics_follow);
    lyrics_page.append(&follow_row);

    let lyrics_stack = gtk4::Stack::new();
    lyrics_stack.set_vexpand(true);
    lyrics_stack.set_transition_type(gtk4::StackTransitionType::Crossfade);

    let loading_page = gtk4::Box::new(gtk4::Orientation::Vertical, 10);
    loading_page.set_halign(gtk4::Align::Center);
    loading_page.set_valign(gtk4::Align::Center);
    loading_page.set_margin_start(20);
    loading_page.set_margin_end(20);
    let lyrics_spinner = gtk4::Spinner::new();
    let loading_label = label("Looking up lyrics…", "lyrics-message");
    loading_label.set_justify(gtk4::Justification::Center);
    loading_label.set_halign(gtk4::Align::Center);
    loading_page.append(&lyrics_spinner);
    loading_page.append(&loading_label);
    lyrics_stack.add_named(&loading_page, Some("loading"));

    let message_page = gtk4::Box::new(gtk4::Orientation::Vertical, 12);
    message_page.set_halign(gtk4::Align::Center);
    message_page.set_valign(gtk4::Align::Center);
    message_page.set_margin_start(22);
    message_page.set_margin_end(22);
    let lyrics_message = label("Select a recording to see its lyrics.", "lyrics-message");
    lyrics_message.set_justify(gtk4::Justification::Center);
    lyrics_message.set_halign(gtk4::Align::Center);
    lyrics_message.set_wrap(true);
    lyrics_message.set_wrap_mode(pango::WrapMode::WordChar);
    lyrics_message.set_max_width_chars(36);
    let lyrics_retry = gtk4::Button::with_label("Retry lyrics");
    lyrics_retry.add_css_class("accent");
    lyrics_retry.set_visible(false);
    message_page.append(&lyrics_message);
    message_page.append(&lyrics_retry);
    lyrics_stack.add_named(&message_page, Some("message"));

    let lyrics_scroll = gtk4::ScrolledWindow::builder()
        .hscrollbar_policy(gtk4::PolicyType::Never)
        .vscrollbar_policy(gtk4::PolicyType::Automatic)
        .vexpand(true)
        .build();
    lyrics_scroll.add_css_class("lyrics-scroll");
    let lyrics_lines = gtk4::Box::new(gtk4::Orientation::Vertical, 3);
    lyrics_lines.add_css_class("lyrics-lines");
    lyrics_lines.set_margin_top(6);
    lyrics_lines.set_margin_bottom(28);
    lyrics_lines.set_margin_start(12);
    lyrics_lines.set_margin_end(12);
    lyrics_scroll.set_child(Some(&lyrics_lines));
    lyrics_stack.add_named(&lyrics_scroll, Some("lines"));
    lyrics_stack.set_visible_child_name("message");
    lyrics_page.append(&lyrics_stack);

    let lyrics_attribution = label("", "lyrics-attribution");
    lyrics_attribution.set_visible(false);
    lyrics_attribution.set_margin_start(16);
    lyrics_attribution.set_margin_end(16);
    lyrics_attribution.set_margin_bottom(10);
    lyrics_page.append(&lyrics_attribution);
    stack.add_named(&lyrics_page, Some("lyrics"));
    stack.set_visible_child_name("queue");
    container.append(&stack);

    SidePanel {
        container,
        close,
        fullscreen,
        title,
        stack,
        queue_current_title,
        queue_current_artist,
        queue_current_duration,
        queue_list,
        queue_stack,
        queue_count,
        queue_clear,
        lyrics_stack,
        lyrics_spinner,
        lyrics_message,
        lyrics_retry,
        lyrics_scroll,
        lyrics_lines,
        lyrics_follow,
        lyrics_attribution,
    }
}

struct FullscreenLyrics {
    window: gtk4::Window,
    title: gtk4::Label,
    artist: gtk4::Label,
    play_icon: gtk4::Image,
    play_button: gtk4::Button,
    previous_button: gtk4::Button,
    next_button: gtk4::Button,
    time_label: gtk4::Label,
    stack: gtk4::Stack,
    spinner: gtk4::Spinner,
    message: gtk4::Label,
    retry: gtk4::Button,
    scroll: gtk4::ScrolledWindow,
    lines: gtk4::Box,
    follow: gtk4::Button,
    attribution: gtk4::Label,
    exit: gtk4::Button,
    backdrop: ArtworkSlot,
    backdrop_picture: gtk4::Picture,
    tint_provider: gtk4::CssProvider,
    tint_layer: gtk4::Box,
    content: gtk4::Box,
    line_labels: Vec<gtk4::Label>,
    line_widgets: Vec<gtk4::Widget>,
    active: Option<usize>,
    fill: Option<(usize, u64)>,
    past: usize,
    following: bool,
    suppress_scroll: Rc<Cell<bool>>,
    scroll_animation: Option<glib::SourceId>,
    backdrop_drift: Option<glib::SourceId>,
}

fn build_fullscreen_lyrics() -> FullscreenLyrics {
    let window = gtk4::Window::builder()
        .title("Ember lyrics")
        .decorated(false)
        .default_width(1180)
        .default_height(760)
        .build();
    window.add_css_class("lyrics-window");

    let overlay = gtk4::Overlay::new();
    let backdrop_picture = gtk4::Picture::new();
    backdrop_picture.set_can_shrink(true);
    backdrop_picture.set_content_fit(gtk4::ContentFit::Cover);
    backdrop_picture.set_hexpand(true);
    backdrop_picture.set_vexpand(true);
    backdrop_picture.set_opacity(0.26);
    backdrop_picture.add_css_class("lyrics-backdrop");
    overlay.set_child(Some(&backdrop_picture));

    let scrim = gtk4::Box::new(gtk4::Orientation::Vertical, 0);
    scrim.set_hexpand(true);
    scrim.set_vexpand(true);
    scrim.add_css_class("lyrics-scrim");
    overlay.add_overlay(&scrim);

    let tint_layer = gtk4::Box::new(gtk4::Orientation::Vertical, 0);
    tint_layer.add_css_class("lyrics-tint");
    tint_layer.add_css_class("tint-immersive");
    tint_layer.set_hexpand(true);
    tint_layer.set_vexpand(true);
    tint_layer.set_can_target(false);
    // Class-scoped tint on a display-level provider: GTK deprecated per-widget
    // style contexts in 4.10.
    let tint_provider = gtk4::CssProvider::new();
    if let Some(display) = gdk::Display::default() {
        gtk4::style_context_add_provider_for_display(
            &display,
            &tint_provider,
            gtk4::STYLE_PROVIDER_PRIORITY_APPLICATION + 1,
        );
    }
    overlay.add_overlay(&tint_layer);

    let content = gtk4::Box::new(gtk4::Orientation::Vertical, 0);
    content.add_css_class("lyrics-fullscreen-content");
    content.set_halign(gtk4::Align::Center);
    content.set_size_request(720, -1);
    content.set_margin_top(28);
    content.set_margin_bottom(22);

    let header = gtk4::Box::new(gtk4::Orientation::Horizontal, 18);
    header.add_css_class("lyrics-fullscreen-header");
    let meta = gtk4::Box::new(gtk4::Orientation::Vertical, 4);
    meta.set_hexpand(true);
    let eyebrow = label("Lyrics", "lyrics-eyebrow");
    let title = label("Nothing playing", "lyrics-fullscreen-title");
    title.set_ellipsize(pango::EllipsizeMode::End);
    title.set_max_width_chars(44);
    let artist = label("", "lyrics-fullscreen-artist");
    artist.set_ellipsize(pango::EllipsizeMode::End);
    artist.set_max_width_chars(52);
    meta.append(&eyebrow);
    meta.append(&title);
    meta.append(&artist);

    let exit = gtk4::Button::new();
    exit.add_css_class("lyrics-exit");
    exit.set_tooltip_text(Some("Exit fullscreen lyrics (Escape)"));
    set_accessible_label(&exit, "Exit fullscreen lyrics");
    let exit_content = gtk4::Box::new(gtk4::Orientation::Horizontal, 7);
    let exit_icon = gtk4::Image::from_icon_name("view-restore-symbolic");
    exit_icon.set_pixel_size(15);
    exit_content.append(&exit_icon);
    exit_content.append(&label("Exit", "lyrics-exit-label"));
    exit.set_child(Some(&exit_content));
    exit.set_valign(gtk4::Align::Start);
    header.append(&meta);
    header.append(&exit);
    header.set_margin_start(26);
    header.set_margin_end(26);
    content.append(&header);

    let stack = gtk4::Stack::new();
    stack.set_vexpand(true);
    stack.set_transition_type(gtk4::StackTransitionType::Crossfade);

    let loading_page = gtk4::Box::new(gtk4::Orientation::Vertical, 14);
    loading_page.set_halign(gtk4::Align::Center);
    loading_page.set_valign(gtk4::Align::Center);
    loading_page.set_vexpand(true);
    let spinner = gtk4::Spinner::new();
    spinner.set_size_request(24, 24);
    let loading_label = label("Looking up lyrics…", "lyrics-fullscreen-message");
    loading_label.set_halign(gtk4::Align::Center);
    loading_page.append(&spinner);
    loading_page.append(&loading_label);
    stack.add_named(&loading_page, Some("loading"));

    let message_page = gtk4::Box::new(gtk4::Orientation::Vertical, 14);
    message_page.set_halign(gtk4::Align::Center);
    message_page.set_valign(gtk4::Align::Center);
    message_page.set_vexpand(true);
    message_page.set_margin_start(40);
    message_page.set_margin_end(40);
    let message = label(
        "Select a recording to see its lyrics.",
        "lyrics-fullscreen-message",
    );
    message.set_justify(gtk4::Justification::Center);
    message.set_halign(gtk4::Align::Center);
    message.set_wrap(true);
    message.set_wrap_mode(pango::WrapMode::WordChar);
    message.set_max_width_chars(52);
    let retry = gtk4::Button::with_label("Try again");
    retry.add_css_class("accent");
    retry.set_visible(false);
    message_page.append(&message);
    message_page.append(&retry);
    stack.add_named(&message_page, Some("message"));

    let scroll = gtk4::ScrolledWindow::builder()
        .hscrollbar_policy(gtk4::PolicyType::Never)
        .vscrollbar_policy(gtk4::PolicyType::Automatic)
        .vexpand(true)
        .build();
    scroll.add_css_class("lyrics-scroll");
    scroll.add_css_class("lyrics-fullscreen-scroll");
    let lines = gtk4::Box::new(gtk4::Orientation::Vertical, 6);
    lines.add_css_class("lyrics-lines");
    lines.add_css_class("lyrics-fullscreen-lines");
    lines.set_margin_top(56);
    lines.set_margin_bottom(72);
    lines.set_margin_start(26);
    lines.set_margin_end(26);
    scroll.set_child(Some(&lines));
    stack.add_named(&scroll, Some("lines"));
    stack.set_visible_child_name("message");

    let area = gtk4::Overlay::new();
    area.set_vexpand(true);
    area.set_child(Some(&stack));
    let follow = gtk4::Button::with_label("Resume following");
    follow.add_css_class("lyrics-follow");
    follow.add_css_class("lyrics-follow-floating");
    follow.set_tooltip_text(Some("Follow the current lyric line again"));
    follow.set_halign(gtk4::Align::Center);
    follow.set_valign(gtk4::Align::End);
    follow.set_margin_bottom(10);
    follow.set_visible(false);
    area.add_overlay(&follow);
    content.append(&area);

    let footer = gtk4::Box::new(gtk4::Orientation::Vertical, 9);
    footer.add_css_class("lyrics-fullscreen-footer");
    footer.set_margin_top(10);
    let transport = gtk4::Box::new(gtk4::Orientation::Horizontal, 10);
    transport.set_halign(gtk4::Align::Center);
    transport.set_valign(gtk4::Align::Center);
    let previous_button = transport_icon_button("media-skip-backward-symbolic", "Previous");
    previous_button.add_css_class("lyrics-transport");
    let play_icon = gtk4::Image::from_icon_name("media-playback-start-symbolic");
    play_icon.set_pixel_size(19);
    let play_button = gtk4::Button::new();
    play_button.set_child(Some(&play_icon));
    play_button.add_css_class("lyrics-play-button");
    set_accessible_label(&play_button, "Play");
    let next_button = transport_icon_button("media-skip-forward-symbolic", "Next");
    next_button.add_css_class("lyrics-transport");
    transport.append(&previous_button);
    transport.append(&play_button);
    transport.append(&next_button);
    let time_label = label("", "lyrics-fullscreen-time");
    time_label.set_halign(gtk4::Align::Center);
    let attribution = label("", "lyrics-attribution");
    attribution.set_halign(gtk4::Align::Center);
    attribution.set_justify(gtk4::Justification::Center);
    attribution.set_wrap(true);
    attribution.set_wrap_mode(pango::WrapMode::WordChar);
    attribution.set_max_width_chars(70);
    attribution.set_visible(false);
    footer.append(&transport);
    footer.append(&time_label);
    footer.append(&attribution);
    content.append(&footer);
    overlay.add_overlay(&content);
    window.set_child(Some(&overlay));

    FullscreenLyrics {
        window,
        title,
        artist,
        play_icon,
        play_button,
        previous_button,
        next_button,
        time_label,
        stack,
        spinner,
        message,
        retry,
        scroll,
        lines,
        follow,
        attribution,
        exit,
        backdrop: ArtworkSlot::new(&backdrop_picture),
        backdrop_picture,
        tint_provider,
        tint_layer,
        content,
        line_labels: Vec::new(),
        line_widgets: Vec::new(),
        active: None,
        fill: None,
        past: 0,
        following: true,
        suppress_scroll: Rc::new(Cell::new(false)),
        scroll_animation: None,
        backdrop_drift: None,
    }
}

impl FullscreenLyrics {
    fn cancel_scroll(&mut self) {
        if let Some(source) = self.scroll_animation.take() {
            source.remove();
        }
    }

    fn cancel_backdrop_drift(&mut self) {
        if let Some(source) = self.backdrop_drift.take() {
            source.remove();
        }
        self.backdrop_picture.set_opacity(1.0);
    }

    fn clear_rows(&mut self) {
        self.cancel_scroll();
        while let Some(child) = self.lines.first_child() {
            self.lines.remove(&child);
        }
        self.line_widgets.clear();
        self.line_labels.clear();
        self.active = None;
        self.fill = None;
        self.past = 0;
    }

    fn set_active(&mut self, data: &LyricsData, active: Option<usize>, position: u64) -> bool {
        if self.active == active {
            return false;
        }
        let previous = self.active;
        handover_lyric_fill(&self.line_labels, data, previous, active, position);
        if let Some(previous) = previous {
            if let Some(widget) = self.line_widgets.get(previous) {
                widget.remove_css_class("active");
            }
        }
        self.active = active;
        self.fill = None;
        mark_past_lines(&self.line_labels, active, &mut self.past);
        if let Some(index) = active {
            if let Some(label) = self.line_labels.get(index) {
                label.add_css_class("active");
            }
            if let Some(widget) = self.line_widgets.get(index) {
                widget.add_css_class("active");
            }
        }
        true
    }
}

fn build_fullscreen_lyric_rows(
    fullscreen: &mut FullscreenLyrics,
    data: &LyricsData,
    weak: &Weak<RefCell<AppUi>>,
) {
    fullscreen.clear_rows();
    let timed = data.kind == LyricsKind::Synced;
    for (index, line) in data.lines.iter().enumerate() {
        if timed {
            let button = gtk4::Button::new();
            button.add_css_class("lyric-line");
            button.add_css_class("lyric-fullscreen-row");
            button.set_hexpand(true);
            button.set_can_focus(true);
            set_accessible_label(&button, &format!("Seek to {}", line.text));
            let text = lyric_label(&line.text, "lyric-text");
            button.set_child(Some(&text));
            let weak = weak.clone();
            button.connect_clicked(move |_| {
                if let Some(app) = weak.upgrade() {
                    app.borrow_mut().seek_to_lyric(index);
                }
            });
            fullscreen.lines.append(&button);
            fullscreen.line_widgets.push(button.upcast());
            fullscreen.line_labels.push(text);
        } else {
            let text = lyric_label(&line.text, "lyric-plain");
            fullscreen.lines.append(&text);
            fullscreen.line_widgets.push(text.clone().upcast());
            fullscreen.line_labels.push(text);
        }
    }
    fade_in(&fullscreen.lines, crate::motion::STATE);
}

pub(crate) fn animations_enabled() -> bool {
    gtk4::Settings::default()
        .map(|settings| settings.is_gtk_enable_animations())
        .unwrap_or(true)
}

/// Fades a widget in over `duration`, or jumps to opaque when animations are
/// disabled. Used for the motion a CSS transition cannot carry: gradients and
/// whole-window entry.
fn fade_in(widget: &gtk4::Box, duration: Duration) {
    let widget = widget.clone();
    if !animations_enabled() {
        widget.set_opacity(1.0);
        return;
    }
    widget.set_opacity(0.0);
    let started = Instant::now();
    widget.add_tick_callback(move |widget, _clock| {
        let progress = crate::motion::eased_progress(started.elapsed(), duration, true);
        widget.set_opacity(progress);
        if progress >= 1.0 {
            glib::ControlFlow::Break
        } else {
            glib::ControlFlow::Continue
        }
    });
}

struct AppUi {
    lastfm: LastFmReporter,
    lastfm_label: gtk4::Label,
    lastfm_connect: gtk4::Button,
    lastfm_finish: gtk4::Button,
    lastfm_disconnect: gtk4::Button,
    library: Rc<RefCell<crate::library::LibraryPane>>,
    library_seq: u64,
    library_revision_seq: u64,
    /// Last opaque revision returned by the server. The first successful
    /// poll only records it: the explicit initial refresh already loaded it.
    library_revision: Option<String>,
    /// Set when a poll wants a refresh but the pane was busy/open; retried
    /// until it can apply, so transient UI is not mistaken for synchronization.
    library_revision_pending: bool,
    /// A revision process is outstanding. Its result is always applied even
    /// when a newer poll was requested, so a change can never be swallowed.
    library_revision_inflight: bool,
    /// The in-flight Library job came from the revision poll, so its success
    /// must not steal focus with a status line.
    library_background_load: bool,
    /// A failed background refresh waits before the next attempt, so a busy
    /// or broken server is not hammered with one refresh every few seconds.
    library_retry_after: Option<Instant>,
    csv_import_seq: u64,
    /// Store downloads run one item at a time; each entry is its command
    /// item and the label used to report failures.
    store_queue: Vec<(serde_json::Value, String)>,
    store_receipt: crate::store::StoreReceipt,
    store_total: usize,
    store_current_label: String,
    /// Intents waiting for their fetch-on-demand download, in click order.
    /// The fetch worker runs one job at a time, so this lines up exactly.
    /// Downloads asked for by a click, one at a time.
    store_fetch_queue: crate::store::SuggestQueue,
    recommendations_seq: u64,
    recommendations_id: String,
    /// Last recording whose playback started. Restarting the same track is
    /// not a track change, so it does not repeat the native notification.
    last_started_track: Option<String>,
    nav_library: gtk4::Button,
    window: gtk4::ApplicationWindow,
    search_entry: gtk4::Entry,
    search_button: gtk4::Button,
    notice: crate::notice::Notice,
    main_stack: gtk4::Stack,
    nav_home: gtk4::Button,
    nav_search: gtk4::Button,
    session_section: gtk4::Box,
    recent_flow: gtk4::FlowBox,
    recent_count: gtk4::Label,
    empty_label: gtk4::Label,
    results_hint: gtk4::Label,
    results_stack: gtk4::Stack,
    results_list: gtk4::ListBox,
    title_label: gtk4::Label,
    artist_label: gtk4::Label,
    play_icon: gtk4::Image,
    play_button: gtk4::Button,
    stop_button: gtk4::Button,
    add_playing: gtk4::Button,
    previous_button: gtk4::Button,
    next_button: gtk4::Button,
    volume_scale: gtk4::Scale,
    volume: f64,
    volume_suppress: Rc<Cell<bool>>,
    progress_scale: gtk4::Scale,
    progress_time: gtk4::Label,
    now_playing: gtk4::Box,
    volume_box: gtk4::Box,
    devices_button: gtk4::MenuButton,
    devices_popover: gtk4::Popover,
    devices_list: gtk4::Box,
    playback_sync: crate::playback_sync::PlaybackSync,
    /// True while applying remote commands, so they never claim the session.
    sync_remote: bool,
    /// A transfer's handoff position, applied once the new stream is playing.
    pending_transfer_seek: Option<u64>,
    titlebar: crate::responsive::ResponsiveBar,
    compact: Cell<bool>,
    progress_suppress: Rc<Cell<bool>>,
    scrub: ScrubState,
    scrub_commit_source: Option<glib::SourceId>,
    player_art: ArtworkSlot,
    artwork_loader: Rc<RefCell<ArtworkLoader>>,
    tracks: Vec<Track>,
    recent_tracks: Vec<Track>,
    bridge: Option<BridgeService>,
    player_tx: mpsc::Sender<PlayerEvent>,
    player: Option<Player>,
    player_ready: bool,
    mpris: Option<Mpris>,
    queue: Queue,
    playback: PlaybackState,
    prepared: Option<ResolveData>,
    cached_playback: Option<String>,
    search_seq: u64,
    radio_task: Option<glib::JoinHandle<()>>,
    radio_generation: u64,
    resolve_seq: u64,
    side_panel: gtk4::Revealer,
    panel_open: Cell<bool>,
    side_close: gtk4::Button,
    side_fullscreen: gtk4::Button,
    side_title: gtk4::Label,
    side_stack: gtk4::Stack,
    queue_toggle: gtk4::Button,
    lyrics_toggle: gtk4::Button,
    queue_current_title: gtk4::Label,
    queue_current_artist: gtk4::Label,
    queue_current_duration: gtk4::Label,
    queue_list: gtk4::ListBox,
    queue_stack: gtk4::Stack,
    queue_count: gtk4::Label,
    queue_clear: gtk4::Button,
    lyrics_stack: gtk4::Stack,
    lyrics_spinner: gtk4::Spinner,
    lyrics_message: gtk4::Label,
    lyrics_retry: gtk4::Button,
    lyrics_scroll: gtk4::ScrolledWindow,
    lyrics_lines: gtk4::Box,
    lyrics_follow: gtk4::Button,
    lyrics_attribution: gtk4::Label,
    lyrics_data: Option<Rc<LyricsData>>,
    lyrics_loading: bool,
    lyrics_seq: u64,
    lyrics_track_id: Option<String>,
    lyrics_following: bool,
    lyrics_active: Option<usize>,
    /// What the karaoke fill last painted: `(line, signature)`. Comparing it
    /// is what keeps a tick that changed nothing from touching any widget.
    lyrics_fill: Option<(usize, u64)>,
    /// How many leading lines are tagged `past`. Only this boundary moves.
    lyrics_past: usize,
    lyrics_line_labels: Vec<gtk4::Label>,
    lyrics_line_widgets: Vec<gtk4::Widget>,
    lyrics_suppress_scroll: Rc<Cell<bool>>,
    lyrics_scroll_animation: Option<glib::SourceId>,
    lyrics_fullscreen: Option<FullscreenLyrics>,
    self_weak: Weak<RefCell<AppUi>>,
    closing: bool,
}

impl AppUi {
    fn cancel_radio(&mut self) {
        self.radio_generation = self.radio_generation.wrapping_add(1);
        if let Some(task) = self.radio_task.take() {
            task.abort();
        }
    }

    fn start_song_radio(&mut self, track: Track) {
        if self.closing {
            return;
        }
        self.cancel_radio();
        self.search_seq = 0;
        let generation = self.radio_generation;
        let weak = self.self_weak.clone();
        self.navigate("search");
        self.clear_results("Loading Last.fm song radio…");
        self.set_loading_status("Loading Last.fm song radio…");
        self.radio_task = Some(glib::MainContext::default().spawn_local(async move {
            let result = crate::lastfm::song_radio(&track).await;
            let Some(app) = weak.upgrade() else {
                return;
            };
            let mut ui = app.borrow_mut();
            if ui.closing || ui.radio_generation != generation {
                return;
            }
            ui.radio_task.take();
            match result {
                Ok(tracks) => {
                    ui.show_search_results(tracks);
                    ui.activate_search_result(0);
                }
                Err(error) => {
                    ui.clear_results("Song radio unavailable.");
                    ui.set_status(&format!("{} Your queue is unchanged.", error), true);
                }
            }
        }));
    }

    fn start_search(&mut self) {
        self.cancel_radio();
        if self.closing {
            return;
        }
        let query = match normalize_query(&self.search_entry.text()) {
            Ok(query) => query,
            Err(error) => {
                self.navigate("search");
                self.set_status(error.message(), true);
                return;
            }
        };
        let result = match self.bridge.as_ref() {
            Some(bridge) => bridge.submit_search(&query),
            None => {
                self.set_status(BRIDGE_NOT_CONFIGURED, true);
                return;
            }
        };
        match result {
            Ok(seq) => {
                self.search_seq = seq;
                self.navigate("search");
                self.clear_results("Searching the local library…");
                self.set_loading_status("Searching the local library…");
            }
            Err(error) => self.set_status(error.message(), true),
        }
    }

    /// Pull after the cheap revision token changes. The pane's own busy gate
    /// decides whether a save or explicit load should postpone this refresh.
    fn poll_library_revision(&mut self) {
        if self.closing || !self.window.is_active() {
            return;
        }
        // Only poll in the library surface. The Stack may keep hidden pages
        // mapped, so ask which page is actually visible.
        if self.main_stack.visible_child_name().as_deref() != Some("library") {
            return;
        }
        // A background refresh that failed backs off for a while.
        if self
            .library_retry_after
            .is_some_and(|until| Instant::now() < until)
        {
            return;
        }
        if self.library_revision_pending {
            self.sync_library_from_revision();
        }
        if self.library_revision_inflight {
            return;
        }
        if let Some(bridge) = self.bridge.as_ref() {
            match bridge.submit_library_revision() {
                Ok(seq) => {
                    self.library_revision_seq = seq;
                    self.library_revision_inflight = true;
                }
                Err(_) => {}
            }
        }
    }

    fn sync_library_from_revision(&mut self) {
        if self.closing || !self.window.is_active() {
            return;
        }
        let ready = self
            .library
            .try_borrow()
            .is_ok_and(|pane| pane.can_background_refresh());
        if !ready {
            self.library_revision_pending = true;
            return;
        }
        self.library_revision_pending = false;
        self.library_background_load = true;
        let Ok(mut pane) = self.library.try_borrow_mut() else {
            self.library_background_load = false;
            return;
        };
        pane.background_refresh = true;
        drop(pane);
        crate::library::LibraryPane::request(
            &self.library,
            serde_json::json!({"operation": "refresh"}),
        );
    }

    fn handle_job(&mut self, job: JobResult) {
        if self.closing {
            return;
        }
        match job.kind {
            JobKind::Library if job.seq == self.library_seq => {
                let background = self.library_background_load;
                self.library_background_load = false;
                let result = match job.result {
                    Ok(BridgePayload::Library(state)) => {
                        if !state.revision.is_empty() {
                            self.library_revision = Some(state.revision.clone());
                        }
                        if background {
                            if state.error.is_empty() {
                                self.library_retry_after = None;
                            } else {
                                // Forget the token so the next poll tries
                                // again, and wait before it does.
                                self.library_revision = None;
                                if self.library_retry_after.is_none() {
                                    self.notify_sync_failure();
                                }
                                self.library_retry_after =
                                    Some(Instant::now() + Duration::from_secs(15));
                            }
                        } else {
                            if !state.error.is_empty() {
                                self.set_status(&state.error, false);
                            } else {
                                self.library_retry_after = None;
                                self.set_status("Shared library updated.", false);
                            }
                        }
                        Ok(state)
                    }
                    _failed => {
                        if background {
                            // A background refresh is an optimization: keep
                            // the library on screen, say nothing, and retry
                            // later rather than every few seconds.
                            self.library_revision = None;
                            if self.library_retry_after.is_none() {
                                self.notify_sync_failure();
                            }
                            self.library_retry_after =
                                Some(Instant::now() + Duration::from_secs(15));
                            Err("Shared library request failed.".to_owned())
                        } else {
                            Err("Shared library request failed.".to_owned())
                        }
                    }
                };
                crate::library::LibraryPane::apply(&self.library, result);
                // Suggestions are a separate, unqueued fetch: this reply already
                // released the pane, so the section fills in when it arrives.
                crate::library::LibraryPane::ensure_recommendations(&self.library);
            }
            JobKind::LibraryRevision => {
                self.library_revision_inflight = false;
                if job.seq == self.library_revision_seq
                    && let Ok(BridgePayload::LibraryRevision(token)) = job.result
                {
                    let changed = self.library_revision.as_deref() != Some(&token);
                    self.library_revision = Some(token);
                    if changed {
                        self.sync_library_from_revision();
                    }
                }
            }
            JobKind::Recommendations if job.seq == self.recommendations_seq => {
                let id = self.recommendations_id.clone();
                let result = match job.result {
                    Ok(BridgePayload::Recommendations(state)) => Ok(state),
                    Err(error) => Err(error.message().to_owned()),
                    Ok(_) => Err("Recommended songs did not return a result.".to_owned()),
                };
                crate::library::LibraryPane::apply_recommendations(&self.library, &id, result);
            }
            JobKind::CsvImport => {
                let result = match job.result {
                    Ok(BridgePayload::CsvImport { messages, playlist }) => {
                        Ok((messages, playlist))
                    }
                    Err(error) => Err(error.message().to_owned()),
                    Ok(_) => Err("Import did not return a result.".to_owned()),
                };
                crate::library::LibraryPane::import_result(&self.library, result);
            }
            JobKind::StoreSearch => {
                let result = match job.result {
                    Ok(BridgePayload::StoreSearch(data)) => Ok(data),
                    Err(error) => Err(error.message().to_owned()),
                    Ok(_) => Err("Search did not return a result.".to_owned()),
                };
                crate::library::LibraryPane::store_search_result(&self.library, result);
            }
            JobKind::StoreMatch => {
                let result = match job.result {
                    Ok(BridgePayload::StoreMatch(data)) => Ok(data),
                    Err(error) => Err(error.message().to_owned()),
                    Ok(_) => Err("Matching did not return a result.".to_owned()),
                };
                crate::library::LibraryPane::store_fill_result(&self.library, result);
            }
            JobKind::StoreDownload => {
                match job.result {
                    Ok(BridgePayload::StoreDownload(receipt)) => {
                        self.store_receipt.absorb(receipt);
                    }
                    Err(error) if error.code() != "cancelled" => {
                        self.store_receipt.failed.push(crate::store::StoreFailure {
                            item: std::mem::take(&mut self.store_current_label),
                            message: error.message().to_owned(),
                        });
                    }
                    _ => {}
                }
                self.store_run_next();
            }
            JobKind::StoreSourceSearch => {
                let result = match job.result {
                    Ok(BridgePayload::StoreSourceSearch(data)) => Ok(data),
                    Err(error) => Err(error.message().to_owned()),
                    Ok(_) => Err("The network search did not return a result.".to_owned()),
                };
                crate::library::LibraryPane::store_source_search_result(&self.library, result);
            }
            JobKind::StoreSourceDownload => {
                let result = match job.result {
                    Ok(BridgePayload::StoreSourceDownload(receipt)) => receipt,
                    Err(error) => crate::store::StoreReceipt {
                        added: Vec::new(),
                        existing: Vec::new(),
                        failed: vec![crate::store::StoreFailure {
                            item: String::new(),
                            message: error.message().to_owned(),
                        }],
                    },
                    Ok(_) => crate::store::StoreReceipt {
                        added: Vec::new(),
                        existing: Vec::new(),
                        failed: vec![crate::store::StoreFailure {
                            item: String::new(),
                            message: "The network download did not return a result.".to_owned(),
                        }],
                    },
                };
                crate::library::LibraryPane::store_download_result(&self.library, result);
            }
            JobKind::StoreFetch => {
                let intent = self.store_fetch_queue.finish();
                let result = match job.result {
                    Ok(BridgePayload::StoreFetch(data)) => Ok(data),
                    Err(error) => Err(error.message().to_owned()),
                    Ok(_) => Err("The download did not return a result.".to_owned()),
                };
                self.store_fetch_result(result, intent);
                // The next click's download starts now that this one landed.
                self.store_fetch_next();
            }
            JobKind::Search if job.seq == self.search_seq => match job.result {
                Ok(BridgePayload::Search(tracks)) => self.show_search_results(tracks),
                Ok(_) => self.set_status("Search failed. Try again.", true),
                Err(error) => {
                    self.cancel_radio();
                    self.clear_results("Search failed.");
                    self.set_status(&format!("Search failed. {}", error.message()), true);
                }
            },
            JobKind::Resolve if job.seq == self.resolve_seq => match job.result {
                Ok(BridgePayload::Resolve(data)) => self.handle_resolved(data),
                Ok(_) => {
                    self.fail_playback("This recording couldn't be prepared. Try again.")
                }
                Err(error) => self.fail_playback(error.message()),
            },
            JobKind::Lyrics if job.seq == self.lyrics_seq => match job.result {
                Ok(BridgePayload::Lyrics(data)) => self.handle_lyrics(data),
                Ok(_) => self.lyrics_failed("Lyrics didn't load. Try again."),
                Err(error) => self.lyrics_failed(error.message()),
            },
            JobKind::LastFm => {
                self.lastfm.handle_result(job);
                self.refresh_lastfm_label();
            }
            JobKind::Cache => {
                match job.result {
                    Ok(BridgePayload::Cache { cleared: true }) => self.set_status("Audio cache cleared.", false),
                    Err(error) if error.code() != "cancelled" => self.set_status("Audio cache unavailable; streaming still works. Check storage or try again later.", false),
                    _ => {}
                }
            }
            _ => {}
        }
    }

    /// Start the next queued fetch when nothing is running.
    ///
    /// The bridge's fetch worker takes one job at a time, and a new job
    /// replaces the one it is running. Two clicks must therefore not be two
    /// submissions: the second waits its turn, so nothing is cancelled.
    fn store_fetch_next(&mut self) {
        let Some(fetch) = self.store_fetch_queue.start_next() else {
            return;
        };
        let submitted = self
            .bridge
            .as_ref()
            .map(|bridge| bridge.submit_store_fetch(&fetch.title, &fetch.artist));
        match submitted {
            Some(Ok(_)) => {
                let waiting = self.store_fetch_queue.waiting();
                let message = if waiting > 0 {
                    format!(
                        "Fetching {}\u{2026} ({} more queued)",
                        fetch.label, waiting
                    )
                } else {
                    format!("Fetching {}\u{2026}", fetch.label)
                };
                self.set_status(&message, false);
            }
            _ => {
                // Nothing started: let the next one try.
                self.store_fetch_queue.finish();
                self.set_status("Music bridge unavailable.", true);
                self.store_fetch_next();
            }
        }
    }

    /// One fetch-on-demand download landed: go on with the click that asked
    /// for it, then tell the person how it went.
    fn store_fetch_result(
        &mut self,
        result: Result<crate::store::StoreFetchData, String>,
        intent: Option<crate::store::SuggestFetch>,
    ) {
        let Some(intent) = intent else {
            return;
        };
        let (matched, receipt) = match result {
            Ok(data) => (data.matched, data.receipt),
            Err(error) => {
                self.set_status(&format!("Could not fetch {}: {}", intent.label, error), true);
                return;
            }
        };
        if !matched {
            self.set_status(
                &format!("{} is not in the music catalog.", intent.label),
                true,
            );
            return;
        }
        if let Some(failure) = receipt.failed.first() {
            self.set_status(&format!("{}: {}", intent.label, failure.message), true);
            return;
        }
        let row = receipt.added.first().or(receipt.existing.first()).cloned();
        match (intent.intent, row) {
            (crate::store::SuggestIntent::Add(playlist), Some(track)) => {
                crate::library::LibraryPane::request(
                    &self.library,
                    serde_json::json!({"operation": "add", "id": playlist, "track": track}),
                );
                self.set_status(&format!("Added {} to your playlist.", intent.label), false);
            }
            (crate::store::SuggestIntent::Play, Some(track)) => match track.playable() {
                Ok(track) => self.start_playback(std::slice::from_ref(&track), 0),
                Err(_) => self.set_status("This recording could not be played.", true),
            },
            _ => self.set_status("The download returned no recording.", true),
        }
        // The recording is part of the library now; show it.
        crate::library::LibraryPane::invalidate_recommendations(&self.library);
        crate::library::LibraryPane::request(&self.library, serde_json::json!({"operation": "refresh"}));
    }

    /// Drives the store download queue one item at a time.
    ///
    /// The download worker replaces whatever it is running, so the next item
    /// is only submitted once the previous one lands. The summary reaches the
    /// dialog when the queue empties.
    fn store_run_next(&mut self) {
        if self.store_queue.is_empty() {
            let receipt = std::mem::take(&mut self.store_receipt);
            let added = receipt.added.len();
            let failed = receipt.failed.len();
            crate::library::LibraryPane::store_download_result(&self.library, receipt);
            if added > 0 {
                self.notify_background(
                    "Download complete",
                    &format!(
                        "Added {} {} to your library.",
                        added,
                        noun(added, "song", "songs")
                    ),
                );
            } else if failed > 0 {
                self.notify_background(
                    "Download failed",
                    &format!(
                        "{} {} could not be added.",
                        failed,
                        noun(failed, "song", "songs")
                    ),
                );
            }
            return;
        }
        let done = self.store_total.saturating_sub(self.store_queue.len());
        crate::library::LibraryPane::store_progress(
            &self.library,
            &format!("Adding {} of {}\u{2026}", done + 1, self.store_total),
        );
        let (item, label) = self.store_queue.remove(0);
        self.store_current_label = label.clone();
        match self
            .bridge
            .as_ref()
            .map(|bridge| bridge.submit_store_download(serde_json::Value::Array(vec![item])))
        {
            Some(Ok(_)) => {}
            _ => {
                self.store_receipt.failed.push(crate::store::StoreFailure {
                    item: label,
                    message: "Music bridge unavailable.".to_owned(),
                });
                self.store_run_next();
            }
        }
    }

    fn show_search_results(&mut self, tracks: Vec<Track>) {
        self.remember_tracks(&tracks);
        self.tracks = tracks;
        while let Some(child) = self.results_list.first_child() {
            self.results_list.remove(&child);
        }
        if self.tracks.is_empty() {
            self.results_stack.set_visible_child_name("empty");
            self.empty_label
                .set_text("No matching songs. Try another search.");
            self.results_hint.set_text("No results");
            self.set_status("No songs found.", false);
            return;
        }
        let weak = self.self_weak.clone();
        for track in &self.tracks {
            let (row, slot) = track_row(track, &weak);
            self.results_list.append(&row);
            if let Some(url) = track.artwork_url.as_deref() {
                ArtworkLoader::request(&self.artwork_loader, url, slot);
            }
        }
        self.results_list.unselect_all();
        self.results_stack.set_visible_child_name("list");
        let count = self.tracks.len();
        self.results_hint
            .set_text(&format!("{count} {}", noun(count, "song", "songs")));
        self.set_status(
            &format!(
                "{count} {} found. Select one to play.",
                noun(count, "result", "results")
            ),
            false,
        );
    }

    fn clear_results(&mut self, message: &str) {
        self.tracks.clear();
        while let Some(child) = self.results_list.first_child() {
            self.results_list.remove(&child);
        }
        self.empty_label.set_text(message);
        self.results_stack.set_visible_child_name("empty");
        self.results_hint.set_text(message);
    }

    /// Starts a queue at one occurrence — on the active device when this one
    /// is mirroring (Spotify: a controller queues remotely), locally as ever
    /// otherwise.
    fn start_playback(&mut self, tracks: &[Track], index: usize) {
        if !self.sync_remote && let Some(target) = self.remote_target() {
            match crate::playback_sync::play_track_body(&target, tracks, index, None) {
                Ok(body) => {
                    self.send_remote_command(body);
                    return;
                }
                Err(message) => {
                    self.set_status(&message, true);
                    return;
                }
            }
        }
        if let Some(entry) = self.queue.replace_search(tracks, index) {
            self.remember_selected(&entry.track);
            self.refresh_queue_view();
            self.begin_entry(&entry, true);
        }
    }

    fn activate_search_result(&mut self, index: usize) {
        if self.closing {
            return;
        }
        let tracks = self.tracks.clone();
        if tracks.get(index).is_none() {
            self.set_status("No recording was selected.", true);
            return;
        }
        self.start_playback(&tracks, index);
    }

    fn activate_recent(&mut self, index: usize) {
        if self.closing {
            return;
        }
        let tracks = self.recent_tracks.clone();
        if tracks.get(index).is_none() {
            return;
        }
        self.start_playback(&tracks, index);
    }

    fn remember_tracks(&mut self, tracks: &[Track]) {
        let mut fresh = Vec::new();
        for track in tracks {
            if !fresh.iter().any(|item: &Track| item.id == track.id) {
                fresh.push(track.clone());
            }
        }
        for track in &self.recent_tracks {
            if !fresh.iter().any(|item: &Track| item.id == track.id) {
                fresh.push(track.clone());
            }
        }
        fresh.truncate(10);
        self.recent_tracks = fresh;
        self.refresh_home();
    }

    fn remember_selected(&mut self, track: &Track) {
        self.recent_tracks.retain(|item| item.id != track.id);
        self.recent_tracks.insert(0, track.clone());
        self.recent_tracks.truncate(10);
        self.refresh_home();
    }

    fn refresh_home(&mut self) {
        while let Some(child) = self.recent_flow.first_child() {
            self.recent_flow.remove(&child);
        }
        if self.recent_tracks.is_empty() {
            self.session_section.set_visible(false);
            self.recent_count.set_text("");
            return;
        }
        self.session_section.set_visible(true);
        self.recent_flow.set_visible(true);
        let count = self.recent_tracks.len();
        self.recent_count.set_text(&format!(
            "{count} {}",
            noun(count, "recording", "recordings")
        ));
        let weak = self.self_weak.clone();
        for group in group_session(&self.recent_tracks) {
            let (card, slot) = if group.album.is_some() {
                album_card(&group, &weak)
            } else {
                recent_card(&group.tracks[0], group.first_index, &weak)
            };
            self.recent_flow.insert(&card, -1);
            if let Some(url) = group.cover_url.as_deref() {
                ArtworkLoader::request(&self.artwork_loader, url, slot);
            }
        }
    }

    fn set_player_artwork(&mut self, track: Option<&Track>) {
        self.player_art.clear();
        if let Some(url) = track.and_then(|track| track.artwork_url.as_deref()) {
            ArtworkLoader::request(&self.artwork_loader, url, self.player_art.clone());
        }
        self.refresh_fullscreen_backdrop();
    }

    fn play_queue_entry(&mut self, id: EntryId) {
        if self.closing {
            return;
        }
        let Some(entry) = self.queue.select(id) else {
            return;
        };
        self.refresh_queue_view();
        self.begin_entry(&entry, true);
    }

    fn begin_current(&mut self, refresh_lyrics: bool) {
        let Some(entry) = self.queue.current().cloned() else {
            return;
        };
        self.begin_entry(&entry, refresh_lyrics);
    }

    fn begin_entry(&mut self, entry: &QueueEntry, refresh_lyrics: bool) {
        self.cancel_radio();
        self.cancel_scrub();
        // A handoff seek belongs to the stream it arrived with, never to a
        // later local selection.
        self.pending_transfer_seek = None;
        self.cached_playback = None;
        if let Some(bridge) = &self.bridge {
            bridge.cancel_cache();
        }
        if self.closing {
            return;
        }
        self.player = None;
        self.prepared = None;
        self.update_now_playing_labels();
        self.set_player_artwork(Some(&entry.track));
        self.refresh_queue_view();
        if refresh_lyrics {
            self.request_lyrics(&entry.track);
        }
        if !self.player_ready {
            self.playback.fail();
            self.set_play_icon(false);
            self.refresh_transport();
            self.set_status(
                "GStreamer playback is unavailable. Fix the plugin setup shown above.",
                true,
            );
            return;
        }
        let Some(bridge) = self.bridge.as_ref() else {
            self.playback.fail();
            self.set_play_icon(false);
            self.refresh_transport();
            self.set_status(BRIDGE_NOT_CONFIGURED, true);
            return;
        };
        let seq = match bridge.submit_resolve(&entry.track) {
            Ok(seq) => seq,
            Err(error) => {
                self.playback.fail();
                self.set_play_icon(false);
                self.refresh_transport();
                self.set_status(error.message(), true);
                return;
            }
        };
        self.resolve_seq = seq;
        self.playback.begin(entry.id, entry.track.id.clone(), seq);
        self.set_play_icon(false);
        self.refresh_transport();
        self.set_loading_status("Loading recording…");
    }

    fn handle_resolved(&mut self, data: ResolveData) {
        if self.closing {
            return;
        }
        let disposition = self
            .playback
            .accept_resolve(self.resolve_seq, &data.track.id);
        if disposition == ResolveDisposition::Stale {
            return;
        }
        if self.queue.current().map(|entry| entry.track.id.as_str()) != Some(data.track.id.as_str())
        {
            self.fail_playback("The resolved recording did not match the selection.");
            return;
        }
        self.title_label.set_text(&data.track.name);
        self.artist_label.set_text(&data.track.artist_line());
        self.prepared = Some(data);
        match disposition {
            ResolveDisposition::Start => self.start_prepared_playback(),
            ResolveDisposition::Ready => {
                self.set_play_icon(false);
                self.refresh_transport();
                self.set_status("Audio is ready. Press Play to start.", false);
            }
            ResolveDisposition::Stale => {}
        }
    }

    fn start_prepared_playback(&mut self) {
        if self.closing || !self.playback.wants_play() {
            return;
        }
        let Some(data) = self.prepared.take() else {
            return;
        };
        self.player = None;
        let (_, key) = crate::library::connection_fields();
        let authorization = (!key.is_empty()).then(|| format!("Bearer {key}"));
        let player = match Player::new(self.player_tx.clone(), authorization) {
            Ok(player) => player,
            Err(message) => {
                self.fail_playback(&message);
                return;
            }
        };
        self.cached_playback = data
            .stream_url
            .starts_with("file:")
            .then(|| data.stream_url.clone());
        player.set_gain_multiplier(data.track.gain_multiplier());
        player.set_volume(self.volume / 100.0);
        if let Err(message) = player.play_uri(&data.stream_url) {
            self.fail_playback(&message);
            return;
        }
        if self.last_started_track.as_deref() != Some(data.track.id.as_str()) {
            self.last_started_track = Some(data.track.id.clone());
            self.notify_background(&data.track.name, &data.track.artist_line());
        }
        if !data.stream_url.starts_with("file:")
            && let Some(bridge) = &self.bridge {
                bridge.cache_track(&data.track);
            }
        self.player = Some(player);
        self.playback.mark_starting();
        self.set_loading_status("Starting playback…");
        self.set_play_icon(true);
        self.refresh_transport();
    }

    fn fail_playback(&mut self, message: &str) {
        if self.closing {
            return;
        }
        self.cancel_scrub();
        if let Some(uri) = self.cached_playback.take() {
            self.player = None;
            if crate::cache::valid_local_uri(&uri) {
                if let Some(path) = gtk4::gio::File::for_uri(&uri).path()
                    && std::fs::remove_file(path).is_ok() {
                        self.begin_current(false);
                        return;
                    }
            } else {
                self.begin_current(false);
                return;
            }
        }
        self.player = None;
        self.prepared = None;
        self.playback.fail();
        self.resolve_seq = self.resolve_seq.saturating_add(1);
        self.update_now_playing_labels();
        self.refresh_progress();
        self.set_play_icon(false);
        self.refresh_transport();
        self.set_status(
            &format!("{message} Press Play to retry, Next to skip, or open Queue."),
            true,
        );
    }

    fn toggle_play(&mut self) {
        self.cancel_radio();
        self.lastfm.break_continuity();
        if self.closing {
            return;
        }
        // While mirroring another device, play/pause is its play/pause.
        if self.playback_sync.mirrored().is_some_and(|snapshot| snapshot.playing) {
            if self.route_remote_transport("pause", Value::Null) {
                return;
            }
        } else if self.route_remote_transport("play", Value::Null) {
            return;
        }
        if self.queue.current().is_none() {
            if self.queue.next_index().is_some() {
                if let Some(entry) = self.queue.select_index(0) {
                    self.refresh_queue_view();
                    self.begin_entry(&entry, true);
                }
            } else {
                self.set_status("Search for a recording to begin.", false);
            }
            return;
        }
        if !self.player_ready {
            self.set_status("GStreamer playback is unavailable.", true);
            return;
        }
        if self.playback.wants_play() {
            match self.playback.pause() {
                PauseAction::CancelPending => {
                    self.set_play_icon(false);
                    self.refresh_transport();
                    self.set_status(
                        "Preparation continues. Playback will stay silent until you press Play.",
                        false,
                    );
                    return;
                }
                PauseAction::PauseGst => {
                    if let Some(player) = self.player.as_ref()
                        && let Err(message) = player.pause() {
                            self.fail_playback(&message);
                            return;
                        }
                    self.set_play_icon(false);
                    self.refresh_transport();
                    self.set_status("Paused.", false);
                    return;
                }
                PauseAction::None => {}
            }
        }
        match self.playback.play() {
            PlayAction::StartPrepared => self.start_prepared_playback(),
            PlayAction::Resume => {
                let Some(player) = self.player.as_ref() else {
                    self.begin_current(false);
                    return;
                };
                match player.play() {
                    Ok(()) => {
                        self.set_play_icon(true);
                        self.set_loading_status("Resuming…");
                        self.refresh_transport();
                    }
                    Err(message) => self.fail_playback(&message),
                }
            }
            PlayAction::Resolve => self.begin_current(false),
            PlayAction::None => {
                if self.playback.is_preparing() {
                    self.set_play_icon(true);
                    self.refresh_transport();
                    self.set_status("Playback will start when the audio is ready.", false);
                } else {
                    self.refresh_transport();
                }
            }
        }
    }

    fn stop_playback(&mut self) {
        self.cancel_radio();
        self.lastfm.break_continuity();
        if self.closing {
            return;
        }
        self.gate_stop();
        self.update_now_playing_labels();
        self.set_play_icon(false);
        self.refresh_transport();
        if let Some(entry) = self.queue.current() {
            self.set_status(
                &format!(
                    "Stopped. Queue preserved; Play will restart “{}”.",
                    entry.track.name
                ),
                false,
            );
        } else {
            self.set_status("Stopped.", false);
        }
    }

    fn gate_stop(&mut self) {
        self.cancel_scrub();
        if let Some(player) = self.player.as_ref() {
            let _ = player.stop();
        }
        self.player = None;
        self.prepared = None;
        self.resolve_seq = self.resolve_seq.saturating_add(1);
        if let Some(bridge) = self.bridge.as_ref() {
            bridge.cancel_resolve();
        }
        self.playback.stop();
    }

    fn next_track(&mut self) {
        if self.closing {
            return;
        }
        if self.route_remote_transport("next", Value::Null) {
            return;
        }
        if self.queue.current().is_none() {
            if let Some(entry) = self.queue.select_index(0) {
                self.refresh_queue_view();
                self.begin_entry(&entry, true);
            } else {
                self.set_status("The queue is empty.", false);
            }
            return;
        }
        let Some(index) = self.queue.next_index() else {
            self.set_status("End of queue.", false);
            return;
        };
        if let Some(entry) = self.queue.select_index(index) {
            self.refresh_queue_view();
            self.begin_entry(&entry, true);
        }
    }

    fn previous_track(&mut self) {
        if self.closing {
            return;
        }
        if self.route_remote_transport("prev", Value::Null) {
            return;
        }
        if self.queue.current().is_none() {
            if let Some(entry) = self.queue.select_index(0) {
                self.refresh_queue_view();
                self.begin_entry(&entry, true);
            }
            return;
        }
        let position = self
            .player
            .as_ref()
            .and_then(Player::position_ms)
            .unwrap_or(0);
        if self.playback.stream_loaded() && position >= 3_000 {
            self.restart_current_audio();
            return;
        }
        if let Some(index) = self.queue.previous_index()
            && let Some(entry) = self.queue.select_index(index) {
                self.refresh_queue_view();
                self.begin_entry(&entry, true);
                return;
            }
        self.restart_current_audio();
    }

    fn restart_current_audio(&mut self) {
        if self.playback.stream_loaded() {
            if self.player.is_none() {
                self.begin_current(false);
                return;
            }
            self.lastfm.break_continuity();
            if let Err(message) = self.seek_player(0) {
                self.set_status(&message, true);
                return;
            }
            self.set_status("Restarted the current recording.", false);
            self.tick_lyrics();
            return;
        }
        self.begin_current(false);
    }

    /// Seeks the current player, remembering where the playhead was so a seek
    /// the stream cannot serve can be undone.
    ///
    /// GStreamer accepts a flushing seek past the end of the encoded data and
    /// then reports end-of-stream at once. Recording the pre-seek playhead
    /// lets `handle_eos` put it back instead of ending the recording.
    fn seek_player(&mut self, target_ms: u64) -> Result<(), String> {
        let Some(player) = self.player.as_ref() else {
            return Err("Start playback before seeking.".to_owned());
        };
        let resume_ms = player.position_ms().unwrap_or(0);
        player.seek_to_ms(target_ms)?;
        self.playback.note_seek(target_ms, resume_ms);
        Ok(())
    }

    fn queue_play_next(&mut self, track: Track) {
        let entry = self.queue.play_next(&track);
        self.refresh_queue_view();
        if self.queue.current_id().is_none() {
            self.set_status(
                &format!(
                    "Queued “{}”. Press Play to start the pending queue.",
                    entry.track.name
                ),
                false,
            );
        } else {
            self.set_status(&format!("“{}” will play next.", entry.track.name), false);
        }
        self.refresh_transport();
    }

    fn queue_add(&mut self, track: Track) {
        let entry = self.queue.add(&track);
        self.refresh_queue_view();
        if self.queue.current_id().is_none() {
            self.set_status(
                &format!(
                    "Queued “{}”. Press Play to start the pending queue.",
                    entry.track.name
                ),
                false,
            );
        } else {
            self.set_status(
                &format!("Added “{}” to the queue.", entry.track.name),
                false,
            );
        }
        self.refresh_transport();
    }

    fn queue_remove(&mut self, id: EntryId) {
        if self.queue.remove_upcoming(id) {
            self.refresh_queue_view();
            self.set_status(
                "Removed the upcoming recording. Playback was not interrupted.",
                false,
            );
            self.refresh_transport();
        }
    }

    fn queue_move_up(&mut self, id: EntryId) {
        self.queue_move(id, -1);
    }

    fn queue_move_down(&mut self, id: EntryId) {
        self.queue_move(id, 1);
    }

    fn queue_move(&mut self, id: EntryId, offset: isize) {
        if self.queue.move_upcoming(id, offset) {
            self.refresh_queue_view();
            self.set_status("Queue order updated. Playback was not interrupted.", false);
        }
    }

    fn queue_clear(&mut self) {
        if self.queue.clear_upcoming() {
            self.refresh_queue_view();
            self.set_status(
                "Cleared upcoming recordings. Playback was not interrupted.",
                false,
            );
            self.refresh_transport();
        }
    }

    fn refresh_queue_view(&mut self) {
        let current = self.queue.current().cloned();
        if let Some(entry) = current.as_ref() {
            self.queue_current_title.set_text(&entry.track.name);
            self.queue_current_artist
                .set_text(&entry.track.artist_line());
            self.queue_current_duration
                .set_text(&entry.track.duration_text());
        } else {
            self.queue_current_title.set_text("Nothing playing");
            if self.queue.is_empty() {
                self.queue_current_artist
                    .set_text("Add a recording to begin.");
            } else {
                self.queue_current_artist
                    .set_text("Pending queue. Press Play to start.");
            }
            self.queue_current_duration.set_text("");
        }

        while let Some(child) = self.queue_list.first_child() {
            self.queue_list.remove(&child);
        }
        let upcoming: Vec<QueueEntry> = self.queue.upcoming().cloned().collect();
        if upcoming.is_empty() {
            self.queue_stack.set_visible_child_name("empty");
        } else {
            let weak = self.self_weak.clone();
            for (index, entry) in upcoming.iter().enumerate() {
                let can_up = index > 0;
                let can_down = index + 1 < upcoming.len();
                self.queue_list
                    .append(&queue_row(entry, index + 1, can_up, can_down, &weak));
            }
            self.queue_list.unselect_all();
            self.queue_stack.set_visible_child_name("list");
        }
        let count = upcoming.len();
        self.queue_count.set_text(&format!("{count} up next"));
        self.queue_clear.set_sensitive(count > 0);
        self.update_now_playing_labels();
    }

    fn update_now_playing_labels(&self) {
        // Following another device: the bar shows its session, not ours.
        if let Some(snapshot) = self.playback_sync.mirrored() {
            self.add_playing.set_sensitive(false);
            match &snapshot.track {
                Some(track) => {
                    self.title_label.set_text(&track.title);
                    self.artist_label
                        .set_text(&format!("{} · Listening on {}", track.artist, snapshot.name));
                }
                None => {
                    self.title_label.set_text("Listening");
                    self.artist_label.set_text(&format!("Listening on {}", snapshot.name));
                }
            }
            return;
        }
        // Without a current recording the button opens no dialog, so it must
        // not look like one that does.
        self.add_playing
            .set_sensitive(self.queue.current().is_some());
        if let Some(entry) = self.queue.current() {
            self.title_label.set_text(&entry.track.name);
            self.artist_label.set_text(&entry.track.artist_line());
        } else if self.queue.is_empty() {
            self.title_label.set_text("Nothing playing");
            self.artist_label.set_text("Search to start listening");
        } else {
            self.title_label.set_text("Pending queue");
            self.artist_label.set_text("Press Play to start the queue");
        }
        if let Some(fullscreen) = self.lyrics_fullscreen.as_ref() {
            if let Some(entry) = self.queue.current() {
                fullscreen.title.set_text(&entry.track.name);
                fullscreen.artist.set_text(&entry.track.artist_line());
            } else if self.queue.is_empty() {
                fullscreen.title.set_text("Nothing playing");
                fullscreen.artist.set_text("Search to start listening");
            } else {
                fullscreen.title.set_text("Pending queue");
                fullscreen.artist.set_text("Press Play to start the queue");
            }
        }
    }

    fn handle_player_event(&mut self, event: PlayerEvent) {
        if self.closing {
            return;
        }
        let Some(player_id) = self.player.as_ref().map(Player::id) else {
            return;
        };
        if player_id != event.player_id {
            return;
        }
        match event.kind {
            PlayerEventKind::Playing => {
                if self.playback.on_playing() {
                    // A transfer whose track had to resolve can only seek once
                    // the stream is actually loaded. Keep sync_remote so the
                    // handoff seek does not claim the session back.
                    if let Some(position) = self.pending_transfer_seek.take() {
                        self.sync_remote = true;
                        self.seek_to_ms(position);
                        self.sync_remote = false;
                    }
                    self.set_play_icon(true);
                    self.refresh_transport();
                    self.set_status("Playing.", false);
                    self.tick_lyrics();
                } else {
                    if let Some(player) = self.player.as_ref() {
                        let _ = player.pause();
                    }
                    self.set_play_icon(false);
                    self.refresh_transport();
                    self.set_status("Paused.", false);
                }
            }
            PlayerEventKind::Eos => self.handle_eos(),
            PlayerEventKind::Error => {
                if self.playback.stream_loaded() || self.playback.is_preparing() {
                    // A local copy that will not play is a GStreamer problem. A
                    // network stream that never started means the Ember server
                    // refused it or could not be reached, so naming the plugins
                    // there would point at the wrong machine.
                    self.fail_playback(if self.cached_playback.is_some() {
                        "Playback failed. Check the GStreamer base/good/soup plugins and try another recording."
                    } else {
                        "Playback failed. The Ember server could not provide this recording; check the connection and try again."
                    });
                }
            }
        }
    }

    fn handle_eos(&mut self) {
        let position = self.player.as_ref().and_then(Player::position_ms);
        let duration = self
            .player
            .as_ref()
            .and_then(Player::duration_ms)
            .filter(|duration| *duration > 0)
            .or_else(|| self.queue.current().map(|entry| entry.track.duration_ms))
            .unwrap_or(0);
        if let Some(resume_ms) = self.playback.eos_seek_recovery(position, duration)
            && let Some(player) = self.player.as_ref()
            && player.seek_to_ms(resume_ms).is_ok()
        {
            // A scrub past the audio the file actually holds ends the
            // pipeline at once. Keep the recording playing from where it was
            // instead of treating the scrub as the end of the queue.
            self.show_progress(resume_ms, duration);
            self.tick_lyrics();
            self.set_status(
                "That part of the recording has no audio. Playback continued from where it was.",
                false,
            );
            return;
        }
        if !self.playback.eos_begin() {
            return;
        }
        if let Some(index) = self.queue.next_index()
            && self.queue.select_index(index).is_some() {
                self.refresh_queue_view();
                self.begin_current(true);
                return;
            }
        self.player = None;
        self.prepared = None;
        self.playback.finish();
        self.cancel_scrub();
        self.update_now_playing_labels();
        self.set_play_icon(false);
        self.refresh_transport();
        self.set_status(
            "Queue finished. Press Play to restart the selected recording.",
            false,
        );
    }

    fn set_volume(&mut self, volume: f64) {
        // While mirroring, the slider drives the active device's volume.
        // Its position is remembered locally so taking playback back resumes
        // at the level the user last saw.
        self.volume = volume.clamp(0.0, 100.0);
        if self.route_remote_transport("volume", json!(self.volume / 100.0)) {
            return;
        }
        // This is a slider position, not an amplitude: the player applies the
        // perceptual curve, and MPRIS reports the position unchanged.
        if let Some(player) = self.player.as_ref() {
            player.set_volume(self.volume / 100.0);
        }
        if let Some(mpris) = self.mpris.as_ref() {
            mpris.volume(self.volume / 100.0);
        }
    }

    fn set_compact_player(&self, compact: bool) {
        if self.compact.replace(compact) == compact {
            return;
        }
        self.volume_box.set_visible(!compact);
        self.progress_time.set_visible(!compact);
        self.now_playing
            .set_size_request(if compact { 280 } else { 380 }, -1);
    }

    fn show_progress_labels(&self, elapsed: u64, duration: u64) {
        let text = format!("{} / {}", format_time(elapsed), format_time(duration));
        self.progress_time.set_text(&text);
        if let Some(fullscreen) = self.lyrics_fullscreen.as_ref() {
            fullscreen.time_label.set_text(&text);
        }
    }

    /// Puts the progress bar and clock on a known playhead without seeking.
    /// Used right after a seek, where GStreamer's own position is briefly
    /// unknown while the flush prerolls.
    fn show_progress(&self, elapsed: u64, duration: u64) {
        self.show_progress_labels(elapsed, duration);
        let fraction = if duration > 0 {
            elapsed as f64 / duration as f64
        } else {
            0.0
        };
        self.progress_suppress.set(true);
        self.progress_scale.set_value(fraction * PROGRESS_MAX);
        self.progress_suppress.set(false);
        if let Some(mpris) = self.mpris.as_ref() {
            mpris.position(elapsed);
        }
    }

    fn current_progress_duration(&self) -> u64 {
        if let Some(snapshot) = self.playback_sync.mirrored() {
            return snapshot
                .track
                .as_ref()
                .and_then(|track| track.duration_ms)
                .unwrap_or(0);
        }
        let fallback = self
            .queue
            .current()
            .map(|entry| entry.track.duration_ms)
            .unwrap_or(0);
        self.player
            .as_ref()
            .and_then(Player::duration_ms)
            .filter(|duration| *duration > 0)
            .unwrap_or(fallback)
    }

    fn preview_scrub(&mut self, fraction: f64) {
        let mut duration = self.scrub.preview_duration();
        if duration == 0 {
            duration = self.current_progress_duration();
            self.scrub.set_preview_duration(duration);
        }
        let elapsed = seek_target(fraction, duration).unwrap_or(0);
        self.show_progress_labels(elapsed, duration);
    }

    fn begin_scrub_drag(&mut self, button: Option<u32>) {
        self.cancel_scrub_timer();
        let duration = self.current_progress_duration();
        self.scrub.begin_drag(button, duration);
    }

    fn end_scrub_drag(&mut self, button: Option<u32>) {
        if self.scrub.end_drag(button) {
            self.seek_to_progress(self.progress_scale.value() / PROGRESS_MAX);
        }
    }

    fn on_progress_value_changed(&mut self, fraction: f64) {
        match self.scrub.on_value_changed() {
            ScrubValueAction::PreviewOnly => self.preview_scrub(fraction),
            ScrubValueAction::ScheduleCommit => {
                self.preview_scrub(fraction);
                self.schedule_scrub_commit();
            }
        }
    }

    fn schedule_scrub_commit(&mut self) {
        self.cancel_scrub_timer();
        let weak = self.self_weak.clone();
        self.scrub_commit_source = Some(glib::timeout_add_local_once(
            Duration::from_millis(SCRUB_DEBOUNCE_MS),
            move || {
                let Some(app) = weak.upgrade() else {
                    return;
                };
                let mut ui = app.borrow_mut();
                ui.scrub_commit_source = None;
                ui.commit_scheduled_scrub();
            },
        ));
    }

    fn commit_scheduled_scrub(&mut self) {
        if self.closing {
            self.scrub.cancel();
            return;
        }
        if self.scrub.take_scheduled_commit() {
            self.seek_to_progress(self.progress_scale.value() / PROGRESS_MAX);
        }
    }

    fn cancel_scrub_timer(&mut self) {
        if let Some(source) = self.scrub_commit_source.take() {
            source.remove();
        }
    }

    fn cancel_scrub(&mut self) {
        self.cancel_scrub_timer();
        self.scrub.cancel();
    }

    fn refresh_progress(&self) {
        let position = self.player.as_ref().and_then(Player::position_ms);
        self.refresh_progress_with(position);
    }

    fn refresh_progress_with(&self, position: Option<u64>) {
        if self.scrub.holds_bar() {
            return;
        }
        // Mirroring another device: its playhead is the truth, ticking on
        // between heartbeat replies.
        if let Some(snapshot) = self.playback_sync.mirrored() {
            let duration = snapshot
                .track
                .as_ref()
                .and_then(|track| track.duration_ms)
                .unwrap_or(0);
            let elapsed = self
                .playback_sync
                .mirror_position(Instant::now())
                .unwrap_or(0)
                .min(duration.max(snapshot.position_ms));
            self.show_progress_labels(elapsed, duration);
            let fraction = if duration > 0 {
                elapsed as f64 / duration as f64
            } else {
                0.0
            };
            self.progress_suppress.set(true);
            self.progress_scale.set_value(fraction * PROGRESS_MAX);
            self.progress_suppress.set(false);
            // A remote seek is always meaningful: the bar drives the active
            // device even when this one holds no queue at all.
            self.progress_scale.set_sensitive(!self.closing);
            if let Some(mpris) = self.mpris.as_ref() {
                mpris.position(elapsed);
            }
            return;
        }
        let fallback_duration = self
            .queue
            .current()
            .map(|entry| entry.track.duration_ms)
            .unwrap_or(0);
        let duration = self
            .player
            .as_ref()
            .and_then(Player::duration_ms)
            .filter(|duration| *duration > 0)
            .unwrap_or(fallback_duration);
        let elapsed = bar_elapsed(
            position,
            self.progress_scale.value() / PROGRESS_MAX,
            duration,
        );
        self.show_progress(elapsed, duration);
        self.progress_scale.set_sensitive(
            !self.closing && self.player.is_some() && self.playback.stream_loaded() && duration > 0,
        );
    }

    fn tick_progress(&mut self) {
        // A flush seek is only proven by seeing the playhead where it was
        // sent; until then an end-of-stream may be the seek overshooting the
        // audio the stream actually holds.
        let position = self.player.as_ref().and_then(Player::position_ms);
        self.playback.settle_seek(position);
        self.refresh_progress_with(position);
    }

    fn tick_lastfm(&mut self) {
        if self.closing {
            return;
        }
        if let Some(url) = self.lastfm.take_connect_url() {
            if !url.starts_with("https://www.last.fm/api/auth/?") {
                self.lastfm
                    .set_error("Last.fm returned an unsafe authorization link.");
            } else if gtk4::gio::AppInfo::launch_default_for_uri(
                &url,
                None::<&gtk4::gio::AppLaunchContext>,
            )
            .is_err()
            {
                self.lastfm
                    .set_error("Could not open the Last.fm authorization page in a browser.");
            }
        }
        let Some(bridge) = self.bridge.as_ref() else {
            self.refresh_lastfm_label();
            return;
        };
        let entry = self.queue.current();
        let track = entry.map(|entry| entry.track.clone());
        let entry_id = entry.map(|entry| entry.id);
        let position = self
            .player
            .as_ref()
            .and_then(Player::position_ms)
            .unwrap_or(0);
        let duration = self
            .player
            .as_ref()
            .and_then(Player::duration_ms)
            .filter(|duration| *duration > 0)
            .or_else(|| track.as_ref().map(|track| track.duration_ms))
            .unwrap_or(0);
        self.lastfm.sample(
            track.as_ref(),
            entry_id,
            position,
            duration,
            self.playback.is_playing()
                && self.player.as_ref().is_some_and(Player::actually_playing),
            bridge,
        );
        self.refresh_lastfm_label();
    }

    /// Heartbeat and device discovery both run on the GTK main loop. The async
    /// helpers each send one request and never block a callback or the player.
    fn tick_playback_sync(&mut self) {
        if self.closing {
            return;
        }
        let now = Instant::now();
        if !self.playback_sync.devices_inflight && self.playback_sync.heartbeat_due(now) {
            self.send_playback_heartbeat();
        }
        if !self.playback_sync.inflight && self.playback_sync.devices_due(now) {
            self.refresh_devices(false);
        }
    }

    fn send_playback_heartbeat(&mut self) {
        let now = Instant::now();
        if self.playback_sync.devices_inflight || !self.playback_sync.heartbeat_due(now) {
            return;
        }
        self.playback_sync.begin_heartbeat(now);
        if !crate::playback_sync::configured() {
            self.playback_sync.finish_heartbeat(false, Instant::now());
            self.update_devices_button();
            return;
        }
        let track = self.queue.current().map(|entry| entry.track.clone());
        let position = self
            .player
            .as_ref()
            .and_then(Player::position_ms)
            .unwrap_or(0);
        let playing = self.playback.is_playing()
            && self.player.as_ref().is_some_and(Player::actually_playing);
        let volume = self.volume / 100.0;
        // Recovery, not a claim: a device producing audio without being the
        // active one says so, and the server takes the session back only
        // while the holder is idle. Transport presses never claim.
        let claim = self.playback_sync.claim_recovery(playing);
        let wait_seconds = self.playback_sync.wait_seconds();
        let body = crate::playback_sync::heartbeat_body(
            self.playback_sync.identity(),
            track.as_ref(),
            position,
            playing,
            volume,
            claim,
        );
        let weak = self.self_weak.clone();
        glib::MainContext::default().spawn_local(async move {
            let result = crate::playback_sync::heartbeat(&body, wait_seconds).await;
            let Some(app) = weak.upgrade() else {
                return;
            };
            let mut ui = app.borrow_mut();
            if ui.closing {
                return;
            }
            match result {
                Ok(value) => {
                    ui.playback_sync.finish_heartbeat(true, Instant::now());
                    if let Ok(heartbeat) = crate::playback_sync::parse_heartbeat(&value) {
                        let update = ui.playback_sync.observe_heartbeat(heartbeat);
                        if update.change == crate::playback_sync::ActiveChange::Lost {
                            // Transferring away silences this device, like
                            // Spotify pausing the source device.
                            ui.pause_from_sync();
                        }
                        for command in update.commands {
                            ui.apply_sync_command(command);
                        }
                        // The remote's volume is the one the slider shows.
                        if let Some(snapshot) = ui.playback_sync.mirrored() {
                            let percent = (snapshot.volume * 100.0).clamp(0.0, 100.0);
                            if ui.volume != percent {
                                ui.volume = percent;
                                let previous = ui.volume_suppress.replace(true);
                                ui.volume_scale.set_value(percent);
                                ui.volume_suppress.set(previous);
                            }
                        }
                        // A mirror may also have just ended: either way the
                        // bar re-renders from whatever session is current.
                        ui.refresh_transport();
                    }
                    ui.update_devices_button();
                }
                Err(_) => {
                    ui.playback_sync.finish_heartbeat(false, Instant::now());
                    ui.update_devices_button();
                }
            }
        });
    }

    fn refresh_devices(&mut self, opened: bool) {
        if self.closing || self.playback_sync.inflight || self.playback_sync.devices_inflight {
            return;
        }
        self.playback_sync.begin_devices(Instant::now());
        if !crate::playback_sync::configured() {
            self.playback_sync.finish_devices(false);
            self.update_devices_button();
            return;
        }
        let weak = self.self_weak.clone();
        glib::MainContext::default().spawn_local(async move {
            let result = crate::playback_sync::devices().await;
            let Some(app) = weak.upgrade() else {
                return;
            };
            let mut ui = app.borrow_mut();
            if ui.closing {
                return;
            }
            match result {
                Ok(value) => {
                    if let Ok(rows) = crate::playback_sync::parse_devices(&value) {
                        ui.playback_sync.set_devices(rows);
                    }
                    ui.playback_sync.finish_devices(true);
                    ui.update_devices_button();
                    if opened || ui.devices_popover.is_visible() {
                        ui.render_devices();
                    }
                }
                Err(_) => {
                    ui.playback_sync.finish_devices(false);
                    ui.update_devices_button();
                }
            }
        });
    }

    fn update_devices_button(&self) {
        self.devices_button.set_visible(
            self.playback_sync.reachable && self.playback_sync.has_other_devices(),
        );
    }

    fn render_devices(&self) {
        while let Some(child) = self.devices_list.first_child() {
            self.devices_list.remove(&child);
        }
        // This device comes first: tapping it is "listen here".
        let this_id = self.playback_sync.identity().id.clone();
        let mut rows: Vec<crate::playback_sync::DeviceRow> = self
            .playback_sync
            .devices
            .iter()
            .filter(|device| device.id == this_id)
            .cloned()
            .collect();
        rows.extend(self.playback_sync.other_devices().cloned());
        if rows.is_empty() {
            let empty = label("No other devices are online", "device-empty");
            empty.set_margin_top(8);
            empty.set_margin_bottom(8);
            empty.set_margin_start(10);
            empty.set_margin_end(10);
            self.devices_list.append(&empty);
            return;
        }
        for device in rows {
            let is_self = device.id == this_id;
            let button = gtk4::Button::new();
            button.add_css_class("device-row");
            button.set_child(Some(&crate::playback_sync::device_row_content(
                &device, is_self,
            )));
            button.set_sensitive(!device.active);
            let weak = self.self_weak.clone();
            let id = device.id.clone();
            button.connect_clicked(move |_| {
                if let Some(app) = weak.upgrade() {
                    app.borrow_mut().transfer_to(&id);
                }
            });
            self.devices_list.append(&button);
        }
    }

    /// The active device's id when this device is mirroring someone else's
    /// session: the target for remote transport commands and plays.
    fn remote_target(&self) -> Option<String> {
        self.playback_sync
            .mirrored()
            .map(|snapshot| snapshot.device_id.clone())
    }

    /// Sends one command to the active device. Failures surface in the status
    /// line; success needs no fanfare because the mirror shows the result.
    fn send_remote_command(&mut self, body: Value) {
        let weak = self.self_weak.clone();
        glib::MainContext::default().spawn_local(async move {
            let result = crate::playback_sync::send_command(&body).await;
            let Some(app) = weak.upgrade() else {
                return;
            };
            let mut ui = app.borrow_mut();
            if !ui.closing
                && let Err(message) = result
            {
                ui.set_status(&message, true);
            }
        });
    }

    /// A transport press while mirroring: command the active device and leave
    /// the local player alone. Returns false when this device plays locally
    /// (including while applying a sync command, which never routes back out).
    fn route_remote_transport(&mut self, action: &str, value: Value) -> bool {
        if self.sync_remote {
            return false;
        }
        let Some(target) = self.remote_target() else {
            return false;
        };
        let body = crate::playback_sync::command_body(action, &target, value);
        self.send_remote_command(body);
        true
    }

    fn transfer_to(&mut self, device_id: &str) {
        if self.closing {
            return;
        }
        let track_id = self.queue.current().map(|entry| entry.track.id.clone());
        self.devices_popover.popdown();
        let weak = self.self_weak.clone();
        let target = device_id.to_owned();
        let taking_here = device_id == self.playback_sync.identity().id;
        glib::MainContext::default().spawn_local(async move {
            let result = crate::playback_sync::transfer_to(&target, track_id.as_deref()).await;
            let Some(app) = weak.upgrade() else {
                return;
            };
            let mut ui = app.borrow_mut();
            if ui.closing {
                return;
            }
            match result {
                Ok(_) => {
                    if !taking_here {
                        // Transferring away silences the source, like
                        // Spotify pausing it.
                        ui.pause_from_sync();
                    } else {
                        // Taking the session here: stop mirroring at once
                        // instead of waiting for the next heartbeat.
                        ui.playback_sync.mark_transferred();
                    }
                    ui.refresh_devices(false);
                }
                Err(message) => {
                    ui.set_status(&format!("Could not transfer playback. {message}"), true)
                }
            }
        });
    }

    fn apply_sync_command(&mut self, command: crate::playback_sync::Command) {
        if self.closing {
            return;
        }
        self.sync_remote = true;
        {
            let mut transport = SyncTransport { app: self };
            crate::playback_sync::apply(&command, &mut transport);
        }
        self.sync_remote = false;
    }

    fn pause_from_sync(&mut self) {
        self.sync_remote = true;
        if self.playback.wants_play() {
            self.toggle_play();
        }
        self.sync_remote = false;
    }

    fn refresh_lastfm_label(&self) {
        let text = self.lastfm.status_text();
        if self.lastfm_label.text() != text {
            self.lastfm_label.set_text(&text);
        }
        if text.starts_with("Last.fm needs") {
            self.lastfm_label.add_css_class("error");
        } else {
            self.lastfm_label.remove_css_class("error");
        }
        let connected = self.lastfm.connected();
        let sensitive = !self.lastfm.busy();
        let update = |button: &gtk4::Button, visible: bool| {
            if button.is_visible() != visible {
                button.set_visible(visible);
            }
            if button.is_sensitive() != sensitive {
                button.set_sensitive(sensitive);
            }
        };
        update(&self.lastfm_connect, !connected);
        update(
            &self.lastfm_finish,
            !connected && self.lastfm.authorization_pending(),
        );
        update(&self.lastfm_disconnect, connected);
    }

    fn seek_to_progress(&mut self, fraction: f64) {
        self.lastfm.break_continuity();
        // Mirroring: the bar seeks the active device's playhead.
        if let Some(snapshot) = self.playback_sync.mirrored() {
            let duration = snapshot
                .track
                .as_ref()
                .and_then(|track| track.duration_ms)
                .unwrap_or(0);
            if let Some(target) = seek_target(fraction, duration) {
                self.route_remote_transport("seek", json!(target));
            } else {
                self.set_status("That recording has no known length to seek.", false);
            }
            self.refresh_progress();
            return;
        }
        let Some(player) = self.player.as_ref() else {
            self.set_status("Start playback before seeking.", false);
            self.refresh_progress();
            return;
        };
        if !self.playback.stream_loaded() {
            self.set_status("Start playback before seeking.", false);
            self.refresh_progress();
            return;
        }
        let fallback = self
            .queue
            .current()
            .map(|entry| entry.track.duration_ms)
            .unwrap_or(0);
        let duration = player
            .duration_ms()
            .filter(|duration| *duration > 0)
            .unwrap_or(fallback);
        let Some(target) = seek_target(fraction, duration) else {
            return;
        };
        match self.seek_player(target) {
            Ok(()) => {
                // Land the bar on the target. GStreamer reports no position
                // while the seek prerolls, so refreshing here would snap the
                // bar back to the start and look like the song restarted.
                self.show_progress(target, duration);
                self.sync_lyrics_to(target);
            }
            Err(message) => {
                self.set_status(&message, true);
                self.refresh_progress();
            }
        }
    }

    fn navigate(&mut self, page: &str) {
        if self.panel_open.get() {
            self.close_side_panel();
        }
        self.main_stack.set_visible_child_name(page);
        crate::library::LibraryPane::set_home_visible(&self.library, page == "home");
        self.sync_nav();
        if page == "search" {
            self.search_entry.grab_focus();
        }
        if page == "library" {
            crate::library::LibraryPane::request(
                &self.library,
                serde_json::json!({"operation":"refresh"}),
            );
        }
    }

    fn open_playlist(&mut self, id: &str) {
        if self.panel_open.get() {
            self.close_side_panel();
        }
        self.main_stack.set_visible_child_name("library");
        crate::library::LibraryPane::set_home_visible(&self.library, false);
        self.sync_nav();
        crate::library::LibraryPane::load(&self.library, id);
    }

    fn sync_nav(&self) {
        let page = self
            .main_stack
            .visible_child_name()
            .map(|name| name.to_string())
            .unwrap_or_else(|| "home".to_owned());
        let queue_open = self.panel_open.get()
            && self.side_stack.visible_child_name().as_deref() == Some("queue");
        let lyrics_open = self.panel_open.get()
            && self.side_stack.visible_child_name().as_deref() == Some("lyrics");
        set_active(&self.nav_library, page == "library" && !queue_open);
        set_active(&self.nav_home, page == "home" && !queue_open);
        set_active(&self.nav_search, page == "search" && !queue_open);
        set_active(&self.queue_toggle, queue_open);
        set_active(&self.lyrics_toggle, lyrics_open);
    }

    fn set_play_icon(&self, playing: bool) {
        self.play_icon.set_icon_name(Some(if playing {
            "media-playback-pause-symbolic"
        } else {
            "media-playback-start-symbolic"
        }));
        self.play_button
            .set_tooltip_text(Some(if playing { "Pause" } else { "Play" }));
        set_accessible_label(&self.play_button, if playing { "Pause" } else { "Play" });
    }

    fn refresh_transport(&self) {
        // Mirroring another device: the transport controls it.
        if let Some(snapshot) = self.playback_sync.mirrored() {
            let remote = !self.closing && self.bridge.is_some();
            self.play_button.set_sensitive(remote);
            self.previous_button.set_sensitive(remote);
            self.next_button.set_sensitive(remote);
            self.stop_button.set_sensitive(false);
            self.set_play_icon(snapshot.playing);
            self.queue_clear
                .set_sensitive(self.queue.upcoming_count() > 0);
            self.update_now_playing_labels();
            self.refresh_progress();
            self.refresh_fullscreen_transport();
            return;
        }
        let has_selection = self.queue.current().is_some() || !self.queue.is_empty();
        self.play_button.set_sensitive(
            !self.closing && self.bridge.is_some() && self.player_ready && has_selection,
        );
        self.stop_button.set_sensitive(self.playback.can_stop());
        self.previous_button
            .set_sensitive(has_selection && !self.closing);
        self.next_button
            .set_sensitive(self.queue.next_index().is_some() && !self.closing);

        let show_pause = self.playback.wants_play()
            && (self.playback.is_playing()
                || self.playback.is_preparing()
                || self.playback.stream_loaded());
        self.set_play_icon(show_pause);

        self.queue_clear
            .set_sensitive(self.queue.upcoming_count() > 0);
        self.update_now_playing_labels();
        self.refresh_progress();
        self.refresh_fullscreen_transport();
        self.sync_mpris();
    }

    fn sync_mpris(&self) {
        let Some(mpris) = self.mpris.as_ref() else {
            return;
        };
        // Mirroring another device: the desktop's media widget shows the
        // remote session, and its keys route there like every other control.
        if let Some(snapshot) = self.playback_sync.mirrored() {
            let track = snapshot.track.as_ref().map(|summary| {
                let artists = if summary.artist.is_empty() {
                    Vec::new()
                } else {
                    vec![summary.artist.clone()]
                };
                MprisTrack {
                    id: summary.id.clone(),
                    title: summary.title.clone(),
                    artists,
                    album: String::new(),
                    duration_ms: summary.duration_ms.unwrap_or(0),
                    artwork_url: None,
                }
            });
            let duration_ms = track.as_ref().map(|track| track.duration_ms).unwrap_or(0);
            let position_ms = self
                .playback_sync
                .mirror_position(Instant::now())
                .unwrap_or(0)
                .min(duration_ms);
            let remote = !self.closing && self.bridge.is_some();
            mpris.update(MprisState {
                track,
                playback: if snapshot.playing {
                    MprisPlayback::Playing
                } else {
                    MprisPlayback::Paused
                },
                position_ms,
                volume: snapshot.volume,
                can_play: remote,
                can_pause: remote,
                can_go_next: remote,
                can_go_previous: remote,
                can_seek: remote,
            });
            return;
        }
        let current = self.queue.current();
        let has_selection = current.is_some() || !self.queue.is_empty();
        let track = current.map(|entry| {
            let duration_ms = self
                .player
                .as_ref()
                .and_then(Player::duration_ms)
                .filter(|duration| *duration > 0)
                .unwrap_or(entry.track.duration_ms);
            MprisTrack {
                id: entry.track.id.clone(),
                title: entry.track.name.clone(),
                artists: entry.track.artists.clone(),
                album: entry.track.album.clone(),
                duration_ms,
                artwork_url: entry.track.artwork_url.clone(),
            }
        });
        let duration_ms = track.as_ref().map(|track| track.duration_ms).unwrap_or(0);
        let position_ms = self
            .player
            .as_ref()
            .and_then(Player::position_ms)
            .unwrap_or(0)
            .min(duration_ms);
        let playback = if self.playback.wants_play() {
            MprisPlayback::Playing
        } else if self.playback.stream_loaded() {
            MprisPlayback::Paused
        } else {
            MprisPlayback::Stopped
        };
        mpris.update(MprisState {
            track,
            playback,
            position_ms,
            volume: self.volume / 100.0,
            can_play: !self.closing && self.bridge.is_some() && self.player_ready && has_selection,
            can_pause: self.playback.wants_play() || self.playback.stream_loaded(),
            can_go_next: self.queue.next_index().is_some() && !self.closing,
            can_go_previous: has_selection && !self.closing,
            can_seek: self.player.is_some() && self.playback.stream_loaded() && duration_ms > 0,
        });
    }

    fn handle_mpris(&mut self, command: MprisCommand) {
        if self.closing {
            return;
        }
        match command {
            MprisCommand::Play => {
                let already_running = self.playback.wants_play()
                    && (self.playback.loading() || self.playback.stream_loaded());
                if !already_running {
                    self.toggle_play();
                }
            }
            MprisCommand::Pause => {
                if self.playback.wants_play() {
                    self.toggle_play();
                }
            }
            MprisCommand::PlayPause => self.toggle_play(),
            MprisCommand::Stop => self.stop_playback(),
            MprisCommand::Next => self.next_track(),
            MprisCommand::Previous => self.previous_track(),
            MprisCommand::SeekBy(offset) => {
                let position = self
                    .player
                    .as_ref()
                    .and_then(Player::position_ms)
                    .unwrap_or(0) as i64;
                let target = if offset >= 0 {
                    position.saturating_add(offset / 1_000)
                } else {
                    let delta = offset.unsigned_abs().min(i64::MAX as u64) as i64;
                    position.saturating_sub(delta / 1_000)
                };
                self.seek_to_ms(target.max(0) as u64);
            }
            MprisCommand::SetPosition(position_ms) => self.seek_to_ms(position_ms),
            MprisCommand::SetVolume(volume) => {
                let percent = (volume * 100.0).clamp(0.0, 100.0);
                let previous = self.volume_suppress.replace(true);
                self.volume_scale.set_value(percent);
                self.volume_suppress.set(previous);
                self.set_volume(percent);
            }
            MprisCommand::Raise => self.window.present(),
            MprisCommand::Quit => self.window.close(),
        }
    }

    fn seek_to_ms(&mut self, requested_ms: u64) {
        if self.closing {
            return;
        }
        self.cancel_scrub();
        if self.route_remote_transport("seek", json!(requested_ms.min(MAX_POSITION_MS))) {
            return;
        }
        let Some(player) = self.player.as_ref() else {
            self.set_status("Start playback before seeking.", false);
            return;
        };
        if !self.playback.stream_loaded() {
            self.set_status("Start playback before seeking.", false);
            return;
        }
        let fallback = self
            .queue
            .current()
            .map(|entry| entry.track.duration_ms)
            .unwrap_or(0);
        let duration = player
            .duration_ms()
            .filter(|duration| *duration > 0)
            .unwrap_or(fallback);
        if duration == 0 {
            return;
        }
        let target = requested_ms.min(duration.saturating_sub(100));
        let result = self.seek_player(target);
        match result {
            Ok(()) => {
                self.lastfm.break_continuity();
                if let Some(mpris) = self.mpris.as_ref() {
                    mpris.seeked(target);
                }
                self.sync_lyrics_to(target);
                self.show_progress(target, duration);
            }
            Err(message) => self.set_status(&message, true),
        }
    }

    fn set_status(&mut self, text: &str, error: bool) {
        self.notice.show(text, error);
    }

    /// Native notifications are for things the listener cannot see because
    /// Ember is not the focused window. Everything else stays in-app.
    fn notify_background(&self, title: &str, body: &str) {
        if self.closing || self.window.is_active() {
            return;
        }
        let Some(application) = self.window.application() else {
            return;
        };
        let notification = gtk4::gio::Notification::new(title);
        notification.set_body(Some(body));
        application.send_notification(None, &notification);
    }

    fn notify_sync_failure(&self) {
        self.notify_background(
            "Library sync failed",
            "Playlists could not refresh. Ember will retry shortly.",
        );
    }

    fn set_loading_status(&mut self, text: &str) {
        self.notice.show_progress(text);
    }

    fn show_queue_panel(&mut self) {
        self.cancel_lyrics_scroll();
        self.refresh_queue_view();
        self.side_title.set_text("Queue");
        self.side_fullscreen.set_visible(false);
        self.side_stack.set_visible_child_name("queue");
        self.side_panel.set_reveal_child(true);
        self.panel_open.set(true);
        self.sync_nav();
    }

    fn show_lyrics_panel(&mut self) {
        self.side_title.set_text("Lyrics");
        self.side_fullscreen.set_visible(true);
        self.side_stack.set_visible_child_name("lyrics");
        self.side_panel.set_reveal_child(true);
        self.panel_open.set(true);
        self.sync_nav();
        self.suppress_lyrics_scroll_for(Duration::from_millis(180));
        self.update_lyrics_highlight_from_player();
        if self.lyrics_lines.first_child().is_some() {
            fade_in(&self.lyrics_lines, crate::motion::STATE);
        }
        if self.lyrics_following {
            self.schedule_lyrics_scroll();
        }
    }

    fn open_lyrics_fullscreen(&mut self) {
        if self.closing {
            return;
        }
        if let Some(fullscreen) = self.lyrics_fullscreen.as_ref() {
            fullscreen.window.present();
            return;
        }

        let fullscreen = build_fullscreen_lyrics();
        fullscreen.window.set_transient_for(Some(&self.window));
        let weak = self.self_weak.clone();
        fullscreen.exit.connect_clicked(move |_| {
            if let Some(app) = weak.upgrade() {
                app.borrow_mut().close_lyrics_fullscreen();
            }
        });
        let weak = self.self_weak.clone();
        fullscreen.retry.connect_clicked(move |_| {
            if let Some(app) = weak.upgrade() {
                app.borrow_mut().retry_lyrics();
            }
        });
        let weak = self.self_weak.clone();
        fullscreen.follow.connect_clicked(move |_| {
            if let Some(app) = weak.upgrade() {
                app.borrow_mut().resume_fullscreen_following();
            }
        });
        let weak = self.self_weak.clone();
        fullscreen.play_button.connect_clicked(move |_| {
            if let Some(app) = weak.upgrade() {
                app.borrow_mut().toggle_play();
            }
        });
        let weak = self.self_weak.clone();
        fullscreen.previous_button.connect_clicked(move |_| {
            if let Some(app) = weak.upgrade() {
                app.borrow_mut().previous_track();
            }
        });
        let weak = self.self_weak.clone();
        fullscreen.next_button.connect_clicked(move |_| {
            if let Some(app) = weak.upgrade() {
                app.borrow_mut().next_track();
            }
        });

        let keys = gtk4::EventControllerKey::new();
        let weak = self.self_weak.clone();
        keys.connect_key_pressed(move |_, key, _, _| {
            if key == gdk::Key::Escape {
                if let Some(app) = weak.upgrade() {
                    app.borrow_mut().close_lyrics_fullscreen();
                }
                glib::Propagation::Stop
            } else {
                glib::Propagation::Proceed
            }
        });
        fullscreen.window.add_controller(keys);

        let weak = self.self_weak.clone();
        fullscreen.window.connect_close_request(move |_| {
            if let Some(app) = weak.upgrade()
                && let Ok(mut app) = app.try_borrow_mut() {
                    if let Some(fullscreen) = app.lyrics_fullscreen.as_mut() {
                        fullscreen.cancel_backdrop_drift();
                    }
                    app.lyrics_fullscreen = None;
                }
            glib::Propagation::Proceed
        });

        self.lyrics_fullscreen = Some(fullscreen);
        let suppress = Rc::clone(
            &self
                .lyrics_fullscreen
                .as_ref()
                .expect("fullscreen was just installed")
                .suppress_scroll,
        );
        let weak = self.self_weak.clone();
        if let Some(fullscreen) = self.lyrics_fullscreen.as_ref() {
            fullscreen
                .scroll
                .vadjustment()
                .connect_value_changed(move |_| {
                    if suppress.get() {
                        return;
                    }
                    let Some(app) = weak.upgrade() else {
                        return;
                    };
                    let Ok(mut app) = app.try_borrow_mut() else {
                        return;
                    };
                    let synced = app
                        .lyrics_data
                        .as_ref()
                        .is_some_and(|data| data.kind == LyricsKind::Synced);
                    if let Some(fullscreen) = app.lyrics_fullscreen.as_mut()
                        && fullscreen.following {
                            fullscreen.cancel_scroll();
                            fullscreen.following = false;
                            fullscreen.follow.set_visible(synced);
                        }
                });
        }
        self.refresh_fullscreen_metadata();
        self.refresh_fullscreen_backdrop();
        self.show_fullscreen_state();
        self.refresh_fullscreen_transport();
        self.update_lyrics_highlight_from_player();
        if self
            .lyrics_fullscreen
            .as_ref()
            .is_some_and(|fullscreen| fullscreen.following)
        {
            self.schedule_fullscreen_scroll();
        }
        if let Some(fullscreen) = self.lyrics_fullscreen.as_ref() {
            fullscreen.window.present();
            fullscreen.window.fullscreen();
            fade_in(&fullscreen.content, crate::motion::IMMERSIVE);
        }
    }

    fn close_lyrics_fullscreen(&mut self) {
        let Some(mut fullscreen) = self.lyrics_fullscreen.take() else {
            return;
        };
        fullscreen.cancel_scroll();
        fullscreen.cancel_backdrop_drift();
        fullscreen.window.close();
        if let Some(display) = gdk::Display::default() {
            gtk4::style_context_remove_provider_for_display(&display, &fullscreen.tint_provider);
        }
        self.window.present();
    }

    fn refresh_fullscreen_metadata(&self) {
        let Some(fullscreen) = self.lyrics_fullscreen.as_ref() else {
            return;
        };
        if let Some(entry) = self.queue.current() {
            fullscreen.title.set_text(&entry.track.name);
            fullscreen.artist.set_text(&entry.track.artist_line());
        } else if self.queue.is_empty() {
            fullscreen.title.set_text("Nothing playing");
            fullscreen.artist.set_text("Search to start listening");
        } else {
            fullscreen.title.set_text("Pending queue");
            fullscreen.artist.set_text("Press Play to start the queue");
        }
    }

    fn refresh_fullscreen_backdrop(&mut self) {
        let url = self
            .queue
            .current()
            .and_then(|entry| entry.track.artwork_url.clone());
        let loader = Rc::clone(&self.artwork_loader);
        let Some(fullscreen) = self.lyrics_fullscreen.as_mut() else {
            return;
        };
        fullscreen.tint_provider.load_from_string("");
        fullscreen.tint_layer.set_opacity(0.0);
        fullscreen.backdrop.clear();
        fullscreen.cancel_backdrop_drift();
        let Some(url) = url else {
            return;
        };
        if animations_enabled() {
            let picture = fullscreen.backdrop_picture.clone();
            let started = Instant::now();
            fullscreen.backdrop_drift = Some(glib::timeout_add_local(
                Duration::from_millis(100),
                move || {
                    picture.set_opacity(crate::motion::drift_opacity(started.elapsed(), true));
                    glib::ControlFlow::Continue
                },
            ));
        }
        let provider = fullscreen.tint_provider.clone();
        let layer = fullscreen.tint_layer.clone();
        let slot = ArtworkSlot::with_tint(
            &fullscreen.backdrop_picture,
            Rc::new(move |tint| {
                provider.load_from_string(&crate::tint::immersive_css(&tint));
                fade_in(&layer, crate::motion::TINT);
            }),
        );
        ArtworkLoader::request(&loader, &url, slot.clone());
        fullscreen.backdrop = slot;
    }

    fn refresh_fullscreen_transport(&self) {
        let Some(fullscreen) = self.lyrics_fullscreen.as_ref() else {
            return;
        };
        let has_selection = self.queue.current().is_some() || !self.queue.is_empty();
        fullscreen.play_button.set_sensitive(
            !self.closing && self.bridge.is_some() && self.player_ready && has_selection,
        );
        fullscreen
            .previous_button
            .set_sensitive(has_selection && !self.closing);
        fullscreen
            .next_button
            .set_sensitive(self.queue.next_index().is_some() && !self.closing);
        let show_pause = self.playback.wants_play()
            && (self.playback.is_playing()
                || self.playback.is_preparing()
                || self.playback.stream_loaded());
        fullscreen.play_icon.set_icon_name(Some(if show_pause {
            "media-playback-pause-symbolic"
        } else {
            "media-playback-start-symbolic"
        }));
        set_accessible_label(
            &fullscreen.play_button,
            if show_pause { "Pause" } else { "Play" },
        );
    }

    fn show_fullscreen_loading(&mut self) {
        let Some(fullscreen) = self.lyrics_fullscreen.as_mut() else {
            return;
        };
        fullscreen.active = None;
        fullscreen.following = true;
        fullscreen.follow.set_visible(false);
        fullscreen.attribution.set_visible(false);
        fullscreen.clear_rows();
        fullscreen.retry.set_visible(false);
        fullscreen.spinner.start();
        fullscreen.stack.set_visible_child_name("loading");
    }

    fn show_fullscreen_message(&mut self, message: &str, retry: bool) {
        let Some(fullscreen) = self.lyrics_fullscreen.as_mut() else {
            return;
        };
        fullscreen.active = None;
        fullscreen.following = false;
        fullscreen.follow.set_visible(false);
        fullscreen.attribution.set_visible(false);
        fullscreen.clear_rows();
        fullscreen.spinner.stop();
        fullscreen.message.set_text(message);
        fullscreen.retry.set_visible(retry);
        fullscreen.stack.set_visible_child_name("message");
    }

    fn show_fullscreen_state(&mut self) {
        if self.lyrics_loading {
            self.show_fullscreen_loading();
            return;
        }
        let Some(data) = self.lyrics_data.as_ref().map(Rc::clone) else {
            let message = self.lyrics_message.text();
            self.show_fullscreen_message(&message, self.lyrics_retry.is_visible());
            return;
        };
        let weak = self.self_weak.clone();
        let Some(fullscreen) = self.lyrics_fullscreen.as_mut() else {
            return;
        };
        fullscreen.spinner.stop();
        fullscreen.active = None;
        fullscreen.attribution.set_text(data.attribution());
        fullscreen.attribution.set_visible(true);
        fullscreen.follow.set_visible(false);
        match data.kind {
            LyricsKind::Synced => {
                fullscreen.following = true;
                build_fullscreen_lyric_rows(fullscreen, &data, &weak);
                fullscreen.stack.set_visible_child_name("lines");
            }
            LyricsKind::Plain => {
                fullscreen.following = false;
                build_fullscreen_lyric_rows(fullscreen, &data, &weak);
                fullscreen.stack.set_visible_child_name("lines");
            }
            LyricsKind::Instrumental => {
                fullscreen.following = false;
                fullscreen.clear_rows();
                fullscreen.message.set_text(
                    data.message
                        .as_deref()
                        .unwrap_or("LRCLIB marks this recording as instrumental."),
                );
                fullscreen.retry.set_visible(false);
                fullscreen.stack.set_visible_child_name("message");
            }
            LyricsKind::Missing => {
                fullscreen.following = false;
                fullscreen.clear_rows();
                fullscreen.message.set_text(
                    data.message
                        .as_deref()
                        .unwrap_or("LRCLIB has no lyrics for this recording."),
                );
                fullscreen.retry.set_visible(true);
                fullscreen.stack.set_visible_child_name("message");
            }
        }
        self.update_lyrics_highlight_from_player();
        if data.kind == LyricsKind::Synced {
            self.schedule_fullscreen_scroll();
        }
    }

    fn resume_fullscreen_following(&mut self) {
        let Some(fullscreen) = self.lyrics_fullscreen.as_mut() else {
            return;
        };
        fullscreen.following = true;
        fullscreen.follow.set_visible(false);
        self.update_lyrics_highlight_from_player();
        self.scroll_fullscreen_to_active();
    }

    fn update_fullscreen_highlight(&mut self, position: u64) {
        let Some(data) = self.lyrics_data.as_ref().map(Rc::clone) else {
            return;
        };
        if data.kind != LyricsKind::Synced {
            return;
        }
        let active = data.active_index(position);
        let Some(fullscreen) = self.lyrics_fullscreen.as_mut() else {
            return;
        };
        let changed = fullscreen.set_active(&data, active, position);
        if changed && active.is_some() && fullscreen.following {
            self.schedule_fullscreen_scroll();
        }
    }

    fn schedule_fullscreen_scroll(&mut self) {
        let weak = self.self_weak.clone();
        glib::idle_add_local_once(move || {
            if let Some(app) = weak.upgrade() {
                app.borrow_mut().scroll_fullscreen_to_active();
            }
        });
    }

    fn scroll_fullscreen_to_active(&mut self) {
        let Some(fullscreen) = self.lyrics_fullscreen.as_mut() else {
            return;
        };
        let Some(index) = fullscreen.active else {
            return;
        };
        let Some(widget) = fullscreen.line_widgets.get(index) else {
            return;
        };
        let Some(bounds) = widget.compute_bounds(&fullscreen.lines) else {
            return;
        };
        let adjustment = fullscreen.scroll.vadjustment();
        let center = f64::from(bounds.y()) + f64::from(bounds.height()) / 2.0;
        let page = adjustment.page_size();
        let lower = adjustment.lower();
        let upper = (adjustment.upper() - page).max(lower);
        let target = (center - page / 2.0).clamp(lower, upper);
        fullscreen.cancel_scroll();
        if !animations_enabled() {
            let previous = fullscreen.suppress_scroll.replace(true);
            adjustment.set_value(target);
            fullscreen.suppress_scroll.set(previous);
            return;
        }
        let from = adjustment.value();
        let started = Instant::now();
        let weak = self.self_weak.clone();
        fullscreen.scroll_animation = Some(glib::timeout_add_local(
            Duration::from_millis(16),
            move || {
                let Some(app) = weak.upgrade() else {
                    return glib::ControlFlow::Break;
                };
                let Ok(mut app) = app.try_borrow_mut() else {
                    return glib::ControlFlow::Break;
                };
                if app.closing {
                    if let Some(fullscreen) = app.lyrics_fullscreen.as_mut() {
                        fullscreen.scroll_animation = None;
                    }
                    return glib::ControlFlow::Break;
                }
                let Some(fullscreen) = app.lyrics_fullscreen.as_mut() else {
                    return glib::ControlFlow::Break;
                };
                if !fullscreen.following {
                    fullscreen.scroll_animation = None;
                    return glib::ControlFlow::Break;
                }
                let eased = crate::motion::eased_progress(
                    started.elapsed(),
                    crate::motion::FULLSCREEN_FOLLOW,
                    true,
                );
                let previous = fullscreen.suppress_scroll.replace(true);
                adjustment.set_value(from + (target - from) * eased);
                fullscreen.suppress_scroll.set(previous);
                if eased >= 1.0 {
                    fullscreen.scroll_animation = None;
                    glib::ControlFlow::Break
                } else {
                    glib::ControlFlow::Continue
                }
            },
        ));
    }

    fn close_side_panel(&mut self) {
        self.cancel_lyrics_scroll();
        self.side_panel.set_reveal_child(false);
        self.panel_open.set(false);
        self.sync_nav();
    }

    fn toggle_panel(&mut self, name: &str) {
        let same = self.panel_open.get()
            && self.side_stack.visible_child_name().as_deref() == Some(name);
        if same {
            self.close_side_panel();
        } else if name == "queue" {
            self.show_queue_panel();
        } else {
            self.show_lyrics_panel();
        }
    }

    fn request_lyrics(&mut self, track: &Track) {
        self.cancel_lyrics_scroll();
        if self.closing {
            return;
        }
        self.lyrics_track_id = Some(track.id.clone());
        self.lyrics_seq = 0;
        self.lyrics_data = None;
        self.lyrics_loading = true;
        self.lyrics_following = true;
        self.lyrics_active = None;
        self.lyrics_follow.set_visible(false);
        self.lyrics_attribution.set_visible(false);
        self.clear_lyric_rows();
        self.show_lyrics_loading();
        self.show_fullscreen_loading();
        self.refresh_fullscreen_metadata();
        self.refresh_fullscreen_backdrop();
        let Some(bridge) = self.bridge.as_ref() else {
            self.lyrics_failed(BRIDGE_NOT_CONFIGURED);
            return;
        };
        bridge.cancel_lyrics();
        match bridge.submit_lyrics(track) {
            Ok(seq) => self.lyrics_seq = seq,
            Err(error) => self.lyrics_failed(error.message()),
        }
    }

    fn handle_lyrics(&mut self, data: LyricsData) {
        if self.closing {
            return;
        }
        if self.lyrics_track_id.as_deref() != Some(data.track_id.as_str())
            || self.queue.current().map(|entry| entry.track.id.as_str())
                != Some(data.track_id.as_str())
        {
            return;
        }
        self.lyrics_loading = false;
        self.lyrics_attribution.set_text(data.attribution());
        self.lyrics_attribution.set_visible(true);
        self.lyrics_active = None;
        self.lyrics_fill = None;
        let data = Rc::new(data);
        self.lyrics_data = Some(Rc::clone(&data));
        self.suppress_lyrics_scroll_for(Duration::from_millis(180));
        match data.kind {
            LyricsKind::Synced => {
                self.lyrics_following = true;
                self.lyrics_follow.set_visible(false);
                self.build_lyric_rows(&data);
                self.lyrics_stack.set_visible_child_name("lines");
                self.update_lyrics_highlight_from_player();
                self.schedule_lyrics_scroll();
            }
            LyricsKind::Plain => {
                self.lyrics_following = false;
                self.lyrics_follow.set_visible(false);
                self.build_lyric_rows(&data);
                self.lyrics_stack.set_visible_child_name("lines");
                self.lyrics_retry.set_visible(false);
            }
            LyricsKind::Instrumental => {
                self.lyrics_following = false;
                self.lyrics_follow.set_visible(false);
                self.lyrics_message.set_text(
                    data.message
                        .as_deref()
                        .unwrap_or("LRCLIB marks this recording as instrumental."),
                );
                self.lyrics_retry.set_visible(false);
                self.lyrics_stack.set_visible_child_name("message");
            }
            LyricsKind::Missing => {
                self.lyrics_following = false;
                self.lyrics_follow.set_visible(false);
                self.lyrics_message.set_text(
                    data.message
                        .as_deref()
                        .unwrap_or("LRCLIB has no lyrics for this recording."),
                );
                self.lyrics_retry.set_visible(true);
                self.lyrics_stack.set_visible_child_name("message");
            }
        }
        if self.lyrics_loading {
            self.lyrics_spinner.start();
        } else {
            self.lyrics_spinner.stop();
        }
        self.show_fullscreen_state();
    }

    fn lyrics_failed(&mut self, message: &str) {
        if self.closing {
            return;
        }
        self.lyrics_loading = false;
        self.lyrics_data = None;
        self.lyrics_active = None;
        self.lyrics_following = false;
        self.lyrics_follow.set_visible(false);
        self.lyrics_attribution.set_visible(false);
        self.lyrics_spinner.stop();
        self.clear_lyric_rows();
        self.lyrics_message
            .set_text(&format!("Lyrics unavailable. {message}"));
        self.lyrics_retry.set_visible(true);
        self.lyrics_stack.set_visible_child_name("message");
        self.show_fullscreen_message(&format!("Lyrics unavailable. {message}"), true);
    }

    fn show_lyrics_idle(&mut self) {
        self.lyrics_loading = false;
        self.lyrics_data = None;
        self.lyrics_track_id = None;
        self.lyrics_active = None;
        self.lyrics_following = false;
        self.lyrics_follow.set_visible(false);
        self.lyrics_attribution.set_visible(false);
        self.lyrics_spinner.stop();
        self.clear_lyric_rows();
        self.lyrics_message
            .set_text("Select a recording to see its lyrics.");
        self.lyrics_retry.set_visible(false);
        self.lyrics_stack.set_visible_child_name("message");
        self.show_fullscreen_message("Select a recording to see its lyrics.", false);
    }

    fn show_lyrics_loading(&mut self) {
        self.lyrics_message.set_text("Looking up lyrics on LRCLIB…");
        self.lyrics_retry.set_visible(false);
        self.lyrics_attribution.set_visible(false);
        self.lyrics_follow.set_visible(false);
        self.lyrics_spinner.start();
        self.lyrics_stack.set_visible_child_name("loading");
    }

    fn retry_lyrics(&mut self) {
        let Some(track) = self.queue.current().map(|entry| entry.track.clone()) else {
            self.show_lyrics_idle();
            return;
        };
        self.request_lyrics(&track);
    }

    fn build_lyric_rows(&mut self, data: &LyricsData) {
        self.clear_lyric_rows();
        let timed = data.kind == LyricsKind::Synced;
        for (index, line) in data.lines.iter().enumerate() {
            if timed {
                let button = gtk4::Button::new();
                button.add_css_class("lyric-line");
                button.set_hexpand(true);
                button.set_can_focus(true);
                set_accessible_label(&button, &format!("Seek to {}", line.text));
                let text = lyric_label(&line.text, "lyric-text");
                button.set_child(Some(&text));
                let weak = self.self_weak.clone();
                button.connect_clicked(move |_| {
                    if let Some(app) = weak.upgrade() {
                        app.borrow_mut().seek_to_lyric(index);
                    }
                });
                self.lyrics_lines.append(&button);
                self.lyrics_line_widgets.push(button.upcast());
                self.lyrics_line_labels.push(text);
            } else {
                let text = lyric_label(&line.text, "lyric-plain");
                self.lyrics_lines.append(&text);
                self.lyrics_line_widgets.push(text.clone().upcast());
                self.lyrics_line_labels.push(text);
            }
        }
        self.lyrics_lines.set_opacity(1.0);
    }

    fn clear_lyric_rows(&mut self) {
        self.cancel_lyrics_scroll();
        while let Some(child) = self.lyrics_lines.first_child() {
            self.lyrics_lines.remove(&child);
        }
        self.lyrics_line_widgets.clear();
        self.lyrics_line_labels.clear();
        self.lyrics_fill = None;
        self.lyrics_past = 0;
    }

    fn update_lyrics_highlight_from_player(&mut self) {
        let Some(position) = self.player.as_ref().and_then(Player::position_ms) else {
            return;
        };
        self.update_lyrics_highlight(position);
        self.paint_lyrics_fill(position);
    }

    fn tick_lyrics(&mut self) {
        let Some(position) = self.player.as_ref().and_then(Player::position_ms) else {
            return;
        };
        self.sync_lyrics_to(position);
    }

    fn sync_lyrics_to(&mut self, position: u64) {
        if self.closing || (!self.panel_open.get() && self.lyrics_fullscreen.is_none()) {
            return;
        }
        if !self
            .lyrics_data
            .as_ref()
            .is_some_and(|data| data.kind == LyricsKind::Synced)
        {
            return;
        }
        self.update_lyrics_highlight(position);
        self.update_fullscreen_highlight(position);
        self.paint_lyrics_fill(position);
    }

    fn update_lyrics_highlight(&mut self, position: u64) {
        let Some(data) = self.lyrics_data.as_ref().map(Rc::clone) else {
            return;
        };
        if data.kind != LyricsKind::Synced {
            return;
        }
        let active = data.active_index(position);
        if active == self.lyrics_active {
            return;
        }
        let previous = self.lyrics_active;
        handover_lyric_fill(&self.lyrics_line_labels, &data, previous, active, position);
        if let Some(previous) = previous {
            if let Some(widget) = self.lyrics_line_widgets.get(previous) {
                widget.remove_css_class("active");
            }
        }
        self.lyrics_active = active;
        self.lyrics_fill = None;
        mark_past_lines(&self.lyrics_line_labels, active, &mut self.lyrics_past);
        if let Some(index) = active {
            if let Some(label) = self.lyrics_line_labels.get(index) {
                label.add_css_class("active");
            }
            if let Some(widget) = self.lyrics_line_widgets.get(index) {
                widget.add_css_class("active");
            }
            if self.lyrics_following {
                self.scroll_to_active_lyric();
            }
        }
    }

    /// Paint the karaoke fill on whichever lines are being sung. Only the
    /// active line is ever touched, and only when its fill has actually
    /// advanced, so the 40 ms tick costs nothing on a settled frame.
    fn paint_lyrics_fill(&mut self, position: u64) {
        let Some(data) = self.lyrics_data.as_ref().map(Rc::clone) else {
            return;
        };
        if let Some(index) = self.lyrics_active {
            paint_karaoke_line(
                &self.lyrics_line_labels,
                &data,
                index,
                position,
                &mut self.lyrics_fill,
            );
        }
        if let Some(fullscreen) = self.lyrics_fullscreen.as_mut() {
            if let Some(index) = fullscreen.active {
                paint_karaoke_line(
                    &fullscreen.line_labels,
                    &data,
                    index,
                    position,
                    &mut fullscreen.fill,
                );
            }
        }
    }

    fn suppress_lyrics_scroll_for(&self, duration: Duration) {
        self.lyrics_suppress_scroll.set(true);
        let suppress = Rc::clone(&self.lyrics_suppress_scroll);
        glib::timeout_add_local_once(duration, move || {
            suppress.set(false);
        });
    }

    fn cancel_lyrics_scroll(&mut self) {
        if let Some(source) = self.lyrics_scroll_animation.take() {
            source.remove();
        }
    }

    fn scroll_to_active_lyric(&mut self) {
        let Some(index) = self.lyrics_active else {
            return;
        };
        let Some(widget) = self.lyrics_line_widgets.get(index) else {
            return;
        };
        let Some(bounds) = widget.compute_bounds(&self.lyrics_lines) else {
            return;
        };
        let adjustment = self.lyrics_scroll.vadjustment();
        let center = f64::from(bounds.y()) + f64::from(bounds.height()) / 2.0;
        let page = adjustment.page_size();
        let lower = adjustment.lower();
        let upper = (adjustment.upper() - page).max(lower);
        let target = (center - page / 2.0).clamp(lower, upper);
        self.cancel_lyrics_scroll();
        if !animations_enabled() {
            let previous = self.lyrics_suppress_scroll.replace(true);
            adjustment.set_value(target);
            self.lyrics_suppress_scroll.set(previous);
            return;
        }
        let from = adjustment.value();
        let started = Instant::now();
        let weak = self.self_weak.clone();
        self.lyrics_scroll_animation = Some(glib::timeout_add_local(
            Duration::from_millis(16),
            move || {
                let Some(app) = weak.upgrade() else {
                    return glib::ControlFlow::Break;
                };
                let mut app = app.borrow_mut();
                if app.closing
                    || !app.lyrics_following
                    || !app.panel_open.get()
                    || app.side_stack.visible_child_name().as_deref() != Some("lyrics")
                {
                    app.lyrics_scroll_animation = None;
                    return glib::ControlFlow::Break;
                }
                let eased = crate::motion::eased_progress(
                    started.elapsed(),
                    crate::motion::FOLLOW,
                    true,
                );
                let previous = app.lyrics_suppress_scroll.replace(true);
                adjustment.set_value(from + (target - from) * eased);
                app.lyrics_suppress_scroll.set(previous);
                if eased >= 1.0 {
                    app.lyrics_scroll_animation = None;
                    glib::ControlFlow::Break
                } else {
                    glib::ControlFlow::Continue
                }
            },
        ));
    }

    fn schedule_lyrics_scroll(&mut self) {
        let weak = self.self_weak.clone();
        glib::idle_add_local_once(move || {
            if let Some(app) = weak.upgrade() {
                app.borrow_mut().scroll_to_active_lyric();
            }
        });
    }

    fn resume_lyrics_following(&mut self) {
        self.lyrics_following = true;
        self.lyrics_follow.set_visible(false);
        self.update_lyrics_highlight_from_player();
        self.scroll_to_active_lyric();
    }

    fn seek_to_lyric(&mut self, index: usize) {
        let Some(line) = self
            .lyrics_data
            .as_ref()
            .and_then(|data| data.lines.get(index))
            .cloned()
        else {
            return;
        };
        let Some(start) = line.start_ms else {
            return;
        };
        let Some(player) = self.player.as_ref() else {
            self.set_status("Start playback before seeking a lyric line.", false);
            return;
        };
        if !self.playback.stream_loaded() {
            self.set_status("Start playback before seeking a lyric line.", false);
            return;
        }
        let fallback = self
            .queue
            .current()
            .map(|entry| entry.track.duration_ms)
            .unwrap_or(0);
        let duration = player.duration_ms().unwrap_or(fallback);
        let target = if duration > 0 {
            start.min(duration.saturating_sub(100))
        } else {
            start
        };
        self.cancel_scrub();
        self.lastfm.break_continuity();
        match self.seek_player(target) {
            Ok(()) => {
                if self
                    .lyrics_data
                    .as_ref()
                    .is_some_and(|data| data.kind == LyricsKind::Synced)
                {
                    self.lyrics_following = true;
                    self.lyrics_follow.set_visible(false);
                    self.suppress_lyrics_scroll_for(Duration::from_millis(400));
                    if let Some(fullscreen) = self.lyrics_fullscreen.as_mut() {
                        fullscreen.following = true;
                        fullscreen.follow.set_visible(false);
                        fullscreen.suppress_scroll.set(true);
                        let suppress = Rc::clone(&fullscreen.suppress_scroll);
                        glib::timeout_add_local_once(Duration::from_millis(400), move || {
                            suppress.set(false);
                        });
                    }
                }
                self.set_status("Seeked to the selected lyric line.", false);
                self.sync_lyrics_to(target);
                self.schedule_lyrics_scroll();
                self.schedule_fullscreen_scroll();
            }
            Err(message) => self.set_status(&message, true),
        }
    }

    fn shutdown(&mut self) {
        self.cancel_scrub();
        self.cancel_lyrics_scroll();
        if let Some(mut fullscreen) = self.lyrics_fullscreen.take() {
            fullscreen.cancel_scroll();
            fullscreen.cancel_backdrop_drift();
            fullscreen.window.close();
        }
        if self.closing {
            return;
        }
        self.closing = true;
        self.cancel_radio();
        self.resolve_seq = self.resolve_seq.saturating_add(1);
        self.lyrics_seq = 0;
        self.prepared = None;
        self.player = None;
        if let Some(bridge) = self.bridge.as_ref() {
            bridge.shutdown();
        }
        self.artwork_loader.borrow_mut().shutdown();
        self.notice.hide();
    }
}

/// Applies remote commands to the real Player and Queue. Everything runs on
/// the GTK main loop, so this is the same path the local transport buttons use.
struct SyncTransport<'a> {
    app: &'a mut AppUi,
}

impl crate::playback_sync::Transport for SyncTransport<'_> {
    fn is_playing(&self) -> bool {
        self.app.playback.wants_play()
    }

    fn play(&mut self) {
        if !self.app.playback.wants_play() {
            self.app.toggle_play();
        }
    }

    fn pause(&mut self) {
        if self.app.playback.wants_play() {
            self.app.toggle_play();
        }
    }

    fn next(&mut self) {
        self.app.next_track();
    }

    fn previous(&mut self) {
        self.app.previous_track();
    }

    fn seek(&mut self, position_ms: u64) {
        self.app.seek_to_ms(position_ms);
    }

    fn set_volume(&mut self, position: f64) {
        let percent = (position * 100.0).clamp(0.0, 100.0);
        let previous = self.app.volume_suppress.replace(true);
        self.app.volume_scale.set_value(percent);
        self.app.volume_suppress.set(previous);
        self.app.set_volume(percent);
    }

    fn transfer(
        &mut self,
        track_id: Option<&str>,
        track: Option<&crate::playback_sync::TransferTrack>,
        position_ms: Option<u64>,
    ) {
        let mut restarted = false;
        if let Some(track_id) = track_id {
            let current = self
                .app
                .queue
                .current()
                .is_some_and(|entry| entry.track.id == track_id);
            if !current {
                if let Some(entry) = self.app.queue.select_track(track_id) {
                    self.app.refresh_queue_view();
                    self.app.begin_entry(&entry, true);
                    restarted = true;
                } else if let Some(summary) = track.filter(|summary| summary.id == track_id) {
                    // The receiving device never had this recording queued, so
                    // the source's summary is the only copy of its metadata.
                    // Start it exactly the way an out-of-queue search result
                    // starts: replace the queue with it and begin that entry.
                    if let Some(entry) = self.app.queue.replace_search(&[summary.to_track()], 0) {
                        self.app.refresh_queue_view();
                        self.app.begin_entry(&entry, true);
                        restarted = true;
                    }
                } else {
                    // An older server sends no summary: keep today's fallback
                    // and say plainly that the requested track was not found.
                    self.app.set_status(
                        "Playback was transferred, but this device does not have that recording.",
                        true,
                    );
                }
            }
        }
        if !self.app.playback.wants_play() {
            self.app.toggle_play();
        }
        // Seeking needs a loaded stream: a freshly transferred track resolves
        // first, so its handoff position waits for the Playing event.
        match position_ms {
            Some(position) if restarted || !self.app.playback.stream_loaded() => {
                self.app.pending_transfer_seek = Some(position);
            }
            Some(position) => {
                self.app.pending_transfer_seek = None;
                self.app.seek_to_ms(position);
            }
            None => {}
        }
    }

    fn play_track(
        &mut self,
        tracks: &[crate::playback_sync::TransferTrack],
        index: usize,
        position_ms: Option<u64>,
    ) {
        // A play sent by a controller: the queue arrives as summaries and
        // starts exactly like an out-of-queue search result does.
        let queue: Vec<Track> = tracks
            .iter()
            .map(crate::playback_sync::TransferTrack::to_track)
            .collect();
        let started = self
            .app
            .queue
            .replace_search(&queue, index)
            .map(|entry| {
                self.app.refresh_queue_view();
                self.app.remember_selected(&entry.track);
                self.app.begin_entry(&entry, true);
            })
            .is_some();
        if started {
            if let Some(position) = position_ms {
                self.app.pending_transfer_seek = Some(position);
            }
        } else {
            self.app
                .set_status("That recording could not be started here.", true);
        }
    }
}

fn install_callbacks(
    ui: &Rc<RefCell<AppUi>>,
    rx: mpsc::Receiver<JobResult>,
    player_rx: mpsc::Receiver<PlayerEvent>,
    library_rx: mpsc::Receiver<crate::library::Action>,
    mpris_rx: mpsc::Receiver<MprisCommand>,
) {
    let weak = Rc::downgrade(ui);
    ui.borrow().search_button.connect_clicked(move |_| {
        if let Some(app) = weak.upgrade() {
            app.borrow_mut().start_search();
        }
    });

    let weak = Rc::downgrade(ui);
    ui.borrow().search_entry.connect_activate(move |_| {
        if let Some(app) = weak.upgrade() {
            app.borrow_mut().start_search();
        }
    });

    for (button, page) in [
        (ui.borrow().nav_library.clone(), "library"),
        (ui.borrow().nav_home.clone(), "home"),
        (ui.borrow().nav_search.clone(), "search"),
    ] {
        let weak = Rc::downgrade(ui);
        button.connect_clicked(move |_| {
            if let Some(app) = weak.upgrade() {
                app.borrow_mut().navigate(page);
            }
        });
    }

    let weak = Rc::downgrade(ui);
    ui.borrow().side_close.connect_clicked(move |_| {
        if let Some(app) = weak.upgrade() {
            app.borrow_mut().close_side_panel();
        }
    });

    let weak = Rc::downgrade(ui);
    ui.borrow().side_fullscreen.connect_clicked(move |_| {
        if let Some(app) = weak.upgrade() {
            app.borrow_mut().open_lyrics_fullscreen();
        }
    });

    let weak = Rc::downgrade(ui);
    ui.borrow()
        .results_list
        .connect_row_activated(move |_, row| {
            let Some(app) = weak.upgrade() else {
                return;
            };
            let index = row.index().max(0) as usize;
            app.borrow_mut().activate_search_result(index);
        });

    let weak = Rc::downgrade(ui);
    ui.borrow().queue_list.connect_row_activated(move |_, row| {
        let Some(app) = weak.upgrade() else {
            return;
        };
        let index = row.index().max(0) as usize;
        let entry_id = {
            let app_ref = app.borrow();
            app_ref.queue.upcoming().nth(index).map(|entry| entry.id)
        };
        if let Some(id) = entry_id {
            app.borrow_mut().play_queue_entry(id);
        }
    });

    let weak = Rc::downgrade(ui);
    ui.borrow().play_button.connect_clicked(move |_| {
        if let Some(app) = weak.upgrade() {
            app.borrow_mut().toggle_play();
        }
    });

    let weak = Rc::downgrade(ui);
    ui.borrow().stop_button.connect_clicked(move |_| {
        if let Some(app) = weak.upgrade() {
            app.borrow_mut().stop_playback();
        }
    });

    let weak = Rc::downgrade(ui);
    ui.borrow().previous_button.connect_clicked(move |_| {
        if let Some(app) = weak.upgrade() {
            app.borrow_mut().previous_track();
        }
    });

    let weak = Rc::downgrade(ui);
    ui.borrow().next_button.connect_clicked(move |_| {
        if let Some(app) = weak.upgrade() {
            app.borrow_mut().next_track();
        }
    });

    let suppress = Rc::clone(&ui.borrow().volume_suppress);
    let weak = Rc::downgrade(ui);
    ui.borrow()
        .volume_scale
        .connect_value_changed(move |scale| {
            if suppress.get() {
                return;
            }
            if let Some(app) = weak.upgrade() {
                app.borrow_mut().set_volume(scale.value());
            }
        });

    let weak = Rc::downgrade(ui);
    ui.borrow().devices_popover.connect_show(move |_| {
        if let Some(app) = weak.upgrade() {
            let mut app = app.borrow_mut();
            app.render_devices();
            app.refresh_devices(true);
        }
    });

    let weak = Rc::downgrade(ui);
    ui.borrow().queue_toggle.connect_clicked(move |_| {
        if let Some(app) = weak.upgrade() {
            app.borrow_mut().toggle_panel("queue");
        }
    });

    let weak = Rc::downgrade(ui);
    ui.borrow().lyrics_toggle.connect_clicked(move |_| {
        if let Some(app) = weak.upgrade() {
            app.borrow_mut().toggle_panel("lyrics");
        }
    });

    let weak = Rc::downgrade(ui);
    ui.borrow().queue_clear.connect_clicked(move |_| {
        if let Some(app) = weak.upgrade() {
            app.borrow_mut().queue_clear();
        }
    });

    for (button, operation) in [
        (ui.borrow().lastfm_connect.clone(), "connect"),
        (ui.borrow().lastfm_finish.clone(), "finish"),
        (ui.borrow().lastfm_disconnect.clone(), "disconnect"),
    ] {
        let weak = Rc::downgrade(ui);
        button.connect_clicked(move |_| {
            let Some(app) = weak.upgrade() else {
                return;
            };
            let mut app = app.borrow_mut();
            let bridge = app.bridge.take();
            let result = match bridge.as_ref() {
                Some(bridge) => app.lastfm.control(operation, bridge),
                None => Err("The music bridge is unavailable.".to_owned()),
            };
            app.bridge = bridge;
            if let Err(message) = result {
                app.lastfm.set_error(message);
            }
            app.refresh_lastfm_label();
        });
    }

    let weak = Rc::downgrade(ui);
    ui.borrow().lyrics_retry.connect_clicked(move |_| {
        if let Some(app) = weak.upgrade() {
            app.borrow_mut().retry_lyrics();
        }
    });

    let weak = Rc::downgrade(ui);
    ui.borrow().lyrics_follow.connect_clicked(move |_| {
        if let Some(app) = weak.upgrade() {
            app.borrow_mut().resume_lyrics_following();
        }
    });

    let progress_controller = gtk4::EventControllerLegacy::new();
    progress_controller.set_propagation_phase(gtk4::PropagationPhase::Capture);
    let weak = Rc::downgrade(ui);
    progress_controller.connect_event(move |controller, event| {
        if let Some(app) = weak.upgrade() {
            match event.event_type() {
                gdk::EventType::ButtonPress => {
                    let button = event
                        .downcast_ref::<gdk::ButtonEvent>()
                        .map(gdk::ButtonEvent::button);
                    if matches!(button, Some(1 | 2))
                        && controller
                            .widget()
                            .is_some_and(|widget| widget.is_sensitive())
                    {
                        app.borrow_mut().begin_scrub_drag(button);
                    }
                }
                gdk::EventType::TouchBegin => {
                    if controller
                        .widget()
                        .is_some_and(|widget| widget.is_sensitive())
                    {
                        app.borrow_mut().begin_scrub_drag(None);
                    }
                }
                gdk::EventType::ButtonRelease => {
                    let button = event
                        .downcast_ref::<gdk::ButtonEvent>()
                        .map(gdk::ButtonEvent::button);
                    if matches!(button, Some(1 | 2)) {
                        app.borrow_mut().end_scrub_drag(button);
                    }
                }
                gdk::EventType::TouchEnd
                | gdk::EventType::TouchCancel
                | gdk::EventType::GrabBroken => {
                    app.borrow_mut().end_scrub_drag(None);
                }
                _ => {}
            }
        }
        glib::Propagation::Proceed
    });
    ui.borrow().progress_scale.add_controller(progress_controller);

    let suppress = Rc::clone(&ui.borrow().progress_suppress);
    let weak = Rc::downgrade(ui);
    ui.borrow()
        .progress_scale
        .connect_value_changed(move |scale| {
            if suppress.get() {
                return;
            }
            if let Some(app) = weak.upgrade() {
                app.borrow_mut()
                    .on_progress_value_changed(scale.value() / PROGRESS_MAX);
            }
        });

    let scroll = gtk4::EventControllerScroll::new(gtk4::EventControllerScrollFlags::VERTICAL);
    let weak = Rc::downgrade(ui);
    scroll.connect_scroll(move |_, _, _| {
        if let Some(app) = weak.upgrade() {
            let mut app = app.borrow_mut();
            app.cancel_lyrics_scroll();
            app.lyrics_following = false;
            app.lyrics_follow.set_visible(
                app.lyrics_data
                    .as_ref()
                    .is_some_and(|data| data.kind == LyricsKind::Synced),
            );
        }
        glib::Propagation::Proceed
    });
    ui.borrow().lyrics_scroll.add_controller(scroll);

    let suppress = Rc::clone(&ui.borrow().lyrics_suppress_scroll);
    let weak = Rc::downgrade(ui);
    ui.borrow()
        .lyrics_scroll
        .vadjustment()
        .connect_value_changed(move |_| {
            if suppress.get() {
                return;
            }
            let Some(app) = weak.upgrade() else {
                return;
            };
            let mut app = app.borrow_mut();
            if app.lyrics_following
                && app.panel_open.get()
                && app
                    .lyrics_data
                    .as_ref()
                    .is_some_and(|data| data.kind == LyricsKind::Synced)
            {
                app.cancel_lyrics_scroll();
                app.lyrics_following = false;
                app.lyrics_follow.set_visible(true);
            }
        });

    let weak = Rc::downgrade(ui);
    ui.borrow().window.connect_is_active_notify(move |window| {
        if window.is_active()
            && let Some(app) = weak.upgrade() {
                let Ok(app) = app.try_borrow() else {
                    return;
                };
                if app.main_stack.visible_child_name().as_deref() == Some("library") {
                    crate::library::LibraryPane::refresh_on_focus(&app.library);
                }
            }
    });
    let weak = Rc::downgrade(ui);
    ui.borrow().window.connect_close_request(move |_| {
        if let Some(app) = weak.upgrade() {
            app.borrow_mut().shutdown();
        }
        glib::Propagation::Proceed
    });

    // The GLib source owns the UI until close; other callbacks remain weak.
    let app = Rc::clone(ui);
    glib::timeout_add_local(Duration::from_millis(40), move || {
        while let Ok(action) = library_rx.try_recv() {
            let mut ui = app.borrow_mut();
            match action {
                crate::library::Action::Request(command) => {
                    if command.get("operation").and_then(serde_json::Value::as_str) == Some("csv_import") {
                        match ui
                            .bridge
                            .as_ref()
                            .map(|bridge| bridge.submit_csv_import(command))
                        {
                            Some(Ok(seq)) => ui.csv_import_seq = seq,
                            _ => crate::library::LibraryPane::import_result(
                                &ui.library,
                                Err("Music bridge unavailable.".into()),
                            ),
                        }
                    } else {
                        match ui
                            .bridge
                            .as_ref()
                            .map(|bridge| bridge.submit_library(command))
                        {
                            Some(Ok(seq)) => ui.library_seq = seq,
                            _ => crate::library::LibraryPane::apply(
                                &ui.library,
                                Err("Music bridge unavailable.".into()),
                            ),
                        }
                    }
                }
                crate::library::Action::Store(command) => {
                    match command.get("op").and_then(serde_json::Value::as_str) {
                        Some("search") => {
                            let query = command
                                .get("query")
                                .and_then(serde_json::Value::as_str)
                                .unwrap_or_default()
                                .to_owned();
                            match ui
                                .bridge
                                .as_ref()
                                .map(|bridge| bridge.submit_store_search(&query))
                            {
                                Some(Ok(_)) => {}
                                _ => crate::library::LibraryPane::store_search_result(
                                    &ui.library,
                                    Err("Music bridge unavailable.".into()),
                                ),
                            }
                        }
                        Some("source_search") => {
                            let query = command
                                .get("query")
                                .and_then(serde_json::Value::as_str)
                                .unwrap_or_default()
                                .to_owned();
                            match ui
                                .bridge
                                .as_ref()
                                .map(|bridge| bridge.submit_store_source_search(&query))
                            {
                                Some(Ok(_)) => {}
                                _ => crate::library::LibraryPane::store_source_search_result(
                                    &ui.library,
                                    Err("Music bridge unavailable.".into()),
                                ),
                            }
                        }
                        Some("source_download") => {
                            let id = command
                                .get("id")
                                .and_then(serde_json::Value::as_str)
                                .unwrap_or_default()
                                .to_owned();
                            let failure = match ui
                                .bridge
                                .as_ref()
                                .map(|bridge| bridge.submit_store_source_download(&id))
                            {
                                Some(Ok(_)) => None,
                                Some(Err(error)) => Some(error.message().to_owned()),
                                None => Some("Music bridge unavailable.".to_owned()),
                            };
                            if let Some(message) = failure {
                                crate::library::LibraryPane::store_download_result(
                                    &ui.library,
                                    crate::store::StoreReceipt {
                                        added: Vec::new(),
                                        existing: Vec::new(),
                                        failed: vec![crate::store::StoreFailure {
                                            item: String::new(),
                                            message,
                                        }],
                                    },
                                );
                            }
                        }
                        Some("download") => {
                            let items = command
                                .get("items")
                                .and_then(serde_json::Value::as_array)
                                .map(|values| {
                                    values
                                        .iter()
                                        .map(|value| {
                                            let label = format!(
                                                "{} - {}",
                                                value
                                                    .get("artist")
                                                    .and_then(serde_json::Value::as_str)
                                                    .unwrap_or_default(),
                                                value
                                                    .get("title")
                                                    .and_then(serde_json::Value::as_str)
                                                    .unwrap_or_default(),
                                            );
                                            (value.clone(), label)
                                        })
                                        .collect::<Vec<_>>()
                                })
                                .unwrap_or_default();
                            ui.store_queue = items;
                            ui.store_total = ui.store_queue.len();
                            ui.store_receipt = crate::store::StoreReceipt::default();
                            ui.store_run_next();
                        }
                        Some("fill") => {
                            let items = command
                                .get("items")
                                .and_then(serde_json::Value::as_array)
                                .cloned()
                                .unwrap_or_default();
                            match ui
                                .bridge
                                .as_ref()
                                .map(|bridge| bridge.submit_store_match(serde_json::Value::Array(items)))
                            {
                                Some(Ok(_)) => {}
                                _ => crate::library::LibraryPane::store_fill_result(
                                    &ui.library,
                                    Err("Music bridge unavailable.".into()),
                                ),
                            }
                        }
                        Some("fetch") => {
                            // Play or Add on a recommended recording the
                            // library does not hold yet: fetch it on demand,
                            // then go on with the click that asked for it.
                            // Several clicks make a queue: the second waits
                            // for the first download instead of replacing it.
                            let title = command
                                .get("title")
                                .and_then(serde_json::Value::as_str)
                                .unwrap_or_default()
                                .to_owned();
                            let artist = command
                                .get("artist")
                                .and_then(serde_json::Value::as_str)
                                .unwrap_or_default()
                                .to_owned();
                            let label = format!("{} - {}", artist, title);
                            let intent = command
                                .get("playlist")
                                .and_then(serde_json::Value::as_str)
                                .map(|id| crate::store::SuggestIntent::Add(id.to_owned()))
                                .or_else(|| {
                                    (command.get("play").and_then(serde_json::Value::as_bool)
                                        == Some(true))
                                    .then_some(crate::store::SuggestIntent::Play)
                                });
                            if let Some(intent) = intent {
                                ui.store_fetch_queue.push(crate::store::SuggestFetch {
                                    intent,
                                    label,
                                    title,
                                    artist,
                                });
                                ui.store_fetch_next();
                            }
                        }
                        _ => {}
                    }
                }
                crate::library::Action::Recommendations(id) => {
                    match ui
                        .bridge
                        .as_ref()
                        .map(|bridge| bridge.submit_recommendations(&id))
                    {
                        Some(Ok(seq)) => {
                            ui.recommendations_seq = seq;
                            ui.recommendations_id = id;
                        }
                        _ => crate::library::LibraryPane::apply_recommendations(
                            &ui.library,
                            &id,
                            Err("Music bridge unavailable.".into()),
                        ),
                    }
                }
                crate::library::Action::OpenPlaylist(id) => ui.open_playlist(&id),
                crate::library::Action::Play(tracks, index) => {
                    // Start the selected occurrence, preserving duplicate song
                    // positions — on the active device while mirroring one.
                    ui.start_playback(&tracks, index);
                }
                crate::library::Action::Radio(track) => ui.start_song_radio(track),
                crate::library::Action::FocusSearch => {
                    ui.search_entry.grab_focus();
                }
                crate::library::Action::Queue(track, next) => {
                    if next {
                        ui.queue_play_next(track);
                    } else {
                        ui.queue_add(track);
                    }
                }
            }
        }
        while let Ok(result) = rx.try_recv() {
            app.borrow_mut().handle_job(result);
        }
        while let Ok(command) = mpris_rx.try_recv() {
            app.borrow_mut().handle_mpris(command);
        }
        while let Ok(event) = player_rx.try_recv() {
            app.borrow_mut().handle_player_event(event);
        }
        app.borrow_mut().tick_lyrics();
        app.borrow_mut().tick_progress();
        app.borrow_mut().tick_lastfm();
        app.borrow_mut().tick_playback_sync();
        if app.borrow().closing {
            glib::ControlFlow::Break
        } else {
            glib::ControlFlow::Continue
        }
    });

    // Local now: a tiny revision probe makes another device's edits appear
    // without a manual refresh. It only runs while Ember is active and the
    // library is visible; the endpoint is an indexed, in-memory-cheap read.
    let weak = Rc::downgrade(ui);
    glib::timeout_add_local(Duration::from_secs(3), move || {
        let Some(app) = weak.upgrade() else {
            return glib::ControlFlow::Break;
        };
        app.borrow_mut().poll_library_revision();
        glib::ControlFlow::Continue
    });
}

fn track_row(track: &Track, weak: &Weak<RefCell<AppUi>>) -> (gtk4::ListBoxRow, ArtworkSlot) {
    let row = gtk4::ListBoxRow::new();
    row.add_css_class("track-row");
    row.set_activatable(true);
    row.set_tooltip_text(Some(&format!("Play {}", track.name)));

    let outer = gtk4::Box::new(gtk4::Orientation::Horizontal, 12);
    outer.set_margin_top(5);
    outer.set_margin_bottom(5);
    outer.set_margin_start(10);
    outer.set_margin_end(8);

    let (artwork_frame, artwork_picture) = artwork_view(38, 15);
    let artwork_slot = ArtworkSlot::new(&artwork_picture);

    let text = gtk4::Box::new(gtk4::Orientation::Vertical, 2);
    text.set_hexpand(true);
    let title = label(&track.name, "row-title");
    title.set_ellipsize(pango::EllipsizeMode::End);
    title.set_max_width_chars(70);
    let artist = label(&track.artist_line(), "row-artist");
    artist.set_ellipsize(pango::EllipsizeMode::End);
    artist.set_max_width_chars(70);
    text.append(&title);
    text.append(&artist);

    let duration = label(&track.duration_text(), "row-duration");
    duration.set_valign(gtk4::Align::Center);
    let play = gtk4::Image::from_icon_name("media-playback-start-symbolic");
    play.set_pixel_size(15);
    play.add_css_class("row-play");

    let menu_button = gtk4::MenuButton::new();
    let menu_icon = gtk4::Image::from_icon_name("view-more-symbolic");
    menu_icon.set_pixel_size(14);
    menu_icon.add_css_class("row-menu-glyph");
    menu_button.set_child(Some(&menu_icon));
    menu_button.add_css_class("row-menu");
    menu_button.set_tooltip_text(Some("Song options"));

    let popover = gtk4::Popover::new();
    popover.add_css_class("track-menu");
    popover.set_has_arrow(false);
    let choices = gtk4::Box::new(gtk4::Orientation::Vertical, 2);
    let play_next = gtk4::Button::with_label("Play next");
    play_next.add_css_class("menu-action");
    let add_queue = gtk4::Button::with_label("Add to queue");
    add_queue.add_css_class("menu-action");
    choices.append(&play_next);
    choices.append(&add_queue);
    let add_playlist = gtk4::Button::with_label("Add to playlist");
    add_playlist.add_css_class("menu-action");
    choices.append(&add_playlist);
    let radio = gtk4::Button::with_label("Song radio");
    radio.add_css_class("menu-action");
    choices.append(&radio);
    let radio_weak = weak.clone();
    let radio_track = track.clone();
    let radio_popover = popover.clone();
    radio.connect_clicked(move |_| {
        radio_popover.popdown();
        if let Some(app) = radio_weak.upgrade() {
            app.borrow_mut().start_song_radio(radio_track.clone());
        }
    });
    let playlist_weak = weak.clone();
    let playlist_track = track.clone();
    let playlist_popover = popover.clone();
    add_playlist.connect_clicked(move |_| {
        playlist_popover.popdown();
        if let Some(app) = playlist_weak.upgrade() {
            crate::library::LibraryPane::add_dialog(&app.borrow().library, &playlist_track);
        }
    });
    popover.set_child(Some(&choices));
    menu_button.set_popover(Some(&popover));

    let next_weak = weak.clone();
    let next_popover = popover.clone();
    let next_track = track.clone();
    play_next.connect_clicked(move |_| {
        if let Some(app) = next_weak.upgrade() {
            app.borrow_mut().queue_play_next(next_track.clone());
        }
        next_popover.popdown();
    });
    let add_weak = weak.clone();
    let add_popover = popover;
    let add_track = track.clone();
    add_queue.connect_clicked(move |_| {
        if let Some(app) = add_weak.upgrade() {
            app.borrow_mut().queue_add(add_track.clone());
        }
        add_popover.popdown();
    });

    outer.append(&artwork_frame);
    outer.append(&text);
    outer.append(&duration);
    outer.append(&play);
    outer.append(&menu_button);
    row.set_child(Some(&outer));
    (row, artwork_slot)
}

fn recent_card(
    track: &Track,
    index: usize,
    weak: &Weak<RefCell<AppUi>>,
) -> (gtk4::Button, ArtworkSlot) {
    let card = gtk4::Button::new();
    card.add_css_class("recent-card");
    card.set_size_request(HOME_CARD_MIN_WIDTH, -1);
    card.set_hexpand(true);
    card.set_halign(gtk4::Align::Fill);
    card.set_tooltip_text(Some(&format!("Play {}", track.name)));
    let content = gtk4::Box::new(gtk4::Orientation::Vertical, 7);
    content.set_hexpand(true);
    content.set_halign(gtk4::Align::Fill);
    let (artwork_frame, artwork_picture) = fill_artwork(24);
    content.append(&artwork_frame);
    let title = label(&track.name, "card-title");
    title.set_ellipsize(pango::EllipsizeMode::End);
    title.set_max_width_chars(24);
    let artist = label(&track.artist_line(), "card-artist");
    artist.set_ellipsize(pango::EllipsizeMode::End);
    artist.set_max_width_chars(24);
    content.append(&title);
    content.append(&artist);
    card.set_child(Some(&content));
    let weak = weak.clone();
    card.connect_clicked(move |_| {
        if let Some(app) = weak.upgrade() {
            app.borrow_mut().activate_recent(index);
        }
    });
    let slot = ArtworkSlot::new(&artwork_picture);
    (card, slot)
}

fn album_card(group: &SessionGroup, weak: &Weak<RefCell<AppUi>>) -> (gtk4::Button, ArtworkSlot) {
    let album = group.album.as_deref().unwrap_or_default();
    let count = group.tracks.len();
    let card = gtk4::Button::new();
    card.add_css_class("recent-card");
    card.add_css_class("album-card");
    card.set_size_request(HOME_CARD_MIN_WIDTH, -1);
    card.set_hexpand(true);
    card.set_halign(gtk4::Align::Fill);
    card.set_tooltip_text(Some(&format!(
        "Play {album} by {} · {count} {}",
        group.artist,
        noun(count, "song", "songs")
    )));
    let content = gtk4::Box::new(gtk4::Orientation::Vertical, 7);
    content.set_hexpand(true);
    content.set_halign(gtk4::Align::Fill);
    let (artwork_frame, artwork_picture) = fill_artwork(24);
    content.append(&artwork_frame);
    let title = label(album, "card-title");
    title.set_ellipsize(pango::EllipsizeMode::End);
    title.set_max_width_chars(24);
    let meta = gtk4::Box::new(gtk4::Orientation::Horizontal, 6);
    let artist = label(&group.artist, "card-artist");
    artist.set_hexpand(true);
    artist.set_ellipsize(pango::EllipsizeMode::End);
    artist.set_max_width_chars(18);
    let badge = label(
        &format!("{count} {}", noun(count, "song", "songs")),
        "album-badge",
    );
    meta.append(&artist);
    meta.append(&badge);
    content.append(&title);
    content.append(&meta);
    card.set_child(Some(&content));
    set_accessible_label(
        &card,
        &format!("Play {album} by {} · {count} {}", group.artist, noun(count, "song", "songs")),
    );
    let weak = weak.clone();
    let first_index = group.first_index;
    card.connect_clicked(move |_| {
        if let Some(app) = weak.upgrade() {
            app.borrow_mut().activate_recent(first_index);
        }
    });
    let slot = ArtworkSlot::new(&artwork_picture);
    (card, slot)
}

fn fill_artwork(glyph_size: i32) -> (SquareArtwork, gtk4::Picture) {
    let (frame, picture) = artwork_view(HOME_CARD_MIN_WIDTH, glyph_size);
    frame.set_halign(gtk4::Align::Fill);
    frame.set_valign(gtk4::Align::Start);
    picture.set_size_request(HOME_CARD_MIN_WIDTH, HOME_CARD_MIN_WIDTH);
    // Ask GTK for height equal to allocated width, not only a minimum square size.
    let square: SquareArtwork = glib::Object::new();
    square.set_halign(gtk4::Align::Fill);
    square.set_valign(gtk4::Align::Start);
    frame.set_valign(gtk4::Align::Fill);
    frame.set_vexpand(true);
    frame.set_parent(&square);
    (square, picture)
}

fn queue_row(
    entry: &QueueEntry,
    position: usize,
    can_up: bool,
    can_down: bool,
    weak: &Weak<RefCell<AppUi>>,
) -> gtk4::ListBoxRow {
    let row = gtk4::ListBoxRow::new();
    row.add_css_class("queue-row");
    row.set_activatable(true);
    row.set_tooltip_text(Some(&format!("Play {}", entry.track.name)));

    let outer = gtk4::Box::new(gtk4::Orientation::Horizontal, 7);
    outer.set_margin_top(6);
    outer.set_margin_bottom(6);
    outer.set_margin_start(8);
    outer.set_margin_end(6);

    let index = label(&format!("{position:02}"), "queue-index");
    index.set_valign(gtk4::Align::Center);
    let text = gtk4::Box::new(gtk4::Orientation::Vertical, 1);
    text.set_hexpand(true);
    let title = label(&entry.track.name, "row-title");
    title.set_ellipsize(pango::EllipsizeMode::End);
    title.set_max_width_chars(28);
    let artist = label(&entry.track.artist_line(), "row-artist");
    artist.set_ellipsize(pango::EllipsizeMode::End);
    artist.set_max_width_chars(28);
    text.append(&title);
    text.append(&artist);

    let controls = gtk4::Box::new(gtk4::Orientation::Horizontal, 1);
    controls.set_valign(gtk4::Align::Center);
    let up = small_icon_button("go-up-symbolic", "Move up");
    up.set_sensitive(can_up);
    let down = small_icon_button("go-down-symbolic", "Move down");
    down.set_sensitive(can_down);
    let remove = small_icon_button("window-close-symbolic", "Remove from queue");
    controls.append(&up);
    controls.append(&down);
    controls.append(&remove);

    let id = entry.id;
    let up_weak = weak.clone();
    up.connect_clicked(move |_| {
        if let Some(app) = up_weak.upgrade() {
            app.borrow_mut().queue_move_up(id);
        }
    });
    let down_weak = weak.clone();
    down.connect_clicked(move |_| {
        if let Some(app) = down_weak.upgrade() {
            app.borrow_mut().queue_move_down(id);
        }
    });
    let remove_weak = weak.clone();
    remove.connect_clicked(move |_| {
        if let Some(app) = remove_weak.upgrade() {
            app.borrow_mut().queue_remove(id);
        }
    });

    outer.append(&index);
    outer.append(&text);
    outer.append(&controls);
    row.set_child(Some(&outer));
    row
}

/// Tag the lines that have already been sung so they recede further than the
/// lines still coming. Playing forward only moves the boundary; a seek
/// backwards is the one case that rescans.
pub(crate) fn mark_past_lines(labels: &[gtk4::Label], active: Option<usize>, marked: &mut usize) {
    let target = active.unwrap_or(0);
    if target < *marked {
        for label in labels.iter() {
            label.remove_css_class("past");
        }
        *marked = 0;
    }
    if target > *marked {
        for label in labels.iter().take(target).skip(*marked) {
            label.add_css_class("past");
        }
        *marked = target;
    }
}

/// Hand the karaoke fill from the line that was being sung to the line that
/// is now.
///
/// The line that was just sung keeps the fill it was painted with: the `past`
/// class dims it into the background, so the line recedes instead of snapping
/// back to plain grey text. Lines a jump skipped, and lines a backwards seek
/// turned back into upcoming ones, go back to plain text.
pub(crate) fn handover_lyric_fill(
    labels: &[gtk4::Label],
    data: &LyricsData,
    previous: Option<usize>,
    active: Option<usize>,
    position: u64,
) {
    let Some(previous) = previous else {
        return;
    };
    if let Some(label) = labels.get(previous) {
        label.remove_css_class("active");
        // Catch the line up with the fill before it is frozen, so the line
        // that was just sung keeps every character it earned. The fill is
        // frozen at the line's own end, which leaves the last word bright
        // instead of snapping it to the sung pink as the line moves on.
        if label.has_css_class("lyric-karaoke") {
            let end = data
                .lines
                .get(previous)
                .and_then(|line| line.end_ms)
                .map_or(position, |line_end| line_end.min(position));
            if let Some(markup) = data.karaoke_markup(previous, end, &LYRIC_PALETTE) {
                label.set_markup(&markup);
            }
        }
    }
    let release = match active {
        Some(next) if next > previous + 1 => Some(previous + 1..=next - 1),
        Some(next) if next < previous => Some(next + 1..=previous),
        _ => None,
    };
    for index in release.into_iter().flatten() {
        let Some(label) = labels.get(index) else {
            continue;
        };
        if !label.has_css_class("lyric-karaoke") {
            continue;
        }
        if let Some(line) = data.lines.get(index) {
            show_plain_lyric_line(label, &line.text);
        }
    }
}

/// Paint one line's karaoke fill. The signature is computed first because it
/// costs nothing: when it has not moved, no widget is touched at all.
pub(crate) fn paint_karaoke_line(
    labels: &[gtk4::Label],
    data: &LyricsData,
    index: usize,
    position: u64,
    fill: &mut Option<(usize, u64)>,
) {
    let Some(label) = labels.get(index) else {
        return;
    };
    let Some(signature) = data.karaoke_signature(index, position) else {
        // No usable word timings: the line keeps its plain text and the CSS
        // line-level highlight, exactly as it did before karaoke existed.
        if *fill == Some((index, u64::MAX)) {
            return;
        }
        *fill = Some((index, u64::MAX));
        if let Some(line) = data.lines.get(index) {
            show_plain_lyric_line(label, &line.text);
        }
        return;
    };
    if *fill == Some((index, signature)) {
        return;
    }
    *fill = Some((index, signature));
    if let Some(markup) = data.karaoke_markup(index, position, &LYRIC_PALETTE) {
        // The markup carries the colours, so the label has to stop asking CSS
        // for one: a `color` rule would paint over every span.
        label.remove_css_class("lyric-text");
        label.add_css_class("lyric-karaoke");
        label.set_markup(&markup);
    }
}

/// Put a line back the way it was built: plain text, CSS-painted colour. Used
/// when a line stops being the one being sung, so it recedes with the rest.
pub(crate) fn show_plain_lyric_line(label: &gtk4::Label, text: &str) {
    label.remove_css_class("lyric-karaoke");
    label.add_css_class("lyric-text");
    label.set_text(text);
}

fn lyric_label(text: &str, class: &str) -> gtk4::Label {
    let label = gtk4::Label::new(Some(text));
    label.set_xalign(0.0);
    label.set_wrap(true);
    label.set_wrap_mode(pango::WrapMode::WordChar);
    label.set_justify(gtk4::Justification::Left);
    label.set_max_width_chars(42);
    label.set_hexpand(true);
    label.add_css_class(class);
    label
}

fn transport_icon_button(icon: &str, tooltip: &str) -> gtk4::Button {
    let button = gtk4::Button::new();
    let image = gtk4::Image::from_icon_name(icon);
    image.set_pixel_size(16);
    button.set_child(Some(&image));
    button.add_css_class("transport-button");
    button.set_tooltip_text(Some(tooltip));
    set_accessible_label(&button, tooltip);
    button
}

fn small_icon_button(icon: &str, tooltip: &str) -> gtk4::Button {
    let button = gtk4::Button::new();
    let image = gtk4::Image::from_icon_name(icon);
    image.set_pixel_size(12);
    button.set_child(Some(&image));
    button.add_css_class("queue-control");
    button.set_tooltip_text(Some(tooltip));
    set_accessible_label(&button, tooltip);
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

fn noun<'a>(count: usize, singular: &'a str, plural: &'a str) -> &'a str {
    if count == 1 {
        singular
    } else {
        plural
    }
}

fn set_active(button: &gtk4::Button, active: bool) {
    if active {
        button.add_css_class("active");
    } else {
        button.remove_css_class("active");
    }
}

fn format_time(milliseconds: u64) -> String {
    let seconds = milliseconds / 1000;
    format!("{}:{:02}", seconds / 60, seconds % 60)
}

fn seek_target(fraction: f64, duration_ms: u64) -> Option<u64> {
    if duration_ms == 0 || !fraction.is_finite() {
        return None;
    }
    let target = (fraction.clamp(0.0, 1.0) * duration_ms as f64).round() as u64;
    Some(target.min(duration_ms.saturating_sub(100)))
}

/// The playhead to show on the progress bar.
///
/// GStreamer reports no position for a moment while a flush seek prerolls.
/// Reading that as zero would drag the bar back to the start after every
/// scrub and look like the whole song restarted, so an unknown position
/// keeps the bar where it already is.
fn bar_elapsed(position: Option<u64>, bar_fraction: f64, duration: u64) -> u64 {
    match position {
        Some(position) => position.min(duration),
        None => (bar_fraction.clamp(0.0, 1.0) * duration as f64).round() as u64,
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum ScrubValueAction {
    /// A pointer drag is active: preview the target clock and defer seeking until release.
    PreviewOnly,
    /// Value changed outside a pointer drag (scroll wheel or arrow keys): debounce the seek.
    ScheduleCommit,
}

#[derive(Default, Debug, Clone, Copy, PartialEq, Eq)]
struct ScrubState {
    dragging: bool,
    drag_button: Option<u32>,
    moved: bool,
    commit_pending: bool,
    duration_ms: u64,
}

impl ScrubState {
    fn begin_drag(&mut self, button: Option<u32>, duration_ms: u64) {
        self.dragging = true;
        self.drag_button = button;
        self.moved = false;
        self.commit_pending = false;
        self.duration_ms = duration_ms;
    }

    fn on_value_changed(&mut self) -> ScrubValueAction {
        if self.dragging {
            self.moved = true;
            ScrubValueAction::PreviewOnly
        } else {
            self.commit_pending = true;
            ScrubValueAction::ScheduleCommit
        }
    }

    fn end_drag(&mut self, button: Option<u32>) -> bool {
        if !self.dragging {
            return false;
        }
        if let Some(released) = button
            && self.drag_button.is_some()
            && self.drag_button != Some(released)
        {
            return false;
        }
        let should_commit = self.moved;
        self.dragging = false;
        self.drag_button = None;
        self.moved = false;
        self.commit_pending = false;
        self.duration_ms = 0;
        should_commit
    }

    fn take_scheduled_commit(&mut self) -> bool {
        if self.dragging || !self.commit_pending {
            return false;
        }
        self.commit_pending = false;
        self.duration_ms = 0;
        true
    }

    fn cancel(&mut self) {
        self.dragging = false;
        self.drag_button = None;
        self.moved = false;
        self.commit_pending = false;
        self.duration_ms = 0;
    }

    fn holds_bar(&self) -> bool {
        self.dragging || self.commit_pending
    }

    fn preview_duration(&self) -> u64 {
        self.duration_ms
    }

    fn set_preview_duration(&mut self, duration_ms: u64) {
        self.duration_ms = duration_ms;
    }
}

#[cfg(test)]
mod layout_tests {
    use super::*;

    #[test]
    #[ignore = "requires a native GTK display; run with --ignored --test-threads=1"]
    fn home_artwork_stays_square_after_hidden_population_and_resize() {
        gtk4::init().expect("GTK display");
        let home = build_home_page();
        let pages = gtk4::Stack::new();
        pages.add_named(&gtk4::Label::new(Some("Search")), Some("search"));
        pages.add_named(&home.page, Some("home"));
        pages.set_visible_child_name("search");
        let body = gtk4::Box::new(gtk4::Orientation::Horizontal, 0);
        body.append(&build_sidebar().container);
        pages.set_hexpand(true);
        body.append(&pages);
        body.set_vexpand(true);
        let root = gtk4::Box::new(gtk4::Orientation::Vertical, 0);
        root.append(&build_player_bar().header);
        root.append(&body);
        let window = gtk4::Window::builder().child(&root).build();
        window.set_size_request(780, 580);
        let track = Track {
            id: "0123456789abcdef".into(),
            name: "A long recording title for allocation verification".into(),
            artists: vec!["Test artist".into()],
            album: String::new(),
            duration_ms: 1000,
            artwork_url: None,
            gain_db: None,
            peak: None,
        };
        for index in 0..10 {
            let (card, _) = recent_card(&track, index, &Weak::new());
            home.recent_flow.insert(&card, -1);
        }
        // refresh_home shows the session section once recordings exist.
        home.session_section.set_visible(true);
        pages.set_visible_child_name("home");
        window.present();
        for (width, height) in [(1180, 760), (780, 580), (1180, 760)] {
            window.set_default_size(width, height);
            let until = Instant::now() + Duration::from_millis(250);
            while Instant::now() < until {
                while glib::MainContext::default().pending() {
                    glib::MainContext::default().iteration(false);
                }
                std::thread::sleep(Duration::from_millis(5));
            }
            let row = home
                .recent_flow
                .first_child()
                .unwrap()
                .downcast::<gtk4::FlowBoxChild>()
                .unwrap();
            let card = row.child().unwrap();
            let square = card
                .first_child()
                .unwrap()
                .first_child()
                .unwrap()
                .downcast::<SquareArtwork>()
                .unwrap();
            let artwork = square.first_child().unwrap();
            assert!(artwork.width() >= HOME_CARD_MIN_WIDTH);
            assert!(
                artwork.width() >= card.width() - 2,
                "artwork must fill card width"
            );
            assert!(
                (artwork.width() - artwork.height()).abs() <= 1,
                "artwork {}x{} at window width {width}",
                artwork.width(),
                artwork.height()
            );
            println!(
                "window width {width}: artwork {}x{}",
                artwork.width(),
                artwork.height()
            );
        }
        window.close();
    }

    #[test]
    #[ignore = "requires a native GTK display; run with --ignored --test-threads=1"]
    fn fullscreen_highlight_changes_only_when_active_line_changes() {
        gtk4::init().expect("GTK display");
        let data = LyricsData {
            track_id: "0123456789abcdef".to_owned(),
            source: "lrclib".to_owned(),
            kind: LyricsKind::Synced,
            lines: vec![
                crate::lyrics::LyricLine { text: "One".to_owned(), start_ms: Some(0), end_ms: Some(1000), words: vec![] },
                crate::lyrics::LyricLine { text: "Two".to_owned(), start_ms: Some(1000), end_ms: None, words: vec![] },
            ],
            message: None,
        }
        .validate()
        .expect("valid lyrics");
        let mut fullscreen = build_fullscreen_lyrics();
        assert!(!fullscreen.set_active(&data, None, 0));
        assert!(fullscreen.set_active(&data, Some(0), 0));
        for _ in 0..10 {
            assert!(
                !fullscreen.set_active(&data, Some(0), 0),
                "unchanged ticks must not restart scrolling"
            );
        }
        assert!(fullscreen.set_active(&data, Some(1), 1000));
        assert!(fullscreen.set_active(&data, None, 2000));
        assert!(!fullscreen.set_active(&data, None, 2000));
    }

    #[test]
    #[ignore = "requires a native GTK display; run with --ignored --test-threads=1"]
    fn karaoke_fill_touches_one_label_and_only_when_the_fill_moves() {
        use crate::lyrics::LyricWord;
        gtk4::init().expect("GTK display");
        let word = |text: &str, start: u64, end: u64| LyricWord {
            text: format!("{text} "),
            start_ms: Some(start),
            end_ms: Some(end),
        };
        let data = LyricsData {
            track_id: "0123456789abcdef".to_owned(),
            source: "lrclib".to_owned(),
            kind: LyricsKind::Synced,
            lines: vec![crate::lyrics::LyricLine {
                text: "I been tryna call".to_owned(),
                start_ms: Some(27_395),
                end_ms: Some(28_960),
                words: vec![
                    word("I", 27_395, 27_549),
                    word("been", 27_549, 27_740),
                    word("tryna", 27_740, 28_077),
                    word("call".trim_end(), 28_077, 28_960),
                ],
            }],
            message: None,
        }
        .validate()
        .expect("karaoke lyrics");
        let label = gtk4::Label::new(Some("I been tryna call"));
        let labels = vec![label.clone()];
        let mut fill = None;

        paint_karaoke_line(&labels, &data, 0, 27_400, &mut fill);
        let first = fill;
        assert!(first.is_some(), "the fill must be tracked");
        assert!(label.text().as_str().starts_with("I been tryna call"));

        // A tick inside the same character changes nothing: the tracked
        // signature stays put, so the renderer never touches the widget.
        paint_karaoke_line(&labels, &data, 0, 27_402, &mut fill);
        assert_eq!(fill, first, "an unchanged character must not repaint");

        // Advancing the fill repaints, and the text still reads as the line.
        paint_karaoke_line(&labels, &data, 0, 28_500, &mut fill);
        assert_ne!(fill, first, "a moved fill must repaint");
        assert_eq!(label.text().as_str(), "I been tryna call");

        // A line without word timings keeps its plain text and is painted once.
        let plain = gtk4::Label::new(Some("No words"));
        let plain_labels = vec![plain.clone()];
        let mut plain_fill = None;
        let untimed = LyricsData {
            track_id: "0123456789abcdef".to_owned(),
            source: "lrclib".to_owned(),
            kind: LyricsKind::Synced,
            lines: vec![crate::lyrics::LyricLine {
                text: "No words".to_owned(),
                start_ms: Some(0),
                end_ms: Some(1000),
                words: vec![],
            }],
            message: None,
        }
        .validate()
        .expect("line-synced lyrics");
        paint_karaoke_line(&plain_labels, &untimed, 0, 500, &mut plain_fill);
        assert_eq!(plain.text().as_str(), "No words");
        let remembered = plain_fill;
        paint_karaoke_line(&plain_labels, &untimed, 0, 900, &mut plain_fill);
        assert_eq!(plain_fill, remembered, "a line-synced row must not repaint");
    }

    #[test]
    #[ignore = "requires a native GTK display; run with --ignored --test-threads=1"]
    fn a_sung_line_keeps_its_fill_until_a_seek_takes_it_back() {
        use crate::lyrics::LyricWord;
        gtk4::init().expect("GTK display");
        let line = |text: &str, start: u64, end: u64| crate::lyrics::LyricLine {
            text: text.to_owned(),
            start_ms: Some(start),
            end_ms: Some(end),
            words: vec![LyricWord {
                text: text.to_owned(),
                start_ms: Some(start),
                end_ms: Some(end),
            }],
        };
        let data = LyricsData {
            track_id: "0123456789abcdef".to_owned(),
            source: "lrclib".to_owned(),
            kind: LyricsKind::Synced,
            lines: vec![line("one", 0, 1000), line("two", 1000, 2000)],
            message: None,
        }
        .validate()
        .expect("karaoke lyrics");
        let labels: Vec<gtk4::Label> = data
            .lines
            .iter()
            .map(|line| {
                let label = gtk4::Label::new(Some(line.text.as_str()));
                label.add_css_class("lyric-text");
                label
            })
            .collect();
        let mut fill = None;

        paint_karaoke_line(&labels, &data, 0, 500, &mut fill);
        assert!(
            labels[0].has_css_class("lyric-karaoke"),
            "the line being sung is painted"
        );

        // Moving on leaves the finished line with its fill.
        handover_lyric_fill(&labels, &data, Some(0), Some(1), 1000);
        assert!(
            labels[0].has_css_class("lyric-karaoke"),
            "a finished line keeps its fill"
        );
        assert!(!labels[0].has_css_class("active"));

        // A backwards seek turns that line back into an upcoming one.
        paint_karaoke_line(&labels, &data, 1, 1500, &mut fill);
        assert!(labels[1].has_css_class("lyric-karaoke"));
        handover_lyric_fill(&labels, &data, Some(1), Some(0), 0);
        assert!(
            labels[1].has_css_class("lyric-text"),
            "a seek gives the fill back"
        );
        assert!(!labels[1].has_css_class("lyric-karaoke"));
    }

    #[test]
    #[ignore = "requires a native GTK display; run with --ignored --test-threads=1"]
    fn past_lines_are_tagged_at_the_boundary_and_retagged_after_a_seek() {
        gtk4::init().expect("GTK display");
        let labels: Vec<gtk4::Label> = (0..6).map(|_| gtk4::Label::new(Some("line"))).collect();
        let tagged = |value: &gtk4::Label| value.css_classes().iter().any(|c| c.as_str() == "past");
        let mut marked = 0usize;

        mark_past_lines(&labels, Some(0), &mut marked);
        mark_past_lines(&labels, Some(3), &mut marked);
        assert!(tagged(&labels[2]), "a passed line recedes");
        assert!(!tagged(&labels[3]), "the line being sung does not");
        assert!(!tagged(&labels[4]), "and neither does what is coming");
        assert_eq!(marked, 3);

        // Seeking back is the only case that walks the sheet, and it has to
        // clear the tags or the second verse would stay dimmed.
        mark_past_lines(&labels, Some(1), &mut marked);
        assert_eq!(marked, 1);
        assert!(!tagged(&labels[2]), "a line ahead of the playhead is upcoming again");
        assert!(tagged(&labels[0]));

        mark_past_lines(&labels, None, &mut marked);
        assert_eq!(marked, 0);
        assert!(!tagged(&labels[0]), "before the first line nothing is past");
    }

    #[test]
    fn progress_seek_targets_are_clamped() {
        assert_eq!(seek_target(0.5, 200_000), Some(100_000));
        assert_eq!(seek_target(-1.0, 200_000), Some(0));
        assert_eq!(seek_target(2.0, 200_000), Some(199_900));
        assert_eq!(seek_target(f64::NAN, 200_000), None);
        assert_eq!(seek_target(0.5, 0), None);
    }

    #[test]
    fn an_unknown_position_keeps_the_bar_where_a_seek_left_it() {
        // A flush seek makes GStreamer report no position for a moment. That
        // must not look like the song restarted: the bar holds on the target.
        assert_eq!(bar_elapsed(Some(15_000), 0.5, 30_000), 15_000);
        assert_eq!(bar_elapsed(None, 0.5, 30_000), 15_000);
        assert_eq!(bar_elapsed(None, 0.75, 30_000), 22_500);
        assert_eq!(bar_elapsed(Some(0), 0.5, 30_000), 0);
        assert_eq!(bar_elapsed(None, 0.0, 30_000), 0);
        assert_eq!(bar_elapsed(Some(40_000), 0.0, 30_000), 30_000);
    }

    #[test]
    fn dragging_the_progress_bar_defers_seeking_until_release() {
        let mut scrub = ScrubState::default();
        assert!(!scrub.holds_bar());

        scrub.begin_drag(Some(1), 180_000);
        assert!(scrub.holds_bar());
        assert_eq!(scrub.preview_duration(), 180_000);

        // Motion events during the drag only preview the clock without seeking.
        assert_eq!(scrub.on_value_changed(), ScrubValueAction::PreviewOnly);
        assert_eq!(scrub.on_value_changed(), ScrubValueAction::PreviewOnly);
        assert!(scrub.holds_bar());

        // An unrelated mouse button release does not terminate the active drag.
        assert!(!scrub.end_drag(Some(3)));
        assert!(scrub.holds_bar());

        // Releasing the drag button commits one seek and stops holding the bar.
        assert!(scrub.end_drag(Some(1)));
        assert!(!scrub.holds_bar());
        assert_eq!(scrub.preview_duration(), 0);
    }

    #[test]
    fn releasing_without_moving_does_not_issue_a_seek() {
        let mut scrub = ScrubState::default();
        scrub.begin_drag(Some(1), 180_000);
        assert!(!scrub.end_drag(Some(1)));
        assert!(!scrub.holds_bar());
    }

    #[test]
    fn non_drag_value_changes_debounce_and_cancel_cleanly() {
        let mut scrub = ScrubState::default();
        assert_eq!(scrub.on_value_changed(), ScrubValueAction::ScheduleCommit);
        assert!(scrub.holds_bar());
        assert!(scrub.take_scheduled_commit());
        assert!(!scrub.holds_bar());
        assert!(!scrub.take_scheduled_commit());

        // Track changes cancel pending debounced seeks.
        assert_eq!(scrub.on_value_changed(), ScrubValueAction::ScheduleCommit);
        scrub.cancel();
        assert!(!scrub.holds_bar());
        assert!(!scrub.take_scheduled_commit());
    }

    /// Renders the widget at its current style and returns one pixel, so a CSS
    /// transition can be observed frame by frame.
    fn sample(widget: &gtk4::Widget) -> Option<Vec<u8>> {
        let width = widget.width().max(1);
        let height = widget.height().max(1);
        let paintable = gtk4::WidgetPaintable::new(Some(widget));
        let snapshot = gtk4::Snapshot::new();
        paintable.snapshot(&snapshot, f64::from(width), f64::from(height));
        let node = snapshot.to_node()?;
        let native = widget.native()?;
        let renderer = native.renderer()?;
        // The explicit viewport keeps the texture at the widget's size even when
        // the widget itself paints nothing (a transparent box renders tiny).
        let viewport =
            gtk4::graphene::Rect::new(0.0, 0.0, width as f32, height as f32);
        let texture = renderer.render_texture(&node, Some(&viewport));
        // Read the pixels in memory: a PNG per frame puts encode and disk I/O
        // between samples, which misses a 120 ms transition on a loaded
        // machine. A window manager can resize the toplevel mid-run, so index
        // by the texture's own geometry rather than the widget's.
        let texture_width = texture.width().max(1) as usize;
        let texture_height = texture.height().max(1) as usize;
        if texture_width < 32 || texture_height < 32 {
            return None;
        }
        let mut downloader = gtk4::gdk::TextureDownloader::new(&texture);
        downloader.set_format(gtk4::gdk::MemoryFormat::R8g8b8a8);
        let (bytes, stride) = downloader.download_bytes();
        let data: &[u8] = bytes.as_ref();
        let x = texture_width / 2;
        let y = 12.min(texture_height - 1);
        let offset = y * stride + x * 4;
        Some(data.get(offset..offset + 4)?.to_vec())
    }

    fn pump(millis: u64) {
        let until = Instant::now() + Duration::from_millis(millis);
        while Instant::now() < until {
            while glib::MainContext::default().pending() {
                glib::MainContext::default().iteration(false);
            }
            std::thread::sleep(Duration::from_millis(1));
        }
    }

    /// Restarts the fade up to three times and samples every frame: a starved
    /// frame must not skip past the intermediate opacity.
    fn assert_fade_animates(layer: &gtk4::Box, duration: Duration, name: &str) {
        let animated = (0..3).any(|_| {
            fade_in(layer, duration);
            let deadline = Instant::now() + duration + Duration::from_millis(100);
            while Instant::now() < deadline {
                pump(1);
                let opacity = layer.opacity();
                if opacity > 0.0 && opacity < 1.0 {
                    return true;
                }
            }
            false
        });
        assert!(animated, "{name} did not animate");
        pump(duration.as_millis() as u64 + 100);
        assert!(layer.opacity() > 0.99, "{name} did not finish");
    }

    #[test]
    #[ignore = "requires a native GTK display; run with --ignored --test-threads=1"]
    fn css_transitions_and_tick_fades_animate_and_honour_reduce_animation() {
        gtk4::init().expect("GTK display");
        install_css();
        let settings = gtk4::Settings::default().expect("GTK settings");
        settings.set_gtk_enable_animations(true);

        let window = gtk4::Window::new();
        window.set_default_size(240, 100);
        // Entries carry the same stylesheet transition as buttons and rows, and
        // have no hover rule, so a class swap is a deterministic trigger.
        let entry = gtk4::Entry::new();
        entry.add_css_class("settings-entry");
        entry.set_size_request(200, 40);
        entry.set_halign(gtk4::Align::Start);
        entry.set_valign(gtk4::Align::Center);
        window.set_child(Some(&entry));
        window.present();
        pump(120);
        let widget = entry.clone().upcast::<gtk4::Widget>();
        let idle = sample(&widget).expect("idle sample");

        // A starved frame can land after the 120 ms window, so each attempt
        // retries the swap instead of failing on one missed frame.
        let mut changed = idle.clone();
        let animating = (0..3).any(|attempt| {
            if attempt > 0 {
                entry.remove_css_class("sidebar-entry");
                entry.add_css_class("settings-entry");
                pump(200);
            }
            entry.remove_css_class("settings-entry");
            entry.add_css_class("sidebar-entry");
            let mut frames = Vec::new();
            let deadline = Instant::now() + Duration::from_millis(400);
            while Instant::now() < deadline {
                pump(1);
                if let Some(pixel) = sample(&widget) {
                    frames.push(pixel);
                }
            }
            if let Some(last) = frames.last() {
                changed = last.clone();
            }
            frames
                .iter()
                .any(|frame| *frame != idle && *frame != changed)
        });
        assert_ne!(idle, changed, "the class change did not change the colour");
        assert!(
            animating,
            "the change snapped to its end colour: no intermediate frame was painted"
        );

        // Reduce animation applies the same change without a transition.
        settings.set_gtk_enable_animations(false);
        entry.remove_css_class("sidebar-entry");
        entry.add_css_class("settings-entry");
        // One frame, not the whole 120 ms: a transition would still be moving.
        pump(20);
        let reduced = sample(&widget).expect("reduced sample");
        assert_eq!(
            reduced, idle,
            "reduce animation still animated the class change"
        );

        // The tick-driven fades share the same switch.
        let layer = gtk4::Box::new(gtk4::Orientation::Vertical, 0);
        layer.set_size_request(120, 60);
        layer.add_css_class("tint-immersive");
        let host = gtk4::Window::new();
        host.set_child(Some(&layer));
        host.present();
        pump(80);
        fade_in(&layer, crate::motion::TINT);
        pump(2);
        assert_eq!(
            layer.opacity(),
            1.0,
            "reduce animation did not skip the tint fade"
        );

        settings.set_gtk_enable_animations(true);
        assert_fade_animates(&layer, crate::motion::TINT, "tint crossfade");
        // The immersive entry uses the same helper over its own duration.
        assert_fade_animates(&layer, crate::motion::IMMERSIVE, "immersive fade");

        host.close();
        window.close();
    }

    #[test]
    #[ignore = "requires a native GTK display; run with --ignored --test-threads=1"]
    fn display_level_tint_providers_paint_only_their_own_surface() {
        gtk4::init().expect("GTK display");
        let display = gdk::Display::default().expect("GTK display");
        let tint = crate::tint::Tint {
            base: [200, 40, 60],
            accent: [40, 120, 200],
        };

        let window = gtk4::Window::new();
        window.set_default_size(340, 140);
        let row = gtk4::Box::new(gtk4::Orientation::Horizontal, 12);
        let hero = gtk4::Box::new(gtk4::Orientation::Vertical, 0);
        hero.add_css_class("tint-hero");
        hero.set_size_request(140, 80);
        hero.set_valign(gtk4::Align::Start);
        hero.append(&label("Hero", "card-title"));
        let immersive = gtk4::Box::new(gtk4::Orientation::Vertical, 0);
        immersive.add_css_class("tint-immersive");
        immersive.set_size_request(140, 80);
        immersive.set_valign(gtk4::Align::Start);
        immersive.append(&label("Immersive", "card-title"));
        row.append(&hero);
        row.append(&immersive);
        window.set_child(Some(&row));
        window.present();
        pump(120);

        let hero_widget = hero.clone().upcast::<gtk4::Widget>();
        let immersive_widget = immersive.clone().upcast::<gtk4::Widget>();
        let hero_before = sample(&hero_widget).expect("hero sample");
        let immersive_before = sample(&immersive_widget).expect("immersive sample");

        let hero_provider = gtk4::CssProvider::new();
        gtk4::style_context_add_provider_for_display(
            &display,
            &hero_provider,
            gtk4::STYLE_PROVIDER_PRIORITY_APPLICATION + 1,
        );
        hero_provider.load_from_string(&crate::tint::hero_css(&tint));
        pump(150);
        let hero_after = sample(&hero_widget).expect("hero sample");
        let immersive_after = sample(&immersive_widget).expect("immersive sample");
        assert_ne!(hero_before, hero_after, "the hero tint did not paint");
        assert_eq!(
            immersive_before, immersive_after,
            "the hero tint leaked onto the immersive surface"
        );

        let immersive_provider = gtk4::CssProvider::new();
        gtk4::style_context_add_provider_for_display(
            &display,
            &immersive_provider,
            gtk4::STYLE_PROVIDER_PRIORITY_APPLICATION + 1,
        );
        immersive_provider.load_from_string(&crate::tint::immersive_css(&tint));
        pump(150);
        let immersive_tinted = sample(&immersive_widget).expect("immersive sample");
        assert_ne!(
            immersive_after, immersive_tinted,
            "the immersive tint did not paint"
        );

        window.close();
    }

    #[test]
    #[ignore = "requires a native GTK display; run with --ignored --test-threads=1"]
    fn device_picker_lists_name_kind_and_playing_state() {
        gtk4::init().expect("GTK display");
        let row = crate::playback_sync::device_row_content(
            &crate::playback_sync::DeviceRow {
                id: "desktop-two".into(),
                name: "Living Room".into(),
                kind: "desktop".into(),
                playing: true,
                active: false,
                track_title: Some("Test Song".into()),
                position_ms: 0,
            },
            false,
        );
        let mut labels = Vec::new();
        collect_labels(row.upcast_ref::<gtk4::Widget>(), &mut labels);
        assert!(labels.iter().any(|text| text.as_str() == "Living Room"));
        assert!(labels.iter().any(|text| text.as_str() == "desktop · Playing"));
    }

    #[test]
    #[ignore = "requires a native GTK display; run with --ignored --test-threads=1"]
    fn the_local_device_row_is_the_listen_here_target() {
        gtk4::init().expect("GTK display");
        let row = crate::playback_sync::device_row_content(
            &crate::playback_sync::DeviceRow {
                id: "desktop-one".into(),
                name: "Studio".into(),
                kind: "desktop".into(),
                playing: true,
                active: false,
                track_title: None,
                position_ms: 0,
            },
            true,
        );
        let mut labels = Vec::new();
        collect_labels(row.upcast_ref::<gtk4::Widget>(), &mut labels);
        assert!(labels
            .iter()
            .any(|text| text.as_str() == "This device · Playing"));
    }

    fn collect_labels(widget: &gtk4::Widget, labels: &mut Vec<String>) {
        if let Some(label) = widget.downcast_ref::<gtk4::Label>() {
            labels.push(label.text().to_string());
        }
        let mut child = widget.first_child();
        while let Some(widget) = child {
            collect_labels(&widget, labels);
            child = widget.next_sibling();
        }
    }
}
