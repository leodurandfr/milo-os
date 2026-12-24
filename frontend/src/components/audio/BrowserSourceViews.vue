<!-- BrowserSourceViews.vue - The two views of a browser source (radio, podcast,
     music library, Spotify): its navigation, and the full player it expands
     into (usePlayerExpansion). The player is a sheet over the navigation, which
     stays mounted and drawn under it (useCover), so going back finds the same
     page at the same scroll and rebuilds nothing; the player comes and goes
     with the same `audio-content` fade a source change uses. -->
<template>
  <div class="browser-source">
    <div ref="navEl" class="browser-view browser-nav"
      :class="{ 'browser-nav--under': playerOnScreen, 'browser-nav--receded': playerShown, 'is-covered': covered }"
      :style="recedeStyle">
      <!-- bar: the one thing the source binds on its AudioPlayer
           (v-bind="bar") — when it shows, what expands it, what releases the
           source's latch once it has left. -->
      <slot name="navigation" :bar="bar" />
    </div>

    <!-- The phone's playing bar, teleported here (BAR_LAYER) out of the
         navigation's scroll and under the player. -->
    <div :id="barLayerId" class="browser-bar-layer" />

    <!-- The veil between the navigation and the player being pulled down: as
         dark as a modal's at rest, clear once the player is out. -->
    <div v-if="pullState" class="browser-view browser-veil" aria-hidden="true" :style="veilStyle" />

    <!-- A drop (the kiosk's swipe) leaves down on the same token, where every
         other way back rises (swapOut reads data-leave-to). -->
    <Transition name="audio-content" @enter="swapIn" @leave="swapOut" @after-enter="onOverlayEntered"
      @after-leave="onPlayerLeft">
      <AudioPlayerFull v-if="playerShown" class="browser-view browser-player" :source="source"
        data-leave-token="--transition-player-leave"
        :data-leave-to="leavingDown ? '--source-drop-to' : undefined"
        @title-click="openInNavigation('title-click')"
        @secondary-click="openInNavigation('secondary-click', $event)">
        <template v-if="$slots['transport-end']" #transport-end="slotProps">
          <slot name="transport-end" v-bind="slotProps" />
        </template>
      </AudioPlayerFull>
    </Transition>
  </div>
</template>

<script setup>
import { computed, inject, nextTick, provide, ref, useId, watch } from 'vue';
import { UNDER_OVERLAY, useCover } from '@/composables/useCover';
import { useIsMobile } from '@/composables/useIsMobile';
import { BAR_LAYER, PLAYER_NAVIGATION, useExpandedView, usePlayerExpansion } from '@/composables/usePlayerExpansion';
import { BROWSER_SOURCES } from '@/constants/audioSources';
import { swapIn, swapOut } from '@/utils/sourceMotion';
import AudioPlayerFull from '@/components/audio/AudioPlayerFull.vue';

const props = defineProps({
  /** The browser source these two views belong to. */
  source: {
    type: String,
    required: true,
    validator: (value) => BROWSER_SOURCES.includes(value)
  },
  /**
   * The source's useSourcePlaybackVisibility(): whether its bar has something
   * to show, and the release of what the bar latched. Null for a stage with no
   * playback behind it (the gallery), whose bar is always up.
   */
  playback: {
    type: Object,
    default: null
  },
  /** The playing track names an album to open (the title's link). */
  canOpenAlbum: {
    type: Boolean,
    default: false
  },
  /**
   * The artist line's names, in its order: the source's own entries, each
   * `{ name, link }` (+ whatever the source needs to open it), `link` where it
   * has a page to open. `secondary-click` hands back the entry pressed. Empty:
   * the line opens nothing.
   */
  artists: {
    type: Array,
    default: () => []
  }
});

// Re-emitted once the navigation is drawn again: the source opens the page.
const emit = defineEmits(['title-click', 'secondary-click']);

const { expand, collapse } = usePlayerExpansion();
const playerShown = useExpandedView(props.source);
const { isMobile } = useIsMobile();

// The pull down on the player (phone and kiosk), as the player reports it ({ progress,
// timing }, null when there is none): the navigation is drawn under it, so the
// pull uncovers the page it returns to.
const pullState = ref(null);
watch(playerShown, (shown) => {
  if (!shown) pullState.value = null;
});

// Covered once the player is in, drawn again for the pull and from the moment
// the player starts leaving, rising as it goes.
// The player is drawn from its expansion to the end of its leave, and the
// navigation stays a layer under it all that time (`browser-nav--under`).
const playerOnScreen = ref(playerShown.value);
watch(playerShown, (shown) => {
  if (shown) playerOnScreen.value = true;
});

const navEl = ref(null);
const { covered, onOverlayEntered } = useCover(playerShown, {
  peek: computed(() => !!pullState.value),
  reveal: navEl
});

// Lyrics, laid over this source by AudioSourceView (none on a stage).
const underOverlay = inject(UNDER_OVERLAY, ref(false));

const veilStyle = computed(() => {
  const { progress, timing } = pullState.value;
  return { opacity: 1 - progress, transition: timing ? `opacity ${timing}` : 'none' };
});

// The navigation steps back under the player as a page does under a modal
// (AudioSourceLayout), and comes forward with the pull, at its pace: from the
// recede at rest to its full size once the player is out.
const RECEDED_SCALE = 0.94;
const recedeStyle = computed(() => {
  if (!pullState.value) return null;
  const { progress, timing } = pullState.value;
  return {
    '--nav-scale': RECEDED_SCALE + (1 - RECEDED_SCALE) * progress,
    // Joined to the column's width transition, so never `none`, which is
    // valid only alone.
    '--nav-scale-transition': timing ? `scale ${timing}` : 'scale 0s'
  };
});

// The kiosk's swipe: the same leave as back, heading down. Set and drawn
// before the player is unmounted, since a leaving element is never patched.
const leavingDown = ref(false);
async function drop() {
  leavingDown.value = true;
  await nextTick();
  collapse();
}

function onPlayerLeft() {
  playerOnScreen.value = false;
  leavingDown.value = false;
}

provide(PLAYER_NAVIGATION, {
  back: collapse,
  drop,
  pull: (state) => { pullState.value = state; },
  canOpenAlbum: computed(() => props.canOpenAlbum),
  artists: computed(() => props.artists)
});

const barLayerId = useId();
provide(BAR_LAYER, `#${CSS.escape(barLayerId)}`);

const hasSomethingToShow = computed(() => props.playback?.shouldShowPlayer.value ?? true);

// The bar has to leave under the player — or Lyrics — only on the phone, where
// it is teleported out of the navigation and so out of reach of its cover; the
// kiosk's sidebar card is covered with the navigation and is just there again
// on the way back.
const bar = computed(() => ({
  visible: hasSomethingToShow.value && !(isMobile.value && (playerShown.value || underOverlay.value)),
  onExpand: expand,
  onAfterHide: () => props.playback?.onAfterHide()
}));

// An ending with nothing to resume, or the auto-stop delay passed, closes the
// player: the bar is gone with it,
// so the player would have nothing left to drive. The source's latch is
// released at once rather than by the bar's leave — the phone's bar is already
// gone, the kiosk's leaves unseen — so a finished album is not one tap away,
// nor a station keeps its favorite.
watch(hasSomethingToShow, (present) => {
  if (present || !playerShown.value) return;
  props.playback?.onAfterHide();
  collapse();
});

// From the player: back to the navigation, then the page — once the navigation
// is drawn again, so the page left behind keeps its scroll for back(). The
// player emits a link only when the flag above says there is one to open.
async function openInNavigation(event, payload) {
  collapse();
  await nextTick();
  emit(event, payload);
}
</script>

<style scoped>
/* The two views share one cell, so the leaving one and the entering one overlap
   while they cross-fade. */
.browser-source {
  display: grid;
  grid-template: minmax(0, 1fr) / minmax(0, 1fr);
  width: 100%;
  height: 100%;
}

.browser-view {
  grid-area: 1 / 1;
  min-width: 0;
  min-height: 0;
}

/* The navigation under the player is a stacking context of its own, so nothing
   in it — the back-to-top button is fixed at z 3 — rises over the veil or the
   player. Only then: on its own the navigation must leave its layers to the
   page. */
.browser-nav--under {
  position: relative;
  z-index: 0;
}

.browser-veil {
  z-index: 1;
  background: var(--color-overlay);
  pointer-events: none;
}

/* The phone's bar: over everything the navigation raises (its back-to-top
   anchor is at 3), under the player. A box of no size, so it takes no taps;
   the bar inside is fixed to the screen. */
.browser-bar-layer {
  position: absolute;
  z-index: 4;
}

/* The player is a sheet over the navigation and the bar, and stays over them in
   every phase: the audio-content swap ranks a leaving view at 0, which would
   drop the player under the navigation as it leaves. Two classes here outrank
   the swap's one. */
.browser-source > .browser-player {
  z-index: 5;
}

/* The player leaves on its own token (data-leave-token, read by swapOut): the
   whole screen going, which the views' 120 ms made abrupt. This is that leave's
   envelope: Vue times the swap off it, so it is the longest of the fades
   below. */
.browser-source > .browser-player.audio-content-leave-active {
  transition: opacity var(--transition-player-leave), transform var(--transition-player-leave);
}

/* The sheet comes in on a short ease-out rather than the swap's 400 ms: it is
   an answer to a tap, and the navigation does not fade out under it. The
   transform only declares the envelope of the rise inside (.source-motion). */
.browser-source > .browser-player.audio-content-enter-active {
  transition: opacity var(--transition-fast), transform var(--transition-source-rise);
}

/* The sheet does not fade as one: its ground (the fill and the dark theme's
   backdrop) and its content (.now-playing) each fade on their own, the ground
   ahead of the content coming in and behind it going out, so it is never
   fainter than what it carries. Faded as one, the dark ground over the dark
   navigation read as gone while the bright cover and lines were still half
   there. The panel itself stays opaque. A pull that drops the player sets the
   panel's opacity inline, which still outranks this. */
.browser-source > .browser-player.audio-content-enter-from,
.browser-source > .browser-player.audio-content-leave-to {
  opacity: 1;
}

.browser-source > .browser-player.audio-content-enter-from::before,
.browser-source > .browser-player.audio-content-leave-to::before,
.browser-player.audio-content-enter-from :deep(.player-backdrop),
.browser-player.audio-content-leave-to :deep(.player-backdrop),
.browser-player.audio-content-enter-from :deep(.now-playing),
.browser-player.audio-content-leave-to :deep(.now-playing) {
  opacity: 0;
}

.browser-source > .browser-player.audio-content-enter-active::before,
.browser-player.audio-content-enter-active :deep(.player-backdrop) {
  transition: opacity var(--transition-fast);
}

/* Coming in, the content waits for its ground: it starts once the ground is
   nearly opaque (over 90 % at 120 ms on its 200 ms ease-out), so the cover and
   the lines appear on the panel, never over the navigation. The rise inside
   (.source-motion) is not held: it is a transform, and runs under the fade. */
.browser-player.audio-content-enter-active :deep(.now-playing) {
  transition: opacity var(--transition-source-enter) 120ms, scale var(--transition-modal-leave);
}

.browser-source > .browser-player.audio-content-leave-active::before,
.browser-player.audio-content-leave-active :deep(.player-backdrop) {
  transition: opacity var(--transition-player-leave);
}

.browser-player.audio-content-leave-active :deep(.now-playing) {
  transition: opacity var(--transition-source-leave), scale var(--transition-modal-leave);
}

/* Under the player, the navigation's content and its player card step back on
   the modal's curve, as one, its gradient staying put (AudioSourceLayout, which
   sets their common origin and brings them forward again on its own transition
   once the class is gone); a pull sets the scale and its timing inline
   (recedeStyle). */
.browser-nav--receded :deep(.audio-source-layout > .content-container) {
  scale: var(--nav-scale, 0.94);
  transition: width var(--transition-player-slide), var(--nav-scale-transition, scale var(--transition-modal));
}

.browser-nav--receded :deep(.audio-source-layout > .player-wrapper) {
  scale: var(--nav-scale, 0.94);
  transition:
    width var(--transition-player-slide),
    padding-left var(--transition-player-slide),
    opacity var(--transition-player-slide),
    var(--nav-scale-transition, scale var(--transition-modal));
}

@media (prefers-reduced-motion: reduce) {
  .browser-nav--receded :deep(.audio-source-layout > .content-container) {
    transition: width var(--transition-player-slide);
  }

  .browser-nav--receded :deep(.audio-source-layout > .player-wrapper) {
    transition:
      width var(--transition-player-slide),
      padding-left var(--transition-player-slide),
      opacity var(--transition-player-slide);
  }
}

/* The navigation's own box, which the source's layout fills. */
.browser-nav {
  display: grid;
  grid-template: minmax(0, 1fr) / minmax(0, 1fr);
}
</style>
