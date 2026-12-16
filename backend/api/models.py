# backend/api/models.py
"""
Pydantic models for API request validation
"""
from pydantic import AfterValidator, BaseModel, Field, field_validator, model_validator
from typing import Annotated, Optional, Dict, Any, List, Literal

from backend.config.constants import (
    BT_REMOTE_ACTIONS,
    GPIO_MAX_PIN,
    GPIO_MIN_PIN,
    LOG_RETENTION_DAYS,
    ROC_FEC_REPAIR_RANGE,
    ROC_FEC_SOURCE_RANGE,
    ROC_FRAME_LENGTHS,
    ROC_LATENCY_PROFILES,
    ROC_PACKET_LENGTHS,
    ROC_TARGET_LATENCY_RANGE,
    SCREEN_THEMES,
)
from backend.core.models.commands import StrictModel


# =============================================================================
# AUDIO CONTROL
# =============================================================================

class AudioControlRequest(BaseModel):
    """Audio control request"""
    command: str = Field(..., min_length=1, max_length=50)
    data: Optional[Dict[str, Any]] = Field(default_factory=dict)

    @field_validator('command')
    @classmethod
    def validate_command(cls, v: str) -> str:
        """Validates that command contains only allowed characters"""
        if not v.replace('_', '').replace('-', '').isalnum():
            raise ValueError('Command must contain only alphanumeric characters, hyphens, and underscores')
        return v


# =============================================================================
# VOLUME
# =============================================================================

class VolumeAdjustRequest(BaseModel):
    """Volume adjustment request (in dB)"""
    delta_db: float = Field(..., ge=-60, le=60, description="Volume delta in dB")
    show_bar: bool = Field(default=True)


class VolumeSetRequest(BaseModel):
    """Absolute global volume request, on the slider's scale.

    0..1 over the operator's `volume_limits`, not decibels: this route has no
    caller that thinks in dB. Its two callers are a phone (Milo-iOS) and the
    web UI's Volume panel, whose slider is drawn on the same 0..1 the server
    publishes as `global_volume` (its − / + still go through `/adjust`); the
    rotary and the IR remote reach VolumeService without HTTP at all. Neither
    caller must hold a copy of limits the operator can change from the other
    end of the house: Milō denormalizes here, with the limits it runs on.
    """
    volume: float = Field(..., ge=0, le=1, description="Target global volume, 0..1 over volume_limits")
    show_bar: bool = Field(default=True)


class ClientVolumeRequest(BaseModel):
    """Client volume request, in dB.

    The web UI and Milo-Mac send `volume_db` (the `body` of Milo-Mac's manifest
    entry, resolved against this model by test_milo_mac_contract.py). The 0..1
    scale went with its one caller, Milo-iOS, at its 9a9ed25.
    """
    volume_db: float = Field(..., ge=-80, le=0, description="Client volume in dB")


class ZoneVolumeRequest(BaseModel):
    """Zone volume request: a delta or a level, exactly one.

    Milo-Mac sends `delta_db` (the `body` of its manifest entry, resolved against
    this model by test_milo_mac_contract.py) and the web UI's zone
    slider sends `volume_db`, the level the thumb sits on. The slider used to
    send a delta against an average it captured itself, and while one request
    was in flight the next reused the same base, so the deltas added up. A level
    carries no base: the service measures the delta against the average it holds
    when the request lands, and a repeated level moves nothing.
    """
    delta_db: Optional[float] = Field(default=None, ge=-60, le=60, description="Zone delta in dB")
    volume_db: Optional[float] = Field(default=None, ge=-80, le=0, description="Zone average to reach, in dB")

    @model_validator(mode="after")
    def _exactly_one_quantity(self):
        if (self.delta_db is None) == (self.volume_db is None):
            raise ValueError("exactly one of 'delta_db' or 'volume_db' is required")
        return self


class ClientMuteRequest(BaseModel):
    """Client mute request"""
    mute: bool = Field(..., description="Mute state")


from backend.core.push.models import ApnsEnvironment, PushTokenKind


# =============================================================================
# PUSH NOTIFICATIONS (APNs)
# =============================================================================

