// frontend/src/composables/usePlayerMetadata.js
// What a source's player names: the title and the lines around it, the cover,
// and what the full player's source bar says — read from the state, and held
// while the player leaves. Read once per player through usePlayerState — by
// both players (AudioPlayer, the playing bar of the navigation;
// AudioPlayerFull, the full player), and taken from there by the body they
// share (PlayerBody) — so the bar and the full player cannot name one record
// differently.
import { computed, ref, watch } from 'vue';
import { useUnifiedAudioStore } from '@/stores/unifiedAudioStore';
import { useSpotifyStore } from '@/stores/spotifyStore';
import { useI18n } from '@/services/i18n';
import { AUDIO_SOURCE_LABEL_KEYS } from '@/constants/audioSources';
import { formatDeviceNames } from '@/utils/deviceName';
import { getFaviconUrl } from '@/utils/faviconUrl';
import { episodeHasOwnImage } from '@/utils/podcastArtwork';
import { generateStationAvatarSvg } from '@/utils/stationAvatar';
import { nowPlayingArtwork, nowPlayingArtworkPending, artworkFallback } from '@/utils/nowPlayingArtwork';
import { nowPlayingOf, nowPlayingSnapshot, untitledTrackOf } from '@/utils/nowPlayingMetadata';

/**
 * Who a Spotify Jam's label names: null until someone joined the host (a Jam
 * of one is the account's own Spotify), else the names to list — the host
 * first, three at most, two once a count follows — and how many more members
 * there are. A member Spotify gives no name is counted among them, never
 * replaced by the next one, so no guest is ever named first; with no name for
 * the host the label falls back to the account's.
 *
 * @param {object|null} jam - `details.jam`
 */
export function jamOf(jam) {
  const members = jam?.members ?? [];
  if (members.length < 2 || !members[0].name) return null;
  const names = members.slice(0, members.length > 3 ? 2 : 3).map(member => member.name).filter(Boolean);
  return { names, others: members.length - names.length };
}

/** Whether two names are one, case and surrounding spaces aside. */
function sameName(a, b) {
  return a.trim().toLowerCase() === b.trim().toLowerCase();
}

/**
 * What surrounds the title, by what the details say the record is.
 *
 * `barLabel` names what the music comes from when the details know something
 * more specific than the source, with `barImage` as its picture: the station
 * whenever the stream names a track (its logo through the favicon proxy, '' when it has
 * none — the label's generated avatar — but only beside a song's own cover,
 * null otherwise), or the show an episode belongs to when
 * the cover is the episode's own picture rather than the show's
 * (utils/podcastArtwork: a show's cover already says which show it is), with
 * the show's image when it has one. `barAccount` is the Spotify account, named
 * from the profiles, and `barJam` the Spotify Jam playing here once someone
 * joined its host (see jamOf). A radio's record names a detected song or, without one,
 * the station itself, which has no artist line to fall back on. An episode's
 * `artist` is its show: drawn under the title only when the bar does not
 * already say it. Anything else is a track, and a track always has an artist
 * line.
 *
 * `barOnCard` says whether the playing bar's card draws the source bar too.
 * Only for a station playing a detected song with its own cover: the card's
 * cover is then the song's, and nothing else on the card says which station it
 * comes from. Every other card names its source already — the station's own
 * logo, the show in the secondary line, the browser around it — and the full
 * player draws the source bar always.
 *
 * @param {object|null} current - the source's `details`
 */
export function linesOf(current) {
  const kind = current?.kind;
  const none = {
    barLabel: null, barImage: null, barAccount: null, barRemote: null, barJam: null, avatarName: '', barOnCard: false
  };
  if (kind === 'radio') {
    const station = current.station;
    const track = current.track;
    // Whatever the stream names takes the title's place, and the station then
    // has no other place to be named: the bar says it as soon as there is a
    // track. Its logo is another matter — it waits for a song with a title, an
    // artist and a cover of its own: without that cover the cover slot holds
    // the logo already, and the bar would draw it a second time.
    // A stream that sends the station's own name as its title already names
    // the station in the title's place.
    const named = !!track?.title && !!station?.name && !sameName(track.title, station.name);
    const detected = named && !!track?.artist && !!track?.artwork;
    return {
      ...none,
      barLabel: named ? station.name : null,
      barImage: detected ? getFaviconUrl(station.favicon) : null,
      avatarName: station?.name || '',
      barOnCard: detected,
      secondary: false
    };
  }
  if (kind === 'podcast') {
    const show = current.episode?.podcast;
    const own = episodeHasOwnImage(current.episode);
    return {
      ...none,
      barLabel: own ? show?.name || null : null,
      barImage: own ? show?.image_url || null : null,
      secondary: false
    };
  }
  if (kind === 'spotify') {
    // What another device plays says where it plays, on the card too: nothing
    // else on it tells that the music is not here.
    const remote = current.remote;
    return {
      ...none,
      barAccount: current.account ?? null,
      barRemote: remote ? { device: remote.device_name, type: remote.device_type, playing: !remote.paused } : null,
      barJam: jamOf(current.jam),
      barOnCard: !!remote,
      secondary: true
    };
  }
  return { ...none, secondary: true };
}

