# backend/core/models/ws_events.py
"""
Typed WebSocket event layer — one class per (category, type) pair.

`CATEGORY`/`TYPE` are class-level, never passed at call sites; the model's own
fields ARE the wire `data` payload. `AudioStateMachine.broadcast(event)`
serializes the model and wraps it in the `{category, type, origin, data,
timestamp}` envelope. No event carries the audio state beside its own
payload: the state is an event of its own (`source/state`).

The model is the payload documentation: each class docstring names its
consumers (frontend store/handler, Milo-Mac where applicable).
"""
import time
from typing import Any, ClassVar, Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

from backend.core.models.audio_wire import AudioState, PositionAnchor
from backend.core.models.notices import SetAsideNotice
from backend.core.models.session import EndReason
from backend.core.network.models import NetworkStatus
from backend.core.models.settings_config import (
    AudioNormalizationConfig,
    AudioResumeConfig,
    AudioStopConfig,
    BtRemoteConfig,
    BtRemoteStepsConfig,
    DockAppsConfig,
    DockVolumeConfig,
    IrRemoteStepsConfig,
    LogRetentionConfig,
    MacRocConfig,
    MusicLibrarySettingsConfig,
    QobuzSettingsConfig,
    RadioSettingsConfig,
    RotaryStepsConfig,
    ScreenBrightnessConfig,
    ScreenColorFilterConfig,
    ScreenEdgeInsetConfig,
    ScreenThemeConfig,
    ScreenAutoPlayerConfig,
    ScreenTimeoutConfig,
    ScreenUiScaleConfig,
    SpotifySettingsConfig,
    VolumeLimitsConfig,
    VolumeStartupConfig,
    VolumeStepsConfig,
)