class PushLiveSessionsRequest(BaseModel):
    """POST /api/push/sessions.

    What the phone still holds. A session token outlives its session and Milō
    cannot tell the two apart — APNs answers 200 either way and the phone drops
    the payload in silence. Only the device knows, and this is how it says.

    `session_ids` may legitimately be empty: "I hold none" is the report that
    matters most, since it is the one that retires a ghost. Silence is NOT that
    report — an app that is not running says nothing at all.
    """
    device_id: str = Field(..., min_length=1, description="Stable per-install id")
    session_ids: List[str] = Field(
        default_factory=list, description="Now Playing sessions the device holds"
    )


class PushTokenRegisterRequest(BaseModel):
    """POST /api/push/tokens.

    `environment` has no default on purpose. A Debug build's token is only
    valid against the sandbox host, and guessing wrong answers BadDeviceToken —
    a 400 indistinguishable from a malformed token, with nothing on the device
    to see. A caller that does not say gets a 422 instead of silence.
    """
    token: str = Field(..., min_length=1, description="APNs device token (hex)")
    kind: PushTokenKind = Field(..., description="What this token may receive")
    environment: ApnsEnvironment = Field(..., description="APNs host that issued it")
    device_id: str = Field(..., min_length=1, description="Stable per-install id")
    session_id: Optional[str] = Field(
        default=None, description="Required for kind=session, forbidden otherwise"
    )
    boot_time: Optional[float] = Field(
        default=None,
        description="Unix seconds the device booted; a change invalidates its sessions",
    )

    @model_validator(mode="after")
    def _session_id_matches_kind(self):
        """A session token without its session reaches nothing, and a session id
        on a widget token is a caller that confused the two — both are silent
        once stored, so they are refused at the door."""
        if self.kind == PushTokenKind.SESSION and not self.session_id:
            raise ValueError("session_id is required when kind is 'session'")
        if self.kind != PushTokenKind.SESSION and self.session_id is not None:
            raise ValueError(f"session_id is not allowed when kind is '{self.kind.value}'")
        return self


# =============================================================================
# SNAPCAST
# =============================================================================

class SnapcastServerConfigRequest(BaseModel):
    """Snapcast server configuration request"""
    config: Dict[str, Any] = Field(default_factory=dict)


class SnapcastCalibrationRequest(BaseModel):
    """Start the automatic Snapcast analysis.

    `quality` is an input to the measurement, not a result of it: the codec
    moves the whole bandwidth ladder, so the model has to know which one the
    user wants before it can size anything.
    """
    quality: Literal["lossless", "economical"] = "lossless"


# =============================================================================
# SETTINGS - LANGUAGE
# =============================================================================

SUPPORTED_LANGUAGES = Literal['french', 'english', 'spanish', 'hindi', 'chinese', 'portuguese', 'italian', 'german']

class LanguageRequest(StrictModel):
    """Language setting request"""
    language: SUPPORTED_LANGUAGES


# =============================================================================
# SETTINGS - VOLUME (all values in dB)
# =============================================================================

class VolumeLimitsRequest(StrictModel):
    """Volume limits request (in dB)"""
    min_db: float = Field(..., ge=-80, le=0, description="Minimum volume in dB")
    max_db: float = Field(..., ge=-80, le=0, description="Maximum volume in dB")

    @model_validator(mode='after')
    def validate_range(self):
        # Inverted first, or it is unreachable: an inverted range also has a
        # span below 6 dB, so the width check answered every one of them with
        # "must be at least 6 dB" — the one message that does not say what is
        # actually wrong with min > max.
        if self.max_db <= self.min_db:
            raise ValueError('max_db must be greater than min_db')
        if self.max_db - self.min_db < 6:
            raise ValueError('Range between min_db and max_db must be at least 6 dB')
        return self


class VolumeStartupRequest(StrictModel):
    """Volume startup configuration request (in dB)"""
    startup_volume_db: float = Field(..., ge=-80, le=0, description="Startup volume in dB")
    restore_last_volume: bool


class VolumeControlRequest(BaseModel):
    """Toggle local device volume control (DAC mode)."""
    volume_control: bool


class VolumeStepsRequest(StrictModel):
    """On-screen volume buttons step request (in dB)"""
    step_interface_db: float = Field(..., ge=1, le=6, description="Step of the on-screen − / + buttons in dB")


class RotaryStepsRequest(StrictModel):
    """Rotary encoder volume steps request (in dB)"""
    step_rotary_db: float = Field(..., ge=1, le=6, description="Rotary volume step in dB")


