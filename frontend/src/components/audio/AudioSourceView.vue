<template>
  <div class="audio-source-view">
    <!-- The source, under Lyrics while they are open: covered, never unmounted
         (useCover), so closing them finds the source as it was left. -->
    <div ref="layerEl" class="audio-source-layer" :class="{ 'is-covered': covered }">
      <Transition name="audio-content" appear @enter="swapIn" @leave="swapOut">
        <div v-if="shouldShowSpotify" :key="contentKey" class="audio-source-slot">
          <SpotifySource />
        </div>

        <div v-else-if="shouldShowRadio" :key="contentKey" class="audio-source-slot">
          <RadioSource />
        </div>

        <div v-else-if="shouldShowPodcast" :key="contentKey" class="audio-source-slot">
          <PodcastSource />
        </div>

        <div v-else-if="shouldShowCD" :key="contentKey" class="audio-source-slot">
          <CDSource />
        </div>

        <div v-else-if="shouldShowMusicLibrary" :key="contentKey" class="audio-source-slot">
          <MusicLibrarySource />
        </div>

        <div v-else-if="shouldShowAirPlay" :key="contentKey" class="audio-source-slot">
          <AirPlaySource />
        </div>

        <div v-else-if="shouldShowQobuz" :key="contentKey" class="audio-source-slot">
          <QobuzSource />
        </div>

        <div v-else-if="shouldShowTidal" :key="contentKey" class="audio-source-slot">
          <TidalSource />
        </div>

        <div v-else-if="shouldShowBluetooth" :key="contentKey" class="audio-source-slot">
          <BluetoothSource />
        </div>

        <div v-else-if="shouldShowSourceStatus" :key="contentKey" class="audio-source-slot source-status-container"
          data-rise-token="--transition-spring">
          <AudioSourceStatus :source-type="currentSourceType" :display-state="displayState"
            :unavailable-reason="unavailableReason" :device-name="currentDeviceName"
            :is-disconnecting="isDisconnecting" @disconnect="handleDisconnect" @connect="handleConnect"
            @retry="handleRetry" @eject="handleEject" @open-network-settings="handleOpenNetworkSettings" />
        </div>

      </Transition>
    </div>

    <Transition name="audio-content" @enter="swapIn" @after-enter="onOverlayEntered">
      <div v-if="lyricsStore.isOpen" class="audio-source-slot lyrics-slot">
        <LyricsView />
      </div>
    </Transition>
  </div>
</template>

<script setup>
import { computed, inject, provide, ref, defineAsyncComponent } from 'vue';
import { UNDER_OVERLAY, useCover } from '@/composables/useCover';
import { useUnifiedAudioStore } from '@/stores/unifiedAudioStore';
import { useLyricsStore } from '@/stores/lyricsStore';
import { useRichDisplay } from '@/composables/useRichDisplay';
import { statusCardKey, useSourceStatusDisplay } from '@/composables/useSourceStatusDisplay';
import { swapIn, swapOut } from '@/utils/sourceMotion';

const LyricsView = defineAsyncComponent(() =>
  import('../lyrics/LyricsView.vue')
);
const SpotifySource = defineAsyncComponent(() =>
  import('../spotify/SpotifySource.vue')
);
const RadioSource = defineAsyncComponent(() =>
  import('../radio/RadioSource.vue')
);
const PodcastSource = defineAsyncComponent(() =>
  import('../podcasts/PodcastSource.vue')
);
const AirPlaySource = defineAsyncComponent(() =>
  import('../airplay/AirPlaySource.vue')
);
const CDSource = defineAsyncComponent(() =>
  import('../cd/CDSource.vue')
);
const MusicLibrarySource = defineAsyncComponent(() =>
  import('../music-library/MusicLibrarySource.vue')
);
const QobuzSource = defineAsyncComponent(() =>
  import('../qobuz/QobuzSource.vue')
);
const TidalSource = defineAsyncComponent(() =>
  import('../tidal/TidalSource.vue')
);
const BluetoothSource = defineAsyncComponent(() =>
  import('../bluetooth/BluetoothSource.vue')
);
import AudioSourceStatus from './AudioSourceStatus.vue';

const unifiedStore = useUnifiedAudioStore();
const lyricsStore = useLyricsStore();

const lyricsOpen = computed(() => lyricsStore.isOpen);
const layerEl = ref(null);
const { covered, onOverlayEntered } = useCover(lyricsOpen, { reveal: layerEl, rise: false });
provide(UNDER_OVERLAY, lyricsOpen);

const activeSource = computed(() => unifiedStore.systemState.source);
const switching = computed(() => unifiedStore.systemState.switching);

// === DISCONNECT LOGIC ===
const isDisconnecting = computed(() => unifiedStore.isDisconnecting(activeSource.value));

function handleDisconnect() {
  unifiedStore.disconnectSource(activeSource.value);
}

// The retry a failed start leaves available: the source stays selected with
// `service: failed`, so re-selecting it is what re-runs the start the state
// machine gave up on (the guard in state.py lets the same source through).
function handleRetry() {
  unifiedStore.changeSource(activeSource.value);
}

// A disc the drive holds but Milō cannot read: ejecting it is the only way out
// of a slot drive.
function handleEject() {
  unifiedStore.sendCommand(activeSource.value, 'eject');
}

