<!-- LyricsPlaybackBar.vue — full-width playback bar pinned to the bottom of
     LyricsView. Its control surface is what the session offers right now:
       - the players' own transport (PlayerTransport, on the card's ink,
         without its toggles) when the source's main button is the pause pair
         — every button drawn iff its command is listed, by
         utils/playerControls, so an AirPlay sender that takes play/pause
         alone gets the main button alone, as on the full player;
       - a progress bar when the session has a duration and a position anchor,
         interactive only while `controls` carries seek (Tidal has the
         transport and no seek, so it gets the buttons and a read-only bar);
       - neither for radio (a live stream: no duration, and its stop/next/prev
         change the station, not the track) — cover and name/artist only.
       The cover sits left of the two lines, as tall as they are, and is
       resolved exactly as the playing bar resolves its own (the station's
       avatar or the bundled placeholder when there is none).
       A receiver that lists no command (Qobuz) gets the bar alone.
     Its source is fixed for its life (the playhead and the controls are read
     for one source), so LyricsView keys it on the source of the state.
     Always visible by default; swipes down to hide, swipes up from the bottom
     edge to show again (useSwipeVisibility — the same gesture the Dock would
     normally own, freed up because useDockDrag ignores .lyrics-view). The
     arrow hint doubles as a tap toggle and as a swipe handle in both
     directions. Shown, the whole bar, its top band around the arrow included,
     is the hide zone: a swipe down anywhere on it hides the bar (the progress
     bar and the buttons keep their own touches). -->

<template>
  <!-- Same inert reveal band as the Dock's (shared .swipe-reveal-band utility) —
       Lyrics borrows the Dock's swipe wholesale while it's open, so it borrows
       its geometry too. -->
  <div ref="dragZone" class="swipe-reveal-band"></div>

  <!-- Static layer sized by the bar it wraps: the bar sits in normal flow here,
       so the layer's height IS the bar's height, and the hide transform doesn't
       shrink it (transforms don't affect layout). That's what lets the swipe
       hint below track the bar's top edge in pure CSS, with no measurement. -->
  <div ref="layer" class="lyrics-bar-layer">
    <!-- Persistent swipe affordance — stays outside the bar so it survives the
         bar being hidden. Resting position: just inside the bar's top edge when
         shown, down near the bottom edge when hidden. Points down while the bar
         is shown and flips to point up once it's hidden (see
         .lyrics-bar-swipe-hint). Also a tap target for the same show/hide the
         swipe performs, so it's a real button (aria-expanded, not aria-hidden)
         rather than decoration. -->
    <button ref="hint" type="button" class="lyrics-bar-swipe-hint" :class="{ 'is-bar-visible': isVisible }"
      :aria-label="t('lyrics.playbackControls')" :aria-expanded="isVisible"
      @pointerdown="onHintPointerDown" @click="onHintClick">
      <SvgIcon name="arrowExtended" :size="24" />
    </button>

    <!-- The bar AND its content stay mounted (the layer takes its height from
         the bar, and unmounting the content would pop it out instantly instead
         of letting it travel with the bar) — show and hide are a plain class
         toggle, styled below. `inert` has to collapse to undefined rather than
         false: Vue renders inert="false" verbatim, and any value at all makes
         the subtree inert. -->
    <div class="lyrics-bar" :class="{ 'is-hidden': !isVisible }" :inert="isVisible ? undefined : true">
      <!-- The band where a swipe down hides the shown bar: the whole bar,
           arrow band included, down to the glass. Painted under the progress
           bar and the transport, so they keep their touches; a swipe only, the
           arrow being the tap toggle (a tap on the title should not close the
           bar). -->
      <div ref="hideZone" class="lyrics-bar-hide-zone" aria-hidden="true"></div>
      <div class="lyrics-bar-content">
        <!-- The cover beside the lines, as tall as the two of them. What fills
             it is the players' answer, not this bar's: the same metadata and
             the same useArtworkTransition, so the cover is held until the next
             one has decoded (an announced one waited for rather than the
             placeholder flashed first), and with none a station's avatar or
             the bundled placeholder, exactly as the playing bar draws. -->
        <div class="lyrics-bar-track">
          <div class="lyrics-bar-artwork" aria-hidden="true">
            <Transition name="cover-reveal" :css="fades">
              <img v-if="shownArtwork" :key="shownArtwork" :src="shownArtwork" alt="" class="lyrics-bar-artwork-image" />
              <div v-else-if="stationAvatarSvg" :key="stationAvatarSvg" v-html="stationAvatarSvg"
                class="lyrics-bar-artwork-image" />
              <img v-else-if="fallbackImage" :key="fallbackImage" :src="fallbackImage" alt=""
                class="lyrics-bar-artwork-image" />
            </Transition>
            <!-- Decodes the incoming cover off-screen; the composable decides
                 whether it is one. -->
            <img v-if="preloadArtwork" :src="preloadArtwork" alt="" class="lyrics-bar-artwork-preload"
              @load="settleFromLoad" @error="settleFromError" />
          </div>
          <PlayerInfoText variant="single" class="lyrics-bar-lines" :title="identity.title"
            :secondary="identity.artist || null" />
        </div>

        <div v-if="hasBar" class="lyrics-bar-progress" :class="{ 'is-seekable': canSeek }">
          <ProgressBar :currentPosition="currentPosition" :duration="duration"
            :progressPercentage="progressPercentage" :isReady="isPositionInitialized"
            :interactive="canSeek" variant="on-contrast" animateIn @seek="seekTo" @skip="skip"
            @track-width="setTrackWidth" />
        </div>

        <!-- Right column: the transport when the source has one — the one the
             playing bar draws on its card, at the compact scale: ghost buttons,
             no pill behind them. Without a transport it stays as an empty
             column of the same width, so the progress bar keeps the exact same
             centered 44% share whether the transport is there or not. The
             column holds the steps and the main button, not the toggles (see
             .lyrics-bar-controls). A relative skip goes through the progress
             bar's playhead, as in the players. -->
        <div v-if="hasBar" class="lyrics-bar-controls transport-scale--compact" :class="{ 'is-spacer': !hasTransport }">
          <PlayerTransport v-if="hasTransport" :source="source" surface="card" :toggles="false" @skip="skip" />
        </div>
      </div>
    </div>
  </div>