class BtRemoteStepsRequest(StrictModel):
    """BT remote volume steps request (in dB)"""
    step_bt_remote_db: float = Field(..., ge=1, le=6, description="BT remote volume step in dB")


class IrRemoteStepsRequest(StrictModel):
    """IR remote volume steps request (in dB)"""
    step_ir_remote_db: float = Field(..., ge=1, le=6, description="IR remote volume step in dB")


class BtRemoteConfigRequest(BaseModel):
    """BT remote partial config update request."""
    enabled: Optional[bool] = None
    device_name_filter: Optional[str] = Field(None, max_length=64)
    key_map: Optional[dict] = None

    @field_validator('device_name_filter')
    @classmethod
    def validate_device_name_filter(cls, v: Optional[str]) -> Optional[str]:
        """A blank filter is not "match nothing", it is "match every BT device".

        `_get_matching_devices` skips its name test when the filter is falsy, so
        an empty one turns `forget_remote()` into `bluetoothctl remove` over every
        bond the appliance holds — the A2DP phone included. Surrounding spaces are
        the quiet half of the same fault: they match no name at all, and the
        remote simply stops working.
        """
        if v is None:
            return v
        v = v.strip()
        if not v:
            raise ValueError("device_name_filter must not be blank")
        return v

    @field_validator('key_map')
    @classmethod
    def validate_key_map(cls, v: Optional[dict]) -> Optional[dict]:
        """Keycodes are evdev codes and actions are the dispatcher's own.

        Both were accepted unchecked and only failed downstream, where a
        non-numeric keycode broke device matching for every remote at debug
        level — a remote that simply never worked again, with nothing to see.

        An empty map is refused too: the settings validator stores the
        declared default in its place, so the controller would run on `{}` —
        every key ignored — while settings.json says otherwise.
        """
        if v is None:
            return v
        if not v:
            raise ValueError("key_map must not be empty")
        for keycode, action in v.items():
            if not str(keycode).isdigit():
                raise ValueError(f"keycode must be a positive integer, got '{keycode}'")
            if action not in BT_REMOTE_ACTIONS:
                raise ValueError(
                    f"unknown action '{action}' (expected one of {sorted(BT_REMOTE_ACTIONS)})"
                )
        return v


class IrRemoteConfigRequest(BaseModel):
    """IR remote partial config update request."""
    enabled: Optional[bool] = None


class FanConfigRequest(BaseModel):
    """Fan control configuration (idempotent full update)."""
    enabled: bool = Field(..., description="Fan on; off = fan stopped (0%)")
    mode: Literal['target', 'manual'] = Field(default='target')
    manual_percent: int = Field(..., ge=0, le=100, description="Speed for manual mode")
    target_temp_c: int = Field(..., ge=55, le=76, description="Setpoint for target mode in °C")


class FanTestRequest(BaseModel):
    """Momentary fan speed test/preview request."""
    percent: int = Field(..., ge=0, le=100)


# =============================================================================
# SETTINGS - DOCK APPS
# =============================================================================

from backend.config.constants import VALID_DOCK_APPS, AUDIO_SOURCE_APPS

class DockAppsRequest(StrictModel):
    """Dock apps configuration request"""
    enabled_apps: List[str]

    @field_validator('enabled_apps')
    @classmethod
    def validate_apps(cls, v: List[str]) -> List[str]:
        invalid_apps = set(v) - VALID_DOCK_APPS
        if invalid_apps:
            raise ValueError(f'Invalid apps: {invalid_apps}. Valid apps: {VALID_DOCK_APPS}')

        # At least one audio source must be enabled
        enabled_audio_sources = set(v) & AUDIO_SOURCE_APPS
        if not enabled_audio_sources:
            raise ValueError('At least one audio source must be enabled')

        return v


class DockVolumeRequest(StrictModel):
    """Where the dock offers the volume control: one switch per screen."""
    milo_screen: bool
    desktop_browser: bool
    phone_browser: bool
    ios_app: bool


# =============================================================================
# SETTINGS - AUDIO AUTO-STOP
# =============================================================================

def _off_or_at_least_one_second(v: Optional[float]) -> Optional[float]:
    """A delay whose 0 is the switch off: anything else is at least 1 s."""
    if v is not None and v != 0 and v < 1.0:
        raise ValueError('Must be 0 (off) or >= 1.0 seconds')
    return v