// The two CTAs a missing prerequisite offers, both of them a settings screen:
// the one-time Qobuz login, and the Wi-Fi/Ethernet setup.
const openSettings = inject('openSettings');
function handleConnect() {
  openSettings?.('qobuz');
}
function handleOpenNetworkSettings() {
  openSettings?.('network');
}

// === DISPLAY DECISION ===
// `richSource` (the active source resolved to a rich full-screen view, or null
// → AudioSourceStatus fallback) is the ONE rule that decides which component
// mounts below. It lives in useRichDisplay so MainView's logo visibility reads
// the exact same decision and can't drift out of sync — see the composable.
const { richSource } = useRichDisplay();

const shouldShowSpotify = computed(() => richSource.value === 'spotify');
const shouldShowRadio = computed(() => richSource.value === 'radio');
const shouldShowPodcast = computed(() => richSource.value === 'podcast');
const shouldShowCD = computed(() => richSource.value === 'cd');
const shouldShowMusicLibrary = computed(() => richSource.value === 'music_library');
const shouldShowAirPlay = computed(() => richSource.value === 'airplay');
const shouldShowQobuz = computed(() => richSource.value === 'qobuz');
const shouldShowTidal = computed(() => richSource.value === 'tidal');
const shouldShowBluetooth = computed(() => richSource.value === 'bluetooth');

const shouldShowSourceStatus = computed(() => {
  if (activeSource.value === 'none') return false;  // nothing active (incl. deactivation)
  if (switching.value) return true;                 // status card while switching
  return richSource.value === null;                 // active source without a rich view
});

// === PROPERTIES FOR SOURCE STATUS ===
const currentSourceType = computed(() => activeSource.value);

// The card's vocabulary — the service, the session's phase and CD's two drive
// operations, through the anti-flash floor — and what stops the source
// working, if anything. Derived in one place so the gallery's source pages document the
// same derivation the app performs.
const { displayState, unavailableReason } = useSourceStatusDisplay();

// Who is sending: AirPlay's client, the Bluetooth device, the Macs (a list,
// one per Mac). Spotify, Tidal and Qobuz name none.
const currentDeviceName = computed(() => unifiedStore.systemState.session?.senders || []);

// Key for transitions: the card crosses over when what it says changes
// (statusCardKey), a full view when the source does.
const contentKey = computed(() => {
  if (shouldShowSourceStatus.value) {
    return statusCardKey(
      activeSource.value, displayState.value, unavailableReason.value, currentDeviceName.value,
    );
  }
  return activeSource.value;
});

</script>

<style scoped>
.audio-source-view {
  width: 100%;
  height: 100%;
  display: flex;
  /* padding: 0 var(--space-06); */
  justify-content: center;
  position: relative;
}

.audio-source-slot {
  position: absolute;
  inset: 0;
  display: grid;
  /* Clamp the single row to the slot's fixed height (minmax min:0, not auto) so a
     source whose content is taller than the viewport doesn't grow the row — which
     would make the child's height:100% resolve to content height, leaving
     .audio-source-layout's overflow-y:auto nothing to scroll and clipping the
     overflow under #app{overflow:hidden}. First surfaced by Music Library's long
     track lists; the row now stays viewport-height and the layout scrolls. */
  grid-template-rows: minmax(0, 1fr);
  /* Same clamp on the column, for the same reason in the other axis: an auto
     track sizes to the source's max-content, so anything unbreakable inside one
     (a nowrap header title) widened the whole app instead of overflowing itself. */
  grid-template-columns: minmax(0, 1fr);
}

/* The box the source slots fill; isolated, so the swap's z-indices stay among
   them and Lyrics, drawn after it, stays over every one. */
.audio-source-layer {
  position: absolute;
  inset: 0;
  isolation: isolate;
}

.source-status-container {
  display: flex;
  align-items: center;
  justify-content: center;
  padding: var(--space-05);
}

/* === TRANSITIONS WITH FORCED DIRECTIONS === */

/* The `audio-content` swap itself lives in design-system.css, next to the other
   named transitions: the gallery's source pages replay it, and a second copy is
   a second thing to keep true. Only the lyrics exception is local — being
   scoped, it outranks the shared rules it overrides. */

/* Lyrics fades in/out over the source on one symmetric curve rather than the
   shared normal-in/fast-out pair. On opening, LyricsView's body — marked
   `.source-motion`, unlike its blurred backdrop — rises with the shared rise
   (swapIn); the transform here only declares that envelope, so Vue keeps the
   enter classes until the rise ends. Closing is a plain fade (no swapOut): a
   rise still under way goes on to its end through it. (The backdrop's own
   progressive reveal is a separate transition, see .lyrics-bg in
   LyricsView.vue.) */
/* The status card ("Démarrage de…") keeps the spring rise a source view had:
   a card, alone on the screen, that the short rise of a page made abrupt. Its
   slot names the token (data-rise-token, read by swapIn); the transform here
   is that rise's envelope. */
.source-status-container.audio-content-enter-active {
  transition: opacity var(--transition-source-enter), transform var(--transition-spring);
}

.lyrics-slot.audio-content-enter-active {
  transition: opacity var(--transition-in-out), transform var(--transition-source-rise);
}
.lyrics-slot.audio-content-leave-active {
  transition: opacity var(--transition-in-out);
}

</style>