</template>

<script setup>
import { computed, ref, onMounted, onBeforeUnmount, watch } from 'vue';
import { useUnifiedAudioStore } from '@/stores/unifiedAudioStore';
import { getTrackIdentity } from '@/stores/lyricsStore';
import { useI18n } from '@/services/i18n';
import { useSourceProgress } from '@/composables/useSourceProgress';
import { usePlayerState } from '@/composables/usePlayerState';
import { useSwipeVisibility } from '@/composables/useSwipeVisibility';
import { useArtworkTransition } from '@/composables/useArtworkTransition';

import PlayerInfoText from '@/components/audio/PlayerInfoText.vue';
import PlayerTransport from '@/components/audio/PlayerTransport.vue';
import ProgressBar from '@/components/audio/ProgressBar.vue';
import SvgIcon from '@/components/ui/SvgIcon.vue';

const props = defineProps({
  source: { type: String, required: true }
});

// `clearance`: how much of the view's foot the bar covers now — its height
// while shown, 0 once hidden or gone — so LyricsView can end the lyrics' fade
// at the bar's top edge rather than under the title.
const emit = defineEmits(['clearance']);

const { t } = useI18n();
const unifiedStore = useUnifiedAudioStore();

// This bar's one reading of its source, shared with the transport it draws
// (usePlayerState): the session and the controls of this source only.
const playerState = usePlayerState(props.source);
const { session, controls, shownControls } = playerState.controls;
const { artwork, fallback, stationAvatarSvg, artworkAnnounced, trackKey } = playerState.metadata;

// The cover on screen, held until the next one has decoded — the composable
// both players run, so this square never disagrees with the playing bar's.
const { shownArtwork, preloadArtwork, fades, settleFromLoad, settleFromError } =
  useArtworkTransition(artwork, trackKey, artworkAnnounced);
// What fills the square with no usable artwork, from the shared helper.
const fallbackImage = computed(() => fallback.value.kind === 'image' ? fallback.value.src : '');

// The transport is the pause pair's: a live stream's stop and a take-over's
// labeled button are not a track's transport.
const hasTransport = computed(() => {
  const main = shownControls.value.find(control => control.id === 'main');
  return !!main && !main.live && !main.labelled;
});
// ProgressBar itself waits for the position anchor (isReady), so the row only
// needs to know whether this session has a length at all.
const hasProgress = computed(() => session.value?.duration_ms != null);
// The bar row exists when either half has something to show; the transport
// column then stands in as a spacer when it has no buttons.
const hasBar = computed(() => hasTransport.value || hasProgress.value);
const canSeek = computed(() => controls.value.includes('seek'));