class WsEvent(BaseModel):
    """Base WS event; subclasses set CATEGORY/TYPE and declare payload fields.

    An unknown field is refused, not dropped: the model's fields ARE the
    wire, so a producer passing one the model no longer declares sends
    something no consumer receives — loudly now, where it was silent.
    """

    model_config = ConfigDict(extra="forbid")

    CATEGORY: ClassVar[str]
    TYPE: ClassVar[str]
    # True on models whose None fields must be absent from the wire, not null.
    EXCLUDE_NONE: ClassVar[bool] = False

    @property
    def origin(self) -> str:
        """Envelope origin: the event's `source` field, falling back to CATEGORY."""
        return getattr(self, "source", None) or self.CATEGORY

    def wire_data(self) -> Dict[str, Any]:
        """The envelope `data` payload."""
        return self.model_dump(exclude_none=self.EXCLUDE_NONE)

    def to_envelope(self, data: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """The full wire envelope. `data` defaults to the model's own
        payload (`wire_data()`)."""
        return {
            "category": self.CATEGORY,
            "type": self.TYPE,
            "origin": self.origin,
            "data": data if data is not None else self.wire_data(),
            "timestamp": time.time(),
        }


# =============================================================================
# SYSTEM (core state machine)
# =============================================================================

class SystemHostnameConflictChanged(WsEvent):
    """Whether the unit is advertised under its own name: `hostname_conflict` is
    true when another device on the network holds `expected_name`, and the unit then
    answers as `advertised_name`.

    App.vue hostname-conflict banner (milo.local advertised under another name).
    """
    CATEGORY = "system"
    TYPE = "hostname_conflict_changed"
    source: Literal["system"] = "system"
    hostname_conflict: bool
    advertised_name: Optional[str]
    local_ip: Optional[str]
    expected_name: str


class SystemTimezoneChanged(WsEvent):
    """The unit's time zone changed. `latitude` and `longitude` are the zone's
    reference point, from which the screen's automatic theme reads the time of
    sunset.

    App.vue → settingsStore.daylightLocation, which the kiosk's `auto` theme
    reads its sunset from. The zone moves from any browser (Language settings,
    or the first one adopting its own zone) and the kiosk never resyncs on its
    own, so the new point travels with the change.
    """
    CATEGORY = "system"
    TYPE = "timezone_changed"
    timezone: Optional[str]
    latitude: Optional[float]
    longitude: Optional[float]


class SystemNoticesChanged(WsEvent):
    """The files Milō could not read and set aside, as far as the owner has not
    acknowledged them: the whole list, after one was added or acknowledged. Each
    started again from its defaults, and its bytes are kept beside it.

    App.vue → systemStore.notices, the banner naming the files. The list is
    persisted (core/system/notices.py) and read again by
    `GET /api/system/notices` at every resync, and it rides in
    `system/initial_state`: the set-asides of a boot happen before any client
    listens.
    """
    CATEGORY = "system"
    TYPE = "notices_changed"
    notices: List[SetAsideNotice]


class SystemPowerRequested(WsEvent):
    """The unit is about to restart (`restart`) or shut down (`shutdown`), as
    asked by `POST /api/system/restart` or `POST /api/system/shutdown`. It is
    sent before the request is answered and about two seconds before the unit
    goes down. `action` is null when the system then refused (a package install
    holds the shutdown, say): the unit stays up, and what was drawn on the first
    event is undone.

    App.vue → systemStore.powerAction, which draws the screen the unit goes
    down behind (PowerOffView) on every page open on it, the kiosk included,
    whichever screen pressed the button. It has no read: the handshake of the
    backend that comes back clears it.
    """
    CATEGORY = "system"
    TYPE = "power_requested"
    action: Optional[Literal["restart", "shutdown"]]


class SystemBackendError(WsEvent):
    """An error the backend logged, forwarded as it was written.

    App.vue error toast — forwarded backend ERROR log records.
    """
    CATEGORY = "system"
    TYPE = "backend_error"
    message: str


class SystemInitialState(WsEvent):
    """The answer to a client's `ready`, sent to that client only: the audio state
    in `state`, whether first-boot setup is complete, whether the unit is running
    its own Wi-Fi access point, the files set aside that the owner has not
    acknowledged (`notices`), and `server_instance`, which changes every time the
    backend starts. `GET /api/initial-state` answers the same object.

    Handshake reply (ws/manager) — sent to the single ready client, never
    broadcast — and the body of its HTTP fallback, `GET /api/initial-state`
    (api/health, for the captive-portal browser). App.vue → unifiedAudioStore (`state`, the AudioState),
    settingsStore (`setup_completed`, `hotspot_active`), systemStore
    (`notices`), and App.vue itself (`server_instance`: a new one means the
    backend restarted, and the dock is revealed).
    """
    CATEGORY = "system"
    TYPE = "initial_state"
    state: Dict[str, Any]
    setup_completed: bool
    hotspot_active: bool
    notices: List[SetAsideNotice]
    server_instance: str


# =============================================================================
# SOURCE (all audio sources — never source-specific categories)
# =============================================================================

class AudioStateChanged(AudioState, WsEvent):
    """The whole audio state, sent whenever one of its fields changes and only then.
    The playhead moving at its own pace is not a change: a jump of it is
    `source/position`.

    App.vue → unifiedAudioStore (strict Zod schema); Milo-Mac
    (WebSocketService → MiloAudioState.decode); core/push reads it to know a
    Now Playing push is due. Its fields are the AudioState's, so `data` is the
    same object `GET /api/audio/state` returns.
    """
    CATEGORY = "source"
    TYPE = "state"

    @property
    def origin(self) -> str:
        return self.source.value

    def wire_data(self) -> Dict[str, Any]:
        return self.model_dump(mode="json")


class SourcePosition(WsEvent):
    """A discontinuity of the playhead — a seek, a skip, or a reading more than 2000
    ms from where the anchor says it should be. Never a tick. A client ignores a
    `session_id` that is not its state's.

    App.vue → unifiedAudioStore (Zod `source.position`).
    """
    CATEGORY = "source"
    TYPE = "position"
    source: str
    session_id: str
    position: PositionAnchor


class SourceSessionEnded(WsEvent):
    """A session ended, for `reason`. Sent before the state that follows, so a
    client always reads the end before the state it led to.

    App.vue → podcastStore (`eof`: the episode was played to its end, marked
    listened). Nothing else reads it today.
    """
    CATEGORY = "source"
    TYPE = "session_ended"
    source: str
    session_id: str
    reason: EndReason

    def wire_data(self) -> Dict[str, Any]:
        return self.model_dump(mode="json")


class SourceErrorReason:
    """The codes SourceError.reason may carry.

    Each has one localized string per language in `audioSources.errors.*`; a
    code with no entry falls back to the generic one, so the banner is never
    empty. Adding a code means adding that string to the eight locales — the
    frontend's SOURCE_ERROR_KEYS table is what pins the two lists together.
    """
    STREAM_DISCONNECTED = "stream_disconnected"   # the stream dropped mid-playback
    STREAM_LOAD_FAILED = "stream_load_failed"     # the stream never opened
    TRACK_LOAD_FAILED = "track_load_failed"       # the sender refused this track
    PLAYBACK_FAILED = "playback_failed"           # playback could not start
    SERVICE_UNREACHABLE = "service_unreachable"   # the external service is down
    DISC_UNREADABLE = "disc_unreadable"           # the disc in the drive is not an audio CD Milō can read
    # A login the service refused, and why. Kept apart because the user's next
    # step differs: upgrade the account, sign in again, or wait for the service.
    PREMIUM_REQUIRED = "premium_required"         # the account's tier is refused
    CREDENTIALS_REFUSED = "credentials_refused"   # the account's credentials are refused
    PROVIDER_UNAVAILABLE = "provider_unavailable"  # the service's own servers are down
    CONNECTION_REFUSED = "connection_refused"     # refused for any other reason


class SourceError(WsEvent):
    """An operation of `source` failed — a station that will not tune, a command the
    player refused — while the source itself keeps working. `reason` is a code,
    never a sentence: the client words it in its own language.

    App.vue maps `reason` via SOURCE_ERROR_KEYS to a localized banner detail;
    SourceErrorCleared dismisses it.

    The banner half of the two error mechanisms: an *operation* failed (a station
    that will not tune, a command the daemon refused) while the source stays
    usable. The source being down is a state instead — `service: failed` in
    the state — and no consumer should infer one from the other.

    A code, never a sentence: this text is read by a user who chose one of eight
    languages, so the wording belongs to the frontend. The technical detail stays
    on this side, in the log line each producer writes next to the broadcast.
    """
    CATEGORY = "source"
    TYPE = "error"
    source: str
    reason: str  # see SourceErrorReason


class SourceErrorCleared(WsEvent):
    """The failure `source/error` reported for `source` is over.

    App.vue dismisses the error banner when data.source matches the displayed error.
    """
    CATEGORY = "source"
    TYPE = "error_cleared"
    source: str


# source/favorite_* is a union discriminated by data.source (radio | podcast).

class RadioFavoriteAdded(WsEvent):
    """A station was added to the radio favorites.

    radioStore favorites sync.
    """
    CATEGORY = "source"
    TYPE = "favorite_added"
    source: Literal["radio"] = "radio"
    station_id: str


class RadioFavoriteRemoved(WsEvent):
    """A station was removed from the radio favorites.

    radioStore favorites sync.
    """
    CATEGORY = "source"
    TYPE = "favorite_removed"
    source: Literal["radio"] = "radio"
    station_id: str


class RadioFavoriteModified(WsEvent):
    """A favorite station was edited; `station` is the station as saved, with its
    `id` and `is_favorite`.

    radioStore metadata edit sync; station dict carries id + is_favorite.
    """
    CATEGORY = "source"
    TYPE = "favorite_modified"
    source: Literal["radio"] = "radio"
    station: Dict[str, Any]


class PodcastFavoriteAdded(WsEvent):
    """A podcast was subscribed to; `podcast` is the subscription.

    podcastStore subscriptions sync; podcast = the subscription dict.
    """
    CATEGORY = "source"
    TYPE = "favorite_added"
    source: Literal["podcast"] = "podcast"
    podcast: Dict[str, Any]


class PodcastFavoriteRemoved(WsEvent):
    """A podcast subscription was removed.

    podcastStore subscriptions sync.
    """
    CATEGORY = "source"
    TYPE = "favorite_removed"
    source: Literal["podcast"] = "podcast"
    uuid: str


class MusicLibraryStoragesChanged(WsEvent):
    """The storage spaces the music library is read from changed, or a scan of them
    started or ended.

    musicLibraryStore.applyStorages — the storage spaces music is browsed from.

    Pushed on every mount, unmount, rename, forget and share write, and on each
    poll while a Navidrome scan runs. Sent as the whole list, not a delta: it is
    one short entry per USB key and share, and a delta would need a replay path
    for the pushes a backgrounded tab slept through.

    Each entry is ``{kind, id, name, mountpoint, mounted, library_id,
    track_count, album_count, missing_count}``. ``scanning`` rides along because
    a scan is precisely what makes those counts move — one event, so a tab can
    never hold a storage list and a scan flag that disagree.

    Whether the catalog answers is not here: it is the audio state's
    `availability.music_library` (`catalog_unavailable` while Navidrome is not
    answering — every count above then reads zero, which only that tells apart
    from a storage space holding nothing).
    """
    CATEGORY = "source"
    TYPE = "storages_changed"
    source: Literal["music_library"] = "music_library"
    storages: List[Dict[str, Any]]
    scanning: bool


class MusicLibraryCoverFound(WsEvent):
    """Milō found online a cover the music library had none for: an album's,
    whose files carry no picture, or an artist's photo.

    musicLibraryStore.handleCoverFound — draws the cover where it was missing.

    `cover_id` is the id the rows already carry (``al-<album id>`` or
    ``ar-<artist id>``), so a client asks for that cover again. Its cover route
    serves only what Milō holds and never waits on the online lookup: it
    answered 404 the first time, and without this push the image already
    drawn as missing would stay so until the page is rebuilt. A push missed
    by a sleeping tab costs only that redraw.
    """
    CATEGORY = "source"
    TYPE = "cover_found"
    source: Literal["music_library"] = "music_library"
    cover_id: str


class SpotifyProfilesChanged(WsEvent):
    """The Spotify accounts Milō keeps signed in changed.

    spotifyStore.applyProfiles — the Spotify accounts Milō keeps.

    Pushed when a profile is kept, described (the name and picture Spotify
    gives, read after the sign-in) or forgotten. None of that moves the audio
    state: a cast from a new account names it there before its profile exists,
    so a list read at that moment lacks the profile it is about to show. Sent
    whole, exactly as `GET /api/spotify/profiles` answers it: one short entry
    per account, ``{username, name, spotify_name, avatar_url}``. Which one is
    signed in is the audio state's `details.account`, never a flag here.
    """
    CATEGORY = "source"
    TYPE = "profiles_changed"
    source: Literal["spotify"] = "spotify"
    profiles: List[Dict[str, Any]]


# =============================================================================
# VOLUME
# =============================================================================

# How a screen shows a volume change; VolumeChanged's docstring lists the values.
VolumeDisplay = Literal["bar", "panel", "none"]


class VolumeChanged(WsEvent):
    """The volume changed. `state` is the whole volume state, the object `GET
    /api/volume/state` answers in `data`; `display` says how a screen shows this
    change: `bar` (the volume bar), `panel` (the full-screen Volume panel on the
    unit's own screen, the bar elsewhere — what a remote control asks for) or
    `none` (shown nowhere: a room's or a zone's own level or mute, a
    reconnection's sync, a heal, a new screen's snapshot, a request sent with
    `show_bar` false).

    unifiedAudioStore (VolumeStateSchema); Milo-Mac reads state.global_volume_db,
    state.mode and multiroom_enabled (mirror of state.mode == "multiroom"), and
    each client's volume_db/mute/available and each zone's
    average_volume_db/all_muted (MultiroomVolume — milo_mac_contract.json).
    """
    CATEGORY = "volume"
    TYPE = "volume_changed"
    display: VolumeDisplay
    multiroom_enabled: bool
    state: Dict[str, Any]  # VolumeState.to_dict()


# =============================================================================
# SETTINGS (envelope: {source: "settings", config|limits|language: …})
# =============================================================================

class SettingsEvent(WsEvent):
    """Base for settings events; category and origin fixed to "settings"."""
    CATEGORY = "settings"
    source: Literal["settings"] = "settings"


class LanguageChanged(SettingsEvent):
    """The interface language changed.

    App.vue switches the i18n locale.
    """
    TYPE = "language_changed"
    language: str


class VolumeLimitsChanged(SettingsEvent):
    """The volume limits changed; `limits` is the `volume_limits` key of `GET
    /api/settings/bulk`.

    App.vue settings listener; Milo-Mac reads limits.min_db/max_db.
    """
    TYPE = "volume_limits_changed"
    limits: VolumeLimitsConfig


class VolumeStartupChanged(SettingsEvent):
    """The volume the unit starts at changed.

    App.vue settings listener.
    """
    TYPE = "volume_startup_changed"
    config: VolumeStartupConfig


class VolumeStepsChanged(SettingsEvent):
    """The volume step of the on-screen − / + buttons changed.

    App.vue settings listener.
    """
    TYPE = "volume_steps_changed"
    config: VolumeStepsConfig


class RotaryStepsChanged(SettingsEvent):
    """The rotary encoder's volume step changed.

    App.vue settings listener.
    """
    TYPE = "rotary_steps_changed"
    config: RotaryStepsConfig


class BtRemoteStepsChanged(SettingsEvent):
    """The Bluetooth remote's volume step changed.

    App.vue settings listener.
    """
    TYPE = "bt_remote_steps_changed"
    config: BtRemoteStepsConfig


class IrRemoteStepsChanged(SettingsEvent):
    """The IR remote's volume step changed.

    App.vue settings listener.
    """
    TYPE = "ir_remote_steps_changed"
    config: IrRemoteStepsConfig


class DockAppsChanged(SettingsEvent):
    """The sources and features shown in the dock changed; `config` is the
    `dock_apps` key of `GET /api/settings/bulk`.

    App.vue dock refresh; Milo-Mac reads config.enabled_apps.
    """
    TYPE = "dock_apps_changed"
    config: DockAppsConfig


class DockVolumeChanged(SettingsEvent):
    """Where the dock offers the volume control changed, screen by screen;
    `config` is the `dock_volume` key of `GET /api/settings/bulk`.

    App.vue settings listener → settingsStore.updateDockVolume, read by the Dock.
    """
    TYPE = "dock_volume_changed"
    config: DockVolumeConfig


class AudioStopChanged(SettingsEvent):
    """The delay after which a paused source is stopped changed.

    App.vue settings listener.
    """
    TYPE = "audio_stop_changed"
    config: AudioStopConfig


class AudioResumeChanged(SettingsEvent):
    """How long a source left with something to resume keeps it changed.

    App.vue settings listener.
    """
    TYPE = "audio_resume_changed"
    config: AudioResumeConfig


class AudioNormalizationChanged(SettingsEvent):
    """Which sources have their loudness evened out changed, or the switch the
    running go-librespot read did; `config` is the `audio_normalization` key
    of `GET /api/settings/bulk`.

    App.vue settings listener → settingsStore.updateAudioNormalization.

    go-librespot reads its switch only at its start, which SpotifySource
    announces with the same event (`spotify_applied`) — AudioPlaybackSettings.vue
    offers "restart to apply" while it differs from the stored `spotify`.
    """
    TYPE = "audio_normalization_changed"
    config: AudioNormalizationConfig


class ScreenTimeoutChanged(SettingsEvent):
    """The screen's sleep delay changed.

    App.vue settings listener.
    """
    TYPE = "screen_timeout_changed"
    config: ScreenTimeoutConfig


class ScreenBrightnessChanged(SettingsEvent):
    """The screen's brightness changed.

    App.vue settings listener.
    """
    TYPE = "screen_brightness_changed"
    config: ScreenBrightnessConfig


class ScreenAutoPlayerChanged(SettingsEvent):
    """Whether the screen opens the player on its own when playback starts changed.

    App.vue settings listener.
    """
    TYPE = "screen_auto_player_changed"
    config: ScreenAutoPlayerConfig


class ScreenUiScaleChanged(SettingsEvent):
    """The interface scale of the screen changed.

    App.vue settings listener.
    """
    TYPE = "screen_ui_scale_changed"
    config: ScreenUiScaleConfig


class ScreenColorFilterChanged(SettingsEvent):
    """The screen's color filter changed.

    App.vue settings listener.
    """
    TYPE = "screen_color_filter_changed"
    config: ScreenColorFilterConfig


class ScreenEdgeInsetChanged(SettingsEvent):
    """The strip of the panel the kiosk's enclosure hides changed.

    App.vue settings listener.
    """
    TYPE = "screen_edge_inset_changed"
    config: ScreenEdgeInsetConfig


class ScreenThemeChanged(SettingsEvent):
    """The interface theme changed.

    App.vue settings listener.
    """
    TYPE = "screen_theme_changed"
    config: ScreenThemeConfig


class MacRocChanged(SettingsEvent):
    """The settings of the Mac audio link changed, for both of its ends; `config` is
    the `mac_roc` key of `GET /api/settings/bulk`.

    App.vue settings listener (the Mac panel's form sync) and Milo-Mac, which
    applies the sender half of `config` to its roc-vad device.
    """
    TYPE = "mac_roc_changed"
    config: MacRocConfig


class MacCalibrationProgress(SettingsEvent):
    """A stage of the Mac link analysis started; `expected_seconds` is how long it
    should take.

    macLinkStore.handleCalibrationEvent — drives the Mac analysis's bar.

    `stage` is a key the frontend localizes ("measuring" | "computing").
    """
    TYPE = "mac_calibration_progress"
    stage: str
    expected_seconds: float = 0.0


class MacCalibrationResult(SettingsEvent):
    """The Mac link analysis finished with a proposal for both ends of the link, not
    yet applied.

    macLinkStore.handleCalibrationEvent — both halves of the link, proposed.

    Not applied by the analysis: the panel stages `config` on its controls and
    the write happens on Apply, through PUT /api/settings/mac-roc. `assumed`
    names what stood in for a measurement; the reasoning is logged, not sent.
    """
    TYPE = "mac_calibration_result"
    config: Dict[str, Any]
    predicted_latency_ms: Dict[str, int]
    measurements: Dict[str, Any]
    assumed: List[str] = Field(default_factory=list)


class MacCalibrationFailed(SettingsEvent):
    """The Mac link analysis reached no verdict; `reason` says why.

    macLinkStore.handleCalibrationEvent — the Mac analysis reached no verdict.

    `reason` is a localization key ("no_mac" | "several_macs" |
    "too_few_samples" | "probe_failed"); `detail` names what did not answer.
    """
    TYPE = "mac_calibration_failed"
    reason: str
    detail: Optional[str] = None


class RadioSettingsChanged(SettingsEvent):
    """The radio settings changed.

    App.vue settings listener.
    """
    TYPE = "radio_settings_changed"
    config: RadioSettingsConfig


class QobuzSettingsChanged(SettingsEvent):
    """The Qobuz settings changed.

    App.vue settings listener (Qobuz 'allow app volume' toggle sync).
    """
    TYPE = "qobuz_settings_changed"
    config: QobuzSettingsConfig


class SpotifySettingsChanged(SettingsEvent):
    """The Spotify settings changed, or the crossfade the running go-librespot
    plays with did.

    App.vue settings listener → settingsStore.updateSpotifySettings.

    Keeps every open screen's crossfade slider on the stored value; the daemon
    itself only picks it up at its next start, which SpotifySource announces
    with the same event (`crossfade_applied_duration`) — SpotifySettings.vue
    offers "restart to apply" while the two differ.
    """
    TYPE = "spotify_settings_changed"
    config: SpotifySettingsConfig


class MusicLibrarySettingsChanged(SettingsEvent):
    """The music library settings changed.

    App.vue settings listener → musicLibraryStore.applySettings.

    Flips the library between one tab per storage space and a single merged view,
    on every screen at once — the storage filter is a display choice, not a
    per-tab one.
    """
    TYPE = "music_library_settings_changed"
    config: MusicLibrarySettingsConfig


class LogRetentionChanged(SettingsEvent):
    """How long the server keeps its systemd journal changed.

    App.vue settings listener → settingsStore.updateLogRetention (Settings ›
    System › Advanced, Troubleshooting).
    """
    TYPE = "log_retention_changed"
    config: LogRetentionConfig


class BtRemoteConfigChanged(SettingsEvent):
    """The Bluetooth remote's configuration changed.

    BT-remote settings form sync.
    """
    TYPE = "bt_remote_config_changed"
    config: BtRemoteConfig


class BtRemoteStatusChanged(SettingsEvent):
    """The Bluetooth remote's link changed: the devices connected, whether discovery
    runs, and whether a remote is paired — true even while it sleeps.

    BT-remote settings panel. `paired` is the durable BlueZ-bond signal
    (true even while the remote sleeps/disconnects); the UI uses it to offer
    the "unpair" action.
    """
    TYPE = "bt_remote_status_changed"
    connected_devices: List[Dict[str, Any]]
    discovering: bool
    paired: bool


class IrRemoteStatusChanged(SettingsEvent):
    """The IR remote's state changed: whether a receiver is there and enabled, the
    remote paired to it, and whether pairing or the listener runs.

    IR-remote settings panel (pairing flow + listener state).
    """
    TYPE = "ir_remote_status_changed"
    available: bool
    enabled: bool
    paired: bool
    device_id: Optional[int]
    paired_at: Optional[float]
    listening: bool
    pairing_in_progress: bool


class FanStatusEvent(SettingsEvent):
    """Base for fan events; payload = FanController.get_status() (config +
    live telemetry)."""
    available: bool
    enabled: bool
    mode: str  # target | manual
    manual_percent: int
    target_temp_c: int
    temp_c: float
    rpm: int
    pwm_percent: int


class FanConfigChanged(FanStatusEvent):
    """The fan's configuration changed; the payload carries its current readings
    too.

    Fan settings form sync (config write).
    """
    TYPE = "fan_config_changed"


class FanStatusChanged(FanStatusEvent):
    """A reading of the fan — temperature, speed and duty cycle — with its
    configuration.

    Fan settings panel telemetry refresh.
    """
    TYPE = "fan_status_changed"


class ScreenSleepChanged(WsEvent):
    """The screen went to sleep or woke up.

    Announced as the panel starts fading to dark, or back up to its level,
    `fade_ms` being how long that takes from this event on.

    App.vue — the kiosk's wake shield, a black veil faded in (or out) over
    `fade_ms`.
    No `source` field (origin falls back to the category, matching the
    historical wire shape).
    """
    CATEGORY = "settings"
    TYPE = "screen_sleep_changed"
    sleeping: bool
    fade_ms: int


# =============================================================================
# EQUALIZER (local CamillaDSP + zone toggles)
# =============================================================================

class EqualizerStateChanged(WsEvent):
    """The connection to the DSP that carries volume and equalizer (CamillaDSP)
    changed state.

    equalizerStore — CamillaDSP daemon connection state.
    """
    CATEGORY = "equalizer"
    TYPE = "state_changed"
    state: str


class EqualizerLevels(WsEvent):
    """The output level meter, `[left_db, right_db]` in dBFS: `signal_peak` is
    the music before the volume, `output_peak` what reaches the DAC.

    Zod equalizer.levels → VU meter: the bar draws signal_peak, and turns to a
    warning only on output_peak, the one level that can clip.
    """
    CATEGORY = "equalizer"
    TYPE = "levels"
    available: bool
    signal_peak: List[float]
    output_peak: List[float]


class EqualizerEnabledChanged(WsEvent):
    """The equalizer and effects were switched on or off for this unit.

    equalizerStore global effects toggle (bypass/restore).
    """
    CATEGORY = "equalizer"
    TYPE = "enabled_changed"
    enabled: bool


class EqualizerZoneEnabledChanged(WsEvent):
    """The equalizer and effects were switched on or off for one zone.

    equalizerStore per-zone effects toggle.
    """
    CATEGORY = "equalizer"
    TYPE = "zone_enabled_changed"
    zone_id: str
    enabled: bool


# =============================================================================
# MULTIROOM (client/zone registry + crossover + pending clients)
# =============================================================================

class MultiroomClientStateChanged(WsEvent):
    """A multiroom speaker was added or changed. When it is removed, `client` is
    left out and `mac_id` alone names it.

    multiroomStore client list sync; `client` is absent (not null) on
    unregister, where only the mac_id remains meaningful.
    """
    CATEGORY = "multiroom"
    TYPE = "client_state_changed"
    EXCLUDE_NONE = True
    mac_id: str
    client: Optional[Dict[str, Any]] = None


class MultiroomZoneChanged(WsEvent):
    """A zone was created, updated or deleted, with `zone` — or a speaker left one,
    with `action: client_removed` and its `mac_id`.

    multiroomStore zone sync — union discriminated by `action`:
    {action: created|updated|deleted, zone} | {action: client_removed, mac_id}
    (zone omitted).

    `deleted` carries the zone dict too — snapshotted before the removal so the
    payload is complete — so `zone` presence says nothing about what happened.
    Branch on `action` only; reading the presence of `zone` gives the exact
    opposite of the truth on both `deleted` and `client_removed`.
    """
    CATEGORY = "multiroom"
    TYPE = "zone_changed"
    EXCLUDE_NONE = True
    action: Literal["created", "updated", "deleted", "client_removed"]
    zone_id: str
    zone: Optional[Dict[str, Any]] = None
    mac_id: Optional[str] = None


class MultiroomEqualizerChanged(WsEvent):
    """The equalizer of one speaker or zone changed; `equalizer_settings` carries
    only the keys that changed.

    equalizerStore targeted EQ sync; equalizer_settings is a PARTIAL wire
    dict (only the changed keys: filters/compressor/loudness/mono/...).
    """
    CATEGORY = "multiroom"
    TYPE = "equalizer_changed"
    target_type: str  # "client" | "zone"
    target_id: str
    equalizer_settings: Dict[str, Any]


class MultiroomPendingClientChanged(WsEvent):
    """A speaker waiting to be set up appeared or changed (`registered`, `updated`,
    with `client`), or went away (`removed`, with `mac_id`).

    multiroomStore pending-client list — union discriminated by `action`:
    {action: registered|updated, client} | {action: removed, mac_id}.
    """
    CATEGORY = "multiroom"
    TYPE = "pending_client_changed"
    EXCLUDE_NONE = True
    action: str
    client: Optional[Dict[str, Any]] = None
    mac_id: Optional[str] = None


# =============================================================================
# ROUTING (multiroom transitions)
# =============================================================================

class RoutingMultiroomEnabling(WsEvent):
    """Multiroom is being switched on.

    multiroomStore.handleRoutingEvent — transition spinner on (empty payload).
    """
    CATEGORY = "routing"
    TYPE = "multiroom_enabling"


class RoutingMultiroomDisabling(WsEvent):
    """Multiroom is being switched off.

    multiroomStore.handleRoutingEvent — transition spinner on (empty payload).
    """
    CATEGORY = "routing"
    TYPE = "multiroom_disabling"


class RoutingMultiroomReady(WsEvent):
    """The multiroom switch is over.

    multiroomStore.handleRoutingEvent — clears the transition spinner (empty payload).
    """
    CATEGORY = "routing"
    TYPE = "multiroom_ready"


class RoutingMultiroomError(WsEvent):
    """The multiroom switch failed; `reason` is a code the client words itself.

    multiroomStore maps `reason` via MULTIROOM_ERROR_KEYS to a localized
    transitionError; also in the Milo-Mac manifest.
    """
    CATEGORY = "routing"
    TYPE = "multiroom_error"
    reason: str  # "enable_failed" | "disable_failed"


class RoutingCalibrationProgress(WsEvent):
    """A stage of the multiroom latency analysis started; `clients_done` of
    `clients_total` speakers are done.

    snapcastStore.handleCalibrationEvent — drives the analysis progress bar.

    The analysis takes tens of seconds and grows with the fleet, so it runs in
    the background and reports here rather than holding an HTTP request open.
    `stage` is a key the frontend localizes, never a sentence.
    """
    CATEGORY = "routing"
    TYPE = "calibration_progress"
    stage: str  # "probing" | "computing"
    clients_total: int = 0
    clients_done: int = 0
    # How long the run is expected to take. The bar animates against this and
    # stops short of full: only the result event may complete it, so a slow
    # network never shows a finished bar over a running analysis.
    expected_seconds: float = 0.0


class RoutingCalibrationResult(WsEvent):
    """The multiroom latency analysis finished with a proposal, not yet applied;
    `limiting_client` is the speaker that set it.

    snapcastStore.handleCalibrationEvent — the proposal the user confirms.

    Deliberately NOT applied by the analysis: `config` is offered, and the write
    only happens when the user presses apply, through the existing
    PUT /api/routing/snapcast/server-config. `assumed` names the fields that had
    to be inferred rather than measured, so a partly-guessed proposal cannot
    present itself as a measured one.

    The per-decision reasoning does not travel here. It was four lines of
    sentences under a table of numbers, in a panel that already shows the result
    on the sliders themselves -- the screen said the same thing three times. The
    model still produces it and the service logs it, which is where a value
    nobody can explain gets explained.
    """
    CATEGORY = "routing"
    TYPE = "calibration_result"
    config: Dict[str, Any]
    predicted_latency_ms: int
    limiting_client: Optional[str] = None
    measurements: List[Dict[str, Any]] = Field(default_factory=list)
    assumed: List[str] = Field(default_factory=list)


class RoutingCalibrationFailed(WsEvent):
    """The multiroom latency analysis reached no verdict; `reason` says why.

    snapcastStore.handleCalibrationEvent — the analysis reached no verdict.

    A speaker that is online but could not be measured stops the whole run,
    because the buffer is one value sized by the worst link and an unweighed
    client may be that link. `reason` is a localization key; `detail` carries
    the speaker's name so the message can point at it.
    """
    CATEGORY = "routing"
    TYPE = "calibration_failed"
    reason: str  # "no_remote_client" | "probe_failed"
    detail: Optional[str] = None


# =============================================================================
# NETWORK
# =============================================================================

class NetworkStatusChanged(NetworkStatus, WsEvent):
    """The network status changed: Wi-Fi on or off, and the state of the Ethernet
    and Wi-Fi links.

    Consumers: `composables/useNetwork.js` (`_setStatus`, the whole NetworkStatus
    payload — wifi_enabled, ethernet, wifi, hotspot_active, link_lost), which
    hands `hotspot_active` to `settingsStore.hotspotActive` (SetupWizard,
    NetworkSettings, the timezone adoption) and `link_lost` to
    `settingsStore.linkLost`, read by App.vue's "WiFi lost" banner
    (`networkLost`).
    """
    CATEGORY = "network"
    TYPE = "status_changed"


# =============================================================================
# PROGRAMS (update progress/complete; the versions are read again over REST)
# =============================================================================

class ProgramsProgressEvent(WsEvent):
    """Base: a progress broadcast carries `status`, plus what its subclass
    names besides — the target (`program`, `mac_id`), and for an update of
    Milō where it stands (`phase`, `from_version`, `to_version`, `item`,
    `index`, `total`). The full inventory lives in GET /api/programs."""
    CATEGORY = "programs"
    status: Literal["updating"] = "updating"


class ProgramsCompleteEvent(WsEvent):
    """Base: a completion carries `success`, plus, per subclass, the cause of
    a failure — `error` on this unit's program, `verdict` and `detail` on a
    satellite's. The versions themselves are read again over REST.

    updatesStore keeps that cause on the row that failed."""
    CATEGORY = "programs"
    success: bool


# Where an update of Milō itself stands. The first four belong to the install
# and its trial, while the unit is out of reach; the last two run once the new
# release has held, beside a usable unit.
MiloUpdatePhase = Literal["download", "install", "restart", "verify", "dependencies", "satellites"]
# What the Milō update is (backend/core/updates/milo_journal.py ACTIONS): a new
# release, or the release that runs reinstalled into the other system slot.
MiloUpdateAction = Literal["update", "repair", "factory_reset"]


class ProgramUpdateProgress(ProgramsProgressEvent):
    """An update of `program` on this unit is running. For `milo`, `phase`
    says where it stands, `from_version` and `to_version` name the two
    releases, and during `dependencies` and `satellites` `item` names the
    program or the room being updated, `index` (from 1) and `total` count
    them, and `action` says whether it installs a new release or reinstalls
    the one that runs (a repair, a factory reset); every one of them is null
    for any other program.

    Zod programs.program_update_progress → App.vue update spinner, and
    updatesStore's `miloUpdate` (the update screen, the post-commit banner) —
    the same shape as GET /api/programs' `milo_update`.
    """
    TYPE = "program_update_progress"
    source: Literal["program_update"] = "program_update"
    program: str
    phase: Optional[MiloUpdatePhase] = None
    from_version: Optional[str] = None
    to_version: Optional[str] = None
    item: Optional[str] = None
    index: Optional[int] = None
    total: Optional[int] = None
    action: Optional[MiloUpdateAction] = None


class ProgramUpdateComplete(ProgramsCompleteEvent):
    """An update of `program` on this unit finished; `success` says whether it
    worked, and `error`, when it did not, is the update's own error line. A
    `milo` update that reached its reboot is announced by the release that
    starts next, with no `error`: its outcome is `last_update` in GET
    /api/programs.

    Zod programs.program_update_complete → App.vue (spinner off + REST refetch)
    → updatesStore, which keeps the failure on the program's row, with Retry.
    """
    TYPE = "program_update_complete"
    source: Literal["program_update"] = "program_update"
    program: str
    error: Optional[str] = None


class MiloUpdateNoticeDismissed(WsEvent):
    """The banner of the last Milō update was closed, for every screen
    (PATCH /api/programs/milo/last-update): the outcome stays in GET
    /api/programs/milo/update's `last_update`, now with `dismissed` true.

    App.vue → updatesStore.markLastUpdateDismissed (the banner leaves the
    screens that did not close it).
    """
    CATEGORY = "programs"
    TYPE = "milo_update_notice_dismissed"
    source: Literal["program_update"] = "program_update"


class ProgramsAvailabilityChanged(WsEvent):
    """Whether the update screen offers at least one update — Milō, one of its
    dependencies, or a satellite's snapclient, app or CamillaDSP — sent when
    that answer changes. Checked a while after the backend starts, every six
    hours, after every update, and whenever the screen is read.
    `GET /api/programs/availability` answers the same.

    App.vue → updatesStore.updateAvailable, the dot on Settings › Updates.
    """
    CATEGORY = "programs"
    TYPE = "availability_changed"
    update_available: bool


# How one update of a satellite ended — its app, its snapclient or its
# CamillaDSP. `committed`: it runs what was pushed (for the app, the new version
# ran HOLD_S without crashing and the satellite dropped the previous one).
# `rolled_back`: it runs its previous version again (the app's guard put it
# back; an install failed and the satellite kept or restored the old binary).
# `rejected`: the satellite refused the update, or never received it, before
# restarting anything. `did_not_return`: no final state was seen before the
# server stopped waiting.
SatelliteUpdateVerdict = Literal["committed", "rolled_back", "did_not_return", "rejected"]


class SatelliteUpdateProgress(ProgramsProgressEvent):
    """An update of a satellite's multiroom player (snapclient) is running.

    Zod programs.satellite_update_progress → App.vue satellite update spinner.
    """
    TYPE = "satellite_update_progress"
    source: Literal["satellite_update"] = "satellite_update"
    mac_id: str


class SatelliteUpdateComplete(ProgramsCompleteEvent):
    """An update of a satellite's multiroom player (snapclient) finished;
    `success` says whether it worked, `verdict` how it ended (`committed` — it
    runs the version named —, `rolled_back` — it still runs its previous one —,
    `did_not_return` or `rejected`) and `detail` the satellite's own error
    line, if any.

    Zod programs.satellite_update_complete → App.vue (spinner off + REST
    refetch) → updatesStore, which keeps the failure on the satellite's row.
    """
    TYPE = "satellite_update_complete"
    source: Literal["satellite_update"] = "satellite_update"
    mac_id: str
    verdict: Optional[SatelliteUpdateVerdict] = None
    detail: Optional[str] = None


class SatelliteAppUpdateProgress(ProgramsProgressEvent):
    """An update of a satellite's Milō app is running.

    Zod programs.satellite_app_update_progress → App.vue satellite update spinner.
    """
    TYPE = "satellite_app_update_progress"
    source: Literal["satellite_update"] = "satellite_update"
    mac_id: str


class SatelliteAppUpdateComplete(ProgramsCompleteEvent):
    """An update of a satellite's Milō app finished; `success` says whether it
    worked, `verdict` how it ended (`committed`, `rolled_back` — the satellite
    went back to its previous version —, `did_not_return` or `rejected`) and
    `detail` the satellite's own error line, if any.

    Zod programs.satellite_app_update_complete → App.vue (spinner off + REST
    refetch) → updatesStore, which keeps the failure on the satellite's row.
    """
    TYPE = "satellite_app_update_complete"
    source: Literal["satellite_update"] = "satellite_update"
    mac_id: str
    verdict: Optional[SatelliteUpdateVerdict] = None
    detail: Optional[str] = None


class SatelliteSystemUpdateProgress(ProgramsProgressEvent):
    """A system order runs on a satellite: this server's release written into
    its other system slot (an update, a repair or a factory reset).

    Zod programs.satellite_system_update_progress → updatesStore (the
    satellite's System section in its Multiroom panel).
    """
    TYPE = "satellite_system_update_progress"
    source: Literal["satellite_update"] = "satellite_update"
    mac_id: str


class SatelliteSystemUpdateComplete(ProgramsCompleteEvent):
    """A system order on a satellite ended; `success` says whether the new
    system holds, `verdict` how it ended (`committed`, `rolled_back` — the
    satellite came back to the system it ran —, `did_not_return` or
    `rejected`, nothing moved) and `detail` the satellite's own line.

    Zod programs.satellite_system_update_complete → updatesStore, which keeps
    the failure on the satellite's System section.
    """
    TYPE = "satellite_system_update_complete"
    source: Literal["satellite_update"] = "satellite_update"
    mac_id: str
    verdict: Optional[SatelliteUpdateVerdict] = None
    detail: Optional[str] = None


class SatelliteCamillaDspUpdateProgress(ProgramsProgressEvent):
    """An update of a satellite's CamillaDSP is running.

    Zod programs.satellite_camilladsp_update_progress → App.vue satellite update spinner.
    """
    TYPE = "satellite_camilladsp_update_progress"
    source: Literal["satellite_update"] = "satellite_update"
    mac_id: str


class SatelliteCamillaDspUpdateComplete(ProgramsCompleteEvent):
    """An update of a satellite's CamillaDSP finished; `success` says whether it
    worked, `verdict` how it ended (`committed`, `rolled_back` — it still runs
    its previous version —, `did_not_return` or `rejected`) and `detail` the
    satellite's own error line, if any.

    Zod programs.satellite_camilladsp_update_complete → App.vue (spinner off +
    REST refetch) → updatesStore, which keeps the failure on the satellite's row.
    """
    TYPE = "satellite_camilladsp_update_complete"
    source: Literal["satellite_update"] = "satellite_update"
    mac_id: str
    verdict: Optional[SatelliteUpdateVerdict] = None
    detail: Optional[str] = None