/**
 * The SvgIcon of a Spotify Connect device, by Spotify's type for it
 * (`details.remote.device_type`, lowercased): one per kind of device, as
 * Spotify draws each. Everything that only plays sound — a speaker, a receiver,
 * a dongle, Cast audio — and every type not known here gets the speaker.
 * Milo-Mac draws the same grouping (NowPlayingInfo.Elsewhere.symbolName).
 *
 * @param {string|null} type
 * @returns {string} an SvgIcon name
 */
export function deviceIconOf(type) {
  switch (type) {
    case 'computer': case 'chromebook': return 'deviceComputer';
    case 'smartphone': return 'deviceSmartphone';
    case 'tablet': return 'deviceTablet';
    case 'tv': case 'stb': case 'cast_video': return 'deviceTv';
    case 'game_console': return 'deviceGameConsole';
    case 'automobile': case 'car_thing': return 'deviceCar';
    case 'smartwatch': return 'deviceWatch';
    default: return 'deviceSpeaker';
  }
}

/**
 * Whether the session on the wire is in its intro — a radio one opened live,
 * younger than the store's STATION_INTRO_MS (see usePlayerMetadata). Read by
 * whatever else draws the song beside the players (the phone's station badge).
 *
 * @param {ReturnType<typeof useUnifiedAudioStore>} unifiedStore
 */
export function inStationIntro(unifiedStore) {
  const session = unifiedStore.systemState.session;
  return !!session && unifiedStore.introSessionId === session.id;
}

/**
 * The station alone, as a radio record with no song names it: what a radio
 * player shows for a session's first moments (see the intro below). Null
 * without a station to name.
 *
 * @param {object|null} current - the radio's `details`
 * @returns {{record: object, details: object}|null}
 */
function stationIntroOf(current) {
  const station = current?.station;
  if (!station?.name) return null;
  return {
    record: { title: station.name, artist: null, artwork: getFaviconUrl(station.favicon) },
    details: { ...current, track: null }
  };
}