const identity = computed(() => getTrackIdentity(unifiedStore.systemState));

const { currentPosition, duration, progressPercentage, seekTo, skip, isPositionInitialized, setTrackWidth } =
  useSourceProgress(props.source);

// === Swipe show/hide ===
const dragZone = ref(null);
const hideZone = ref(null);
const hint = ref(null);
// Starts hidden for exactly one painted frame so opening Lyrics plays the very
// same slide-in the swipe does — one code path for both, instead of a separate
// mount-only keyframe. Two rAFs: the first still runs inside the frame that
// mounted us, so the browser needs the second to have painted the hidden state
// and have something to transition from.
const isVisible = ref(false);
onMounted(() => {
  requestAnimationFrame(() => requestAnimationFrame(() => { isVisible.value = true; }));
});

// The layer keeps the bar's height whether it is shown or not (the hide is a
// transform), so its border box is the bar's height in every state; observed
// rather than restated as tokens, because the rows the bar draws (progress,
// transport) and the stacked phone layout all move it.
const layer = ref(null);
const layerHeight = ref(0);
let layerObserver = null;
onMounted(() => {
  layerObserver = new ResizeObserver(([entry]) => {
    layerHeight.value = Math.round(entry.borderBoxSize[0].blockSize);
  });
  layerObserver.observe(layer.value);
});
watch([isVisible, layerHeight], ([visible, height]) => emit('clearance', visible ? height : 0));
onBeforeUnmount(() => {
  layerObserver?.disconnect();
  emit('clearance', 0);
});

useSwipeVisibility({
  dragZone,
  hideZone,
  handle: hint,
  isVisible,
  onShow: () => { isVisible.value = true; },
  onHide: () => { isVisible.value = false; },
});

// Tapping the hint toggles the bar. A swipe started on it drives
// useSwipeVisibility AND can end in a native click (a mouse drag always does) —
// that click has to be dropped or the bar would flip straight back.
const TAP_SLOP_PX = 10;
let pressY = null;

function onHintPointerDown(event) {
  pressY = event.clientY;
}

function onHintClick(event) {
  const swiped = pressY !== null && Math.abs(event.clientY - pressY) > TAP_SLOP_PX;
  pressY = null;
  if (!swiped) isVisible.value = !isVisible.value;
}
</script>

<style scoped>
.lyrics-bar-layer {
  position: absolute;
  left: 0;
  right: 0;
  bottom: 0;
  z-index: 3;
  /* The layer keeps the bar's height while the bar is hidden (a transform moves
     no layout), so as a hit target it would sit invisible over the lyrics and
     swallow their scroll. Only the controls, the hint and the hide zone take
     touches. */
  pointer-events: none;
}

.lyrics-bar {
  /* The hide zone's containing block. */
  position: relative;
  /* Only the hide zone and the controls below take touches. */
  pointer-events: none;
  /* No background of its own: the lyrics' fade stops at the bar (LyricsView),
     leaving only a faint trace under it, so the backdrop the title sits on is
     the dimmed cover itself, in its own tone. */
  display: flex;
  align-items: center;
  gap: var(--space-06);
  padding:
    var(--space-09)
    calc(var(--space-07) + var(--screen-inset))
    calc(max(var(--space-06), env(safe-area-inset-bottom, 0px)) + var(--screen-inset));
  transition: transform var(--transition-normal), opacity var(--transition-normal);
}

.lyrics-bar.is-hidden {
  transform: translateY(100%);
  opacity: 0;
}

/* The whole bar, from its top edge (the arrow's band, where a swipe down is
   most likely to start) to the glass. A swipe started over the bar never
   scrolls the lyrics under it. */
.lyrics-bar-hide-zone {
  position: absolute;
  inset: 0;
  /* A swipe down here is the bar's, never a pan of anything beneath. */
  touch-action: none;
}

/* What takes a touch of its own — a seekable progress bar, an enabled button —
   is positioned after the zone in tree order, so it paints over it (a
   positioned box paints above an in-flow one whatever the DOM order). The rest
   — a read-only progress bar, a disabled button, the gaps between buttons —
   stays in flow under the zone, so a swipe down started there still hides the
   bar. */