class AudioStopRequest(StrictModel):
    """Global audio auto-stop delay request (applies to all sources)"""
    auto_stop_delay: Annotated[float, AfterValidator(_off_or_at_least_one_second)] = Field(..., ge=0, le=9999)


class AudioResumeRequest(StrictModel):
    """How long a source left with something to resume keeps it, in seconds
    (applies to all sources); 0 keeps nothing past the departure, null keeps
    it for good."""
    resume_window: Annotated[Optional[float], AfterValidator(_off_or_at_least_one_second)] = Field(
        ..., ge=0, le=86400,
    )


class AudioNormalizationRequest(StrictModel):
    """Whether the loudness is evened out from one item to the next: one
    switch per source, all five sent together.

    `apply_now` is request-only, as on SpotifySettingsRequest: True restarts
    go-librespot so the Spotify switch takes effect at once (the settings
    page's "restart to apply"); False stores it for the daemon's next start.
    The mpv sources take theirs at once either way.
    """
    radio: bool
    podcast: bool
    cd: bool
    music_library: bool
    spotify: bool
    apply_now: bool = False


# =============================================================================
# SETTINGS - SCREEN
# =============================================================================

class ScreenTimeoutRequest(StrictModel):
    """Screen timeout configuration request"""
    screen_timeout_enabled: bool
    screen_timeout_seconds: int = Field(..., ge=0, le=3600)

    @field_validator('screen_timeout_seconds')
    @classmethod
    def validate_timeout(cls, v: int) -> int:
        # 0 means disabled, otherwise must be >= 3
        if v != 0 and v < 3:
            raise ValueError('Timeout must be 0 (disabled) or >= 3 seconds')
        return v


class ScreenBrightnessRequest(StrictModel):
    """Screen brightness request"""
    brightness_on: int = Field(..., ge=1, le=10)


class ScreenAutoPlayerRequest(StrictModel):
    """Screen auto player configuration request"""
    auto_player_enabled: Optional[bool] = None
    auto_player_delay_seconds: Optional[int] = Field(None, ge=5, le=3600)


class ScreenUiScaleRequest(StrictModel):
    """Screen UI scale request"""
    ui_scale: float = Field(..., ge=1.0, le=1.3)


class ScreenColorFilterRequest(StrictModel):
    """Screen warm color filter request"""
    enabled: Optional[bool] = None
    warmth: Optional[int] = Field(None, ge=0, le=100)


class ScreenEdgeInsetRequest(StrictModel):
    """The strip of the panel the kiosk's enclosure hides, in millimeters"""
    edge_inset_mm: float = Field(..., ge=0.0, le=3.0)


class ScreenThemeRequest(StrictModel):
    """Kiosk theme request"""
    theme: SCREEN_THEMES


# =============================================================================
# DSP (CamillaDSP)
# =============================================================================

EQUALIZER_FILTER_TYPES = Literal['Peaking', 'Lowshelf', 'Highshelf', 'Lowpass', 'Highpass', 'Notch', 'Allpass']


class EqualizerFilterUpdateRequest(BaseModel):
    """Equalizer filter update request (partial update allowed)"""
    freq: Optional[float] = Field(None, ge=20, le=20000)
    gain: Optional[float] = Field(None, ge=-15, le=15)
    q: Optional[float] = Field(None, ge=0.1, le=10.0)
    filter_type: Optional[EQUALIZER_FILTER_TYPES] = None
    enabled: Optional[bool] = None


class EqualizerEnabledRequest(BaseModel):
    """An equalizer switch: the master toggle (Milo-Mac's Equalizer switch
    sends it) and a target's mono."""
    enabled: bool


class EqualizerCompressorRequest(BaseModel):
    """Equalizer compressor settings request"""
    enabled: Optional[bool] = None
    threshold: Optional[float] = Field(None, ge=-60, le=0, description="Threshold in dB")
    ratio: Optional[float] = Field(None, ge=1, le=20, description="Compression ratio")
    attack: Optional[float] = Field(None, ge=0.1, le=100, description="Attack time in ms")
    release: Optional[float] = Field(None, ge=10, le=1000, description="Release time in ms")
    makeup_gain: Optional[float] = Field(None, ge=0, le=30, description="Makeup gain in dB")


