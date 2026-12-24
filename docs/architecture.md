# Architecture

This document explains the technologies used in Milō and how they work together.

## Overview

Milō is built around a client-server architecture with real-time synchronization:

```
┌─────────────────────────────────────────────────────────────────────────────┐
│                               Frontend (Vue 3)                              │
│                          Responsive user interface                          │
└─────────────────────────────────────────────────────────────────────────────┘
                     │ WebSocket (real-time)
                     │ HTTP REST (actions)
┌─────────────────────────────────────────────────────────────────────────────┐
│                           Backend (Python FastAPI)                          │
│                        State machine + Audio routing                        │
└──┬───────┬───────┬───────┬───────┬───────┬───────┬─────┬────────────┬───────┘
   │       │       │       │       │       │       │     │            │
 ┌─▼──┐ ┌──▼──┐ ┌──▼──┐ ┌──▼──┐ ┌──▼──┐ ┌──▼───┐ ┌─▼─┐ ┌─▼──┐ ┌───────▼───────┐
 │Spo-│ │Qobuz│ │Tidal│ │Air- │ │Blue-│ │Music │ │Ra-│ │Pod-│ │Mac (roc) + CD │
 │tify│ │(qob-│ │(SDK │ │Play │ │tooth│ │Libra-│ │dio│ │cast│ │               │
 │(li-│ │uz-  │ │dae- │ │(sha-│ │(blu-│ │ry    │ │(mp│ │(mpv│ │               │
 │bre-│ │pro- │ │mon) │ │irpo-│ │ez)  │ │(navi-│ │v) │ │)   │ │               │
 │spot│ │xy)  │ │     │ │rt)  │ │     │ │drome)│ │   │ │    │ │               │
 └─┬──┘ └──┬──┘ └──┬──┘ └──┬──┘ └──┬──┘ └──┬───┘ └─┬─┘ └─┬──┘ └───────┬───────┘
   └───────┴───────┴───────┴───────┴───────┴───────┴─────┴────────────┘
                                       │
                                       ▼
                             ┌───────────────────┐
                             │     CamillaDSP    │
                             │ (volume + EQ/DSP) │
                             └───────────────────┘
                                       │
                                       ▼
                             ┌───────────────────┐
                             │  Audio Amplifier  │
                             │    (HiFiBerry)    │
                             └───────────────────┘
```

## Technologies used

### Backend: Python + FastAPI

**Source-based architecture:**
- **Core**: Domain models, state machine, services (volume, DSP, multiroom, settings)
- **Sources**: Self-contained audio source modules (spotify, airplay, radio, etc.)
- **API**: REST endpoints + WebSocket server
- **Hardware**: Hardware controllers (rotary encoder, IR remote, BT remote, screen)

**Key components:**
- `AudioStateMachine`: Single source of truth for system state
- `AudioRoutingService`: Manages multiroom routing between sources and outputs
- `SettingsService`: Centralized settings management (atomic writes, file locks, an unreadable file set aside as `<name>.<stamp>.bad`)
- `VolumeService`: Unified volume control across all ALSA devices

### Frontend: Vue 3 + Vite

**Architecture:**
- **Pinia**: State management (synced with backend via WebSocket)
- **Components**: Organized by domain (audio, equalizer, multiroom, settings)
- **Services**: WebSocket (auto-reconnect), i18n (8 languages)

**Real-time synchronization:**
```
User Action → API Call → Backend Update → WebSocket Event → Store Update → UI Update
```

## Audio sources

### A source's state on the wire