.lyrics-bar-progress.is-seekable,
.lyrics-bar-controls :deep(.icon-button:not(:disabled)) {
  position: relative;
}

.lyrics-bar:not(.is-hidden) .lyrics-bar-hide-zone,
.lyrics-bar:not(.is-hidden) .lyrics-bar-progress.is-seekable,
.lyrics-bar:not(.is-hidden) .lyrics-bar-controls :deep(.icon-button:not(:disabled)) {
  pointer-events: auto;
}

.lyrics-bar-content {
  display: contents;
}

/* The three sections rise + fade in behind the bar's own travel (a staggered
   entrance, as the full player's body has), and fade back out
   with it. Transitions rather than keyframes so both directions replay on every
   toggle — an `animation ... forwards` only ever runs on mount and would then
   pin these properties, overriding anything the hide state sets. The stagger
   lives on the shown selector alone: a transition takes its timing from the
   state it moves *to*, so the way out has no delay and the bar leaves as one
   piece. */
.lyrics-bar-track,
.lyrics-bar-progress,
.lyrics-bar-controls {
  transition: transform var(--transition-spring), opacity var(--transition-normal);
}

.lyrics-bar.is-hidden .lyrics-bar-track,
.lyrics-bar.is-hidden .lyrics-bar-progress,
.lyrics-bar.is-hidden .lyrics-bar-controls {
  opacity: 0;
  transform: translateY(var(--space-04));
}

.lyrics-bar:not(.is-hidden) .lyrics-bar-progress { transition-delay: 60ms; }
.lyrics-bar:not(.is-hidden) .lyrics-bar-controls { transition-delay: 120ms; }

/* Basis accounts for the row's two gaps (gap isn't excluded from percentage
   flex-basis automatically) so 28/44/28 sums to the container's true content
   width instead of overflowing it. */
.lyrics-bar-track {
  flex: 0 0 calc((100% - 2 * var(--space-06)) * 0.28);
  min-width: 0;
  display: flex;
  align-items: center;
  gap: var(--space-04);
}

.lyrics-bar-lines {
  flex: 1 1 auto;
  min-width: 0;
}

/* As tall as the two lines beside it: the title's line, PlayerInfoText's gap
   and the artist's line, from the same tokens the type scale uses, so it
   follows them at every breakpoint. A fixed square rather than one stretched
   to the text, so a track with no artist line keeps the same cover. */
.lyrics-bar-artwork {
  --lyrics-bar-artwork-size: calc(var(--line-height-h2) + var(--space-01) + var(--line-height-body-medium));

  /* The Lyrics view is dark in both themes, so the placeholder's ground below
     takes its dark value: in light, --color-fill-faint is a dark tint that
     vanishes on the dimmed cover. */
  color-scheme: dark;
  position: relative;
  /* The outgoing cover sits under the incoming one inside the square only. */
  isolation: isolate;
  flex: none;
  width: var(--lyrics-bar-artwork-size);
  height: var(--lyrics-bar-artwork-size);
  border-radius: var(--radius-02);
  /* Clips the cover coming in zoomed and blurred (cover-reveal). */
  overflow: hidden;
}

.lyrics-bar-artwork-image {
  display: block;
  width: 100%;
  height: 100%;
  object-fit: cover;
  /* The bundled placeholder is transparent by design: without a ground of its
     own the blurred backdrop would show through it. */
  background: var(--color-fill-faint);
}

/* The station avatar is an inline SVG: let it fill the square. */
.lyrics-bar-artwork-image :deep(svg) {
  display: block;
  width: 100%;
  height: 100%;
}

.lyrics-bar-artwork > .cover-reveal-leave-active {
  position: absolute;
  inset: 0;
  z-index: -1;
}

/* Decodes the incoming cover out of sight. Not `display: none`, which lets a
   browser skip the fetch whose load event is the whole mechanism. */
.lyrics-bar-artwork-preload {
  position: absolute;
  width: 1px;
  height: 1px;
  opacity: 0;
  pointer-events: none;
}

.lyrics-bar-progress {
  /* Fills whatever's left after the two 28% columns — i.e. the 44% middle share,
     without a third magic number to keep in sync. */
  flex: 1 1 0;
  min-width: 0;
}