class EqualizerLoudnessRequest(BaseModel):
    """Equalizer loudness compensation request"""
    enabled: Optional[bool] = None
    high_boost: Optional[float] = Field(None, ge=0, le=15, description="High frequency boost in dB")
    low_boost: Optional[float] = Field(None, ge=0, le=15, description="Low frequency boost in dB")


class LevelsMonitorRequest(BaseModel):
    """Keepalive for the WS levels push; client MACs to aggregate (empty = local DAC)."""
    client_ids: List[str] = Field(default_factory=list)


# =============================================================================
# ZONE MANAGEMENT
# =============================================================================

# Import from domain model to avoid duplication (single source of truth)
from backend.core.multiroom.models import MAX_ZONE_NAME_LENGTH


class ZoneCreate(BaseModel):
    """Request model for zone creation."""
    name: str = Field(..., min_length=1, max_length=MAX_ZONE_NAME_LENGTH)
    client_ids: List[str] = Field(..., min_length=2)

    @field_validator('name')
    @classmethod
    def validate_name(cls, v: str) -> str:
        stripped = v.strip()
        if not stripped:
            raise ValueError('Zone name cannot be empty')
        return stripped

    @field_validator('client_ids')
    @classmethod
    def validate_client_ids(cls, v: List[str]) -> List[str]:
        seen = set()
        result = []
        for client_id in v:
            cleaned = client_id.strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                result.append(cleaned)
        if len(result) < 2:
            raise ValueError('At least 2 different clients are required for a zone')
        return result