No single word says how a source is doing. The one `AudioState`
([audio_wire.py](https://github.com/leodurandfr/milo-os/blob/main/backend/core/models/audio_wire.py), field by field in the
[API overview](api-overview.md#the-audio-state)) publishes separate axes, each
with one owner:

| Axis | Fields | Owner |
|---|---|---|
| Selection | `source`, `switching` | the state machine: `transition_to_source()`, `multiroom_switch()` |
| Service | `service` (`ServiceState`: `stopped` / `starting` / `running` / `failed`), `service_error` | the state machine |
| Availability | `availability`, all ten sources | the state machine's connectivity check, then each source's `availability()` |
| Session | `session`: its `phase` (`Phase`: `loading` / `playing` / `paused` / `connected`), its content, its position anchor | the source, through the session model |
| Resume | `resume` | the source, through its `RESUME_POLICY` |
| Content and commands | `details`, `controls` | the source |

A source contributes the last three as its **view** (`SourceView`) and the
state machine composes the rest (`AudioStateMachine.state()`): one publisher
per source, the base class's `_publish()`.

Three things are worth spelling out:

- **The service is not the session.** `running` says the source's program is
  up; whether sound comes out is the session's `phase`. A paused CD is
  `running` with a `paused` session, a radio with nothing tuned is `running` with
  no session. "Ready" is not on the wire: it is the frontend's display state for
  a running source with no session.
- **`switching` is a source transition or a multiroom switch.** The machine
  keeps two records — `transitioning` for a transition, and a count of the
  multiroom toggles in flight, held by `multiroom_switch()` from the start of
  a toggle to the end of its volume sync — and `switching` is either. `service`
  reads `starting` meanwhile and `controls` is empty. So the end of a multiroom
  toggle is the first state where `switching` is false again; no separate event
  announces it. Only a transition drops the source's publishes (the post-start
  resync re-reads `source.view`); a reroute's publish reaches the wire live.
- **`connected` is a phase, not a service state.** It is a sender Milō cannot
  call playing or paused: an AirPlay Realtime stream with no item (a Mac's system
  audio), a Bluetooth device with no AVRCP player (or one saying `playing` over a
  stream that stopped), every Mac.

**Two kinds of error, two mechanisms, no overlap.** A source that will not start
is the service axis: the failed transition leaves the source **selected** with
`service: failed` and `service_error.reason` `start_timeout` or `start_failed`
(re-selecting it is therefore the retry). A reroute whose reacquire does not
come back (a multiroom toggle, the Mac link's Apply) settles the same way, as
`start_failed`: the source is stopped, and re-selecting it restarts it. The
failure is sticky: `update_source_view()` drops every publish while it holds,
and only the resync after a start that succeeded (a transition, or a reroute's
reacquire, even under a mode switch that failed) lifts it — a source whose
feed outlives its start (the CD's disc watcher) otherwise published over it,
and the card lost its retry. An *operation* that fails while the source
keeps working — a station that will not tune, a rejected command — rides the
typed `source/error` event (`broadcast_error()`) and raises the notification
banner only, never touching the state. Putting the second into the state would
be the mirror of the bug it replaced: a Radio whose browser is perfectly usable
would claim to be down.

The frontend reads the axes in two places, each the only one of its kind.
`useSourceStatusDisplay` derives the card's *display* state: `starting`
(switching, or `service: starting`), `error` (`failed`), CD's two drive
operations read off its availability (`reading_disc` → `loading_disc`,
`ejecting`), else the session's phase, else `ready` — and that list,
`DISPLAY_STATES`, is what `AudioSourceStatus` validates against.
`useRichDisplay` decides between the card and the source's full view: the card
while switching or not `running`, when the session is `connected` without a
cover, a title and an artist (with all three, an iPhone's AirPlay stream that
stays `connected` throughout keeps its player), and when neither the
session nor the resume point has a title (and for an AirPlay cover too small
to trust); the four sources played
from Milō's own browser (Radio, Podcast, Music Library, Spotify — `BROWSER_SOURCES`) keep their
view with nothing playing (Spotify only once an account is signed in), since it is where the first station, episode or album is
chosen. The Lock Screen and the Mac's menu bar name a `connected` session by the same clause. The Now Playing push (`payloads.shown_track`) and both apps (`MiloAudioState.shown`, one file in Milo-iOS and Milo-Mac) show the source's card, and the Mac shows no row, unless the session names a cover, a title and an artist. `backend/tests/contracts/connected_naming_cases.json` holds the push and the screen to the same answers, paused and loading sessions included. The apps' rule, which no Milō test can run, is pinned word for word by `test_milo_ios_contract.py` and run by the apps' own `MiloAudioStateTests`. The AirPlay cover gate belongs to the screen alone (an image-quality call for the kiosk), so the Lock Screen still names a track whose cover is small.

### Unavailable, which is not a state

A source can be perfectly operational and still unable to do anything, because a
prerequisite outside it is missing. That is its own axis, `availability`: one
entry per source, always all ten, selected or not — the reason, or `null` when
the source can work. `AudioStateMachine.availability_of()` resolves it in one
order: the link first (`_connectivity_reason()`), then a component the unit is
installing for it (`core/installs/`), then the source's own `availability()`. A source whose answer moves calls `_availability_changed()`,
which republishes the state. On the card the reason replaces the state's own
phrase, and `useRichDisplay` drops to the card — a Radio favourites grid whose
every tap fails is a worse screen than one saying why. Two exceptions: a session
still `playing` keeps its player (a buffered track plays on after the link drops,
and the card would take away the only control that stops it), and the four
browser sources give their view up for a missing link only.

| Reason | Source | Source of truth | CTA |
|---|---|---|---|
| `no_network` | every source that needs a network | connectivity × `NETWORK_REQUIREMENT` | Network settings |
| `no_internet` | Radio, Podcast, Spotify, Tidal, Qobuz | connectivity × `NETWORK_REQUIREMENT` | Network settings |
| `no_account` | Qobuz | the relay's account while it runs (unauthenticated for `LOGOUT_S`, 1 s, since a sidecar coming up answers `authenticated: false` for ~0.3 s), the credentials cache otherwise — the predicate `GET /api/qobuz/account` uses | Qobuz login |
| `no_drive`, `no_disc` | CD | the drive's `DiscState` (`NO_DRIVE`, `EMPTY`) | none — the UI cannot plug a drive in or insert a disc |
| `reading_disc`, `ejecting` | CD | `DiscState` `READING`, `IDENTIFYING` while its lookup runs, for at most `IDENTIFY_GRACE_S` (3 s) once CD is active (started only once CD is active, so a disc awaiting it under another source reads as ready), `EJECTING` | none — drawn as an operation under way, with a spinner |
| `unreadable_disc` | CD | `DiscState.UNREADABLE` | Eject |
| `no_storage`, `catalog_unavailable` | Music Library | no mounted storage carrying a library; Navidrome not answering or not provisioned | none on the card — the library's own view draws both, with the storage wizard at hand |
| `installing`, `download_failed` | a source whose component the image does not carry (`core/installs/registry.py`: Spotify's go-librespot, Qobuz's qobuz-proxy venv, Tidal's runtime tree) | `InstallService`: the component queued or installing, or its last install ended without it | none while installing; Retry once it failed (re-selecting the source puts it first in the queue) |
| `updating` | the same sources | `InstallService`, told by `UpdateService.add_program_update_listener` from `_dispatch_update` (Settings › Updates, or a Milō update's reconciliation): the component is being replaced | none — the update's end selects the source again where its start failed meanwhile |

**Components the unit installs for itself.** The public image carries no
unofficial client of a streaming service. `core/installs/` declares each one
(`registry.py`: its catalog entry, its source, the file whose presence is its)
and `InstallService` installs it from its upstream, at the version and digest
`dependencies.env` declares, through the path an in-app update already takes
(`UpdateService.install_validated` for a binary in a release archive). One
queue, one install at a time, in the registry's order (the quickest first,
measured), for every source the Dock enables: queued at the backend's start,
when the Dock enables a source, and again whenever the link comes back to full
connectivity — nothing starts before NetworkManager reports full connectivity
(told at the backend's start too). The unknown level right after a boot is not
taken for full here: installs tried then failed on name resolution on a fresh
card; it fails open only after `UNKNOWN_GRACE_S` (90 s). A
selection of the source moves its component to the head of the queue and fails
as a start that cannot run (`AudioStateMachine._start_source`); once the
component lands, the source is selected again by itself, if its failed start is
still the state. A failed install is tried again by the next of those triggers,
never on a timer. While an in-app update replaces a component the source reads
`updating`, and a selection fails rather than start the daemon under the swap
(the file is there all along); the update's end selects it again.

Bluetooth has no reason: nothing measured makes it unavailable from the screen,
and its failures go through `source/error`.

The two network values are computed by the **backend**, in
`AudioStateMachine._connectivity_reason()`, by crossing two axes:

- **NetworkManager's `Connectivity` property**, kept whole as `ConnectivityLevel`
  (`unknown` / `none` / `portal` / `limited` / `full`). `limited` is literally
  "LAN reachable, no internet"; `portal` is a captive portal, folded into the
  same answer because Milō has no browser to accept one with. `unknown` is the
  fail-open value and reads as `full`.
- **Each source's `NETWORK_REQUIREMENT`** (`none` / `lan` / `internet`),
  a class attribute on `BaseAudioSource`: `internet` for Spotify, Qobuz, Tidal,
  Radio and Podcast; `lan` for AirPlay and Mac (ROC); `none` for
  Bluetooth, CD and the Music Library.

So a router with no route out blocks Spotify and leaves AirPlay alone, and
nothing at all blocks a CD. Neither axis alone can say that, which is why the
level is published whole rather than flattened to an `online` boolean — and why
there is no global offline banner any more: it fired on every `!online`,
including while listening over Bluetooth.

The catalogue flag `api_error` is a different layer and stays: Podcast's
discovery routes and Radio's station search set it when the upstream catalogue
(itunes.apple.com, radio-browser.info) does not answer, which happens while
perfectly online. It is deliberately *not* a source-level fact and never reaches
the status card — the loss is partial and per-view, so it is answered in the
block that failed, with a retry: Radio's favourites and its streams keep working
with radio-browser.info down, and a subscribed podcast still plays with Apple's
charts down, since its episodes come from the publisher.

### 1. Spotify Connect (go-librespot)

**What is it?**
- Open-source implementation of the Spotify Connect protocol
- Allows any Spotify device to cast to Milō
- [**Go to go-librespot repository**](https://github.com/devgianlu/go-librespot)

**How does it work?**
- go-librespot announces itself on the network as "Milō"
- The Spotify app (mobile/desktop) detects it automatically
- Direct audio streaming from Spotify servers (320kbps quality)
- Milō backend controls play/pause via go-librespot HTTP API
- Not in the image: an unofficial client of a streaming service is not the
  project's to distribute, so a unit installs go-librespot itself, at the
  version and digest `dependencies.env` declares, once its link is up
  (`core/installs/`, see *Unavailable, which is not a state*). Selected before
  that, Spotify reads `installing` and starts by itself once it lands

**The Jam.** go-librespot plays a Spotify Jam but says nothing of it, so Milō
asks Spotify itself (`sources/spotify/jam.py`): it reads the signed-in account's
Jam from the social-connect service once when it opens a dealer socket, with
go-librespot's token, then follows the updates Spotify pushes on that socket.
It never polls, because Spotify answered 429. The only consumer is the source
bar, which reads "Spotify Jam with Léo and Cla" once someone has joined the host
(`details.jam`). Milō neither starts nor ends a Jam: the host does, from the
Spotify app, and guests join the way the app offers.

**Configuration:**
- Device name: "Milō"
- API: http://localhost:3678
- Audio output: ALSA (milo_spotify)

### 2. Bluetooth (bluez-alsa + BlueZ AVRCP)

**What is it?**
- Linux Bluetooth stack + ALSA plugin
- A2DP support (Advanced Audio Distribution Profile) = high quality

**How does it work?**
- `bluealsad`: daemon that manages Bluetooth connections
- `bluealsa-aplay`: reads Bluetooth audio and sends to ALSA, at unity
  (`--volume=none`): the phone's volume slider scales nothing, CamillaDSP is
  the only attenuation stage
- Milō backend automatically detects connections/disconnections
- **Two independent feeds.** BlueALSA carries the audio and the connection
  (`sources/bluetooth/monitor.py` scrapes `bluealsactl monitor`); track
  metadata and the transport ride AVRCP, which `bluetoothd` terminates itself
  and publishes as `org.bluez.MediaPlayer1` (`sources/bluetooth/avrcp.py`).
  BlueALSA never sees a title — asking it for one is a category error

**Codecs (sink side):**
- The image builds `--enable-aptx --enable-aptx-hd --with-libfreeaptx`: SBC, aptX
  and aptX HD. A built decoder is not an offered one: `bluealsad` enables SBC and
  AAC alone unless `-c` names a codec, so `milo-bluealsa.service` passes
  `-c aptX -c aptX-HD` (held by `test_bluealsa_aac.py`); until 2026-12-07 it did
  not, and an aptX phone streamed SBC. The decoder set is what the *sender* picks from, so an Apple device,
  which offers only AAC and SBC, streams SBC until the unit has AAC
- **AAC is built by the unit, not shipped**: its only decoder, `fdk-aac`, carries a
  license incompatible with the GPL (Debian ships it in `non-free`), and `bluealsad`
  links `libbluetooth`, which is GPL and mandatory — so a `bluealsad` built with AAC
  cannot be redistributed in the image. `milo-bluealsa.service` pulls in
  `milo-bluealsa-aac.service` (`Wants=`, no `After=`), which runs
  `/usr/local/bin/milo-bluealsa-aac` once as root: `libfdk-aac-dev` from Debian
  non-free, the same bluez-alsa tag and commit as the image (`dependencies.env`),
  the stage's configure line plus `--enable-aac` (held equal by
  `tests/architecture/test_bluealsa_aac.py`), at `Nice=19`, idle I/O and two
  cores, then `/usr/bin/bluealsad` alone is replaced — the one file AAC changes.
  Bluetooth plays SBC (and aptX) meanwhile, and AAC serves from BlueALSA's next
  start. The script runs at every BlueALSA start and leaves at once when the
  installed `bluealsad` has AAC, so a slot a system update or a repair wrote, which
  has none, builds it again. The marker `/var/lib/milo/bluealsa-aac` is only what the
  Update Manager reads (it builds a later version with AAC too, and refuses a unit
  whose AAC build has not run yet); a failed run is tried at the next start. `pi-gen/inspect-image.sh` refuses
  an image that carries `libfdk-aac` or the marker
- LDAC is deliberately absent: decoding needs `ldacBT-dec`, which Debian does
  not package (only the encoder), so enabling it would advertise LDAC in the
  source role Milō never uses
- Check what a live session actually negotiated with `bluealsactl info <pcm-path>`

**Metadata and transport (AVRCP):**
- `Track` gives title/artist/album/duration and `Status` gives play/pause, both
  pushed as `PropertiesChanged`; `Play`/`Pause`/`Next`/`Previous` go back the
  other way, wired to `COMMANDS` and to the hardware dispatcher
- **The playhead has two sources of unequal trust.** BlueZ does not read
  `Position` off the link on demand — it extrapolates from the sender's last
  anchor and re-anchors only when the transport state changes. So a `Get` issued
  next to a state change reads an anchor not yet corrected (traced: 41552 ms on a
  track playing at 65 s), while the `PropertiesChanged` arriving ~10 ms later
  carries the truth. Hence the rule: **a signalled Position is authoritative, a
  read one is advisory** and is discarded while a state change settles. Between
  state changes nothing is signalled at all, so a 5 s poll keeps the published
  value current for a client arriving mid-track
- **Milō counts the playhead itself wherever BlueZ cannot.** A Previous that
  restarts a track republishes an identical Track dict — no signal fires, and
  BlueZ keeps counting from the old anchor *permanently* (traced: 44 s with no
  discontinuity, 20 s adrift). Same after a track change when no Position
  follows. In both cases the playhead is counted from the press, and handed back
  the moment BlueZ signals anything
- **A seek done on the sender is invisible, and the cause is upstream.** BlueZ
  subscribes to AVRCP's position-changed event with the largest interval the
  field can carry — `bt_put_be32(UINT32_MAX / 1000, …)`, commented *"we only use
  it to resync"* — so a position is reported only at state and track changes,
  never periodically. Hardcoded, no D-Bus knob; seeing a scrub would take a
  patched `bluetoothd`. Measured: 94 s of scrubbing produced not one signal and
  left the bar 14.3 s adrift, and a pause snapped it back in one step. Accepted,
  not worked around — it recovers on the next pause, skip, or track end
- **No seek** — AVRCP has only hold-style FastForward/Rewind, so the progress
  bar is read-only (`seek` is never in its `controls`)
- **No cover art over the link** — AVRCP 1.6 puts images behind a separate OBEX
  BIP connection that BlueZ exposes only as the experimental `ImgHandle`, and a
  live iPhone's Track dict was measured to carry no image field at all. The
  cover is instead resolved from the track text by the shared
  [artwork_resolver.py](https://github.com/leodurandfr/milo-os/blob/main/backend/shared/artwork_resolver.py) (iTunes Search),
  the same one radio uses — by **album** first, since one album has one cover
  while a track can sit on a dozen compilations. Best-effort and async; a miss
  leaves `AudioPlayerFull` drawing the disc placeholder
- All of it is optional: an AVRCP target is not mandatory and senders publish
  empty tracks, so the source stays fully usable with no metadata — the UI falls
  back to the device-name status card

**Configuration:**
- Profile: A2DP Sink (Milō receives audio)
- Visible name: "Milō · Bluetooth"
- Audio output: ALSA (milo_bluetooth)

### 3. Mac streaming (roc-toolkit)

**What is it?**
- Network audio streaming protocol with error correction
- Automatic clock synchronization + adaptive buffering
- [**Go to roc-toolkit repository**](https://github.com/roc-streaming/roc-toolkit)

**How does it work?**
- Milō Mac application (using [**roc-vad**](https://github.com/roc-streaming/roc-vad)) captures system audio 
- Encodes and sends over network (RTP + Reed-Solomon FEC)
- `roc-recv` on Raspberry Pi decodes and plays to ALSA
- Target latency 50 ms by default, adjustable from 20 to 500 ms in the Mac link settings

**Configuration:**
- Source port: 10001
- Repair port: 10002
- Control port: 10003
- Audio output: ALSA (milo_roc)

### 4. Internet Radio (mpv + Radio Browser API)

**What is it?**
- Internet radio streaming via mpv media player
- Station discovery via Radio Browser API (community-driven database)
- 50,000+ stations from around the world
- [**Go to Radio Browser API**](https://www.radio-browser.info/)

**How does it work?**
- Radio Browser API provides searchable database of internet radio stations
- mpv plays HLS/MP3/AAC streams with automatic codec detection
- Backend manages favorites, custom stations, and metadata caching
- Image upload support for custom station branding

**Now playing — three tiers, arbitrated** (in-band, then Radio France, then
Shazam; `RadioSource._resolve_track` is the one place that orders them):
- **In-band ICY metadata is the primary source.** mpv's `icy-title`, polled
  every ~4 s and parsed for two conventions (`Artist - Title` and
  `Title by Artist`), minus station-promo suffixes and `(Vinyl)/(Mono)` noise.
  `icy-name` is deliberately never used as a track title — that would show the
  station as the song. Instant and exact, but text only: no artwork
- **Radio France names its own stations.** Its streams carry no in-band title,
  but Radio France publishes what it plays
  ([sources/radio/radiofrance.py](https://github.com/leodurandfr/milo-os/blob/main/backend/sources/radio/radiofrance.py):
  `livemeta/live/{id}/fip_extended`, unauthenticated). The station is
  recognized from the stream URL alone (icecast, HLS and the `direct.*`
  aliases, against a table of its 78 stations), read at the tune and then as
  the answer's `delayToRefresh` says, bounded to 10-60 s. The API announces a
  song's *playout* start, and the listener hears it later — ~37 s on icecast
  (its 33 s burst on connect, plus the ~6 s from the announced start to the
  audible change), ~24 s on HLS — so a song is shown at `start + lead`, never
  when the answer lands, held `HOLD_S` (30 s) past its end when nothing is
  known to follow, and only that schedule clears it: "Le direct" is also the
  feed's placeholder between two songs. Planned times are corrected by 6-14 s
  in later answers; a correction moves a song not yet heard, never one
  already on screen back off it. The cover comes with the song (no
  lookup, no `artwork_pending`). The first song it names stops Shazam, as the
  first in-band title does; on a Radio France station the Shazam grace also
  waits for the feed's first answer and Shazam never starts once a song was
  named, so talk stations (Inter, Culture, franceinfo, ICI), which only answer
  "Le direct", keep the Shazam fallback. A failed read changes nothing and is
  retried at the normal cadence; an outage past 60 s is one warning, its end
  one info line
- **Shazam is the fallback, not the default.** `ShazamRecognitionService` starts
  only once in-band has stayed empty past a grace period (metadata-less
  streams) and Radio France named nothing, fingerprinting a 12 s ffmpeg capture
  of the stream. The first in-band or Radio France title shuts it back down. A
  station whose stream named a song once is remembered (`radio_inband.json`)
  and gets a 60 s grace instead of 8 s, because a tune can open on an intro
  that carries no title (about 20 s on Generations, measured 2026-12-02); a
  remembered station that stays without a title past it is forgotten and
  Shazam starts. It
  *does* return an artwork URL. Shazam refuses (429) from about 3 calls in a
  rolling minute, and under throttling its "no match" answers alternate with
  429s (a week of journal, 2026-11), so the loop sends one call per try and
  keeps under the limit by its budget, not by asking less:
  - **a match is shown at once, a clear takes two no-matches in a row** — a
    refusal, a timeout or a transport error is no verdict at all, nor is a
    no-match answered right after a refusal (that is how throttling ends), and
    a non-200 answer is never read as "no match" (Milō's own shazamio HTTP
    client, no retry layer);
  - **one steady cadence** — the next try 20 s after every answer, a title
    that holds included, since a station changes song whenever it likes
    (asking less while a title held, tried on 2026-11-08, left the screen a
    song or two behind); a failed capture after 10 s (three times, then every
    60 s); a refusal backs off 60 s × 2ⁿ (±20 %, at most 900 s), never before a
    `Retry-After` or the `retryms` of a 200, and nothing is retried at once;
  - **one budget for the unit** — at most 2 requests in any 60 s, and the
    backoff deadline, in a `RecognitionQuota` the radio source keeps for its
    whole life and hands to every service it builds, so neither a station
    change nor a source switch starts them over
- **Cover art for in-band tracks** is resolved from the artist/title by
  [shared/artwork_resolver.py](https://github.com/leodurandfr/milo-os/blob/main/backend/shared/artwork_resolver.py) (iTunes
  Search) and patched into the same `track_artwork` field Shazam fills, so both
  paths look identical on screen. The same resolver serves Bluetooth
- In-band and Shazam expire a stale title so a phantom track cannot stay
  pinned over ads or talk — in-band after ~16 s of empty metadata, Shazam after
  two no-matches in a row or 120 s with no verdict at all (only refusals and
  failures) — and a per-station toggle suppresses **all three** tiers, not
  just Shazam (no request reaches Radio France for a station opted out). The
  global toggle ("…using Shazam") gates Shazam alone

**Features:**
- Search by station name, country, or genre
- Favorite stations with fast cached loading
- Custom station creation (add your own stream URLs)
- Broken station detection (auto-hide non-working streams)
- Station image customization (upload custom logos)
- Metadata display (bitrate, codec, country, genre)

**Configuration:**
- Service: milo-radio.service (mpv)
- IPC Socket: /run/milo/radio-ipc.sock
- Audio output: ALSA (milo_radio)
- API Endpoint: https://all.api.radio-browser.info/json
- Country list cache: 24 hours (stale copy served while every mirror is down)
- Max upload size: 5MB (JPG, PNG, WEBP, GIF)
- Station logos: every external logo goes through `GET /api/radio/favicon`, the
  cache in `backend/sources/radio/logos.py` — Wikimedia thumbnail widths repaired
  (hotlinks at a non-standard width answer 400), images under 48 px refused so the
  generated avatar shows instead, wide logos padded to a square, WebP for browsers
  and JPEG for iOS

### 5. Podcasts (mpv + Apple discovery + publisher RSS feeds)

**What is it?**
- Podcast streaming via mpv media player
- Discovery from Apple: charts (top + by genre) from the keyless iTunes RSS
  feeds, term search from the keyless iTunes Search API
- Content — a podcast's details, its episodes, an episode's audio URL — read
  from the RSS feed its publisher serves

**How does it work?**
- Reuses the `MpvController` shared with the Radio source (separate mpv instance)
- No third-party directory and no credentials. A chart or search hit carries its
  Apple id, which **is** the series `uuid`; `feed_resolver.py` turns it into the
  publisher's feed URL (Apple's `/lookup` first, its product page second, for the
  publishers who withhold the URL from the API), and `rss_parser.py` reads the
  feed. An episode is addressed by `{itunes_id}:{sha1(guid)[:16]}`.
- Search is **podcasts-only** (there is no cross-podcast episode search)
- The episode layer reads the publisher's feed, never a third-party index of
  it: an index built on the feed URL Apple withholds has no mapping for Radio
  France, FIP and franceinfo — 77 of the 454 podcasts in the French charts.
  Reading the feed is also what AntennaPod, podgrab, Poddr, kima-hub and Anytime
  all do.
- Responses are cached in-memory (120min TTL)
- Playback progress is saved every 10s and resumed on next launch (if > 10s in)
- Seek and the −15 / +30 s skip supported; every episode plays at 1x

**Configuration:**
- Service: milo-podcast.service (mpv)
- IPC Socket: /run/milo/podcast-ipc.sock
- Audio output: ALSA (milo_podcast)
- Data: `/var/lib/milo/podcast_data.json` (subscriptions, favorites, progress)

### 6. AirPlay 2 (shairport-sync + NQPTP)

**What is it?**
- AirPlay 2 receiver — any Apple device can stream to Milō
- Metadata pipe for track info and cover art
- [**Go to shairport-sync repository**](https://github.com/mikebrady/shairport-sync)

**How does it work?**
- `shairport-sync` announces Milō as an AirPlay 2 receiver via mDNS
- NQPTP daemon provides precision timing required by AirPlay 2
- Two feeds (shairport-sync 5.6). The session — who connected and left, the
  device name, each stream's begin, end, pause and type — is read from the named
  pipe `/tmp/shairport-sync-metadata` by `MetadataReader`. What the sender plays
  — title, artist, album, duration, its playhead, the picture (a file
  shairport-sync writes), the commands it takes, its shuffle/repeat and its
  volume slider — is read from shairport-sync's D-Bus object
  (`org.gnome.ShairportSync`, `Client.NowPlayingInformation` and friends) by
  `remote.py`, which since 5.6 is the only place it is decoded
- The transport is the sender's own, relayed over D-Bus: pause/resume,
  next/prev, shuffle and repeat, listed in `controls` only when the sender says
  it takes them. No seek: shairport-sync 5.6 has no request that carries a
  position, so the bar is read-only
- The volume is one level on both sides: the sender's slider moves Milō's volume
  and Milō's moves the sender's slider (`ignore_volume_control` stays on:
  CamillaDSP is the only attenuation)
- The session is shairport-sync's: Milō follows what it announces
  (`reconcile`). A pause is a Buffered stream's `paus` (iPhone Music) or the
  item's PlaybackRate 0 (a Mac, Spotify); a track change is loading, not a
  pause; a Realtime stream with no item (a Mac's system audio) is shown as
  connected. A long pause ends nothing: the session stays as long as the
  sender keeps Milō as its output (ending it, D-Bus `DropSession`, hands the
  sender back its own speaker, and nothing here can start AirPlay again); a
  daemon killed outright ends the session when its process exits (pidfd)

**Configuration:**
- Service: milo-airplay.service (shairport-sync)
- Metadata pipe: /tmp/shairport-sync-metadata
- Audio output: ALSA (milo_airplay), `output_format = "S32_LE"` — see below
- Visible name: "Milō · AirPlay"

**Audio format.** `output_format = "S32_LE"` matches what CamillaDSP captures,
so the `plug` in front of `milo_airplay` no longer truncates to 16 bits. The
rate stays `"auto"` (44.1 kHz for most senders) and the 44.1 → 48 kHz conversion
is done by `plug`/`speexrate_medium`. Rates above 48 kHz are out of reach:
AirPlay 2 does not carry them and the pipeline is fixed at 48 kHz.

### 7. CD Player (libdiscid + MusicBrainz)

**What is it?**
- Optical CD playback for USB CD drives
- Automatic disc identification via MusicBrainz (TOC lookup)

**How does it work?**
- The drive is followed through udev (`sources/cd/drive.py`): plug, unplug,
  a disc readable, an eject — no polling, except every 2 s while CD is the
  active source over an empty drive (udev announces an inserted disc only once
  it is readable, ~10 s on the measured SuperDrive)
- `libdiscid` computes the disc TOC; queries MusicBrainz for metadata. Its
  track offsets count the 150-sector lead-in and `CDROMREADAUDIO` counts from
  0, so the reader subtracts it
- An ioctl reader thread feeds raw PCM into a FIFO that mpv plays; a track
  change or a seek restarts both at the new LBA
- A disc already in the drive when the source opens is preloaded paused; a
  disc inserted while CD is the active source plays by itself. Inserted, then
  left before it played, it is a disc already in the drive on the next open;
  asked out by an eject the drive did not carry out, it is parked paused
- A disc MusicBrainz has not named within `IDENTIFY_GRACE_S` (3 s) of CD
  being active does the same, unnamed (tracks numbered by each screen); the
  lookup still in flight stands for the retry, and its answer names the disc
  in place, with no reload. A disc the drive kept after an eject gets the
  grace again. A half-open connection to MusicBrainz once held a new disc
  silent for the lookup's full 120 s

**Configuration:**
- Service: milo-cd.service
- Audio output: ALSA (milo_cd)
- Data: `/var/lib/milo/cd_data.json` (TOC cache), `cd_covers/` (cover art)

### 8. Qobuz Connect (qobuz-proxy)

**What is it?**
- Qobuz Connect receiver — any Qobuz app (mobile/desktop) can cast lossless
  audio to Milō, rich metadata included
- Qobuz Connect has no official DIY path, so Milō embeds **qobuz-proxy**, a
  reverse-engineered virtual Qobuz Connect device, as a **sidecar** — the exact
  model as go-librespot for Spotify
- Not in the image, for the same reason as go-librespot: the unit builds its venv
  itself once online with Qobuz in the Dock (`core/installs/`), and Qobuz reads
  `installing` until it is there
- [**Go to qobuz-proxy repository**](https://github.com/leolobato/qobuz-proxy)

**How does it work?**
- `qobuz-proxy` announces Milō as a Qobuz Connect device via mDNS and receives
  the Qobuz cloud's play/pause/seek commands (protobuf) — there is **no local
  playback-control API**, so control belongs to the Qobuz app (Family B); the
  UI hides controls and shows only now-playing
- The proxy's `local` (PortAudio) backend renders to the named ALSA PCM
  `milo_qobuz`; Milō's `QobuzMonitor` **polls `GET http://127.0.0.1:8689/api/status`**
  (4 Hz, `POLL_INTERVAL_S`, while Qobuz is the active source — the poll is the
  only word of a pause, and at 1 Hz one reached the screen up to a second late)
  for `now_playing` (title/artist/album/album-art URL + position/duration).
  Upstream reports progress only to the Qobuz cloud, so the launcher
  [rootfs/usr/local/bin/milo-qobuz](https://github.com/leodurandfr/milo-os/blob/main/rootfs/usr/local/bin/milo-qobuz) adds
  `position_ms`/`duration_ms` to that payload at runtime, and `player_state` /
  `renderer_active` beside it — the player's own state and whether the Qobuz
  cloud has Milō as the app's output. The session follows those two: it opens
  at the first track with a title, is LOADING for the ~100 ms of each skip, and
  ends the moment the app picks another output. The poll doubles as the
  progress feed (a correction every 10 s, the frontend interpolates) and the
  bar is read-only — seeking belongs to the Qobuz app
- A long pause ends nothing: the only end that works is a restart of the
  sidecar, after which the app falls back to its own output (measured
  2026-09-24; releasing ownership locally leaves the app on Milō), and Milō
  has no play button for Qobuz to bring it back
- Artwork is a plain Qobuz CDN URL loaded directly by the kiosk — no binary
  artwork route
- A **one-time Qobuz account login** is required (unlike Spotify's zeroconf) or
  the device won't advertise; done via the in-app **Qobuz account** settings
  screen (backend relay `/api/qobuz/account/*` → the proxy's OAuth), token cached
  in `credentials.json` (see below)
- Volume: by default qobuz-proxy's stream stays at unity gain and CamillaDSP is the
  only attenuation. The `qobuz.allow_app_volume` setting (passed to the sidecar as the
  flag file `qobuz/allow_app_volume`) lets the Qobuz app's slider scale the stream in
  qobuz-proxy itself, before CamillaDSP

**Configuration:**
- Service: milo-qobuz.service (qobuz-proxy sidecar, backend-managed)
- API: port 8689 on every interface — the phone reaches it over the LAN (`/api/status` polled by the backend; OAuth on `/auth/*`), behind the launcher's copy of the request origin gate (see Security)
- Audio output: ALSA (milo_qobuz)
- Visible name: "Milō" (the speaker's id becomes "mil", which is why the backend
  matches it by its audio device; Milō's own UI shows "Qobuz")
- Data: `/var/lib/milo/qobuz/` (venv + `config.yaml` + OAuth `credentials.json`)

### 9. Music Library (Navidrome + mpv)

**What is it?**
- The user's own music, played from a **USB key** or **SMB/NFS network share** — an indexed
  library (Artists / Albums / Genres / Playlists / search / playlists), UI-controlled with rich
  metadata (Family C, like Radio/Podcast/CD)
- First source split into a catalog **engine** (Navidrome) + a **player** (mpv): the engine
  indexes and serves metadata, the player streams bit-perfect audio
- [**Go to Navidrome**](https://www.navidrome.org/)

**How does it work?**
- **Storage layer (ours):** a USB key is detected unprivileged via `pyudev` and mounted
  read-only under `/media/milo/<label>` by the `milo-mount` sudoers helper (SMB/NFS shares the
  same way; `milo-umount` reverses it). Navidrome only indexes folders — mounting the device is
  the backend's job
- **Catalog engine:** `milo-navidrome.service` (runs exactly while the dock enables Music Library,
  whether or not the source is active — no `[Install]`, the backend starts it at init and on the dock
  toggle; `PartOf=milo-backend.service` — *not* `BindsTo=`, which propagates stop only; the engine
  must follow a backend **restart** too) indexes
  everything under `/media/milo` and exposes a localhost **Subsonic API** (`127.0.0.1:4533`). A
  mount change triggers an explicit rescan, and a 6-hourly one (`shares.py::_backstop_scans`)
  catches a trigger that was lost; Navidrome schedules none of its own (`Scanner.Schedule = "0"`).
  Every scan names the libraries whose storage space is mounted (`startScan target=<id>:`), so a
  storage space that is away keeps its library without being walked. Scan state is **pushed, not polled**: one backend
  watcher (`shares.py::_watch_scan`) observes Navidrome for the whole appliance and broadcasts it
  with the storage list on `source/storages_changed`, surfaced as a "building library…" state with
  a live indexed-track count. That count is the storage space's **own** (`totalSongs` from
  Navidrome's native `/api/library`), because the Subsonic scan status reports a global counter
  that does not move until a scan ends — it read "2419 tracks indexed…" for the whole 18 minutes
  it took to index a 10 000-track iPod, then jumped
- **One Navidrome library per storage space.** Each mount — a USB key, an SMB/NFS share — gets its
  own Navidrome library, created and retired by `libraries.py` through Navidrome's *native* admin
  API (`navidrome_admin.py`, JWT; the Subsonic API cannot create a library). That library's id is
  the Subsonic `musicFolderId`, and it is the only handle a browse call can be scoped by: a track's
  catalog entry names its library, never its mount. It is what `GET /api/music-library/storages`
  returns and what the library view's storage filter switches between (shown only from two storage
  spaces up, and hidden entirely when `settings.music_library.separate_storages` is off — that
  setting merges every space into one catalog). Two consequences worth knowing:
  `MusicFolder` in `navidrome.toml` points at an **empty** directory, because Navidrome insists on
  one and pins the library it creates from it as undeletable — on `/media/milo` it would index
  every mount a second time; and a **configured share keeps its library while its NAS is offline**
  (deleting it would purge a valid catalog every time the NAS boots slower than the Pi), **and so
  does an unplugged USB key**: it keeps its library and its whole index, so a replug costs a quick
  scan (~0.4 s measured over 12 488 tracks) instead of re-reading every tag. That is why an unplug
  triggers no scan at all: one would only walk a path that no longer exists. What protects the
  index while the key is away is that the mountpoint is *gone* rather than left behind empty —
  Navidrome skips a library whose path does not exist, but walks an empty directory and marks every
  track under it missing, which is why `milo-umount` retries its `rmdir` and fails loudly if the
  directory survives. A key only loses its library when the user forgets it
  (`DELETE /api/music-library/usb-devices/{uuid}`, offered while it is unplugged)
- **A USB key can be named** (`PUT /api/music-library/usb-devices/{uuid}`, a sub-screen of the
  Music Library settings). The name is filed under the key's filesystem UUID — the only identity
  that survives a relabel or a replug into another port — and becomes its Navidrome library name,
  so the settings row, the storage filter and Navidrome's own UI agree
- **Playlists and favourites belong to a storage space too**, so browsing a key never turns up a
  NAS playlist. Favourites come scoped from Navidrome (`getStarred2` honours `musicFolderId`);
  playlists do not — Navidrome keeps them catalog-wide and ignores the parameter — so a playlist
  created in Milō records the storage space it was created in (`playlist_storages`, keyed by
  storage id so it survives a library being recreated), and any other playlist, such as an `.m3u`
  Navidrome imported from a key, is placed by its first track's album
- **Player:** `sources/music_library` browses the Subsonic API through the backend proxy and
  builds an mpv native playlist from `stream?id=…&format=raw` URLs (bit-perfect, no transcode),
  played gapless (`--gapless-audio`) to `alsa/milo_music_library` → CamillaDSP — the same shape
  as Podcast, with Navidrome standing in for the podcast catalogue. The queue is built from any context
  (album / genre / playlist / search)
- **Cover art** is proxied localhost-only behind `/api/music-library/cover/{id}`; the frontend
  never talks to Navidrome (or sees its credentials) directly. Online metadata/art agents are
  always enabled (no toggle) — album covers still come from embedded/folder art first, the
  agents only enrich what's missing and fail back silently offline
- **Auth:** one service account, provisioned per-device on first boot by
  `milo-navidrome-provision`, stored in a milo-owned 0600 cred file — never in settings.json or
  WS payloads

**Configuration:**
- Services: milo-navidrome.service (catalog engine) + milo-music-library.service (mpv player)
- Storage: milo-mount / milo-umount privileged helpers (pinned sudoers) → mounts under /media/milo
- API: http://127.0.0.1:4533 (Subsonic, localhost only); REST under /api/music-library
- Audio output: ALSA (milo_music_library)
- Data: `/var/lib/milo/navidrome/` (DB + cache + service-account cred), `music_library_data.json`
  (network-share config, non-secret); share passwords live in root-only cred files, never here

### 10. Tidal Connect (Tidal Connect Device SDK)

**What is it?**
- Tidal Connect receiver — any Tidal app (mobile/desktop) casts to Milō and keeps
  full control, while Milō also drives transport and draws the track (Family C,
  like Spotify)

**How it works:**
- The daemon is a **32-bit armhf binary from Tidal's proprietary Connect Device
  SDK, frozen since 2020**. There is no source, no rebuild, and no upstream to
  follow — which is why it is deliberately absent from
  `backend/core/updates/catalog.py`: there is no version to read and no release
  to compare against
- It is distributed only as a container image, and Milō runs no containers:
  `provisioning/tidal_connect_runtime.py` pulls the pinned image's layers straight
  from the registry and unpacks them into `/opt/milo/tidal-connect`, then runs
  the binary through **that tree's own dynamic loader**. Uninstalling is
  `rm -rf` on one directory. Three corrections are applied on top of the image,
  each documented in that script's docstring: 16K-page-mappable replacements for
  `libsystemd`/`libudev` (from **bullseye**, read from snapshot.debian.org by
  pool path and sha256 — bookworm is the one that breaks it), removal of the
  image's shadowing copies, and the ALSA rate converter below. Every download
  is checked against a digest the script names: the manifest, each layer, each
  `.deb`
- **The image does not carry the tree.** The SDK is Tidal's and the device
  certificate iFi's, not Milō's to redistribute in a release. It is one of the
  components the unit installs itself (`core/installs/`, `tidal-connect`): as
  soon as the unit is online with Tidal in the Dock, and first of all when
  Tidal is selected, `milo-deploy-update install-tidal-runtime` builds it as
  root into a staging directory, renamed into place once verified. Meanwhile
  the source's availability is `installing`; a failed build is
  `download_failed`, and selecting Tidal again retries it. A tree that lands
  while Tidal is still selected starts it without another gesture. `pi-gen/inspect-image.sh` refuses
  an image that carries the tree
- Control is a **length-framed JSON protocol on a Unix socket** (`tisoc`,
  undocumented, read off a live session): `FF 02 | uint16 length | JSON | FF 03`.
  Two answers are mandatory — `startService` on connect (without it the daemon's
  SessionManager rejects every phone session **and stays wedged until a
  restart**) and `grantResources` in reply to `requestResources` (without it the
  session opens and stalls before a sample is decoded)
- **No seek**: the controller protocol exposes none, so the progress bar is
  read-only (`seek` is never in its `controls`) in both the full player and the
  Lyrics bar
- **No status query**: the daemon pushes and never answers, so a controller
  reconnect resets the session rather than re-affirming a track that may be gone
- Artwork is a plain Tidal CDN URL loaded directly by the kiosk — no binary
  artwork route, same as Qobuz

**Configuration:**
- Service: milo-tidal.service (backend-managed, started with the source)
- Runtime tree: `/opt/milo/tidal-connect` (root-owned, read-only at runtime;
  fetched by the unit at first use, never in the image)
- Controller socket: `/run/milo/tidal-controller.sock`
- Audio output: ALSA (milo_tidal)
- Visible name: "Milō" — the macron survives the mDNS TXT record and the apps
  render it

## Lyrics (LRCLIB)

**What is it?**
- Time-synced (or plain) lyrics for the current track, opened from the dock like
  the Equalizer and Multiroom "apps" — not an audio source
- [**Go to LRCLIB**](https://lrclib.net/)

**How does it work?**
- A **transverse** feature: `core/lyrics/LyricsService` is keyed off the
  now-playing `(artist, title, duration)` of whichever source is active,
  so it works for any rich-metadata source. Mac, Podcasts and Bluetooth are
  excluded client-side — a Mac has no `(artist, title)` to key off, a podcast is
  spoken word rather than a song, and
  Bluetooth has one but no playhead worth syncing to: AVRCP position updates are
  a notification the sender may send coarsely or not at all. The key is the
  session's `artist` and `title`, which for Radio name the recognized song
  (in-band, Radio France or Shazam) and otherwise the station with no artist, so a bare
  station never reads as a track
- One route, `GET /api/lyrics?artist=&title=&duration=`; the frontend
  fetches on modal open (and on track change while open), never over WebSocket
- LRCLIB needs no API key and returns both an LRC (synced) and a plain body.
  Matching drops parenthetical annotations and `- Remastered …` suffixes before
  falling back to search
- **No album, deliberately.** LRCLIB filters `album_name` by exact string match
  with none of the ±2 s tolerance it gives duration, against free text its
  contributors typed — and its own data carries mojibake (measured: one record
  spells an album with an ASCII caret for a circumflex), so the correct string
  404s forever and the whole lookup falls onto the fuzzy search. Duration is the
  discriminator instead, and it is in the cache key for the same reason it is in
  the query: without it a live take and the studio one share an entry
- **Three answers, cached differently.** Lyrics found → kept with no expiry, a
  track's lyrics do not change. A genuine no-match → kept for one week only:
  LRCLIB is crowd-sourced and *grows*, so "no lyrics" is an answer with a shelf
  life and a new release is exactly the case that outlives it. An unreachable
  *or refusing* LRCLIB → cached nowhere (`LyricsUnavailable` → HTTP 200 +
  `status: error`), so a brief outage isn't frozen into "no lyrics". Any status
  but 200 and the `/get` 404 is that third case: lrclib.net serves
  `503 ServerOverloaded` in bursts, and reading one as a miss is what wrote
  permanent false negatives to disk
- The disk cache is a disposable derived cache — no `schema_version`, and
  nothing set aside. A file that does not carry the expected fields, with the
  expected types, reads as a miss, so a shape change costs one refetch per
  track rather than a migration. That self-healing read covers correctness, not
  reclamation: a change to the **cache key** leaves every existing file at an
  address nothing will ever look up again, so `rm /var/lib/milo/lyrics/*.json`
  is part of deploying one — as it is for any change to the record shape

**Configuration:**
- No service — in-process, `aiohttp` (8s timeout, 0.3s polite spacing, 256-entry
  LRU in memory)
- Data: `/var/lib/milo/lyrics/` (disposable cache)

## Multiroom (Snapcast)

**What is it?**
- Multi-room synchronized audio streaming system
- Server/client architecture (like Sonos but open-source)
- [**Go to snapcast repository**](https://github.com/badaix/snapcast)

**How does it work?**

### Direct mode (multiroom disabled)
```
Audio source → ALSA → CamillaDSP → Amplifier → Speakers
```

### Multiroom mode (multiroom enabled)
```
Audio source → ALSA Loopback → Snapserver → Network
                                    ↓
            ┌───────────────────────┼───────────────────────┐
            ↓                       ↓                       ↓
      Snapclient 1            Snapclient 2            Snapclient 3
      (Raspberry 1)           (Raspberry 2)           (Raspberry 3)
            ↓                       ↓                       ↓
        Speakers                Speakers                Speakers
```

**Which stream each room plays:** every source writes its own Loopback substream
and snapserver captures each as a named stream (`MULTIROOM_STREAMS` in
`config/constants.py`, held equal to `provisioning/snapcast.sh`; no OTA ships
`/etc/snapserver.conf`, so the backend rewrites its `source =` lines from the
table at each start, and restarts snapserver in multiroom when they moved). The backend
points every group at the stream of the source it starts (`Group.SetStream`,
before the start, on a multiroom enable, and for a client at its admission) —
the `Multiroom` meta stream left alone kept the previous source until it had
been silent for `idle_threshold` (5 s), so a switch lost up to 5 s in every room.

**Synchronization:**
- Snapserver sends precise timestamps with each audio packet
- Snapclients adjust their playback to stay synchronized (±1ms)
- Automatic network jitter compensation

**Configuration:**
- Server: JSON-RPC over HTTP and WebSocket on `127.0.0.1:1780`, for the backend
  alone — no snapweb, no TCP control port (1705); only the stream port (1704) is
  on the LAN. Every backend request rides the one control WebSocket that also
  carries the notifications, each answer paired by id; HTTP carries only the
  start-up probe (snapserver logs each HTTP control session the client closes as
  an error, and 0.35 garbles requests in flight on a kept-alive one). The backend rewrites `[http]` and `[tcp-control]` with the captures
  at each start (`SNAPSERVER_CONTROL_SECTIONS`), and an admission lifts a mute
  snapserver kept on the client's group
- Buffer: 300 ms by default (adjustable based on network latency)
- Format: PCM 48kHz 32-bit stereo (`48000:32:2`, forced in `snapcast.py`)

**What the server hands every satellite besides the audio:** its own WiFi, kept
as a standby link (`SatelliteWifiService` → `PUT :8001/api/system/wifi`, read through
`NetworkService.shareable_wifi`, see Security › The home WiFi key), and its
own timezone (`SatelliteTimezoneService` → `PUT :8001/api/system/timezone`). Both
are pushed at every admission and again whenever the server's own value changes
— its WiFi coming up or changing network, `PUT /api/system/timezone` — and never
from a panel. The zone is read off the server's `/etc/localtime`
(`core/system/localtime.py`), never from a browser, so a satellite is on the
server's zone even before any browser opened the UI; without it a flashed
satellite keeps the image's `Etc/UTC` for good. The satellite applies it through
`milo-client-set-timezone`, which leaves a zone already in force alone (an
admission writes nothing) and refuses one its own tzdata does not ship (400).
journald stores UTC and formats at read time, so the journal follows at once;
the app re-reads the zone (`time.tzset()`), while snapclient and CamillaDSP,
whose own log text carries local time, follow at their next start. A satellite
whose app predates the route answers 404, reported once at info. Neither push
retries: a change that does not reach an online satellite (unreachable for a
moment, a timeout, a refusal — each one WARNING) is caught up only at that
satellite's next admission, so `sat conf all` can disagree with the server until
then.

**How a satellite takes an app update:** as a trial it can end on its own. The
server posts the `milo-client/` tree to `POST :8001/app/update`, with the secret
that satellite pinned (a form field; refused with 403 without it, before
anything is saved); the satellite
(`milo-client/app/services/app_update.py`) first waits for dpkg's lock, which
unattended-upgrades holds for its whole run (read without root from
`/proc/locks`, `app/dpkg_lock.py`), and past 60 s refuses the push with 409,
naming the holder and having touched nothing; it then finishes a dpkg run a
power cut interrupted (`milo-client-finish-dpkg`). It opens the trial
(`/var/lib/milo-client/update-trial`) before it swaps anything, keeps what it
replaces (`app.old`, `configs.old`, the identity files as `.old`, and a copy of
the venv only when `app/requirements.lock` changed, the one case it runs pip, with
`--require-hashes`), imports
the new app with the venv's python, runs the root deploy, and restarts — or
reboots, when a security fix waits for a reboot (`/var/run/reboot-required`), no
dpkg runs and the room is known to be silent (its CamillaDSP captured nothing
above -80 dB over the last 10 s; a capture it cannot read is never silence), so
the new version starts its trial at boot. A refused reboot restarts the app. A step
that fails before the restart, the import included, is put back before the
satellite answers, so a refused push never cuts the room; a push during a trial
answers 409. From then on `milo-client-update-guard` decides, run as
milo-client without sudo: as `ExecStartPre=-` of `milo-client.service` it counts
the starts of the new version, and the third start runs the previous one, put
back (two real tries, a reboot or a `sat restart` counting as one); the new
process ends the trial itself once it has stayed up 120 s after READY=1, which
is sent only once :8001 listens. A version that hangs instead of dying still
gets there: the app feeds `WatchdogSec=30` from its event loop, so systemd
kills a wedged loop (SIGABRT, its stack in the journal through faulthandler)
and the guard counts the restart. Either end is written to `last-update.json`
(`committed`, or `rolled_back` with the journal line that says why), which
`GET :8001/status` reports as `app.last_update` beside `app.trial`, and which the
server turns into a verdict per satellite. The root layer — units, sudoers,
helpers — is never rolled back: it is installed after the import check, file by
file through a rename, and every shell script both rootfs trees ship must parse
(`backend/tests/architecture/test_satellite_update_trial.py`).

The server (`backend/core/updates/satellite.py::update_satellite_app`) follows
the satellite's `/status` until it reads one of four verdicts: `committed` (the
pushed payload runs, no trial open, and a committed `last_update` for it — or
none at all, for the push that installs the guard, applied by the updater it
replaces), `rolled_back` (a new `last_update` says so, its `detail` the
satellite's error line), `rejected` (the POST answered an error, the import
check and a 409 included: nothing restarted) or `did_not_return` (nothing final
before `APP_UPDATE_CEILING_S`, held above the slowest trial a satellite can run by
`backend/tests/architecture/test_satellite_app_ceiling.py`). A POST that times
out is not a verdict: the wait keeps reading `/status`, and re-reads the
satellite's address from the registry, since it may come back over its WiFi
link. Every verdict but `committed` is kept in `updates.satellite_app_failures`
(one entry per MAC, cleared once that satellite reports the payload committed,
whether or not the server followed that push; a rollback the satellite recorded
of the payload on offer is taken in when no wait recorded it), and
`GET /api/programs/satellites` lists an offline satellite that holds one, so its
row still says why and offers the retry. A push that reached no satellite
records nothing. A pushed tree that ships no guard (a release from before it,
pushed back) is applied without a trial, since nothing in it would close one. Two app pushes never run at once.
One rule (`SatelliteUpdateService._holds_back_fleet`) says when a satellite's
failure holds the others back from a payload, read alike by a Milō update's
fleet push and by the admission's catch-up below: its recorded verdict for the
server's payload is `rolled_back` or `did_not_return`, whether it came from this
push or was recorded before — and only for a satellite this server still pushes,
since one removed from the registry or answering another server can never settle
on the payload here. The rest keep the app they run, and a satellite that already
went back from this payload is not pushed again. The hold lifts once that
satellite settles on the payload (its record goes when its status says so, or
when a push of it commits), and the online satellites it held back are handed
to the catch-up then, since one that stays online is never admitted again. A
satellite that answers another server is pushed by neither path.

**A satellite left behind is caught up at its admission.** One unplugged while a
Milō update pushed the fleet keeps the old app, and the server then sends it
request keys its handlers do not read. So once the admission counts it online,
after the secret's hand-over, `SatelliteUpdateService.catch_up_app` asks whether
it is owed the push: it answers, its payload differs from the server's, no trial
is open on it, it does not answer another server, no failure recorded for it
says it `refused` this payload, it did not record a rollback of it itself, and no
other satellite's failure holds it back (the rule above). `refused` is kept with
each failure: an error the satellite answered about the payload, or a rollback —
never a 409 (busy) or a 403 (the secret of a server it does not follow, which
the next hand-over replaces), and never a push that reached nothing or saw no
end. The push runs through the programs router, under the claim the row's button
takes, and announced the same way; a Milō update or another app push in flight
holds it back until that claim ends, then the question is asked again. A push
the satellite refuses because dpkg stays held past its own wait (its 409 starts
with `dpkg is busy`, words frozen since a satellite on the previous release
writes them) installed nothing, and nothing else pushes a satellite that stays
online, so it is tried again `ADMISSION_DPKG_RETRY_S` later, at most
`ADMISSION_DPKG_RETRIES` times, each try asking the question again; a 409 for an
open trial is not retried, and a re-admission during the wait adds nothing. It runs
in the satellite update service's own task set, cancelled only by the backend's
teardown, never by a multiroom toggle.

**snapclient and CamillaDSP installs** answer `started` and run in the
background on the satellite; the server follows `GET :8001/update/status` (or
`/camilladsp/update/status`) as long as it says the install runs, up to
`PROGRAM_UPDATE_CEILING_S` (held above the satellite's own budget, read from its
source, by `backend/tests/architecture/test_satellite_program_ceiling.py`), and
gives up after `PROGRAM_SILENCE_S` without an answer. The satellite's
`last_result` names the step that failed, and the completion event carries it as
`verdict` and `detail`.

## DSP Processing (CamillaDSP)

**What is it?**
- Real-time audio DSP processor written in Rust
- Parametric equalizer, compressor, and loudness control
- WebSocket API for configuration (port 1234)
- [**Go to CamillaDSP repository**](https://github.com/HEnquist/camilladsp)

**How does it work?**
- CamillaDSP is ALWAYS in the audio path (for volume control)
- DSP effects (EQ, compressor, loudness) can be enabled/disabled via toggle
- When effects are disabled, CamillaDSP still handles volume control
- Configuration stored in `/var/lib/milo/camilladsp/config.yml`

**Features:**
- **Parametric EQ**: 10-band fully configurable (frequency, gain, Q)
- **Compressor**: Dynamic range control with makeup gain
- **Loudness**: Fletcher-Munson curve compensation
- **Volume control**: -80 dB to 0 dB range

## ALSA audio routing

ALSA (Advanced Linux Sound Architecture) is the Linux audio subsystem. Milō uses a complex configuration to dynamically route audio.

### Dynamic virtual devices

Each of the ten sources has an alias, `milo_<source>` (Mac's is `milo_roc`), that `MILO_MODE` resolves to one of two ALSA devices:
```
milo_spotify_direct          → Via CamillaDSP to amplifier
milo_spotify_multiroom       → To Snapcast (loopback, each client applies CamillaDSP locally)
```

### Automatic selection

The backend uses environment variables to select the right device:
```bash
MILO_MODE=direct           # or "multiroom"
```

**Example:** If multiroom enabled:
```
MILO_MODE=multiroom → milo_spotify_multiroom
```

**Note:** CamillaDSP is always in the audio path for volume control. DSP effects (EQ, compressor, loudness) are toggled via bypass/restore within CamillaDSP, not via ALSA routing.

### ALSA Loopback

Virtual device that captures audio and makes it available to snapcast:
```
Source → Loopback (hw:Loopback,0,X) → Snapserver reads from hw:Loopback,1,X
```

Every consumer addresses a sound card by its **id**, never by its index: asound.conf (`card Loopback`, `card LoopbackDLNA`, `card sndrpihifiberry`), the CamillaDSP capture (`plughw:Loopback,1,0`) and playback (`hw:sndrpihifiberry,0`), and snapserver's captures (`MULTIROOM_STREAMS`, `config/constants.py`). The index is wherever the kernel happened to probe the card, so the module options claim none: an explicit `index=` that another card already holds makes snd-aloop's registration of that card fail with `-EBUSY`, and every multiroom stream on it dies without a message. Held by `tests/architecture/test_multiroom_capture_map.py`.

Loopback subdevice layout (**card `Loopback`**):
- subdevice 0: DSP input (`pcm.camilladsp`) — captured by milo-camilladsp on `plughw:Loopback,1,0`. Written by the active source (direct mode) or by snapclient (multiroom mode); the two writers are mutually exclusive.
- subdevice 1: Bluetooth (multiroom)
- subdevice 2: ROC / Mac (multiroom)
- subdevice 3: Spotify (multiroom)
- subdevice 4: Radio (multiroom)
- subdevice 5: Podcast (multiroom)
- subdevice 6: AirPlay (multiroom)
- subdevice 7: CD (multiroom)

`Loopback` is full: DSP fills slot 0 and the seven sources fill slots 1..7. `snd-aloop` caps at **8 substreams per card** (kernel limit), so the remaining sources live on a **second loopback card** (id `LoopbackDLNA` — historical, only an id) created by the same module:

```
options snd-aloop enable=1,1 id=Loopback,LoopbackDLNA pcm_substreams=8,8
```

- **`LoopbackDLNA`**, subdevice 0: free — the next source takes it.
- **`LoopbackDLNA`**, subdevice 1: Qobuz (multiroom) — qobuz-proxy writes `hw:LoopbackDLNA,0,1`, Snapserver reads `hw:LoopbackDLNA,1,1`.
- **`LoopbackDLNA`**, subdevice 2: Music Library (multiroom) — mpv writes `hw:LoopbackDLNA,0,2`, Snapserver reads `hw:LoopbackDLNA,1,2`. Direct mode routes `pcm.milo_music_library` → `camilladsp`, the same trio pattern as `milo_cd`/`milo_qobuz`.
- **`LoopbackDLNA`**, subdevice 3: Tidal (multiroom) — the Tidal Connect daemon writes `hw:LoopbackDLNA,0,3`, Snapserver reads `hw:LoopbackDLNA,1,3`.
- **`LoopbackDLNA`**, subdevices 4..7: free.

A new source takes subdevice 0 of `LoopbackDLNA` first, then 4..7; only once all eight are taken does it need another loopback card (extend `enable`/`id`/`pcm_substreams` in the module options, written once in `rootfs/etc/modprobe.d/snd-aloop.conf`).

### High-quality resampling (44.1 → 48 kHz)

The pipeline runs at a fixed **48 kHz**, so any natively-44.1 kHz source (CD, Spotify, AirPlay, Bluetooth, some radio stations) is resampled by the `type plug` PCM that wraps it. Both `asound.conf` files set:

```
defaults.pcm.rate_converter "speexrate_medium"
```

This replaces ALSA's default low-quality linear-interpolation converter with a **sinc/polyphase resampler** (`speexrate_medium`, from `libasound2-plugins`) for every `type plug` — a good CPU/quality balance on the Pi. The resampling runs **in the address space of the client that opens the PCM** (e.g. inside `go-librespot` for Spotify), not in CamillaDSP; the measured cost is ~+0.6 pt of one core for a 44.1 kHz source. The gain is measurable but inaudible — this is polishing, not a transformation; source quality (lossless vs lossy) remains the real lever.

**Tidal is the one source that cannot inherit this by itself.** `libasound` resolves a rate converter by `dlopen`ing a path baked in at build time — `/usr/lib/arm-linux-gnueabihf/alsa-lib`, which an arm64 host does not have — and the 1.1.3 in the Tidal runtime tree offers no environment override. With no converter, `plug` cannot resample and **PortAudio never opens the stream at all**: the app shows a track playing and the speakers stay silent. So `provisioning/tidal_connect_runtime.py` installs the armhf `speexrate` modules into the runtime tree and `milo-tidal.service` bind-mounts them onto that path *for itself only*. Every other source is a 64-bit process and finds the module on the host without help.

**Multiroom:** the 44.1→48 conversion still happens at the source's `type plug` (`milo_<src>_multiroom`), *before* the loopback, so it is covered by the same `rate_converter`. Snapserver opens every loopback capture at `48000:32:2` and therefore only ever sees already-48 kHz audio — it is pass-through and does **not** resample (its bundled soxr is present but not exercised on this path).

## Hardware control

### Rotary encoder (optional)

**GPIO pins:**
- CLK: GPIO 22 (rotation)
- DT: GPIO 27 (direction)
- SW: GPIO 23 (button)

**Operation:**
- Adaptive GPIO polling (1 ms while the knob moves, ~16 ms at rest)
- Software debouncing (5 ms for rotation, 20 ms for the button)
- Configurable volume step adjustment

### IR remote — Apple Remote A1156 (optional)

**Hardware:** TSOP4838 IR receiver, VS → 3V3, GND → GND, OUT → GPIO17 (configurable from the Hardware settings page; persisted in `hardware.json` under `hardware.ir_remote.gpio_pin`).

**Decoding chain:**
```
TSOP4838 pulses → gpio-ir overlay → /dev/lirc0
                                   → rc-core NEC decoder
                                   → /dev/input/eventN (EV_MSC + EV_KEY)
```

**Pairing model:** the user runs an in-app wizard that listens for `EV_MSC/MSC_SCAN`, extracts the Apple Remote's `device_id` byte from the 32-bit scancode (`0x87EE DD CC`), and writes `/etc/rc_keymaps/milo-apple-remote.toml` containing only that `device_id` — strict filtering ignores any other Apple Remote in range. Both parity variants of each command byte are emitted so the keymap survives a user-side `Menu+Play` device_id roll without re-pairing.

**Runtime:** `IrRemoteController` listens for `EV_KEY` (the wizard listens for `EV_MSC`; the two modes are mutually exclusive via an `asyncio.Lock`). Volume ± share `VolumeAccumulator` with the rotary encoder. Track Next/Prev/Play-Pause go through the public `PlaybackDispatcher.dispatch_*` methods. The Menu button resolves at T+400 ms: hold → `screen.force_sleep()`, 1-click → cycle to the next dock-ordered audio source, 2+ clicks → `transition_to_source(NONE)`. Volume buttons hold-to-repeat at the same cadence as the `Dock.vue` long-press.

### Bluetooth remote — ANTICATER VK-01 (optional)

**Discovery:** persistent D-Bus BlueZ listener for instant reconnect, periodic discovery+pair, on-demand battery read.

**Runtime:** evdev `EV_KEY` listener on the BlueZ-created `/dev/input/eventN`. Shares `VolumeAccumulator` + `PlaybackDispatcher` with the rotary encoder. SW button uses the same multi-click resolver (1=play/pause, 2=next, 3=prev) as the rotary; no hold gesture.

### Touch screen (optional)

**Support:**
- Waveshare 7" USB (1024x600)
- Waveshare 8" DSI (1280x800)

**Power management:**
- Configurable timeout
- Automatic shutoff when inactive
- Wake on touch

## Data persistence

A versioned file (`"schema_version": N`, read and written through `backend/shared/persistence.py`) that cannot be used — not JSON, not an object, another `schema_version` (older, or newer after a rollback), a top-level key its owner always writes missing, a value its owner cannot take — is **set aside**: renamed `<name>.<UTC stamp>.bad` beside itself (for example `settings.json.20261121T143005Z.bad`), and read as absent. Its owner starts that section again from its defaults, exactly as on a fresh install, and the unit always starts: nothing loops on a mismatch and no write is refused. Nothing reads the old shape back — this is not a migration — but its bytes are kept, mode and owner included, for whoever wants them; putting one back is a rename while the backend is stopped. Each set-aside is one ERROR line in the journal and `errors.log` (`report_set_aside`), which also hands it to `core/system/notices.py`: kept in `notices.json` until acknowledged, it reaches every screen as a translated banner naming the files — in the initial state, by `GET /api/system/notices` at every resync and by `system/notices_changed` — because the live error banner is lost at boot, when no client listens, and a set-aside `settings.json` brings the setup wizard back first. A card that cannot be read at all (an `OSError`), or a file that cannot be renamed aside, is not a set-aside: the file stays where it is, its owner degrades as for any failed init, and nothing the owner holds in memory is written over it — the volume store and the equalizer hold their writes until the next start, and the DAC-mode toggle reads `hardware.json` before it writes. The files this applies to are the ten versioned ones — `settings.json`, `hardware.json`, `push_tokens.json`, `equalizer.json`, `radio_data.json`, `podcast_data.json`, `music_library_data.json`, `spotify/profiles.json`, `spotify/history.json` and `notices.json` (`VERSIONED_DATA_FILES`) — and `last_volume.json`, outside the versioned API. Disposable caches are wiped instead.

### The card: two system slots and a data partition

An image is laid out for two systems side by side (`rootfs/etc/milo/ab-layout`, the one
place the geometry is declared): `autoboot` (p1, FAT, holding only `autoboot.txt`), `boot-a`
and `boot-b` (p2, p3), and in an extended partition `root-a`, `root-b` and `data` (p5, p6,
p7). The firmware boots `boot_partition=2`; a system update will write the other slot and try
it once with Raspberry Pi tryboot (`[tryboot]` → `boot_partition=3`). The published image
carries p1, p2 and p5 only (`pi-gen/make-ab-image.sh` repacks pi-gen's two partitions,
and leaves beside it the two slot pieces a release publishes for a system update: p2's
FAT and p5's ext4 shrunk to its smallest, `inspect-image.sh --slots` holding both to the
image);
the unit's first boot grows root-a to a whole slot and creates root-b and data on the rest
of the card (`milo-data prepare`). A card too small for two slots and 4 GiB of data is
left as flashed. Raspberry Pi OS's own first-boot resize is turned off (no `resize` in
`cmdline.txt`): its initramfs scripts act only on a root on p2.

What must outlive a system is on data, bind-mounted from `/data/state<path>` before
`local-fs.target` (`milo-data-generator`): the paths of `rootfs/etc/milo/data-paths` —
`/var/lib/milo`, `/var/lib/milo-client`, `/opt/milo`, the Bluetooth pairings, the WiFi
networks, the journal, and both accounts' `.ssh`. The first boot copies the slot's own
copy there once (`milo-data seed`), so what the image put there is kept; from then on the
slot's copy is hidden. Everything else is the slot's, and a system update replaces it.
`milo-client` is created by the image at uid 1001 on every unit, so files it owns on data
keep their owner across systems. Each slot carries `/etc/milo/slot-id` (a UUID drawn at
build) and `/etc/milo/system-epoch` (`SYSTEM_EPOCH`, `system-manifest.env`). On a unit of
the earlier two-partition layout none of this runs: the generator writes nothing there.

**The system update.** A release whose `system_epoch` (in its signed manifest) is above the
running slot's is installed as a system, never as an app (`UpdateService._update_milo_system`);
the user still sees one Update. The running slot downloads the two slot pieces onto data,
checks each against the manifest's sha256 once fully downloaded, copies the versioned data
aside and opens the app update's own journal, marked `kind: system` with both slots' root
partitions (`milo_journal.py`). The root helper `milo-system-update install` then writes the
pieces into the other slot (hashing what it writes; a mismatch wipes the slot), grows its
root, gives it a filesystem UUID of its own, and carries what is the unit's rather than the
release's: this card's PARTUUIDs in `cmdline.txt` and `fstab`, the unit's MILO blocks of
`config.txt` (all but `SYSTEM`, the release's; a block the running slot's
`milo-apply-hardware` manages and the unit removed stays removed) and its WiFi country token,
the machine id, the SSH host keys, the `milo`/`milo-client` passwords, the names, the time
zone, the radios' state (NetworkManager's switch, systemd-rfkill's saved blocks), the IR
remote's keymap, the clock timesyncd starts from offline (its file's mtime), and whether SSH
and the kiosk start (a mask included). It decompresses with the standard library's `lzma`,
writes through the page cache in 64 MiB steps, flushed and dropped, at a lower CPU priority,
and refuses to run while the running slot is itself on trial (the other slot is then the
only one the firmware boots), or beside another run of itself; a target a killed run left
mounted under `/run/milo-system-update` is detached, one mounted anywhere else refused.
`milo-system-update tryboot` reboots into it once; `autoboot.txt` is not touched, and a
reboot logind refuses leaves no tryboot argument in `/run/systemd/reboot-param` for the next
ordinary one. A release whose epoch is *below* the running slot's is refused
(`refused: "system"`): a system is fixed forward. On the new slot the guard counts the
backend's starts as for an app trial, and the backend commits after `HOLD_S` through
`milo-update-guard commit`, which first has `milo-system-update commit` rewrite
`autoboot.txt` (a rename, the protocol's one non-atomic instant, which Linux's vfat makes a
single rewrite of one directory entry) so the firmware boots that slot from then on; the post-commit phase (dependencies,
satellites) is the app update's. Any other way out comes back to the slot that left: a third
failed start or `milo-system-trial.timer` (15 min into a boot the firmware made as a tryboot,
no commit in it — read from `/proc/device-tree/chosen/bootloader/tryboot` and the marker the
commit leaves in `/run`, never from the journal, since a slot on trial may fail to mount data)
reboots, a crash or a hang resets (`panic=10`, the hardware watchdog), and the firmware boots
the slot it boots. Its guard reads the journal at the trial, puts the data snapshot back and
records `rolled_back` with the line the other slot's journal ended on (`journalctl -b -1`: the
journal is on data). A system journal is judged by the root partition that runs, never by HEAD.
A slot the firmware boots for good (a boot that is not a tryboot, or one whose commit landed)
is never rebooted to give its trial up, since a reboot would come back to it: its guard
finishes the commit the journal missed (a power cut after `autoboot.txt`, a data partition
gone read-only) instead of falling back without end.
What the slot that left installed for itself outside data (go-librespot, a dependency at a
forced version) is not in the new slot: the post-commit reconciliation and `core/installs/`
install it again.

**Repair and factory reset** (Settings › System › Maintenance, `POST /api/programs/milo/repair`
and `/factory-reset`) are the same path with the release that runs as its target
(`UpdateService.reinstall_system`): its signed manifest must carry the slot's own epoch, its
pieces come from its own release (a development build, or a release no longer published, is
refused), and the journal records `action: repair` or `factory_reset`, which the update screen
and the rollback banner read. A repair carries the unit over exactly as an update does. A factory
reset has the helper carry nothing of the unit (`install --factory-reset`: only this card's
PARTUUIDs, and the clock) and leave `/etc/milo/factory-reset` in the new slot; that slot's
`milo-data prepare`, at its trial boot and before `/data` is mounted, notes in the marker that the
reset has begun, commits itself (`milo-system-update commit`), formats p7, then drops the marker,
so the unit starts as from a new card. A trial that fails before the commit comes back to the slot
that asked, with its data, and the banner says the reset did not finish; a power cut after it boots
the new slot again, which finishes the format.

**A satellite's system** moves on its server's order, from the speaker's Multiroom panel
(`POST /api/programs/satellites/{mac}/system`, `update` while its epoch is below the server's,
`repair` when equal, `factory_reset` either way). The server sends, signed with the satellite's
secret, its own release (`POST /api/system/slots/install` on the satellite: the tag, the signed
manifest's URL on GitHub's release host, each piece's size, and the app identity that release
carries); the satellite downloads the manifest, its signature and the two pieces itself,
verifies them with its own `/etc/milo/release-signing.pub` (`release_signature.py`, a twin of the
server's), and runs the server's helper (`milo-system-update`, a twin in the satellite tree,
bare grant). On a satellite the helper gives the new slot, an image's server, the client role by
the new slot's own `milo-first-boot apply-client-role` in its chroot (the slot half of the
conversion), since its first boot is a trial that cannot reboot to convert. The satellite's
order journal (`/var/lib/milo-client/system-update.json`) is committed by its app once it held
120 s on the new slot, or met as a rollback on the slot it left; `GET /api/system/slots` (and
`system` in `/status`) carries the last outcome, which the server waits on. A factory reset's
trial formats the record away: the server then waits for the speaker to answer from its other
slot, converted again by `milo-first-boot` over Ethernet.

**The boot counter.** A slot that held its trial can break later. `milo-boot-count.service`
counts, at each boot that is not a tryboot, the boots that never reached the app
(`/data/boot-count.json`); the backend, or a satellite's app, writes the boot's id into its
own `boot-ok` as soon as it listens (`core/system/boot_count.py`,
`milo-client/app/boot_ok.py`): a unit cut or rebooted right after a good start is no failed
boot, and a slot whose app crashes after listening is not one the counter leaves. At three in a row, `milo-system-update fall-back` points
`autoboot.txt` at the other slot if it holds a system, and the unit reboots into it, once (a slot
fallen back to that fails too keeps running). `system-fallback.json` beside each `boot-ok` makes
the banner offer Repair while that slot runs. That slot boots with the sound card and the passwords
of the day it was left, and nothing is written to it: the banner says to check both, and Apply stays
available in Settings › Hardware meanwhile. A satellite says it in its log, and the counter removes
its app's identity, so the server pushes its app again.

### Configuration files in /var/lib/milo/

**settings.json** - Central file for all system parameters:
```json
{
  "schema_version": 4,
  "language": "english",
  "volume": { "limit_min_db": -80.0, "limit_max_db": -20.0, "step_interface_db": 2.0, ... },
  "screen": { "timeout_seconds": 120, ... },
  "routing": { "multiroom_enabled": false, "equalizer_effects_enabled": false },
  "dock": { "enabled_apps": [...] }
}
```

**hardware.json** - Hardware configuration (audio card, screen, rotary encoder, IR remote, power button):
```json
{
  "schema_version": 2,
  "audio":  { "id": "hifiberry_amp4pro", "overlay": "hifiberry-amp4pro", "volume_control": true },
  "screen": { "type": "waveshare_8_dsi", "resolution": "1280x800" },
  "rotary_encoder": { "enabled": true,  "clk_pin": 22, "dt_pin": 27, "sw_pin": 23 },
  "ir_remote":      { "enabled": false, "gpio_pin": 17 },
  "power_button":   { "enabled": false, "led_gpio_pin": 26 }
}
```
The `audio` block is built by one function, `hardware/registry.py::audio_config`, for the wizard and the Hardware page alike (and for the payload a satellite is pushed); `volume_control` is always stored, so nothing derives it on read. The server refuses `none` on both write routes: it plays through a HAT or not at all, and `none` survives in the registry only as a satellite's "not configured yet". The ALSA card is not stored either — every supported overlay registers the same id, `OUTPUT_CARD` (`sndrpihifiberry`), which the boot check looks for in `/proc/asound/cards` and which `tests/architecture/test_output_card_name.py` holds equal to the six configs that spell it.

**radio_data.json** - Radio favorites and custom stations. Durable (`schema_version: 1`).
**radio_images/** - Station artwork the user uploaded (custom stations, edited favorites), stored as WebP ≤1024×1024 with a JPEG rendition beside each for callers that cannot draw WebP. Durable — it is the user's own work.
**radio_logos/** - External station logos (radio-browser's `favicon` URLs) as `GET /api/radio/favicon` serves them: fetched once, checked, padded to a square, WebP plus a lazy JPEG rendition, keyed by the SHA-256 of the repaired URL; `.miss` files remember a host that answered without a logo for 6 h. Disposable derived cache: no `schema_version`, safe to wipe, entries expire after 30 days. Bounded at 64 MiB and 2,000 files (`.webp`, `.jpg` and `.miss` together): past either, the oldest written is evicted before a new write. See `backend/sources/radio/logos.py`.
**radio_covers/** - Radio France song covers as `GET /api/radio/covers/{id}` serves them (`TrackCovers`, a `StationLogos` over its own directory, so a day of songs does not evict the stations' logos): kept like the logos — checked, WebP plus a lazy JPEG rendition, `.miss` files for 6 h, entries expiring after 30 days. Disposable derived cache: no `schema_version`, safe to wipe. Bounded at 64 MiB and 2,000 files of its own, on top of `radio_logos/`'s, so the two together reach 128 MiB and 4,000 files. See `backend/sources/radio/logos.py`.
**radio_inband.json** - The stations whose stream named a song in-band, and whether each writes "Title - Artist" (as the cover lookup proved it), keyed by station id (stream URL for a station without one). Gives a known station the long Shazam grace and reads its titles in its own order from its first song after a restart. Disposable derived cache: no `schema_version`, safe to wipe (each station is learned again as it plays), an unreadable file is started over with a warning; bounded at 2,000 stations, the one learned first going first. See `backend/sources/radio/inband_memory.py`.
**radio_stream_access.json** - Which of Infomaniak's two streaming servers each Infomaniak stream host is, and so the agent it is tuned under. AIS9 (every Nova stream) plays no ad to `curl/` (24 connections out of 24, measured 2026-12-02), so its hosts are tuned as `curl/8.7.1`. IcecastSC (Generations, Radio Meuh) plays its intro (~20-30 s) to a listener it has not heard within 5-10 minutes, and remembers one by the address and the agent (measured overnight 2026-12-03, then over 24 h on 38 pairs of connections): the first tune after 10 minutes or more of silence plays the intro once whatever is sent — 33 times out of 38, with its `IcecastId` cookie or without, agent known or not — and a tune within 5 minutes of the last one under the same agent (a stop and resume, a station and back) opens live; so its hosts are tuned as `libmpv`, named so the Shazam captures send it too, and no cookie is kept or sent. The first tune of a host asks it for its answer's headers (as `curl/`, closed before any audio): a host that hands out `IcecastId` is IcecastSC, one that does not is AIS9. Kept per host, asked again after 30 days. Each tune of such a host writes one `Tune check:` line (journal, INFO) naming the station, host and agent, and saying how soon the stream named a song (a few seconds: the live programme; ~20 s: the intro) — or, for a station known to name its songs left before it named one, how long it played without a title (most likely an intro zapped). `journalctl -u milo-backend | grep 'Tune check'` reads them back; a station that names nothing (Nova) writes none. Disposable derived cache: no `schema_version`, safe to wipe (the next tune asks again). See `backend/sources/radio/stream_access.py`.
**podcast_data.json** - Subscriptions, favorites, playback progress. Durable (`schema_version: 3`).
**cd_data.json** - MusicBrainz disc-TOC/metadata lookup cache, keyed by disc ID. Disposable — no `schema_version`; re-fetched on next disc read if lost.
**cd_covers/** - Downloaded CD cover art, keyed by disc ID. Disposable cache (re-downloadable from Cover Art Archive).
**equalizer.json** - Persisted parametric-EQ/compressor/loudness/mono state (active preset, custom gains, filters). Durable (`schema_version: 2`). Distinct from `camilladsp/config.yml`: CamillaDSP itself resets to its baked static defaults on every restart, and it's this file the backend replays over its WebSocket API to restore the live EQ state afterwards. A file that cannot be read — a schema drift included, or a gain that is not a number — is set aside and CamillaDSP opens on the default curve; the next EQ change writes a new file. A file the card refuses to read stays where it is, and no EQ change is written over it until the next start.
**camilladsp/** - CamillaDSP daemon working directory (`WorkingDirectory=` in `milo-camilladsp.service`): `config.yml` is the static default config, copied from `rootfs/var/lib/milo/camilladsp/config.yml` at image-build time by `pi-gen/stage-milo/02-install-milo/01-run.sh` and again by every Milō update (`milo-deploy-update sync-system-files`, which installs every rootfs file) — no backend code rewrites it at runtime, the backend only talks to the running daemon over its WebSocket API. `configs/` and `coeffs/` are empty subdirectories created for future coefficient-file support; nothing reads or writes into them today. A satellite's own copy (`/var/lib/milo-client/camilladsp/config.yml`) is different: its app persists every EQ change into it, so a push only replaces its `devices` and `mixers` sections, with those of `milo-client/configs/camilladsp/config.yml`, at the next DSP connect.
**go-librespot/** - `config.yml` is written at image-build time (`provisioning/go-librespot.sh::configure_go_librespot`, sourced by the pi-gen stage — the binary itself is not in the image, `core/installs/`), which owns every key in it *except six*, re-applied by the backend on every `SpotifySource._do_start()`: `crossfade_duration` and `normalisation_disabled` (the negation of `audio.normalization.spotify`, Settings › Audio playback's Spotify switch; absent, go-librespot normalizes) from `SettingsService`, and four constants (`SpotifySource.MANAGED_CONSTANT_CONFIG`) — `external_volume` (go-librespot never scales the samples: CamillaDSP is the only attenuation; whether the Spotify app's slider moves Milō's volume is `spotify.allow_app_volume`, applied without a restart), `credentials` (zeroconf with `persist_credentials`: the first cast's account is stored and signs the daemon back in, with no phone, at every start and after every session end), `metadata` (the cache behind `/context/tracks`, the browser's track listings; `max_tracks` sized on measured libraries) and `search` (the browser's catalog search, `/search/{tracks,artists,albums,playlists}` and `/search/suggestions`; a daemon built without it ignores the key and answers those paths 404). go-librespot parses its config once, at process start, so that is the only moment a change can reach it (hence the settings pages' "restart to apply", for the crossfade and the normalization alike). The patch is key-scoped and atomic; it drops the writer's comments from the deployed copy, whose rationale stays in `provisioning/go-librespot.sh`. Disposable — a deleted file is rebuilt by a reflash plus the next Spotify start. go-librespot itself runs with `--config_dir` pointed at this directory and writes its own state here: `state.json` holds `device_id`, `last_volume` and the stored account's `credentials` (written atomically, before `/status` names the account). Milō reads that account from it at each start.
**routing.env** - Derived artifact of `settings.routing.multiroom_enabled`. Holds `MILO_MODE=direct|multiroom`. Read by every source systemd unit via `EnvironmentFile=` and by `/etc/asound.conf` via `@func getenv vars [ MILO_MODE ]` for `milo_*` alias resolution. Regenerated exclusively by `AudioRoutingService` whenever the setting changes.
**mac.env** - `ROC_TARGET_LATENCY`/`ROC_LATENCY_PROFILE`/`ROC_FRAME_LENGTH`, read only by `milo-mac.service`. Regenerable — derived purely from `settings.json`'s `mac` config by `MacEnv.regenerate()`.
**snapclient.env** - `MILO_SNAPCLIENT_BUFFER_TIME`/`MILO_SNAPCLIENT_FRAGMENTS`, read only by `milo-snapclient-multiroom.service`. Regenerable, same model as `mac.env`, via `SnapclientEnv.regenerate()`.
**kiosk.env** - `MILO_UI_SCALE`, the interface scale (Settings > Screen), read only by `milo-kiosk.service`, whose `ExecStartPre=milo-kiosk-zoom` writes it into the kiosk profile as Chromium's default page zoom (`partition.default_zoom_level`). Not `--force-device-scale-factor`: a non-integer factor drew the page into the top-left quarter of the panel under cage, measured 2026-09-29. Written by `ScreenController.write_kiosk_env()` at init (before the backend answers, so before the kiosk starts) and on every change, which then restarts a running kiosk: Chromium reads the factor at launch only. It also holds `MILO_ACCEPT_LANG`, the language setting's BCP 47 tag, which the unit hands Chromium's `--accept-lang`, rewritten on every language change without a restart: only the rescue page reads it, through `navigator.languages`, when the kiosk starts while the backend never came up to say the language. Not `LANGUAGE`: Chromium takes a UI locale only where its `.pak` is installed, the image has no `chromium-l10n`, and the en-US it falls back to hands pages en-US as well. Regenerable; absent, the unit defaults to 1 and `en`.

**kiosk-debug.env** - development only, never written by the backend: `MILO_KIOSK_DEBUG_FLAGS`, extra Chromium switches appended to the kiosk's own, written by hand to measure the kiosk itself — typically `--remote-debugging-port=9222`, the DevTools protocol on 127.0.0.1, which a profiler attaches to for traces and input on the real panel and GPU. Read at the next kiosk start (`systemctl restart milo-kiosk`). Absent on a unit in use; delete it when done, since any local process can drive a Chromium whose port is open. Never a sandbox switch.
**pending_clients.json** - Staging area for multiroom client devices that registered via the API but haven't yet appeared in Snapcast. Transient by design: entries self-expire after 45s if never claimed. Safe to lose — clients just re-register.
**pending_client_role.json** - Written by `become_client()` when converting a unit from server to multiroom-client role; consumed and deleted by `milo-first-boot` on the next boot. Normally absent in steady state — only exists mid-conversion.
**password-changed** - Empty marker, created by `milo-set-password` and read only for its existence. Absent means the unit still carries the factory password `pi-gen/config` bakes — the same on every Milō, and published with the source — so `PUT /api/system/ssh` refuses to open SSH (409) and `GET /api/system/ssh` reports `password_is_default`, which the settings screen reads to keep the switch closed and say why. Durable: losing it only closes the way to SSH again until the password is set anew. A satellite carries the same marker, written by its own twin of the helper (`milo-client/rootfs/`) and read by its `GET /api/system/ssh`, which the server relays as `GET /api/multiroom/clients/{mac_id}/ssh`, and by its `PUT /api/system/ssh`, which refuses to open SSH (409) while the marker is absent, as the server's own route does; the server relays that refusal.
**in-service-since** - One ISO 8601 UTC line: when this card first ran Milō with a synchronized clock (`core/system/identity.py`, `IN_SERVICE_SINCE_FILE`). Written once, only after `systemd-timesyncd` says the clock is synchronized (`/run/systemd/timesync/synchronized` — the Pi has no RTC, and a stamp taken on the clock it boots with can be weeks early), and never over an existing file. Read by `GET /api/system/identity`, which the "Another Milō detected" takeover shows for this unit and, through `GET /api/system/other-milo`, for the other server of the conflict, so the owner can tell the unit in use from the one just added. Durable: a reboot, an update and a setup reset keep it; a reflash starts it over. A file that holds no date is left in place and reported, never rewritten to today.
**satellite-key** - The key every satellite's secret derives from (`core/multiroom/satellite_http.py`): 32 random bytes in hex, `milo`-owned, 0600, created at the first start. Each satellite is handed an HMAC of its `mac_id` under it at every admission and pins the first it is given (`/var/lib/milo-client/server-secret` on the satellite, outside `app/`, so an update's trial keeps it). Durable, and never replaced by the backend: a key that does not parse is reported at boot and refused, because a new key is one no satellite pinned — every one of them then refuses this server's app update, SSH switch, password and reboot until it is unplugged and plugged back in. A satellite that holds a pin and starts on a boot no clean stop came before (no `/var/lib/milo-client/clean-stop`, which its app writes when systemd stops it, and the first start since the kernel's boot id changed, kept in `/var/lib/milo-client/started-boot`) lets the hand-over replace its pin for five minutes, says so in its heartbeat (`accepts_new_server`), and closes that window at the first secret it takes or at the first request carrying the pinned one. The server hands its secret over at every heartbeat that says so, and to a configured speaker it meets ahead of its admission; a speaker waiting to be configured keeps the reboot that configures it as its first contact. The server records each satellite's answer to the hand-over (`other_server`, on the registry record or the pending entry), and Settings › Multiroom names the speakers that answer another server with that gesture.
**reset-setup** - Empty marker, dropped by `POST /api/system/reset-setup` and consumed (with `settings.json` and any `pending_client_role.json`) by `milo-first-boot` on the next boot. The deletion belongs there, not in the backend: this process owns `settings.json`, so any write in the second before the reboot would recreate it with `setup_completed` still true — a reset that silently did nothing. Normally absent; only exists between the request and the reboot.
**wifi_radio_forced** - Empty marker, present while the WiFi radio is on only because the network recovery turned it back on over the user's "off" (no link at all, so the access point needs the radio). Written by `NetworkService._ensure_radio_on`, removed when the setting is given back (an ethernet lease returns) or the user sets the radio or picks a network, and read back by `NetworkService.initialize()`: NetworkManager keeps the radio on across a backend restart, so the override has to outlive the process too. The access point itself needs no marker: NetworkManager is asked at the same moment whether the unit's own `Milō` AP is up or still activating, and one found is adopted. Disposable runtime state: no `schema_version`, safe to delete (the radio then simply stays as NetworkManager has it).
**last_volume.json** - The level and the mute of every client (`local_mac_id` plus `clients: {mac: {volume_db, mute}}`), read at boot: the levels are restored when `volume.restore_last_volume` is on (off, every room starts at the startup level), the mutes always. Durable, with no `schema_version`: a file missing any of those keys, or holding a level that is not a finite number, is set aside like a versioned one, and every room then comes back at the startup level, unmuted — nothing is filled in, since a level made up at load is the level a room is sent. Written by `core/volume/state.py` only when its bytes would change.
**spotify/profiles.json** - The Spotify accounts that cast to Milō at least once, each with go-librespot's stored credentials (verbatim from its `state.json`), the name and picture Spotify's profile service gave, when it was added and when it last signed in (`signed_in_at`: when the signed-in profile is forgotten, or Spotify refuses its credentials and it is forgotten for it, the one signed in last takes its place). Durable (`schema_version: 2`), and a secret: the file is 0600 in a 0700 directory, no route answers a credential, no log line names an account, and no diagnostic collector reads it. Losing it costs one cast per account.
**spotify/history.json** - The tracks milo-spotify started, per account, newest first, 500 at most, replays kept: the queue page's recently played tab. The Spotify apps keep this list on each device for that device's own player (measured on the Mac app, 2026-10-10), and no Spotify service lists it for a Connect device, so Milō keeps its own. Each entry carries what the tab draws and the context the track played in, to play it there again. Durable (`schema_version: 1`), private like `profiles.json` (same 0700 directory). Losing it empties the tab.
**qobuz/** - qobuz-proxy sidecar home (`QOBUZPROXY_DATA_DIR`): `venv/` (the pinned qobuz-proxy install), `config.yaml`, and the OAuth `credentials.json` written on first login. Owned `milo` (`03-configure` re-owns `/var/lib/milo` as `milo:milo` after the install's `milo:audio`). The token is a secret: `credentials.json` is 0600 (`UMask=0077` on `milo-qobuz.service`, `private=True` on the logout's rewrite) in a 0700 directory. Not baked into the image — the account login is per-user.
**navidrome/** - Navidrome catalog engine `DataFolder`: the library **DB** (`navidrome.db`), the regenerable art/transcode **cache/**, the baked `navidrome.toml`, and the per-device service-account cred (`milo-service.cred`, 0600) + `navidrome-auth.env` written on first boot. Owned `milo:milo`. Placed under `/var/lib/milo` so any whole-tree backup captures the catalog (see Backups).
**lyrics/** - LRCLIB lookup cache (one JSON per track key, negatives included). Disposable derived cache: no `schema_version`, safe to wipe.
**artist_images/** - Music Library artist photos resolved from Deezer by Milō itself, one JPEG per artist keyed by the SHA-256 of its normalised name (hashed because an artist name is not a filename — "AC/DC"). Exists because Navidrome's own online tier is switched off in `navidrome.toml`: its agent keeps the first Deezer hit whose name matches and Deezer does not order by popularity, so it dressed 25 of one 108-artist library in someone else's face. Disposable derived cache: no `schema_version`, safe to wipe, refills one artist at a time as they are displayed. See `backend/sources/music_library/artist_images.py`.

**album_covers/** - Music Library album covers found online by Milō for the albums whose files carry no picture (no image beside the tracks, none embedded — 309 of an iTunes-synced iPod's 764 albums). One JPEG per Navidrome album id, found by the shared iTunes resolver (`backend/shared/artwork_resolver.py`, the one radio and Bluetooth use) from the album's name and artist, and served by the cover route only after Navidrome answered with its stand-in. The route serves only what is cached and never waits on the store: a cover not found yet is a `no-store` 404 while the lookup runs in the background, one album at a time, because lookups inline held every connection the kiosk's browser opens and delayed the transport buttons behind them; a cover found is pushed as `source/cover_found`, which gives its URL a new version in `musicLibraryStore` so the views that drew it missing ask again, and an album the store has none for is not asked about again until a rescan (`artist_images/` follows the same rule and push). Disposable derived cache: no `schema_version`, safe to wipe, refills one album at a time as they are displayed. See `backend/sources/music_library/album_covers.py`.
**music_library_data.json** (`schema_version` 3) - Music Library storage config, three keys: `shares` — SMB/NFS non-secret metadata only (id/type/host/path/name/`has_credentials`); `known_usb` — every USB key ever mounted, keyed by filesystem UUID, each `{name, label, mountpoint, last_seen}`; `playlist_storages` — which storage space each Milō-created playlist belongs to, keyed by playlist id and valued by *storage* id (not a Navidrome library id, which is reassigned whenever a key comes back). Share passwords never land here — they live in root-only cred files written by `milo-mount`. A USB key's mountpoint is persisted because it is what keeps its Navidrome library — and therefore its index — alive while it is unplugged and across a backend restart. Mounts themselves appear under `/media/milo/`, which is a mount root, not persisted data — and note it is **not** the Navidrome `MusicFolder` (see Music Library above). A schema bump (2→3 was `usb_names` → `known_usb`) sets the file aside like every other: the configured shares and the remembered keys are lost to the new release and have to be re-added (the orphaned cred files of the shares are dropped by `milo-mount --forget` only on a share deletion).
**shares/** - Root-only (0700, `root:root`) credential store for network (SMB/NFS) shares, one `<id>.cred` file (0600) per share, written/read/removed exclusively by the privileged `milo-mount`/`milo-umount` helpers — the backend process never reads these directly. Durable for any share that has credentials; losing it just means re-entering them on the next mount attempt.
**avahi-interface** - One-line cache of which physical interface (`eth0`/`wlan0`) Avahi should bind mDNS to, written by the NetworkManager dispatcher on every link up/down or IPv4 lease change (and reset to `eth0` by `milo-first-boot` while setup is incomplete), read by `milo-apply-avahi-iface` before avahi-daemon starts. Regenerable — defaults to `eth0` if absent. Exists to avoid the `milo.local` → `milo-2.local` self-loop rename bug. A satellite runs the same mechanism from its own tree — `/var/lib/milo-client/avahi-interface` + `milo-client-apply-avahi-iface` — because re-applying persisted intent is the only shape that survives the avahi restart the dispatcher itself issues: a drop-in that reset the interface to a hardcoded `eth0` undid the WiFi fallback it had just been asked to publish.
**app-update/** - The state of a Milō app update (see [App updates on the server](#app-updates-on-the-server)), under the names `backend/core/updates/milo_journal.py` declares: `journal.json` while an update is open (written by the updater, moved by the guard and the arriving backend, removed when it ends), `attempts` (the starts its trial counted), `rolling-back.json` (a rollback under way or cut), and `last-update.json`, how the last update ended (`committed`, `rolled_back` or `rollback_failed`), kept until the next one opens a journal and read by the Milō row in Settings › Updates. No `schema_version`: the names are frozen across releases instead. Never delete the journal by hand: it is the only record of what a cut update moved, and without it the next start puts nothing back.
**shairport-sync-version** - Last successfully-installed shairport-sync version, written by the updater after a verified update. Best-effort cache: `version.py` falls back to invoking `shairport-sync --version` if the file is missing. Works around 4.3.7's version string not being reliably parseable post-update.
**apns/** - APNs provider signing key, exactly one `AuthKey_<KEYID>.p8` (`milo:milo`, 0600, directory 0700). **Provisioned per device and deliberately absent from the image**: one `.p8` signs for every app in the Apple team, so baking it into pi-gen would ship that credential on every card. The Key ID is read from the filename — Apple's own naming, and the only copy of it, so there is no second place for it to drift from. Owned by `milo` rather than `root` because the backend must read it to mint provider tokens, and a root-only key would need a new privileged `milo-*` helper for nothing. Absent on a unit that never enabled push: `ApnsClient` logs once and reports every send as skipped, so a dev host runs with no Apple account at all. Not regenerable — Apple serves the key once, and a lost one is revoked and replaced.
**push_tokens.json** - APNs device tokens, one record per token, keyed by the token string because that is the only identifier APNs names a dead token by. Each record carries its `kind` (widget / push-to-start / Now Playing session), the `environment` that issued it (sandbox vs production — a Debug build's token is only valid against `api.sandbox.push.apple.com`, and the wrong host answers `BadDeviceToken`, a 400 that looks exactly like a malformed token), the install's `device_id`, and `registered_at`, which is what lets a 410 Unregistered be refused when the token has been registered again since. Durable (`schema_version: 1`), but cheap to lose: the iOS app re-registers on launch. Written only by `core/push/token_registry.py`; the `.p8` signing key it is used with is **not** here and is never baked into the image.
**notices.json** - The files set aside because they could not be read, each with where it lived, the name its bytes are kept under, why and when, until the owner closes the banner naming them (`DELETE /api/system/notices/{id}`). Durable (`schema_version: 1`), bounded to the 50 latest. Written only by `core/system/notices.py`. Losing it loses the banner, never the data: the `.bad` copies stay beside their files.
**errors.log** - Rotating application error log (`RotatingFileHandler`), not user data.

One file outside `/var/lib/milo/` follows a setting: `/etc/systemd/journald.conf.d/99-milo-retention.conf`, the journal retention the owner chose (`system.log_retention_days`, see [Slow operations and the logs page](#slow-operations-and-the-logs-page)). It is written and removed by `milo-set-journal-retention` only, absent at 7 days, and outside every tree an update deploys: `milo-deploy-update sync-system-files` installs `rootfs/` over `/` and removes nothing, so an update leaves it in place, and the backend puts it back in step with the setting at each start.

`music_library-test-tone.flac` may be seen alongside these on a live unit but has no corresponding code path anywhere in `backend/`, `provisioning/`, or `rootfs/` — it isn't created by any Milō script and is excluded from this inventory as operator-placed residue, not appliance data.

**Integrity protection:**
- ✅ Atomic write (`os.replace()`)
- ✅ File locks for concurrent access
- ✅ An unreadable file set aside as `<name>.<stamp>.bad`, never overwritten without a copy

### Backups

Automatic binary backups during updates:
```
/var/lib/milo/backups/
├── go-librespot/
├── shairport-sync/
├── multiroom/
├── camilladsp/
├── qobuz/
├── navidrome/
└── milo-app/
```
One directory per program, holding what its last update replaced — the binary and its config
(`go-librespot.backup`, `config.yml.backup`), shairport-sync with its NQPTP, the qobuz-proxy
venv — so a failed update can roll back.

`milo-app/` is Milō's own, and what the open app update kept aside for its guard: `data/` (the
versioned JSON files and the `manifest.json` naming where each goes back), `dist/` (the previous
frontend), `venv/` (the previous venv, only when the update ran pip). It is emptied when an update
opens its journal and when a trial commits. After a rollback, `discard/` holds what the rollback
renamed aside, and `data/` the snapshot it copied back, until the next update empties them.

There is no whole-tree backup/restore feature today; the appliance's durable state simply lives
under `/var/lib/milo/`. Everything there — including the Navidrome library DB (`navidrome/navidrome.db`)
and per-device credentials — is therefore captured by any backup that archives that directory. The
`navidrome/cache/` subdirectory is a rebuildable art/transcode cache and can be safely excluded from a
future backup (Navidrome regenerates it on demand).

## Real-time communication (WebSocket)

### Architecture

```
Backend State Change → state_machine.broadcast(WsEvent) → WebSocketManager → All clients
                                                               ↓
                                              Frontend Store Update → Reactive UI Update
```

### Typed event layer

Every event is a Pydantic `WsEvent` subclass in
`backend/core/models/ws_events.py` — one class per `(category, type)` pair,
`CATEGORY`/`TYPE` pinned at class level, and the model's own fields ARE the
wire `data` payload. The model is the payload documentation: each class
docstring names its consumers (frontend store/handler, Milo-Mac where
applicable). There is no dict-based emission path — a new event means a new
subclass.

`AudioStateMachine.broadcast(event)` serializes the model and wraps it in the
envelope via `WsEvent.to_envelope()`. The audio state is an event of its own:
`publish_state()`
composes the whole `AudioState` and compares it with the last one sent. When
anything but the playhead moved it sends `source/state`, whose `data` is the
whole state; when only the playhead moved (a seek, a reading more than 2 s
from the anchor) it sends `source/position`; otherwise nothing.
Every writer of something the state is composed of calls it — the transitions,
a source's publish, a source's availability, the connectivity service, the
multiroom and equalizer toggles.

### Message format

Wire format: `{ category, type, origin, data, timestamp }`. The `origin` field
is the event's `source` field (falling back to `CATEGORY`).

```json
{
  "category": "source",
  "type": "state",
  "origin": "spotify",
  "data": {
    "source": "spotify",
    "switching": false,
    "service": "running",
    "service_error": null,
    "availability": { "radio": null, "cd": "no_disc", ... },
    "session": { "id": "e5…", "phase": "playing", "title": "Hyperballad", ...,
                 "position": { "ms": 45000, "at": 1790270000.25, "rate": 1.0 } },
    "controls": ["pause", "seek", "skip", "next", "prev"],
    "resume": null,
    "details": null,
    "multiroom_enabled": false,
    "equalizer_effects_enabled": true
  },
  "timestamp": 1790270000.48
}
```

Event categories: `source`, `system`, `routing`, `equalizer`, `multiroom`,
`settings`, `volume`, `programs`, `network`. Event classes with category
`source` declare a `source` field so the envelope carries a meaningful
`origin`.

The subset of this surface consumed by Milo-Mac is pinned in
`backend/tests/contracts/milo_mac_contract.json`; its payload invariants are
statically verified against the event models on every `pytest` run.

### Disconnection handling

**Frontend:**
- The connection stays open while the tab is hidden; on its return, a socket the browser closed in
  the background is reopened at once
- Exponential backoff between attempts: `min(1000 × 2^(attempt−1), 30000)` ms, i.e. 1 s, 2 s, 4 s …
  capped at 30 s, each delay jittered by ×0.75–1.25 so the clients of a restarted backend do not
  all return on the same tick. The counter resets on a successful connection (`services/websocket.js`)

**Backend:**
- Automatic ping every 30s
- Clean client disconnection handling
- No connection limit (domestic use)

### Delivery guarantee — why there is no gap detection

`WebSocketManager.broadcast_dict()` sends to each connection under a timeout and
**closes and drops any connection whose send fails**. A broadcast can therefore
never be lost in silence: either it arrives, or the socket dies and the client
reconnects into `initial_state`, which carries the whole audio state.

**So "missed delta" is not a bug class on this transport.** Per-domain snapshots,
sequence numbers, gap detection, epochs and watermarks all detect a failure it
cannot produce — don't build them. The two classes that are real:

1. **State changes and is never published** — a handler that moves the source
   and calls no `_publish()` (mpv refusing a load, for instance). The actor's net,
   `_republish_if_moved()`, compares the view after every message and publishes
   what moved, so a forgotten publish costs a message's delay, not the state.
2. **State is published in a shape the consumer reads backwards** — why
   `multiroom/zone_changed` is discriminated by an explicit `action` field
   rather than by the presence of `zone`.

What the transport does *not* cover is a store fed by deltas alone: a
reconnecting client is handed `initial_state`, not every store's domain. That
is `App.vue::resyncStores()`, enforced by
`tests/architecture/resyncStores.test.js` per ref, not per store: every ref an
App.vue WS handler writes is also written on its store's `resync()` path, or
sits in the test's `DELTA_ONLY` with the reason it needs no refetch, and a
handler held by a composable (`useNetwork`) is healed by a `createServerSync`
entry calling into the same module.

## Systemd services

All components are managed by systemd:

```bash
milo-backend              # FastAPI backend (nginx serves frontend/dist/ — no frontend service)
milo-spotify              # Spotify Connect (go-librespot)
milo-airplay              # AirPlay 2 (shairport-sync + NQPTP)
milo-bluealsa             # Bluetooth daemon
milo-bluealsa-aplay       # Bluetooth player
milo-mac                  # Mac receiver (ROC)
milo-radio                # Radio player (mpv)
milo-podcast              # Podcast player (mpv, separate instance from radio)
milo-cd                   # CD player
milo-qobuz                # Qobuz Connect (qobuz-proxy sidecar, backend-managed)
milo-tidal                # Tidal Connect (proprietary armhf daemon, backend-managed)
milo-navidrome-config     # Oneshot pulled by milo-navidrome: re-emit the Navidrome TOML from provisioning/navidrome.sh (before it)
milo-navidrome            # Music Library catalog engine (Navidrome, backend-managed while the dock enables it, PartOf=milo-backend)
milo-music-library        # Music Library player (mpv, gapless; streams from Navidrome)
milo-camilladsp           # CamillaDSP audio processing (always in path for volume)
milo-snapserver-multiroom # Snapcast server (started/stopped by AudioRoutingService — no WantedBy)
milo-snapclient-multiroom # Local snapcast client (started/stopped by AudioRoutingService — no WantedBy)
milo-ir-keytable          # Boot oneshot: enable NEC decoding + reload paired Apple Remote keymap
milo-kiosk                # Chromium kiosk (touchscreen)
milo-readiness            # Boot splash: drives the Plymouth progress bar, quits it when the UI can take over
milo-first-boot           # Boot oneshot: first-boot/role setup (consumes pending_client_role.json)
milo-cpu-governor         # Boot oneshot: pin the CPU governor
milo-update-inhibit       # Root, while a Milō update installs: logind block inhibitor on shutdown + the power key
nqptp                     # NQPTP, the AirPlay 2 clock milo-airplay requires
```

The list above is the whole of `system/` — `ls system/*.service` is the authoritative check.

**Dependencies:**
- Source units use `BindsTo=milo-backend` (stop if the backend stops)
- The four backend-owned daemons — `milo-camilladsp`, `milo-navidrome`,
  `milo-snapserver-multiroom`, `milo-snapclient-multiroom` — use `PartOf=milo-backend.service`
  instead, because `BindsTo=` propagates *stop* only and each of them must follow a backend
  **restart** as well. The two directives are not interchangeable. `PartOf=` orders nothing:
  the backend is `After=` CamillaDSP and the two Snapcast units it talks to, so it stops before
  them (Navidrome is `After=` the backend instead, which starts it).
- `milo-navidrome` and the two Snapcast units have no `WantedBy`: the backend starts and stops
  them (Navidrome while the dock enables Music Library, Snapcast with the multiroom mode).
- `milo-backend` is `Type=notify`: systemd counts it started once `main.py` sends `READY=1`,
  which it does when uvicorn's socket listens, and a start that never gets there fails on
  `TimeoutStartSec` (see [App updates on the server](#app-updates-on-the-server), the reason
  for both). Every unit ordered `After=` it — the source units, `milo-navidrome`,
  `milo-bluealsa` — has its start job held until then, so a *blocking* `systemctl start` of
  one, issued before `READY=1`, waits for the backend that issued it. That is why the
  lingering-unit sweep runs after `READY=1` (`main.py::_once_listening`), not in the lifespan.
  Two starts the backend issues during init are held that way, bounded by their own timeout
  rather than awaited by the lifespan: the catalog's `milo-navidrome` (`MusicLibrarySource`), and
  the unit of a source selected before `READY=1`.
- `milo-update-inhibit` has no `[Install]`: only the updater starts it, and it is
  `BindsTo=milo-backend.service`, so a backend stopped mid-update releases the power key, and
  a backend that starts stops one still up
- Automatic restart on error

**Multiroom lifecycle:** Snapserver and snapclient units do **not** auto-start at boot. `AudioRoutingService` is the only writer: `_sync_snapcast_state` reads `settings.routing.multiroom_enabled` and reconciles both units at backend init, the multiroom toggle starts or stops them, and every restart (a new snapserver.conf, a new snapclient.env) goes through `restart_snapserver` / `restart_snapclient`, which refuse in direct mode — a restart starts a stopped unit. The multiroom update's install is the one other hand on them, and starts them back only while multiroom is on. This avoids the desync class where snapcast could run while the backend believed it was in direct mode (which holds `hw:Loopback,0,0` and produces `Device or resource busy` on other sources).

## App updates on the server

An update of Milō on the server is a **trial**, built like a satellite's (see *How a satellite
takes an app update* under Multiroom): the release that is leaving installs the new one, and the
release that arrives decides whether it stays. Everything the update moves is named, before it
moves, in a journal (`/var/lib/milo/app-update/journal.json`) that both sides read.
[backend/core/updates/milo_journal.py](https://github.com/leodurandfr/milo-os/blob/main/backend/core/updates/milo_journal.py)
declares every name the update leaves on disk, the steps in order, the outcomes and the trial's
numbers; read it rather than a copy. Those names cross a release boundary in both directions —
the journal one release writes is read by the guard and the backend of the next, and the outcome
that guard records is read by the previous release once it is back — so they are frozen and
append-only. The guard restates them, and `backend/tests/architecture/test_server_update_trial.py`
holds the two copies equal.

**The leaving release installs the app, and only the app** (`UpdateService._update_milo_app`):

1. **Refusals, before anything moves.** Free space for a copy of the venv, three frontends and the
   data snapshot; the release's manifest and its signature downloaded and verified with
   `ssh-keygen -Y verify` against the keys the running release lists
   (`/etc/milo/release-signing.pub`; `core/updates/release_signature.py`, and
   [development.md § Signing a release](development.md#signing-a-release) for the owner's half);
   the release's frontend downloaded, checked against the `sha256` the signed manifest names and
   staged beside `frontend/dist`; `HEAD` read by hash *before* the fetch (tags have been re-cut,
   so a tag name is no way back to the release a unit runs); a clean `git status`; the stale git
   locks a cut git command left (`milo_journal.GIT_LOCKS` and `refs/**/*.lock`) removed, since a
   ref lock refuses every later fetch and an index lock fails the checkout after the journal has
   opened; the tags fetched; the tag resolved to its commit, which must be the one the signed
   manifest names. A failure here answers an error and has
   changed nothing. So does a journal still open (one the guard did not close, or a post-commit
   phase that could not): what it kept aside is its only way back, and a restart finishes it.
2. **What can be put back is kept aside** under `/home/milo/.milo-app-backup/`, emptied first
   so that a copy found there is always this update's. Every versioned JSON file is copied to
   `data/`, with a manifest written last (the set is `data_snapshot.VERSIONED_DATA_FILES`, held
   equal to the classes declaring a `SCHEMA_VERSION` by `test_update_data_snapshot.py`: a
   release that bumps a schema rewrites its file, and the release a rollback puts back would
   refuse it at every start). Then the journal opens, and `milo-update-inhibit.service` starts.
3. **The install**, each step recorded in the journal once what it wrote is on the card:
   `git checkout --force <commit>`, the signed one; a copy of the venv and a `pip install --require-hashes` of
   `requirements.lock` only when the lock pins something new, then an import of every backend module but
   `main` with the venv's python, a compile of `main.py` and `pip check`;
   `milo-deploy-update sync-system-files`, which renames every file into place, then applies the
   release's `system-manifest.env` — the packages it names that are missing (one `apt-get
   install --no-install-recommends --no-remove`, after a `dpkg --configure -a` that waits out a
   held lock), config.txt's `# BEGIN MILO SYSTEM` block, cmdline.txt's managed tokens, the units
   it enables and masks — and syncs; the frontend swapped in, the previous one kept as `dist/`.
   The manifest is what the image applies too, by the same code, so a unit updated to a release
   holds what a card flashed with it holds (`test_image_update_convergence.py`).
4. **The reboot**: the journal at `rebooting`, the inhibitor stopped, the unit rebooted. A refused
   reboot restarts the backend instead, and the trial runs in the same boot.

A failure once the journal is open is recorded in it, and the backend restarts. The rollback is
never done in process: there is one implementation, the guard's, and it runs the same after a
failure here, a crash, a power cut or a release that does not start. The route answers `pending`, so no
completion event is broadcast before the reboot: the release that starts next says how it ended.

**The guard** (`rootfs/usr/local/bin/milo-update-guard`) runs before every start of
milo-backend.service (`ExecStartPre=-`, so it can never keep the backend down), as `milo` — git as
root would leave root-owned files in the checkout — with the system python and the standard
library alone, since the venv may be the broken part. With no journal it does nothing. A journal
naming neither side of `HEAD` (a hand checkout since, a development tree) is closed and the tree
left as it is, so a development checkout, which never has one, is never touched. A `HEAD` git
cannot read (a card that stalls past the read's timeout) skips only that check: the restore
checks the origin out by hash, and a trial start is still counted. An install that
never reached `rebooting`, or a failure the updater recorded, is put back at once. On trial, each
start is counted (`attempts`), and the start that reaches `MAX_ATTEMPTS` puts the previous release
back before the app runs (two real starts, the third runs the previous release), as does a start
that cannot be counted. Putting back runs `RESTORE_STEPS` in order, each idempotent, under a marker
written before the first (`rolling-back.json`), so a restore cut by a power loss or by
`TimeoutStartSec` is resumed by the next start rather than decided afresh:

- stale git lock files removed (by explicit name, and only under an open journal), then
  `git checkout --force <origin commit>` — a checkout that fails ends the rollback there;
- `git clean -fd`, never `-x`: `venv/` and `frontend/dist` are ignored and must stay;
- the kept venv and frontend renamed back, what they replace renamed into `discard/` (deleting a
  venv on an SD card can outlast the start timeout);
- the data copied back from the snapshot, and a file that did not exist when the update began
  removed, since the new release may have created it in a schema the previous one refuses;
- the previous release's system files installed again through
  `sudo -n milo-deploy-update sync-system-files`, the backend's own grant. Files the new release
  added stay: nothing is removed. Nor is anything from its manifest — a package stays installed, a
  unit enabled, a cmdline token in place — which is what lets this step run at boot and offline:
  what the previous release declares is already there, so it reads no package list. The step runs
  the newer release's `milo-deploy-update` over the previous release's tree, which is why the
  manifest's array names are frozen. A rollback to a release older than the manifest puts its files
  back, then finds no `system-manifest.env` and fails there: it reads `rollback_failed`, and the unit
  runs the previous release with its files.

The outcome goes to `last-update.json` — `rolled_back`, or `rollback_failed` naming the first step
that failed — and the journal is closed, so a release is rolled back once and its starts are no
longer counted. A restore cut `MAX_ATTEMPTS` times is given up as `rollback_failed` rather than
looped, and the unit then runs whatever starts. Every failure is a stderr line beginning
`ERROR: milo-update-guard:` (stderr reaches the journal at priority 6 whatever it says).

A backend that starts anyway over a journal its guard should have put back — the guard failed —
finds it once it listens (`UpdateService.hand_stranded_journal_to_the_guard`) and restarts once,
so the guard runs again; the boot it did so in is written into the journal
(`guard_retry_boot`). Found again in the same boot, the journal is let go of: the update screen
lifts, the power routes answer, an error says so, and the next restart tries the guard again.

**The arriving release is started once it listens.** `READY=1` is sent once uvicorn's socket
accepts connections. A release that dies is restarted (`Restart=always`) and counted; one that
hangs before `READY=1` fails its start on `TimeoutStartSec` and is counted the same, which is the
whole reason for `Type=notify` — there is no watchdog. Once it has stayed up `HOLD_S` after
listening (on the monotonic clock: there is no RTC, and the wall clock steps during boot), the
backend runs `milo-update-guard commit`, which moves the journal to `committed` and drops what was
kept aside. A commit that fails is retried every minute: left open over a release that held, the
trial would roll it back two restarts later. After `COMMIT_ATTEMPTS` failures (a card remounted
read-only, a full card, which fail the same way every time) the backend lets go of the trial
(`UpdateService.let_go_of_the_trial`, one ERROR): the update screen lifts and the power routes
answer again, so a restart — the first useful gesture on a sick card — can be asked for. The
journal stays on trial, so that restart counts as one of its starts, and every other install — a
program, a satellite push, the one an admission owes — stays refused until it
(`milo_update_holds_installs`, a 409 that names the restart): nothing moves for a release the guard
may still put back. So does any journal open short of `committed` — an install handed to the guard
whose restart has not landed, one its guard did not put back and the backend let go of: the tree may
then be the new release's checkout, half installed. `GET /api/programs` no longer lists `milo` in
`active_updates` then, since nothing runs that a client could wait for. A commit the guard declines with exit 0 (a restore in progress,
a failure recorded beside the journal, a HEAD that is not the release on trial) is let go of the
same way, under the reason the guard printed; `let_go_of_the_trial` reads the journal first, so a
committed one is left to the post-commit phase.

**Then the post-commit phase** (`UpdateService.run_post_commit`), run by the release that arrived
and never by the one that left: the dependency set it declares (`_reconcile_dependencies`,
qobuz-proxy first, because `milo-qobuz` checks its bindings at every start and Qobuz cannot start
before its venv has moved), then the satellites (`push_client_app_to_fleet`, which stops at the
first satellite that rolls back or does not return). Neither can undo the app: a dependency or a
satellite left behind is written into the outcome's `detail`, and the outcome is `committed`. A
phase cut by a restart runs again at the next start, since the journal still says `committed`,
but each run is counted in the journal before it begins (`post_commit_runs`, with
`post_commit_at` naming the dependency or room it reached): a phase that kills the backend at the
same item every time — a compile that runs its cgroup out of memory — is given up after
`MAX_ATTEMPTS - 1` runs, the journal closed as `committed` with a detail naming where it was cut.
A qobuz-proxy installed again because its lock moved at an unchanged version is recorded
(`qobuz_relocked`), so a run that follows a cut does not install it once more.
A phase that cannot close its journal (a full card) lets go of the unit and runs again at the
next start.
Until it has run, the new release runs over the previous dependency set — the state any unit is
in for a dependency nobody updated. Moving them after the trial is what keeps the rollback inside
the checkout: before it, nothing outside has moved.

**While an update holds the unit** — this process runs one, the new release is on trial, or its
post-commit phase is still to run (`UpdateService.milo_update_active`) — the six routes that reboot or power off
answer 409 naming it: restart, shutdown, setup reset, hardware apply, setup completion and client
adoption. A reboot during the install throws the install away, and one during the trial counts as
a failed start of the new release. `milo-update-inhibit.service` covers what does not go through
the API, the power key and a reboot typed in a shell: it runs as root (logind grants a block
inhibitor on shutdown to root or to an active session, and the backend is neither), from the
journal's opening until just before the update's reboot. Since systemd 257 logind obeys a block
inhibitor whoever asks, root included, so the backend's own `systemctl reboot` is refused too while
it holds: the updater stops it before its reboot, and before the restart that hands a failed
install to the guard — `BindsTo=milo-backend.service` restarts it along with the backend. A
backend that dies mid-update may leave it up, so every backend stops one it finds running once it
listens (`UpdateService.release_stale_inhibitor`), and `RuntimeMaxSec` bounds it. The routes refuse
on their own all the same: the inhibitor is gone once the update reboots, while the trial and the
post-commit phase still hold the unit, and only the route's refusal names the update. A journal
the guard is to put back holds nothing, and neither does one a post-commit phase let go of: a
restart is what ends each, and refusing it would keep the unit as it is.

**What a stranger sees.** Through the download, the install, the restart and the trial, every
client draws a full-screen view over the whole app (`components/system/UpdateInProgressView.vue`,
dark in both themes): the title, the two versions, a moving bar, the step — Downloading,
Installing, Restarting, Checking — and *Do not unplug* at the bottom, where the boot screen writes
its message. While the backend is away the view stays on *Restarting* rather than reporting a lost
connection; the kiosk, which reloads after the reboot, shows its boot screen and then the view at
*Checking* until the trial commits, `HOLD_S` after the backend listens. Every client reads where
the update stands at each resync through `GET /api/programs/milo/update`, which probes nothing
(`GET /api/programs` carries the same two keys behind its version probes), and its boot screen
waits for that read, bounded, so the first frame after it is the view rather than the app it
covers. The post-commit phase is a banner that cannot be dismissed (*Updating the programs*, then
*Updating the speakers*, each with its item and *k of n*), drawn only while it installs
something: reading the set and finding the speakers current is an update going well. A success
shows nothing. A rollback shows a banner that can be dismissed, once for every screen: the close
is kept in the record on the server (`PATCH /api/programs/milo/last-update`, announced as
`programs/milo_update_notice_dismissed` so the other screens drop it), since the kiosk's private
profile forgets anything a browser keeps at every restart. The next outcome is a new record, shown
again. The Milō row in Settings › Updates renders the record like a
satellite's failure: the cause, the raw detail and Retry. The offer itself does not change, so
trying again is always a press.

**The first release that carries the guard is installed unprotected.** It is installed by the
updater it replaces, which writes no journal: that update runs the previous flow — dependencies
and satellites before the reboot, its own rollback for a failure before it — and the release it
installs is not on trial, so one that fails at start is not put back. Its `sync-system-files`
installs the guard, the `Type=notify` unit and the inhibitor all the same, and the update after it
is the first trial. A satellite took its guard the same way.

## Security

The threat model is a **trusted home LAN**: there is no authentication, no authorization and no
rate limiting anywhere in the stack. What protects a unit is that nothing reaches it from outside
the local network. Do not expose a Milō to the internet.

The LAN is the only boundary, the routes that reach root included: opening SSH, the `milo`
password, an upstream program install and the setup reset answer whoever reaches the API, as
every other route does. What stands besides concerns the unit, not the asker: SSH stays closed
while the factory password is in place, and a satellite's paths to root answer only the server
that holds its secret.

One network a unit serves is not that LAN: its recovery access point, which is open to anyone in
radio range (below). Its clients are confined to reading, but for a WiFi save once the unit is
set up.

### Rate limiting
**None.** There is no rate limiter in the backend and none in the nginx config — no `slowapi`, no
`limit_req`. The API answers every request it receives.

### Request origin gate
CORS only decides which pages may *read* a response; it does not stop a foreign page from making a
browser on the LAN *send* a request (a bodyless `POST` needs no preflight). `RequestOriginGate`
(`backend/api/middleware.py`) answers 403 to two kinds of request:
- a `Host` header that is neither one of the unit's names (`localhost`, `milo`, `milo-<n>`, either
  bare or under `.local`, `.lan`, `.home`, `.home.arpa`, `.internal` or `.localdomain` — the names a
  router's DNS gives the unit's DHCP lease) nor a private IP address — which defeats DNS rebinding,
  since no outside party can make a reserved or undelegated suffix resolve (`milo.fritz.box`, under
  a delegated public TLD, is refused);
- on `POST`/`PUT`/`PATCH`/`DELETE`, an `Origin` header that is neither one of those names, nor a
  private IP address, nor a CORS origin. A request with no `Origin` (curl, a native app) passes.

The `/ws` upgrade passes the same two checks, the `Origin` one whatever the upgrade asks for, and
is refused with an HTTP 403 when either fails: the socket is never opened. The socket changes nothing — the server
reads nothing a client sends after the `ready` handshake — but it hands the whole state to whoever
opens it, and CORS does not apply to a WebSocket, so without the `Origin` check any page on the
internet could read it.

The gate keeps out pages from the internet, not the LAN: a page served by another local machine
under its private IP passes both checks.

Each satellite's API (port 8001) has its own gate, `OriginGate` (`milo-client/app/origin_gate.py`),
rewritten rather than imported because a satellite update ships `milo-client/` alone. It is
stricter, because no browser ever calls a satellite: its one caller is the server, which dials an
IP address and sends no `Origin`. So a `POST`/`PUT`/`PATCH`/`DELETE` carrying any `Origin` is
refused, a LAN page's included, and the `Host` must be `localhost`, `milo-client`, `milo-client-<n>`
(with or without `.local`) or a private IP address. `X-Forwarded-*` headers are ignored.

qobuz-proxy's web UI (port 8689) is a third server on every interface, for the phone's OAuth flow,
and upstream mounts it with no middleware while its routes change state (`POST /api/auth/logout`
clears the account's token, `/api/speakers` rewrites `config.yaml`). The launcher
(`rootfs/usr/local/bin/milo-qobuz`) puts it behind the same two checks as `RequestOriginGate`,
restated rather than imported because the sidecar's venv holds neither the backend nor starlette;
`test_the_qobuz_gate_agrees_with_the_backend_gate` holds the copy equal to the backend's. The
backend's own calls (loopback, no `Origin`) and the OAuth page (same origin) pass. One gap stays
out of its reach: upstream's `/auth/callback` carries no `state`, so a login CSRF — a foreign page
landing the browser on a callback with the attacker's code — is not something a Host/Origin gate
can tell from a real login.

### Recovery access point
With no link at all, `NetworkService` raises the `Milō` access point on wlan0 (`10.42.0.1/24`:
`RECOVERY_AP_ADDRESS`/`RECOVERY_AP_PREFIX` in `backend/config/constants.py`). It is how a fresh
unit with no cable reaches its setup wizard, how a unit whose WiFi went away stays reachable, and
the hotspot a fresh speaker raises for its WiFi adoption. It is **open on purpose**: brcmfmac
offers neither OWE nor SAE in AP mode. The profile is created in memory (`nmcli connection add
save no`), so it is never written under `/etc/NetworkManager/system-connections`; it survives an
NM restart in `/run` and is gone at reboot (`connection.autoconnect no` and the cleanup before
each creation stay for that reason). It sets `ipv6.method disabled`, so a client of it has only
the IPv4 address to reach the unit on. The captive DNS answer
(`rootfs/etc/NetworkManager/dnsmasq-shared.d/milo-captive.conf`) is held equal to
`RECOVERY_AP_ADDRESS` by `tests/architecture/test_captive_dns_address.py`.

What a client of the AP may do over HTTP is decided by one ASGI middleware,
`RecoveryAccessPointGuard` (`backend/api/middleware.py`), which **refuses by default**. A client
is one whose address — `X-Real-IP` when nginx is the peer, the peer otherwise — is in
`RECOVERY_AP_SUBNET`, while `NetworkService.open_ap_reachable` holds: the unit's own AP may be
carrying clients, or an adoption holds wlan0 on a speaker's open hotspot, where the unit is a
client among whoever else joined it. It may:
- read: `GET`, `HEAD`, `OPTIONS`, and `/ws`, which takes no command;
- before setup only (`setup_completed` reads exactly `false` — which, for a wizard sent over the
  AP, lasts until the unit's first link to a network, below), send `PRE_SETUP_WRITES`: the
  wizard's `PUT /api/network/wifi/country`, `POST /api/network/wifi/save` and
  `POST /api/setup/complete`, and the adoption's `POST /api/setup/become-client`, which the
  adopting server sends from a `10.42.0.x` address straight to the fresh speaker's :8000;
- once set up, and from the unit's own AP only (`recovery_ap_possible`, never a speaker's
  hotspot during an adoption, where a client is a stranger on that hotspot and `save_network`
  deletes the saved name's other profiles), send `SET_UP_WRITES` — `POST /api/network/wifi/save`
  alone. On the kiosk and the LAN, saving a network is a setting like any other.

Every other request answers 403 `{"detail": "Not available over the recovery access point"}`,
SSH and the password included, before setup too. A `setup_completed`
that cannot be read counts as set up. The lists are matched on the exact decoded path, which is
the router's own match since no entry takes a parameter; a spelling the router would normalize is
refused, never admitted. A refused client is logged once at WARNING per AP episode, then at DEBUG.
Middleware order at runtime: `RequestOriginGate` → CORS → `RecoveryAccessPointGuard` →
`RecoveryClientTracker` → app; the guard sits outside the tracker so a refused request never holds
off the home-network retry. `tests/architecture/test_recovery_ap_guard.py` sends every write in the
live route table as an AP client and expects 403 for all but the lists, holds the save over the AP
both ways (admitted from the unit's own AP, refused from a speaker's hotspot), and requires every
entry to be one route with a caller: in the wizard or `wifi_adoption.py`, or, for a write once set
up, a page that sends it. The other way too: every write the wizard can send — read from the
components it renders and the store or composable functions they name — is in `PRE_SETUP_WRITES`
or in the test's `OFF_AP_WIZARD_WRITES`, each with the condition that keeps it off the AP.

**A wizard sent over the AP counts as set up at the unit's first link.** Over the AP the wizard
*saves* the home network (`save_network`), so nothing has tried the key when it reboots. Counted
as set up then, a mistyped key left a unit whose AP refused the wizard's writes. So
`POST /api/setup/complete` applies the hardware inside the request (a refusal answers 500 with the
helper's reason, the previous hardware config put back by `HardwareService.replace_config`, the
Hardware page's transaction), then sets `setup_completed` at once when the unit has a link, else
`setup_awaiting_network`, and reboots. The setup router listens to the network service
(`NetworkService.add_link_listener`, awaited before the status is broadcast); the first link that
comes up while `setup_awaiting_network` holds sets `setup_completed`. Until then the wizard comes
back on the AP, on its Network step (`GET /api/system/status` carries `setup_awaiting_network`),
naming the network it could not join, which stays in the list so its key can be typed again.
Meanwhile the unit is a server already: `POST /api/setup/become-client` refuses it (409) and
`milo-first-boot` skips its role detection. Once set up, a unit that lost its network says *WiFi lost*
on every client from the moment its recovery AP rises until a link comes back (`link_lost` in the
network status, which `network/status_changed` sends whenever a link or the AP rises or ends — the
kiosk's socket, over localhost, outlives every network change). It is not `hotspot_active`: the
home-network retry takes the AP down for its attempt while the unit is still unlinked, and the banner
would leave for that half-minute every few minutes. Nor is it the link alone: a boot before its lease,
a speaker adoption that takes a WiFi-only server onto a speaker's hotspot and a reassociation are all
unlinked without the unit being lost, and none raises the AP.

So a unit that is set up is repaired over its AP in one way only: Settings › Network, from a
browser on the AP, *saves* a network rather than joining it (joining would take the one radio
from under that browser) with `try_now`, and the unit tries it `STATION_TRY_AFTER_SAVE_S` (5 s)
after the answer, the AP down under that browser for the try and back only if it fails; later
turns of the home-network retry (`STATION_RETRY_S`) try every saved profile, the old home's among
them, the network saved first. That is the
repair of a server with no screen and no Ethernet whose home WiFi changed. Everything else is
repaired from the touch
screen (the kiosk is loopback, not an AP client, and joins at once) or over Ethernet.

Both repair paths go through `POST /api/network/wifi/connect`, which never deletes before it
tries. It writes a trial profile in memory with autoconnect off and brings it up by UUID; on
success it switches autoconnect on (which writes the profile to disk), checks that the profile's
file now lives under `/etc`, and only then deletes the SSID's other profiles. On failure the trial
is deleted and the profile that was up before comes back at once, or the AP, raised again at once.
A mistyped key therefore no longer costs the working profile. `POST /api/network/wifi/save` writes
first and removes the SSID's other profiles after — at once with no try to come (the wizard, which
reboots next), and only once the network is joined with `try_now`, by a try or by NetworkManager's
autoconnect: the retry brings profiles up by UUID, since the two share a name, and the one that joins
becomes the SSID's one profile, so a key
mistyped over the AP, or typed while the box was off, leaves the unit the profile that brings it
home. A profile belongs to an SSID by the SSID it
carries (a `milo-*` profile by its name, which carries it), so an Imager `preconfigured` profile or
one written by hand is replaced and forgotten with Milō's own; the satellite's
`milo-client-join-wifi` matches the same way.

Below HTTP, sshd refuses every connection from the AP's subnet
(`rootfs/etc/ssh/sshd_config.d/milo-recovery-ap.conf`: `Match Address 10.42.0.0/24` /
`RefuseConnection yes`, OpenSSH ≥ 10.0), whatever address it dialed, so the shell is reachable
only over the home network or Ethernet. Matched on the source, it also covers the two cases a match
on the dialed `10.42.0.1` left open: a client of the AP that dials the unit's LAN address over
wlan0, and, while an adoption holds the server on a speaker's open hotspot, that hotspot's other
clients, among which the server is a `10.42.0.x` client itself. The match is IPv4, so neither link
carries IPv6: the AP's profile and the adoption's (`wifi_adoption.py`) both set
`ipv6.method disabled`, or a link-local address would reach sshd past it. The price: a home LAN
numbered `10.42.0.0/24`, like NetworkManager's `shared` default, has no SSH from its clients. sshd reads its config at start; a Milō update installs the drop-in only once
`sshd -t` accepts the whole config (the previous copy is put back otherwise, since sshd refuses to
start on a config it cannot parse), then reloads a running sshd (`try-reload-or-restart`, which
starts none). `tests/architecture/test_recovery_ap_lockdown.py` holds its subnet
equal to `RECOVERY_AP_SUBNET` and refuses a match on the dialed address, checks that the image
ships it and `inspect-image.sh` compares it, pins the polkit rule (Permissions, below) and requires
`X-Forwarded-For` on every nginx location that proxies to the backend, `/ws` included. Known
limit: the other ports under Exposure stay reachable from the AP at L4, each with its own gate or
none.

### The home WiFi key
The key of the network the server is on never leaves it through the API. One reader decides what
the server may hand to a peer, `NetworkService.shareable_wifi`: it reads only the station profile
active on wlan0, by UUID, and answers the SSID and key or names a refusal (`no_network`,
`unreadable`, `hidden`, `unsupported_security`). Two callers:
- the standby link pushed to every satellite (`SatelliteWifiService`, three reads 10 s apart);
- the WiFi adoption of a fresh speaker. The form offers the server's network by name only,
  through `GET /api/discovery/server-wifi` → `{available, ssid}`. Choosing it sends
  `use_server_network: true` with the SSID shown and no `wifi_password` (sending one is a 422);
  the server reads the key itself, inside the adoption lock and the recovery hold, before wlan0
  leaves home. A server that has since moved to another network, or to none, is refused with
  `server_network_changed`, a key that would not read with `server_key_unreadable` (both 409,
  never pushed empty), a hidden or WPA3-only/802.1X network with `unsupported_target_wifi`. A
  network typed by hand is pushed as typed.

The key still crosses an open network twice, as decided: from the phone to a fresh unit during
the wizard, and from the server to a fresh speaker's `Milō` hotspot during a WiFi adoption.
Ethernet avoids both, and both screens say so in one sentence — the wizard's network step when it
runs in a browser on the AP with no cable, the adoption form whenever it offers WiFi. Neither the
unit nor the speaker is authenticated to the one sending the key, so a fake `Milō` network in
range could collect it; nor is the server's push to a satellite (`PUT :8001/api/system/wifi`).

### Exposure
nginx serves the app and proxies `/api/` and `/ws` on port 80; when it cannot reach the backend it
answers 502/503/504 with the static rescue page (`frontend/milo-down.html`), which the app and the
kiosk also open once nginx answers for a backend that does not come back. The backend also listens on port
8000 on every interface, because satellites register with the server there; the gate applies on
both ports. The OpenAPI schema and its docs are public on the LAN (`/api/openapi.json`,
`/api/docs`). While Qobuz is the selected source, qobuz-proxy listens on 8689 (its web UI, gated as
above) and 8690 (the Connect endpoint the Qobuz app calls, ungated).

snapserver opens only its stream port (1704) to the LAN, which the satellites play from. Its
JSON-RPC answers any client with no authentication and no `Origin` check, and a group it mutes or
moves stays so across its restarts, so it listens on `127.0.0.1:1780` for the backend alone, with
no snapweb and no mDNS record, and its TCP control port (1705) is off.

### OS security fixes

Every unit installs Debian's security fixes without a gesture: `unattended-upgrades` is in
`system-manifest.env` with apt's two daily timers, and its rule is one file both trees ship,
`etc/apt/apt.conf.d/52milo-unattended-upgrades` (a card converted into a satellite keeps the
server's copy, and every app update installs the satellite's). It takes the `Debian-Security`
origin only — not Debian's point releases, nothing from the Raspberry Pi archive —, never reboots,
never removes a package, and keeps a configuration file Milō rewrote rather than skipping its fix.
It holds dpkg's lock for its whole run, so what installs waits for it first: a satellite's app push
(above), the server's snapcast update and its Milō update (`UpdateService._wait_for_apt`, before
the one stops anything and before the other's journal opens), and every `apt-get` on the unit for
a minute (`DPkg::Lock::Timeout`). Both helpers that finish an interrupted dpkg match its words for a
held lock in C, as dpkg 1.22 writes them (`… lock was locked by <program> process with pid N`). A fix that waits for a reboot
takes effect when a Milō update reboots the server, and at the end of a satellite's next app push
when nothing plays there. Held by `backend/tests/architecture/test_unattended_upgrades.py`, which
has apt itself read the file over the package's own.

### CORS
Allowed origins only (`ALLOWED_ORIGINS` in `backend/api/middleware.py`):
- `http://milo.local`, `https://milo.local`
- `http://localhost:5173`, `http://127.0.0.1:5173` (dev)

Allowed methods: `GET POST PUT PATCH DELETE OPTIONS`. Allowed headers: `Content-Type`, `Accept`,
`Authorization`. Credentials allowed.

### Permissions
- Backend runs as `milo` user, and on the server that user is **root by construction**: the `milo-backend` policy grants a bare `systemctl` (any argv), `milo-deploy-update` (installs, as root, a checkout `milo` can write) and `milo-set-password` (no old password asked). Scoping one of them closes nothing while the others stand. The boundary is the LAN — nothing on the API authenticates, the routes that reach root included (opening SSH, refused only while the factory password is in place; the `milo` password; the same two relayed to a satellite; an `upstream` program install, or a satellite push of one; the setup reset) — plus `NoNewPrivileges=true` on every other unit running as `milo`, so a compromised daemon cannot reach those grants (`backend/tests/architecture/test_unit_hardening.py`), and `ProtectHome=read-only` on the source daemons, so none can rewrite the checkout systemd runs as the backend (a daemon that needs a writable HOME gets one under `/var/lib/milo`, as qobuz-proxy does). Known limits: a process of the same uid can still ptrace the backend, and the units without `ProtectHome` (kiosk, snapserver, snapclient, camilladsp, navidrome) can still write the checkout that the backend and the root oneshot `milo-navidrome-config` run. The satellite's policy is argument-scoped: a grant names the exact argv (`systemctl stop milo-client-snapclient.service`), or `""` — no argument at all — for a helper that takes its input on stdin and validates it itself (`milo-client-set-timezone`, `milo-client-join-wifi`, `milo-set-password`), or takes none (`milo-client-finish-dpkg`). Each of them also refuses an argument itself — on the server, whose grant of the `milo-set-password` twin stays bare since scoping it would close nothing, that refusal is the only one — and `test_privileged_exec_contract.py` holds the satellite helpers that refuse an argument and the `""` grants equal — on the server too, where the one helper granted `""` is `milo-set-journal-retention` and the `milo-set-password` grant is the one bare exception. That scoping keeps each call in step with its grant; it is not a privilege boundary, because `milo-client` is **root by construction too**. Its policy grants `milo-client-deploy-update` bare, and that helper installs as root whatever tree under `/tmp` it is handed — unit files, `/usr/local/bin`, `/etc/sudoers.d` included, which `visudo -c` checks for syntax only — while `POST /app/update` hands it the uploaded tarball — from the server the satellite pinned only: that route, the SSH switch, the `milo` password and the reboot answer 403 to a request that does not carry the secret the satellite was handed at its first contact (`milo-client/app/server_secret.py`, the server's half in `backend/core/multiroom/satellite_http.py`, held by `backend/tests/architecture/test_satellite_secret.py`); every other route stays open to the LAN, the two dependency installs included — `POST /update` (snapclient) and `POST /camilladsp/update` install as root, for any host, a release upstream published at the version the caller names, checked against the digest it sends — or against none, for a version past its server's manifest. So `milo-client` installs a tree as root for that server only, the `""` grants are hygiene, an argv kept away from helpers that never read one, and they close nothing while that grant stands. The secret proves the request comes from the server that reached the satellite first, nothing more: a fresh satellite pins whoever reaches it first with one, the server hands a speaker's secret to whatever snapclient it admits under that speaker's identity, and the key (`/var/lib/milo/satellite-key`) is readable by every process running as `milo`.
- Privileged exec is centralized: systemd + power actions via `SystemdServiceManager` (`sudo systemctl …`), file deploys via pinned `/usr/local/bin/milo-*` sudoers helpers — all `NOPASSWD` for the `milo` user. One call comes from outside the backend's code: `milo-update-guard`, run as `milo` before each backend start, puts a release's system files back through the same `milo-deploy-update sync-system-files` grant, and `test_privileged_exec_contract.py` reads the rootfs's Python programs to see it. `milo-update-inhibit.service`, which runs `systemd-inhibit` as root, is started and stopped through the bare `systemctl` grant. PolicyKit covers only NetworkManager, for the `milo` user (`rootfs/etc/polkit-1/rules.d/50-milo-networkmanager.rules`). Every Milō daemon runs as `milo` and so does an SSH login, so all of them hold that right. Binding the rule to `milo-backend.service` (`subject.system_unit`) was measured on 2026-11-16 to refuse the backend itself with NetworkManager 1.52.1 and polkit 126 ("Not authorized" at every start, so no recovery AP either); narrowing it needs a condition measured on a unit first.
- Each policy file is authored once under `rootfs/etc/sudoers.d/` (satellite: `milo-client/rootfs/`) and copied verbatim by `pi-gen/`, the only provisioning path, so no second spelling of a grant set exists. `backend/tests/contracts/test_privileged_exec_contract.py` compares the granted commands against the argv the code builds, in both directions.
- The scoping only means something because each policy's first rule withdraws the blanket `NOPASSWD: ALL` Raspberry Pi OS grants the image's first user (`/etc/sudoers.d/010_pi-nopasswd`, shipped by `raspberrypi-sys-mods`, its username rewritten on first boot by `userconf-pi`). Any unit whose appliance account is also that first user held unrestricted passwordless root until then — measured on a satellite. sudo reads `/etc/sudoers.d` in lexical order and applies the *last* matching rule, so `milo-*` is read after `010_*` and the withdrawal must sit above the grants, never below them.

## Performance

### Optimizations

**Backend:**
- Async/await for non-blocking I/O
- Locks for thread-safety (no race conditions)
- Bounded waits so a stalled device cannot hang a request — e.g. `VolumeService.wait_for_availability`
  defaults to 5 s, and the multi-device apply is wrapped in a 10 s `asyncio.timeout`
- Settings cached in memory (avoids file reads)

**Frontend:**
- Lazy loading components
- WebSocket singleton (one shared connection)
- User event debouncing

### Slow operations and the logs page

Slowness is said in the journal by one tool, `backend/shared/timing.py`: a timed operation that runs past its threshold writes one WARNING, `slow: <operation> took N ms (threshold M ms): <detail>`, under the logger `backend.shared.timing` — below the ERROR that `WebSocketLogHandler` turns into a banner. The thresholds are declared once, in `THRESHOLDS_MS`, and each comes from a measurement on a unit (journal of 2026-11-25 to 2026-11-27: the larger of median × 3 and p90 × 1.5, rounded up to the next 500 ms), cited beside it:

| Operation | Placed in | Threshold |
|---|---|---|
| `source.transition` — the transition lock taken → the final publish of a successful transition | `core/state.py::_transition` | 2000 ms (n=36, median 660, p90 1129) |
| `source.until_playing.<source>` — a session opened LOADING → the first publish carrying it PLAYING, one operation per source | `core/audio_source.py` | radio 2000 ms (n=14 by proxy, median 615); every other source to measure |
| `multiroom.admission` — the successful attempt of a speaker's admission → shown online | `core/multiroom/websocket.py` | 1500 ms (n=66, median 343, p90 404) |
| `update.*` — each step of a program or Milō update (backup, download, configure, compile, install, verify, service control, rollback), named with what it worked on | `core/updates/update.py`, `@measured` | to measure |
| `music_library.navidrome_request` — one Subsonic JSON request, the scan watcher's poll excepted | `sources/music_library/navidrome_client.py` | to measure |

An operation marked *to measure* writes `timed: <operation> took N ms (threshold to measure)` at INFO on every run and never a WARNING: its threshold is set once five or more runs of it have been read off a unit. A run that failed — it raised, or an update step returned its failure — writes nothing, so the samples hold successes only.

The logs page (`/logs`, opened from Settings › System) reads `GET /api/system/logs` and `GET /api/system/logs/context`, served by `backend/core/system/logs/`. Nothing runs in the background: each read takes errors.log and its rotations (a rotation last written before the window is not read), the server's journal (JSON, each read bounded at 5000 entries, newest kept, and 8 s) and each online speaker's own journal over the same window, at warning and above (its `GET /diagnostic/journal`: its `milo-client*` units by priority, the app's and CamillaDSP's by their text — journald files their stderr at priority 6 —, and its kernel over every boot, each read capped at 5000 entries on the speaker, newest kept, and 8 s; asked in parallel and bounded at 20 s; a speaker the registry shows offline is not asked, one that answers anything but 200 is named), and the Pi's throttling state (`vcgencmd get_throttled`, shown at the top of the page, anything but 0 a warning, its bits named now and since boot; a vcgencmd that is absent and one that fails are said apart), and lists any place that could not be read as *not collected* with its reason. The journal is the `milo-*` units at every level, and at warning and above only, the context included, the system services Milō depends on (`whitelist.LOGS_PAGE_SYSTEM_UNITS`: NetworkManager, wpa_supplicant, bluetoothd, nginx, systemd-udevd, avahi-daemon, seatd — the diagnostic report still excludes the two WiFi daemons) and the kernel (`_TRANSPORT=kernel`, filed under `kernel`; `journalctl -k` would be the current boot only). A severity of warning or above is asked of journalctl, before the cap, so a week fits: by PRIORITY — the backend's stderr opens each line with its syslog `<N>` when stderr is the journal, snapserver logs through syslog — and, for the daemons whose level is only in their text, by a `-g` over the priorities the first read leaves out, so no entry is read twice: `level=` for the two logrus ones (Navidrome, go-librespot), and in a read of its own CamillaDSP's `WARN [` / `ERROR [`, whose color codes are taken off before the line is read. With every severity, those reads are made at warning, and beside them a read of every `milo-*` level keeps its newest 5000 and says where it was cut — below warning only, the warnings being whole. A read that fails is named in *not collected* (`journal/kernel`, `journal/warnings`…), never as the whole journal. A speaker's lines are journal JSON, read by the same parsers as the server's, so its kernel's critical undervoltage is critical on the page, and a request it refused is a warning there, its uvicorn access line saying so by its status alone. The same collection (`backend/core/system/logs/collect.py`) is what the maintainer's triage reads on the unit, unredacted. errors.log is written in UTC and says so (`[2026-11-27T09:00:00.123Z] …`), so a line keeps its moment across a time zone change. A record the backend wrote to both errors.log and the journal is shown once. Lines are grouped on a template (numbers, hex ids, MAC and IP addresses masked) with a count and a first and last occurrence. Every line is redacted before it is filtered, grouped or sent — the diagnostic's Redactor, built from the same reads as a report (which also cuts a path under `/media/milo` after its mount) and told the service of each line (on a WiFi daemon's line every quoted value is a network and an address an access point's, on bluetoothd's an address is a device's), then `strip_public_ipv4` — because the API is not authenticated and the page is meant to stay publishable. The parsing, the redaction and the grouping run in a thread, one answer at a time, never on the event loop. The context of an event is the 20 lines on each side of it, every service together, the event's own text redacted with them, the release the unit runs, and the audio source at that moment: the last logged transition (a failed one leaves its target selected), else a backend start, else the current state, labeled as such.

**How far back the journal reaches** is the owner's choice, in Settings › System › Advanced (Troubleshooting): 7, 15 (the default, owner decision 2026-11-27) or 30 days, and nothing else (`system.log_retention_days`, `PUT /api/settings/log-retention`, `settings/log_retention_changed`). The image keeps the journal on the SD card (`rootfs/etc/systemd/journald.conf.d/99-milo-journald.conf`: `Storage=persistent`, 7 days, 100 MB); a longer period is one drop-in of the root helper `milo-set-journal-retention`, `99-milo-retention.conf`, named to sort after that file since journald reads drop-ins in lexical order and the last value wins — `MaxRetentionSec=15d` with `SystemMaxUse=160M`, or `30d` with `300M`, for a journal measured on a unit at 8.4 MB a day (2026-11-27). Seven days removes the drop-in, so the 7-day caps are declared once — which is why a freshly flashed server, whose setting starts at 15, writes the drop-in and restarts journald once at its first start. The helper reads the days on stdin and refuses any argument and any other input before touching anything; it restarts systemd-journald only when the drop-in changed. The route applies the value first and stores it only once the helper took it. At each start the backend (`core/system/journal_retention.py`) reads the drop-in back (absent is 7 days) and calls the helper only when it disagrees with the setting, in the background, failing open with one warning on a host without the helper. The drop-in is outside every deployed tree, so `sync-system-files`, which removes nothing, leaves it where it is. Satellites stay at 7 days: their twin of `99-milo-journald.conf` is the only journald configuration they carry. `GET /api/system/logs` carries the chosen retention (`system.log_retention_days`, as `retention_days`), which the reconcile at each start brings journald back in line with, and the page offers 1 h, 6 h, 24 h and 7 days always, 15 days from a 15-day retention and 30 days at 30 (`frontend/src/utils/logPeriods.js`); a selected window the retention no longer reaches falls back to the longest offered. The route itself still takes windows up to 30 days, since errors.log's rotations can reach past the journal. The journal read's 8 s bound and 5000-entry cap were measured against a week, not against 15 or 30 days.

### Known limitations

- Mac streaming target latency: 50 ms by default (20–500 ms)
- Multiroom buffer: 300 ms by default (adjustable)
- System state broadcast on every change (can be optimized if needed)

## Extending Milō

Adding a source is a **six-step checklist across both code bases** (enum, module, `dependencies.py`
registration, two ALSA device variants, frontend touchpoints, i18n), and which files a source needs
depends on its family — a passive receiver and an active player do not have the same layout. That
checklist is maintained in one place, so it cannot drift from the rules that enforce it:

- **Family rules and the source contract** → [the family table](development.md#adding-a-new-audio-source) and
  `backend/tests/architecture/test_source_conformance.py`
- **Step-by-step walkthrough**, incl. the ALSA loopback-subdevice constraint and the frontend
  touchpoint table → [Adding a new audio source](development.md#adding-a-new-audio-source)
- **Adding a service** (creator in `dependencies.py::_create_service`, async `initialize()`
  registration, the init-order constraints) → [development.md](development.md)

## Additional resources

- [Developer Guide](development.md)
- [API Overview](api-overview.md)