/* Persistent swipe affordance, independent of the bar's own visibility —
   centered, stacked over it (z-index) so it stays visible whether the bar is
   shown or hidden. Both resting spots are expressed against the layer, whose
   height is the bar's and whose bottom edge is the view's: hidden → down at
   100% (the bottom edge); shown → inside the bar's top band. Anchoring on
   `top` in both states is what makes them interpolate — the two used to be
   `bottom` against a JS-measured bar height, which needed a ResizeObserver to
   stay in sync. The wrapper owns position and hit area only; the arrow's
   direction is flipped on the injected <path> below. */
.lyrics-bar-swipe-hint {
  position: absolute;
  left: 50%;
  top: 100%;
  /* 24px between the glyph and the visible bottom edge, at every breakpoint: the
     tap padding is invisible, so it's subtracted here rather than shifting the
     arrow up by 8px. --space-05-fixed and --space-02 both hold their value on
     mobile (--space-06, used before, was 32px desktop / 24px mobile). */
  transform: translate(-50%, calc(-100% - var(--space-05-fixed) + var(--space-02) - var(--screen-inset)));
  z-index: 1;
  display: flex;
  /* 24px glyph + this padding = a 40px tap target; the bare glyph is too small
     to hit reliably on the kiosk touchscreen. */
  padding: var(--space-02);
  pointer-events: auto;
  cursor: pointer;
  color: var(--color-text-on-contrast-secondary);
  transition: top var(--transition-spring-light), transform var(--transition-spring-light);
}

.lyrics-bar-swipe-hint.is-bar-visible {
  /* 16px below the bar's top edge, so the arrow sits in its top band rather
     than floating over the lyrics. */
  top: var(--space-07);
  transform: translate(-50%, 0);
}

/* Flip the chevron to face the direction the swipe will take: down while the
   bar is shown (swipe down to hide), up once it's hidden. Mirroring about
   y=9.6 — the line through arrow-extended.svg's two endpoints — pins those
   endpoints and moves only the middle point (14.63 → 4.57), so the arrow
   inverts in place instead of tumbling; the rounded apex mirrors along with
   it. non-scaling-stroke is what makes it work: transform scales stroke width
   too, so without it the trace thins to nothing as it passes through flat.
   Both states must name scaleY() explicitly — interpolating from `none` goes
   through a matrix decomposition that can surface a negative scale as a
   180deg rotation. */
.lyrics-bar-swipe-hint :deep(path) {
  vector-effect: non-scaling-stroke;
  transform-box: view-box;
  transform-origin: 12px 9.6px;
  transform: scaleY(-1);
  transition: transform var(--transition-normal);
}

.lyrics-bar-swipe-hint.is-bar-visible :deep(path) {
  transform: scaleY(1);
}

/* Same basis as .lyrics-bar-track (identical calc, gaps included) so the row
   reads 28/44/28 and the progress bar sits optically centred. The transport is
   fixed-size and can't shrink: its steps and main button take ~164px at the
   compact scale, which 28% holds down to ~590px of content width — narrower
   than that is already the stacked mobile layout below. Shuffle and repeat
   would add ~80px, past the 28% of the 1024px kiosk's row, so the bar draws
   the transport without them. */
.lyrics-bar-controls {
  flex: 0 0 calc((100% - 2 * var(--space-06)) * 0.28);
  display: flex;
  justify-content: center;
}


/* Portrait/mobile: the transport + track-info + progress bar don't fit in one
   row at phone widths — stack each section on its own row instead. */
@media (max-aspect-ratio: 4/3) and (max-width: 1023px) {
  .lyrics-bar {
    flex-wrap: wrap;
    gap: var(--space-03) var(--space-04);
    padding-inline: var(--space-05);
  }

  .lyrics-bar-track {
    flex-basis: 100%;
  }

  .lyrics-bar-progress {
    flex-basis: 100%;
  }

  .lyrics-bar-controls {
    flex-basis: 100%;
    display: flex;
    justify-content: center;
    /* Stacked, the transport reads as a section of its own rather than a third
       line of the same block — it gets more air above it than the row gap the
       title/progress pair shares. */
    margin-top: var(--space-03);
  }

  /* Stacked rows are already full-width and centred, so the spacer column has
     no work left to do — keeping it would only add an empty row + row gap. */
  .lyrics-bar-controls.is-spacer {
    display: none;
  }
}
</style>