class ZoneUpdate(BaseModel):
    """Request model for zone updates (PATCH operations)."""
    name: Optional[str] = Field(None, min_length=1, max_length=MAX_ZONE_NAME_LENGTH)

    @field_validator('name')
    @classmethod
    def validate_name(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return v
        stripped = v.strip()
        if not stripped:
            raise ValueError('Zone name cannot be empty')
        return stripped


class ZoneAddClient(BaseModel):
    """Request model for adding a client to a zone."""
    mac_id: str = Field(..., min_length=1, description="MAC address of client to add")

    @field_validator('mac_id')
    @classmethod
    def validate_mac_id(cls, v: str) -> str:
        return v.strip()


# =============================================================================
# Speaker Types / Crossover Integration
# =============================================================================

class ZoneCrossoverRequest(BaseModel):
    """Zone crossover frequency configuration.

    `null` — or an omitted field — is *auto*: the frequency is derived from the
    zone members' speaker types. A number pins it until the caller asks for auto
    again, so the request has to be able to say "auto" at all.
    """
    frequency: Optional[Annotated[float, Field(ge=40, le=200)]] = Field(
        default=None,
        description="Crossover frequency in Hz (highpass cutoff), or null for auto"
    )


class EqualizerPresetRequest(BaseModel):
    """Equalizer preset loading request"""
    preset_id: str = Field(..., min_length=1, max_length=50, description="Preset ID to load")

    @field_validator('preset_id')
    @classmethod
    def validate_preset_id(cls, v: str) -> str:
        # Preset IDs should be alphanumeric with underscores
        cleaned = v.strip().lower()
        if not cleaned.replace('_', '').isalnum():
            raise ValueError('Preset ID must contain only alphanumeric characters and underscores')
        return cleaned


# =============================================================================
# SETTINGS - MAC ROC STREAMING
# =============================================================================
# The accepted values and the defaults live in config/constants.py, shared with
# the settings validator and with MacEnv (which writes them to mac.env).


class RadioSettingsRequest(StrictModel):
    """Radio settings request"""
    shazam_enabled: bool


class QobuzSettingsRequest(StrictModel):
    """Qobuz settings request"""
    allow_app_volume: bool


class MusicLibrarySettingsRequest(StrictModel):
    """Music Library settings request"""
    separate_storages: bool


class LogRetentionRequest(StrictModel):
    """How long the journal is kept, in days: one of the three periods offered."""
    log_retention_days: LOG_RETENTION_DAYS


class SpotifySettingsRequest(StrictModel):
    """Spotify settings request.

    `apply_now` is request-only — it is an action, not a stored value, so it
    stays out of SpotifySettingsConfig (the shape /bulk and the WS event share).
    True restarts go-librespot so the new crossfade takes effect immediately;
    False just stores it for the daemon's next start. Ceiling matches the
    Spotify app's own 0-12 s range.
    """
    crossfade_duration: int = Field(ge=0, le=12000)
    allow_app_volume: bool
    apply_now: bool = False


# =============================================================================
# HARDWARE CONFIGURATION
# =============================================================================

def validate_configurable_audio_id(v: str) -> str:
    """A card a unit can be configured with: any registry id but 'none', on the server
    as on a satellite."""
    from backend.hardware.registry import AUDIO_CARDS
    if v not in AUDIO_CARDS or v == 'none':
        valid = [k for k in AUDIO_CARDS if k != 'none']
        raise ValueError(f"Invalid audio_id '{v}'. Must be one of: {', '.join(valid)}")
    return v


class HardwareAudioRequest(StrictModel):
    """Audio card selection"""
    id: str = Field(..., min_length=1, max_length=50)
    volume_control: Optional[bool] = None  # Override DAC auto-detection (None = derive from card category)

    @field_validator('id')
    @classmethod
    def validate_audio_id(cls, v: str) -> str:
        return validate_configurable_audio_id(v)


class HardwareScreenRequest(StrictModel):
    """Screen type selection"""
    type: str = Field(..., min_length=1, max_length=50)

    @field_validator('type')
    @classmethod
    def validate_screen_type(cls, v: str) -> str:
        from backend.hardware.registry import SCREENS
        if v not in SCREENS:
            raise ValueError(f"Unknown screen type '{v}'. Valid: {list(SCREENS.keys())}")
        return v


class HardwareRotaryEncoderRequest(StrictModel):
    """Rotary encoder configuration (enabled flag + GPIO pins)"""
    enabled: bool = True
    clk_pin: int = Field(default=22, ge=GPIO_MIN_PIN, le=GPIO_MAX_PIN)
    dt_pin: int = Field(default=27, ge=GPIO_MIN_PIN, le=GPIO_MAX_PIN)
    sw_pin: int = Field(default=23, ge=GPIO_MIN_PIN, le=GPIO_MAX_PIN)

    @model_validator(mode='after')
    def validate_unique_pins(self):
        if self.enabled:
            pins = [self.clk_pin, self.dt_pin, self.sw_pin]
            if len(set(pins)) != len(pins):
                raise ValueError('All GPIO pins must be different')
        return self


class HardwareIrRemoteRequest(StrictModel):
    """IR remote configuration (enabled flag + TSOP4838 data line GPIO pin)"""
    enabled: bool = True
    gpio_pin: int = Field(default=17, ge=GPIO_MIN_PIN, le=GPIO_MAX_PIN)


class HardwarePowerButtonRequest(StrictModel):
    """Power button on the Pi 5's J2 pads (wired means the board waits for a press
    to boot) + the GPIO sinking its LED's cathode"""
    enabled: bool = False
    led_gpio_pin: int = Field(default=26, ge=GPIO_MIN_PIN, le=GPIO_MAX_PIN)


class HardwareConfigRequest(StrictModel):
    """Full hardware configuration request"""
    audio: HardwareAudioRequest
    screen: HardwareScreenRequest
    rotary_encoder: HardwareRotaryEncoderRequest
    ir_remote: HardwareIrRemoteRequest
    power_button: HardwarePowerButtonRequest

    @model_validator(mode='after')
    def validate_no_pin_collision(self):
        """Two peripherals, one GPIO header. The rotary encoder rejects its own
        duplicates but knows nothing of the IR data line, and this route reboots
        the unit — an accepted collision comes back as a dead remote (or a dead
        encoder) with nothing to point at."""
        if self.rotary_encoder.enabled and self.ir_remote.enabled:
            rotary_pins = {
                self.rotary_encoder.clk_pin,
                self.rotary_encoder.dt_pin,
                self.rotary_encoder.sw_pin,
            }
            if self.ir_remote.gpio_pin in rotary_pins:
                raise ValueError(
                    f'GPIO {self.ir_remote.gpio_pin} cannot be the IR data line: '
                    'the rotary encoder already uses it'
                )
        return self

    @model_validator(mode='after')
    def validate_power_led_pin_is_free(self):
        """The power button's LED holds its GPIO low from the first instant of
        boot (config.txt), so a peripheral declared on the same pin would read a
        line pinned to ground."""
        if not self.power_button.enabled:
            return self
        led_pin = self.power_button.led_gpio_pin
        users = []
        if self.rotary_encoder.enabled and led_pin in {
            self.rotary_encoder.clk_pin, self.rotary_encoder.dt_pin, self.rotary_encoder.sw_pin,
        }:
            users.append('the rotary encoder')
        if self.ir_remote.enabled and self.ir_remote.gpio_pin == led_pin:
            users.append('the IR receiver')
        if users:
            raise ValueError(
                f'GPIO {led_pin} cannot drive the power button LED: '
                f'{" and ".join(users)} already uses it'
            )
        return self

    @model_validator(mode='after')
    def validate_pins_the_card_holds(self):
        """The audio overlay is written to the same config.txt as these lines:
        a peripheral on a GPIO it claims (I2S, its I2C bus, a mute or reset
        line) leaves one of the two drivers unprobed after the reboot, and it
        may be the sound card."""
        from backend.hardware.registry import AUDIO_CARDS, reserved_pins
        held = reserved_pins(self.audio.id)
        pins = []
        if self.rotary_encoder.enabled:
            pins += [self.rotary_encoder.clk_pin, self.rotary_encoder.dt_pin, self.rotary_encoder.sw_pin]
        if self.ir_remote.enabled:
            pins.append(self.ir_remote.gpio_pin)
        if self.power_button.enabled:
            pins.append(self.power_button.led_gpio_pin)
        for pin in pins:
            if pin in held:
                raise ValueError(f'GPIO {pin} is held by {AUDIO_CARDS[self.audio.id]["label"]}')
        return self


class MacRocConfigRequest(StrictModel):
    """Both halves of the Mac ROC link: roc-recv's three, then roc-vad's four.

    Every field is required. A PUT replaces the whole link, and a default here
    would quietly reset the Mac's half whenever a client sent only the Pi's.
    """
    target_latency_ms: int = Field(ge=ROC_TARGET_LATENCY_RANGE[0], le=ROC_TARGET_LATENCY_RANGE[1])
    latency_profile: ROC_LATENCY_PROFILES
    frame_length_ms: ROC_FRAME_LENGTHS
    packet_length_ms: ROC_PACKET_LENGTHS
    fec_block_source: int = Field(ge=ROC_FEC_SOURCE_RANGE[0], le=ROC_FEC_SOURCE_RANGE[1])
    fec_block_repair: int = Field(ge=ROC_FEC_REPAIR_RANGE[0], le=ROC_FEC_REPAIR_RANGE[1])
    packet_interleaving: bool


# =============================================================================
# MULTIROOM - CLIENT
# =============================================================================

# Import from domain model to avoid duplication (single source of truth):
# `SpeakerType` IS the accepted set, so Pydantic rejects anything else on
# its own and no per-model validator can add to it.
from backend.core.multiroom.models import DEFAULT_SPEAKER_TYPE, SpeakerType


class ClientUpdateRequest(BaseModel):
    """Request to update client properties (name, speaker_type, volume_control)."""
    name: Optional[str] = None
    speaker_type: Optional[SpeakerType] = None
    volume_control: Optional[bool] = None  # True = Milo manages volume, False = external amp


class ClientEqIndependentRequest(BaseModel):
    """Toggle a zone member's EQ independence (its EQ detaches from the zone)."""
    enabled: bool


class ClientDelayRequest(BaseModel):
    """Set a client's playback delay (native Snapcast latency, in ms)."""
    delay_ms: int = Field(..., ge=0, le=100, description="Playback delay in milliseconds")


class ClientGainRequest(BaseModel):
    """Set a remote client's level trim (a fixed CamillaDSP Gain stage, in dB).

    A trim only lowers a speaker: the rooms are balanced by lowering the louder
    ones. A stage above unity is gain nothing reserves headroom for, so a
    speaker trimmed up clips as soon as the fader nears the top (Bureau at
    +8 dB clipped past a -8 dB fader).
    """
    gain_db: float = Field(..., ge=-12.0, le=0.0, description="Level trim in dB, cut only")


class RegisterClientRequest(BaseModel):
    """Request from a milo-client to register as a pending speaker."""
    mac_id: str = Field(..., min_length=17, max_length=17)
    ip: str = Field(..., min_length=7)
    hardware_configured: bool
    audio_id: str = Field(default="none")
    volume_control: bool = Field(default=True)  # False for DAC cards (external amp)
    # Identity carried by wifi-adopted clients so the server can pre-fill the
    # registry without waiting for a separate configure step.
    name: Optional[str] = Field(default=None, max_length=64)
    speaker_type: Optional[SpeakerType] = None
    # The ids /proc/asound/cards lists; None when the satellite could not read it.
    alsa_cards: Optional[List[str]] = None
    # True in the minutes after the satellite was plugged back in, when its
    # hand-over takes a new server's secret (milo-client/app/server_secret.py).
    accepts_new_server: bool = False

    @field_validator('mac_id')
    @classmethod
    def validate_mac_id(cls, v):
        """Validate MAC address format (xx:xx:xx:xx:xx:xx)."""
        import re
        if not re.match(r'^([0-9a-f]{2}:){5}[0-9a-f]{2}$', v, re.IGNORECASE):
            raise ValueError(f"Invalid MAC address format: '{v}'")
        return v.lower()

    @field_validator('name')
    @classmethod
    def validate_name(cls, v):
        if v is None:
            return v
        stripped = v.strip()
        return stripped or None


class ConfigureClientAudioRequest(BaseModel):
    """Request to change audio card on a registered milo-client and reboot it."""
    audio_id: str = Field(..., min_length=1)
    volume_control: Optional[bool] = None  # Override auto-detection (None = derive from card category)

    @field_validator('audio_id')
    @classmethod
    def validate_audio_id(cls, v):
        return validate_configurable_audio_id(v)


class ConfigurePendingClientRequest(BaseModel):
    """Request to configure a pending client's audio and reboot it."""
    name: Optional[str] = None
    speaker_type: Optional[SpeakerType] = Field(default=DEFAULT_SPEAKER_TYPE)
    audio_id: str = Field(..., min_length=1)
    volume_control: Optional[bool] = None  # Override auto-detection (None = derive from card category)

    @field_validator('audio_id')
    @classmethod
    def validate_audio_id(cls, v):
        return validate_configurable_audio_id(v)


class SatelliteSystemOrderRequest(BaseModel):
    """What a satellite's system order does with this server's release:
    `update` (a newer system), `repair` (the same system written again, the
    unit kept) or `factory_reset` (as on a new card)."""
    action: Literal['update', 'repair', 'factory_reset']


class ProgramUpdateRequest(BaseModel):
    """Which release a program update installs.

    "validated" is the version `dependencies.env` declares, and — when the unit
    was moved past it — the return to that version. "upstream" is what GitHub
    published beyond the manifest, installed to try it before the set is bumped:
    its latest release, or `version` — one of the offer's `trials`, the only
    list it is checked against.
    """
    target: Literal['validated', 'upstream']
    version: Optional[str] = None

    @model_validator(mode="after")
    def version_is_a_trial(self):
        if self.version is not None and self.target != 'upstream':
            raise ValueError("version applies to the upstream target only")
        return self


class LastUpdatePatch(BaseModel):
    """`PATCH /api/programs/milo/last-update`: the part of the last Milō
    update's outcome a client may change, its banner, closed for every screen.
    A client never opens it again; the next outcome is a new record."""
    dismissed: Literal[True]


# =============================================================================
# SYSTEM (Settings > Appareil > Système)
# =============================================================================

class SshRequest(BaseModel):
    """Open or close the SSH server.

    Opening is refused (409) while the factory password is in place — the
    reasoning lives on `set_ssh_state` — and closing is never refused for that.
    Relayed to a satellite, both directions carry this server's secret and can
    be refused for it as well: see `set_client_ssh`.
    """
    enabled: bool


class DevicePasswordRequest(BaseModel):
    """New password for the `milo` account (SSH login + sudo).

    The floor is 8 characters, matching the helper that actually sets it —
    stated in both places on purpose: this one gives the user a 422 with a
    message, the helper's is what holds if anything ever calls it directly.
    """
    password: str = Field(..., min_length=8, max_length=128)

    @field_validator('password')
    @classmethod
    def validate_printable(cls, v: str) -> str:
        if not v.isprintable():
            raise ValueError('Password must not contain control characters')
        return v


class TimezoneRequest(BaseModel):
    """IANA zone name, e.g. `Europe/Paris`. Existence is checked by the route
    against the zones this system actually ships."""
    timezone: str = Field(..., min_length=1, max_length=64)