export function usePlayerMetadata(source) {
  const unifiedStore = useUnifiedAudioStore();
  const spotifyStore = useSpotifyStore();
  const { t, formatList, currentLanguage } = useI18n();

  const isSelected = computed(() => unifiedStore.systemState.source === source);
  const session = computed(() => (isSelected.value ? unifiedStore.systemState.session : null));
  const details = computed(() => (isSelected.value ? unifiedStore.systemState.details : null));

  // A station just tuned is shown alone for its first moments — its logo and
  // its name — before the song it plays: Radio France names the song before
  // the first sound, and the station would otherwise never be seen at all.
  // The clock is the store's (introSessionId), which runs for radio sessions
  // only, so every player ends it on the same tick. The intro is the screen's
  // alone: the wire, the Lock Screen and the widget name the song at once.
  const intro = computed(() => (inStationIntro(unifiedStore) ? stationIntroOf(details.value) : null));

  // The song's cover is fetched while the intro runs, so it is in the cache
  // when the intro ends and the swap does not wait on the network. Held until
  // then: an image nothing references may be dropped mid-fetch.
  let introPreload = null;
  watch(
    () => (intro.value ? nowPlayingArtwork(nowPlayingOf(unifiedStore.systemState, source)) : ''),
    (url) => {
      introPreload = null;
      if (url) {
        introPreload = new Image();
        introPreload.src = url;
      }
    },
    { immediate: true }
  );

  // The last record worth naming, so the title and cover do not blank out while
  // the player leaves (a source switch clears the record under it) — see the
  // util. The lines around the title come from the details and are kept with it.
  const metadata = ref({
    title: '',
    artist: '',
    artwork: '',
    ...linesOf(null)
  });

  watch(
    // The language too: an untitled CD track is named in it.
    () => [
      intro.value?.record ?? nowPlayingOf(unifiedStore.systemState, source),
      intro.value?.details ?? details.value,
      currentLanguage.value
    ],
    ([record, current]) => {
      const number = untitledTrackOf(current);
      const untitled = number === null ? '' : t('audioSources.cdSource.trackN', { n: number });
      const snapshot = nowPlayingSnapshot(record, untitled);
      if (snapshot) metadata.value = { ...snapshot, ...linesOf(current) };
    },
    { immediate: true }
  );

  const title = computed(() => metadata.value.title || t('status.unknownTitle'));

  // A track with no artist says so; a station or an episode has no such line.
  const secondaryLine = computed(() => {
    const { artist, secondary, barLabel } = metadata.value;
    if (secondary) return artist || t('status.unknownArtist');
    return artist && artist !== barLabel ? artist : '';
  });

  // The name of the Spotify account playing, from the profiles the Spotify
  // store holds (SpotifySource loads them).
  const accountName = computed(() => {
    const username = metadata.value.barAccount;
    if (!username) return null;
    return spotifyStore.profiles.find(profile => profile.username === username)?.name || null;
  });

  // The source bar's label. Who is sending, when the channel says so (AirPlay's,
  // Bluetooth's and the Mac's senders); else what the details name (the
  // station, the show, the account); else the source itself, read from the same
  // key the status card and the dock use, never a label a backend hardcoded in
  // one language. Nothing identifies the sender on the other receiver channels —
  // the Qobuz proxy only knows the speaker.
  const senderNames = computed(() => formatDeviceNames(session.value?.senders));
  // Another device is named as Spotify names it: its kind as an icon
  // (sourceDevice), then its name — no verb, so nothing to translate.
  const remoteLabel = computed(() => metadata.value.barRemote?.device || null);
  const jamLabel = computed(() => {
    const jam = metadata.value.barJam;
    if (!jam) return null;
    const listed = jam.others ? [...jam.names, t('spotify.jamOthers', { count: jam.others })] : jam.names;
    return t('spotify.jamOf', { names: formatList(listed) });
  });
  const sourceLabel = computed(
    () => senderNames.value
      || metadata.value.barLabel
      || remoteLabel.value
      || jamLabel.value
      || (accountName.value && t('spotify.accountSpotify', { name: accountName.value }))
      || t(AUDIO_SOURCE_LABEL_KEYS[source])
  );
  // The icon's replacement: a named station's logo, a show's image.
  const sourceImage = computed(() => (senderNames.value ? null : metadata.value.barImage));
  // When the label is another device's: its icon, drawn before its name in a
  // pill — or, while it plays there, the playing bars (SourceBar).
  const sourceDevice = computed(() => {
    const remote = metadata.value.barRemote;
    if (!remote || senderNames.value || metadata.value.barLabel) return null;
    return { icon: deviceIconOf(remote.type), playing: remote.playing };
  });
  // Whether the playing bar's card draws it as well — see linesOf.
  const sourceOnCard = computed(() => metadata.value.barOnCard);

  // Which cover this source shows is decided in one place — see the util.
  const artwork = computed(() => nowPlayingArtwork(metadata.value));
  // What the slot shows with no cover at all.
  const avatarName = computed(() => metadata.value.avatarName || metadata.value.title);
  const fallback = computed(() => artworkFallback(source, avatarName.value));
  // The generated station avatar, and only where the helper says so (radio):
  // inline markup rather than an image, so it renders in the app's own font.
  const stationAvatarSvg = computed(() => {
    if (fallback.value.kind !== 'avatar') return '';
    return generateStationAvatarSvg(avatarName.value);
  });
  // Live, not from the held copy: a lifted flag must end the hold at once. Not
  // during the intro: the cover announced is the song's, and holding for it
  // would keep the previous station's logo in place of this one's.
  const artworkAnnounced = computed(
    () => isSelected.value && !intro.value && nowPlayingArtworkPending(unifiedStore.systemState)
  );
  const trackKey = computed(() => `${metadata.value.title}|${metadata.value.artist}`);

  return {
    metadata, title, secondaryLine, sourceLabel, sourceImage, sourceDevice, sourceOnCard,
    artwork, fallback, stationAvatarSvg, artworkAnnounced, trackKey
  };
}
