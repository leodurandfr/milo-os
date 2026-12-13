<!-- LyricsView.vue — Lyrics app, laid by AudioSourceView over the source, which
     stays mounted under it, instead of overlaying a modal. The slot
     only fades, both ways; on opening, the body (not the backdrop) also rises
     with the shared source-switch spring, through its .source-motion marker
     (utils/sourceMotion, timed by the .lyrics-slot rule in AudioSourceView.vue).
     Mounted only while lyricsStore.isOpen, so lyrics are fetched on open (see
     lyricsStore.open()) and refetched when the track changes while open. -->

<template>
  <!-- The bar's clearance is the height the lyrics' fade stops short of. -->
  <div class="lyrics-view" :class="{ 'has-bar': barClearance > 0 }"
    :style="{ '--lyrics-bar-clearance': `${barClearance}px` }">
    <!-- Blurred, darkened current-track artwork as the backdrop, scaled to fill
         the slot and dimmed so the lyrics stay legible over it. Keyed on the URL
         so a track change crossfades the two covers, and the layer drifts
         slowly on its own for a living backdrop — a drift that moves a cover
         blurred once (BlurredArtwork), never one blurred again each frame. -->
    <Transition name="lyrics-bg" appear @before-enter="startDrift" @after-leave="stopDrift">
      <div class="lyrics-view-bg" :key="artworkUrl">
        <BlurredArtwork v-if="artworkUrl" :src="artworkUrl" blur="--blur-05" :saturate="1.4" :brightness="0.38" />
      </div>
    </Transition>

    <div ref="closeButtonWrapper" class="lyrics-view-close">
      <IconButton ref="closeButtonRef" icon="close" variant="glass-on-contrast" size="large"
        :aria-label="t('common.close')" @click="lyricsStore.close()" />
    </div>

    <div class="lyrics-view-body source-motion">
      <Transition name="lyrics-fade" mode="out-in">
        <!-- Deliberately empty while the lookup is in flight: the loader below
             covers this slot, and keeping the slot blank is what lets the real
             state animate in afterwards instead of being merely revealed. -->
        <div v-if="lyricsStore.loading" key="pending" class="lyrics-view-state"></div>

        <div v-else-if="!lyricsStore.found" key="empty" class="lyrics-view-state">
          <MessageContent variant="on-contrast" icon="lyrics" :title="emptyState.message"
            :details="emptyState.showTrack ? lyricsStore.trackLine : null" />
        </div>

        <LyricsContent v-else :key="`content-${activeSource}`" :source="activeSource"
          :synced="lyricsStore.synced" :plain="lyricsStore.plain"
          @update:ready="contentReady = $event" />
      </Transition>

      <!-- One loader for both waits — the LRCLIB lookup and then LyricsContent's
           centring. It sits outside the Transition above so it stays put across
           that swap: the reader sees a single uninterrupted spinner rather than
           two loading screens trading places mid-wait. -->
      <Transition name="lyrics-loader">
        <div v-if="showLoader" class="lyrics-view-loader">
          <LoadingSpinner :size="LOADER_SIZE[isMobile ? 'mobile' : 'desktop']" />
        </div>
      </Transition>

      <!-- Keyed on the source like LyricsContent, for the same reason: the bar
           reads the playhead and the controls of the source it was mounted
           for, and the state can name another one in a single step (a
           reconnection's initial state, a resync) without the empty view in
           between that would have unmounted it. -->
      <LyricsPlaybackBar v-if="showPlaybackBar" :key="`bar-${activeSource}`" :source="activeSource"
        @clearance="barClearance = $event" />
    </div>
  </div>
</template>

<script setup>
import { computed, ref, watch, onMounted, onUnmounted, nextTick } from 'vue';
import { useI18n } from '@/services/i18n';
import { useTimer } from '@/composables/useTimer';
import { useIsMobile } from '@/composables/useIsMobile';
import { markDarkSurface } from '@/composables/useDarkSurface';
import { useUnifiedAudioStore } from '@/stores/unifiedAudioStore';
import { useLyricsStore, isLyricsCompatible, getTrackIdentity } from '@/stores/lyricsStore';

import IconButton from '@/components/ui/IconButton.vue';
import BlurredArtwork from '@/components/audio/BlurredArtwork.vue';
import MessageContent from '@/components/ui/MessageContent.vue';
import LoadingSpinner from '@/components/ui/LoadingSpinner.vue';
import LyricsContent from './LyricsContent.vue';
import LyricsPlaybackBar from './LyricsPlaybackBar.vue';

const { t } = useI18n();
const unifiedStore = useUnifiedAudioStore();
const lyricsStore = useLyricsStore();
const timer = useTimer();
const { isMobile } = useIsMobile();

// Smaller than MessageContent's standalone loading spinner (96/64): over the
// moving backdrop, between two tracks, the wait is a pause in the lyrics rather
// than a screen of its own.
const LOADER_SIZE = { desktop: 72, mobile: 52 };

// Contrast backdrop filling the whole slot, so the volume bar App.vue mounts
// over it needs its on-contrast variant. Mounted only while open, so the mounted life
// is the signal.
markDarkSurface();

const closeButtonWrapper = ref(null);
const closeButtonRef = ref(null);

const activeSource = computed(() => unifiedStore.systemState.source);

// Reported by LyricsContent once it has centred (or immediately, for plain
// lyrics). The loading screen spans both waits — the LRCLIB lookup and this one —
// so it is the same message throughout, never two in a row.
const contentReady = ref(false);

// How much of the view's foot the playback bar covers (0 hidden or absent),
// read by LyricsContent's fade through --lyrics-bar-clearance.
const barClearance = ref(0);
const showLoader = computed(() =>
  lyricsStore.loading || (lyricsStore.found && !contentReady.value)
);

// A new lookup unmounts LyricsContent (the blank slot below wins the v-if), and an
// unmount emits nothing — so without this reset the previous track's `true` would
// survive, hiding the loader the moment the fetch resolves and letting it flash
// back in once the remounted content reports it hasn't centred yet.
watch(() => lyricsStore.loading, (isLoading) => {
  if (isLoading) contentReady.value = false;
});

// The backdrop's slow drift — scale 1.12 → 1.24 and up 3 %, there and back
// every 24 s on CSS's ease-in-out — stepped DRIFT_HZ times a second rather
// than animated every frame. It moves ~10 device px a second at its fastest, so
// a frame-rate animation redrew the whole screen 60 times a second for
// 0.05 px each: half the Pi's GPU while Lyrics was open (53 % → 5–11 % at 8 Hz,
// measured). A step of about a pixel on a cover blurred this much is not seen.
// Each layer — both while a track change crossfades two covers — holds a paused
// animation that the browser evaluates on its own curve; the tick only moves its
// clock, so nothing else in the view re-renders.
const DRIFT_HZ = 8;
const DRIFT_KEYFRAMES = [
  { transform: 'scale(1.12) translate3d(0, 0, 0)' },
  { transform: 'scale(1.24) translate3d(0, -3%, 0)' }
];
const DRIFT_TIMING = { duration: 24000, direction: 'alternate', iterations: Infinity, easing: 'ease-in-out' };
const driftStart = performance.now();
const drifts = new Map();

function startDrift(el) {
  const drift = el.animate(DRIFT_KEYFRAMES, DRIFT_TIMING);
  drift.pause();
  drift.currentTime = performance.now() - driftStart;
  drifts.set(el, drift);
}

function stopDrift(el) {
  drifts.get(el)?.cancel();
  drifts.delete(el);
}

timer.setInterval(() => {
  const elapsed = performance.now() - driftStart;
  drifts.forEach((drift) => { drift.currentTime = elapsed; });
}, 1000 / DRIFT_HZ);

// One key for every source: the session's artwork is already the source's own
// pick (radio's recognized track, else its station favicon), so the backdrop is
// one read rather than a branch per source.
const artworkUrl = computed(() => unifiedStore.systemState.session?.artwork || '');

// Track identity — refetch on change (a new track, or a mid-stream Shazam hit on
// radio). A position update moves the anchor but not artist/title, so it doesn't
// retrigger. The component only exists while lyricsStore.isOpen (AudioSourceView
// mounts/unmounts it), so the initial fetch is lyricsStore.open()'s job.
const trackKey = computed(() => {
  const identity = getTrackIdentity(unifiedStore.systemState);
  return `${identity.artist}|||${identity.title}`;
});
watch(trackKey, () => lyricsStore.loadLyrics());

// Empty-state message, most specific case first:
// - no active source at all → "nothing playing"
// - a source with no plausible track metadata (bluetooth/mac/podcast) → "not compatible"
// - radio playing but no track recognized yet (in-band, Radio France or Shazam) → "no song detected"
// - a compatible source with no track loaded → "nothing playing"
// - a track identity is known but LRCLIB refused to answer → "service unavailable",
//   which is the one of these the reader should respond to by reopening the view
// - a track identity is known and a lookup completed with found=false → "no lyrics found for",
//   with the searched title/artist shown below (same track values loadLyrics() searched with).
const emptyState = computed(() => {
  const source = activeSource.value;
  if (!source || source === 'none') {
    return { message: t('lyrics.notPlaying'), showTrack: false };
  }
  if (!isLyricsCompatible(source)) {
    return { message: t('lyrics.notCompatible'), showTrack: false };
  }
  const identity = getTrackIdentity(unifiedStore.systemState);
  if (!identity.artist || !identity.title) {
    return {
      message: source === 'radio' ? t('lyrics.noTrackDetected') : t('lyrics.notPlaying'),
      showTrack: false
    };
  }
  if (lyricsStore.unavailable) {
    return { message: t('lyrics.unavailable'), showTrack: true };
  }
  return { message: t('lyrics.noLyrics'), showTrack: true };
});

// The playback bar needs an actual track identity to show anything useful —
// same presence check as emptyState's "no lyrics found for" branch, but
// independent of whether lyrics were actually found for it.
const showPlaybackBar = computed(() => {
  const source = activeSource.value;
  if (!isLyricsCompatible(source)) return false;
  const identity = getTrackIdentity(unifiedStore.systemState);
  return !!(identity.artist && identity.title);
});

// Escape to close.
function handleKeydown(event) {
  if (event.key === 'Escape') lyricsStore.close();
}
onMounted(async () => {
  document.addEventListener('keydown', handleKeydown, { passive: true });

  // Delayed pop-in for the close button — same choreography as Modal.vue's
  // close button: wrapper slides in on the spring curve, button fades in
  // separately, both held back until the view has settled.
  await nextTick();
  if (!closeButtonWrapper.value || !closeButtonRef.value) return;

  closeButtonWrapper.value.style.transition = 'none';
  closeButtonWrapper.value.classList.remove('visible');
  closeButtonRef.value.$el.style.transition = 'none';
  closeButtonRef.value.$el.style.opacity = '0';

  // Force reflow so the hidden state above is committed before animating in.
  closeButtonWrapper.value.offsetHeight;

  timer.setTimeout(() => {
    if (!closeButtonWrapper.value || !closeButtonRef.value) return;
    closeButtonWrapper.value.style.transition = 'transform var(--transition-spring-snappy)';
    closeButtonWrapper.value.classList.add('visible');
    // Keeps the press curve: this inline value replaces .interactive-press's.
    closeButtonRef.value.$el.style.transition = 'var(--transition-press), opacity 350ms var(--easeOutCubic)';
    closeButtonRef.value.$el.style.opacity = '1';
  }, 500);
});
onUnmounted(() => document.removeEventListener('keydown', handleKeydown));
</script>

<style scoped>
/* Registered so the lyrics' fade glides with the bar's slide when it is
   swiped away or back, instead of jumping to its new end. */
@property --lyrics-bar-clearance {
  syntax: '<length>';
  inherits: true;
  initial-value: 0px;
}

/* How much of a line still shows under the shown bar: registered so it fades
   with the bar's slide. */
@property --lyrics-under-bar {
  syntax: '<percentage>';
  inherits: true;
  initial-value: 0%;
}

.lyrics-view {
  transition: --lyrics-bar-clearance var(--transition-normal), --lyrics-under-bar var(--transition-normal);
  position: absolute;
  inset: 0;
  overflow: hidden;
  /* Solid dark base so the view reads as dark even with no artwork, and so the
     dimmed backdrop blends toward dark rather than the page behind it. */
  background: var(--color-contrast);
}

.lyrics-view-bg {
  position: absolute;
  inset: -40px;
  z-index: 1;
  /* Darkened and softened (BlurredArtwork's filter) so large light lyrics
     stay legible over any cover. */
  opacity: 0.62;
  will-change: transform, opacity;
  -webkit-backface-visibility: hidden;
  backface-visibility: hidden;
  /* The slow ambient drift is stepped from script (startDrift). */
}

/* Under the shown bar the lyrics are a trace, not gone (LyricsContent's fade). */
.lyrics-view.has-bar {
  --lyrics-under-bar: 8%;
}

/* Crossfade the two covers when the track changes (both layers overlap). */
.lyrics-bg-enter-active,
.lyrics-bg-leave-active {
  transition: opacity 1200ms var(--easeOutCubic);
}
.lyrics-bg-enter-from,
.lyrics-bg-leave-to {
  opacity: 0;
}

.lyrics-view-close {
  position: absolute;
  top: calc(var(--space-07) + var(--screen-inset));
  right: calc(var(--space-07) + var(--screen-inset));
  z-index: 3;
  transform: translateY(-24px);
  visibility: hidden;
}

.lyrics-view-close.visible {
  transform: translateY(0);
  visibility: visible;
}

/* Mobile: same spot and slide-in as Modal.vue's mobile close button — its
   overlay padding-top (76px + safe-area term) plus its own wrapper offset
   (-space-03 - 52px), collapsed into one top value since this view has no
   overlay of its own to carry that padding. */
@media (max-aspect-ratio: 4/3) and (max-width: 1023px) {
  .lyrics-view-close {
    top: calc(76px + env(safe-area-inset-top, 0px) - min(env(safe-area-inset-top, 0px), var(--space-03)) - var(--space-03) - 52px);
    left: 50%;
    right: auto;
    transform: translateX(-50%) translateY(-24px);
  }

  .lyrics-view-close.visible {
    transform: translateX(-50%) translateY(0);
  }
}

/* Modal.vue's standalone offset, so the two close buttons keep one spot. */
@media (max-aspect-ratio: 4/3) and (max-width: 1023px) and (display-mode: standalone) {
  .lyrics-view-close {
    top: calc(76px + env(safe-area-inset-top, 0px) - min(env(safe-area-inset-top, 0px), var(--space-03)) + min(env(safe-area-inset-top, 0px), var(--space-05-fixed)) - var(--space-03) - 52px);
  }
}

.lyrics-view-body {
  position: relative;
  z-index: 2;
  height: 100%;
  display: flex;
  flex-direction: column;
}

/* Empty state: MessageContent owns its layout and light-on-dark copy
   (variant="on-contrast"), so this only centers it over the backdrop. */
.lyrics-view-state {
  flex: 1;
  display: flex;
  align-items: center;
  justify-content: center;
}

/* Desktop only: a third of the view rather than shrink-to-fit, so the card
   reads as a deliberate column over the backdrop instead of an arbitrary
   width driven by its longest line. Reset back to auto on mobile below. */
.lyrics-view-state :deep(.message-content) {
  width: 33.333%;
}

.lyrics-view-state :deep(.mc-title) {
  text-wrap: balance;
}

@media (max-aspect-ratio: 4/3) and (max-width: 1023px) {
  .lyrics-view-state :deep(.message-content) {
    width: auto;
  }
}

/* The loading screen is a layer, not one of the states above — that's what lets
   it survive the state swap underneath it. Later in the DOM than the Transition,
   so it paints over it without needing a z-index (the playback bar's own layer
   carries z-index: 3 and still wins). */
.lyrics-view-loader {
  position: absolute;
  inset: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  color: var(--color-text-on-contrast);
}

/* Lifts away upward when both waits are over. On opening it is simply there (no
   `appear`): the first thing on screen has nothing to arrive from. On a track
   change it arrives only once the outgoing lyrics have lifted away — same 200ms
   hold as .lyrics-fade-enter-active, for the same reason: the two never share
   the screen. */
.lyrics-loader-enter-active {
  transition: opacity var(--transition-normal), transform var(--transition-normal);
  transition-delay: 200ms;
}
.lyrics-loader-enter-from {
  opacity: 0;
  transform: translateY(var(--space-06));
}
.lyrics-loader-leave-active {
  transition: opacity var(--transition-fast-leave), transform var(--transition-fast-leave);
}
.lyrics-loader-leave-to {
  opacity: 0;
  transform: translateY(calc(-1 * var(--space-06)));
}

/* Keyed state transition (pending → empty → content): the outgoing state lifts
   away upward, then the incoming one rises from below. mode="out-in" makes them
   strictly sequential, never overlapping — no crossfade. Asymmetric on purpose:
   easeIn accelerates the exit away, easeOut decelerates the arrival into place. */
.lyrics-fade-leave-active {
  transition: opacity var(--transition-fast-leave), transform var(--transition-fast-leave);
}
.lyrics-fade-enter-active {
  transition: opacity var(--transition-normal), transform var(--transition-normal);
  /* Matches the loader's leave duration (--transition-fast-leave, 200ms). The
     loader lives in its own Transition, so out-in can't sequence them — without
     this the two would overlap and read as a crossfade. */
  transition-delay: 200ms;
}
.lyrics-fade-enter-from,
.lyrics-fade-leave-to {
  opacity: 0;
}
.lyrics-fade-enter-from {
  transform: translateY(var(--space-06));
}
.lyrics-fade-leave-to {
  transform: translateY(calc(-1 * var(--space-06)));
}
</style>
