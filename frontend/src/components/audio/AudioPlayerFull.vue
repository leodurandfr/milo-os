<!-- AudioPlayerFull.vue - Full-screen player, for every source that has one: a
     shell — the cover and its backdrop, the top row (PlayerTopRow) — around
     PlayerBody, the source bar, lines, bar and transport it shares with the
     playing bar, centred here. What it offers is read from the state, never
     from its caller. What is not a command is the source's to put in the top
     row: `#top-start` (CD's tracklist) and `#top-end` (CD's eject, Bluetooth's
     disconnect) — or at the end of the transport, `#transport-end` (radio's
     favorite). The cover — and on a touch screen a swipe down, which the
     phone's player follows — is the way back to the navigation this player was
     expanded out of; the album (the title) and
     artist links are emitted, never followed. -->
<template>
  <div class="connect-player" :class="{ 'connect-player--backdrop': isDark, 'connect-player--sheet': !!navigation, 'connect-player--receded': overlayOpen }" :style="sheetStyle"
    @touchstart="pull.onTouchStart" @touchmove="pull.onTouchMove" @touchend="pull.onTouchEnd"
    @touchcancel="pull.onTouchEnd" @click.capture="pull.onClickCapture">
    <!-- The dark theme's ground: the cover again, blurred edge to edge and
         dimmed under a veil. Drawn only in that theme, so the light one does
         not pay for a full-screen blur it would not show. -->
    <div v-if="isDark" class="player-backdrop" aria-hidden="true">
      <!-- Each picture in a layer of its own, which the cover fade moves: the
           image keeps its own faint opacity. -->
      <Transition name="cover-fade" :css="fades">
        <div v-if="shownArtwork" :key="shownArtwork" class="player-backdrop-layer">
          <img :src="shownArtwork" alt="" class="player-backdrop-image" />
        </div>
        <div v-else-if="stationAvatarSvg" :key="stationAvatarSvg" class="player-backdrop-layer">
          <div v-html="stationAvatarSvg" class="player-backdrop-image" />
        </div>
      </Transition>
    </div>

    <!-- source-motion: what the source swap rises, leaving .connect-player (the
         clipping box and the panel's fill) welded to the screen edges. -->
    <div class="now-playing source-motion">
      <!-- Left side: Cover image with CSS staggering -->
      <div class="artwork-section stagger-1" :class="{ 'art-collapsed': hideContent }">
        <div class="artwork-container">
          <!-- Background blur, in a layer the cover fade moves (the halo keeps
               its own opacity). -->
          <Transition name="cover-fade" :css="fades">
            <div :key="haloUrl || ''" class="artwork-halo">
              <div class="artwork-blur" :style="{ backgroundImage: haloImage }"></div>
            </div>
          </Transition>

          <!-- Main cover art. The fallback is not decoration: Bluetooth can
               never carry a cover over the link (AVRCP puts images behind an
               OBEX channel BlueZ gives no client for), so when the lookup that
               replaces it finds nothing, this is what the slot shows instead of
               a blank square reading as a failed image. Which one it is
               comes from the shared helper, not from here — the playing bar
               resolves it the same way, and a fallback chosen per view is how
               two views came to disagree in the first place. A station with no
               logo is the one exception to a fallback: the generated avatar
               is its identity.
               Where there is a navigation behind the player, the cover is the
               way back to it. -->
          <div class="artwork"
            :class="{ 'is-link': !!navigation }"
            :role="navigation ? 'button' : undefined" :tabindex="navigation ? 0 : undefined"
            :aria-label="navigation ? t('common.back') : undefined"
            @click="back" @keydown.enter.space.prevent="back">
            <!-- One cover revealed over the next, whichever kind each is. -->
            <Transition name="cover-reveal" :css="fades">
              <img v-if="shownArtwork" :key="shownArtwork" :src="shownArtwork"
                alt="" />
              <div v-else-if="stationAvatarSvg" :key="stationAvatarSvg" v-html="stationAvatarSvg" class="artwork-avatar" />
              <img v-else-if="fallback.kind === 'image'" :key="fallback.src" :src="fallback.src"
                alt="" class="artwork-placeholder" />
            </Transition>
          </div>

          <!-- Decodes the incoming cover off-screen while the outgoing one stays
               on screen as it is; @load is what promotes it — or rejects it, the
               size rule living in the composable rather than in this view. -->
          <img v-if="preloadArtwork" :src="preloadArtwork" alt="" class="artwork-preload"
            @load="settleFromLoad" @error="settleFromError" />
        </div>
      </div>

      <!-- Right side: Info and controls with CSS staggering. -->
      <div class="content-section stagger-2" :class="{ 'has-top-row': hasTopRow }">
        <!-- What the source puts in the top row, drawn only when it puts
             something there. Start: CD's tracklist. End: CD's eject,
             Bluetooth's disconnect. It takes no room: its buttons sit on the
             source bar's line, so the bar stays where it is without them. -->
        <PlayerTopRow v-if="hasTopRow" class="player-topbar">
          <template #start>
            <slot name="top-start" />
          </template>
          <template #end>
            <slot name="top-end" />
          </template>
        </PlayerTopRow>

        <!-- Content: player info or replacement (e.g., CD tracklist) -->
        <Transition name="player-swap" mode="out-in">
          <!-- The lines, the bar and the transport: the body both players
               share, centred here. -->
          <PlayerBody v-if="!hideContent" key="player-info" class="player-info" :source="source"
            surface="full" @title-click="emit('title-click')" @secondary-click="emit('secondary-click', $event)">
            <template v-if="$slots['transport-end']" #transport-end="slotProps">
              <slot name="transport-end" v-bind="slotProps" />
            </template>
          </PlayerBody>
          <div v-else key="content-replace" class="content-replace">
            <slot name="content-replace" />
          </div>
        </Transition>
      </div>
    </div>

    <!-- No error branch here on purpose: a failed service is refused a rich
         display by useRichDisplay before it looks at the source at all, so
         this player is never mounted with a message to show. The status card
         draws it. -->
  </div>
</template>

<script setup>
import { computed, inject, useSlots, watch } from 'vue';
import { useTheme } from '@/composables/useTheme';
import { useIsMobile } from '@/composables/useIsMobile';
import { isKiosk } from '@/utils/kiosk';
import { usePullToDismiss } from '@/composables/usePullToDismiss';
import { PLAYER_NAVIGATION } from '@/composables/usePlayerExpansion';
import { useI18n } from '@/services/i18n';
import { useArtworkTransition } from '@/composables/useArtworkTransition';
import { usePlayerState } from '@/composables/usePlayerState';
import { useOverlayOpen } from '@/composables/useOverlayOpen';

import PlayerTopRow from './PlayerTopRow.vue';
import PlayerBody from './PlayerBody.vue';

const props = defineProps({
  source: {
    type: String,
    required: true
  },
  hideContent: {
    type: Boolean,
    default: false
  }
});

// The album and artist behind the title and the artist line, emitted only when
// the navigation around the player says there is one. The player does not know
// how to open either: its source does, in its own browser.
const emit = defineEmits(['title-click', 'secondary-click']);

const { t } = useI18n();
const { isDark } = useTheme();
const overlayOpen = useOverlayOpen();
const slots = useSlots();
const hasTopRow = computed(() => !!(slots['top-start'] || slots['top-end']));

// The cover this player draws: from this player's one reading of its state,
// which the body under it takes too (usePlayerState).
const {
  artwork, fallback, stationAvatarSvg, artworkAnnounced, trackKey
} = usePlayerState(props.source).metadata;

// === BACK ===
// The navigation this player was expanded out of, when there is one: the cover
// is the way back to it (the album and artist links are the body's). Injected
// rather than passed, so the props stay the source's and hideContent's. Without
// it — the only view of a source with nothing to browse — the cover is inert.
const navigation = inject(PLAYER_NAVIGATION, null);

// The player is a sheet over that navigation. On the phone and the kiosk a
// swipe down is a way back to it too (touch events only; a computer keeps the
// cover alone). On the phone the player follows the finger, its top corners
// rounding as it goes, and slides out or back; the navigation draws itself
// under it, behind a veil that clears as the pull goes on (BrowserSourceViews),
// from what is reported here. On the kiosk nothing follows the finger: the
// swipe drops the player the moment it is seen going down — down a little,
// fast, while it fades out — square-cornered and with no veil, since it is the
// screen, not a card over it. The kiosk's cover drops it the same way, so its
// two ways back leave alike; elsewhere the cover takes the leave every view
// shares, which rises — against a finger going down, hence the kiosk's drop,
// after which that leave still plays, on a player already gone.
const { isMobile } = useIsMobile();
const drops = computed(() => isKiosk() && !isMobile.value);
const pull = usePullToDismiss({
  enabled: computed(() => !!navigation && (isMobile.value || drops.value)),
  slide: isMobile,
  onDismiss: () => navigation.back()
});

function back() {
  if (!navigation) return;
  if (drops.value) pull.drop();
  else navigation.back();
}

// Fully rounded within the first pixels of the pull: the corners are what say
// the player has come loose from the screen. Only where it follows the finger:
// the kiosk's player is the screen, not a sheet.
const ROUNDED_AT_PX = 32;

const sheetStyle = computed(() => {
  if (!pull.active.value) return null;
  const timing = pull.timing.value;
  const radius = isMobile.value
    ? `calc(var(--radius-06) * ${Math.min(1, pull.offset.value / ROUNDED_AT_PX)})`
    : null;
  return {
    transform: `translateY(${pull.offset.value}px)`,
    borderTopLeftRadius: radius,
    borderTopRightRadius: radius,
    opacity: pull.dropping.value ? 0 : null,
    transition: timing ? `transform ${timing}, border-radius ${timing}, opacity ${timing}` : 'none'
  };
});

watch(
  // The kiosk's navigation is drawn under the player unveiled (progress 1).
  () => (pull.active.value
    ? { progress: isMobile.value ? pull.progress.value : 1, timing: pull.timing.value }
    : null),
  (state) => navigation?.pull(state)
);

// === ARTWORK TRANSITION ===
// The halo behind the cover. In the dark theme a station's avatar gets one too,
// as its backdrop does: CSS needs a URL rather than markup, and under that much
// blur the avatar's font cannot be told from a fallback.
const haloUrl = computed(() => {
  if (shownArtwork.value) return shownArtwork.value;
  if (isDark.value && stationAvatarSvg.value) {
    return `data:image/svg+xml;utf8,${encodeURIComponent(stationAvatarSvg.value)}`;
  }
  return null;
});

// Quoted: unquoted, url() refuses a `(`, `)`, `'` or space — and the avatar's
// SVG always carries `hsl(…)` and a quoted font name, which encodeURIComponent
// leaves as is, so the whole declaration was dropped and that halo never drawn.
const haloImage = computed(() =>
  haloUrl.value ? `url("${haloUrl.value.replace(/["\\]/g, '\\$&')}")` : 'none'
);

// The outgoing cover stays as it is until the next one has decoded.
const { shownArtwork, preloadArtwork, fades, settleFromLoad, settleFromError } =
  useArtworkTransition(artwork, trackKey, artworkAnnounced);
</script>

<style scoped>
/* === SIMPLE AND NATURAL STAGGERING === */

/* Initial states: all elements are hidden */
.stagger-1,
.stagger-2 {
  opacity: 0;
  transform: translateY(var(--space-07));
}

/* Animation with two separate effects */
.connect-player .stagger-1,
.connect-player .stagger-2 {
  animation:
    stagger-transform var(--transition-spring) forwards,
    stagger-opacity 0.4s ease forwards;
}

/* Simple staggered delays */
.connect-player .stagger-1 { animation-delay: 0ms; }
.connect-player .stagger-2 { animation-delay: 0ms; }

/* Expanded over a navigation, the panel's fade is the only one
   (BrowserSourceViews): the cover and the lines rise without fading on their
   own. Multiplied into the panel's, their fade left them at 1 % and 0 % 60 ms
   after the tap and under a third at 150 ms — the tap looked unanswered. The
   !important is what outranks an animation's opacity, PlayerBody's included. */
.connect-player--sheet .stagger-1,
.connect-player--sheet .stagger-2,
.connect-player--sheet :deep(.player-body--full > .player-body-info),
.connect-player--sheet :deep(.player-body--full > .player-body-bottom) {
  opacity: 1 !important;
}

/* Spring animation for transform */
@keyframes stagger-transform {
  to {
    transform: none;
  }
}

/* Ease animation for opacity */
@keyframes stagger-opacity {
  to {
    opacity: 1;
  }
}

/* === COMPONENT STYLES === */
/* The clipping box, and therefore where the panel's fill lives: it is welded to
   the slot's edges, so its overflow cut and the fill's edge both sit exactly on
   the screen edge, where neither can be seen. The fill used to sit on
   .now-playing, which carries the swap's rise — so a source change lifted it and
   opened a strip of page background along the bottom. See .source-motion in
   design-system.css.
   The fill is a layer of its own (::before) rather than the panel's
   background, so it can fade apart from the content: the sheet over a
   navigation (BrowserSourceViews) keeps its ground at least as opaque as what
   it carries, both ways. `isolation` makes the panel the stacking context the
   fill's and the backdrop's negative z-index sink into, under the content
   however it is layered. */
.connect-player {
  width: 100%;
  height: 100%;
  overflow: hidden;
  position: relative;
  isolation: isolate;
}

.connect-player::before {
  content: '';
  position: absolute;
  inset: 0;
  z-index: -1;
  background: var(--color-surface-solid);
  pointer-events: none;
}

/* === DARK THEME BACKDROP ===
   Set from useTheme().isDark, never from a theme selector: the blurred cover
   fills the panel, under a veil that keeps the text legible over any cover.
   It follows the fill in the tree, so it paints over it. */
.connect-player--backdrop::before {
  background: var(--color-backdrop);
}

.player-backdrop {
  position: absolute;
  inset: 0;
  z-index: -1;
  overflow: hidden;
  pointer-events: none;
}

/* Two of them overlap while one cover fades into the next. */
.player-backdrop-layer {
  position: absolute;
  inset: 0;
  display: flex;
  align-items: center;
  justify-content: center;
}

.player-backdrop-image {
  flex-shrink: 0;
  min-width: 150%;
  min-height: 150%;
  object-fit: cover;
  transform: scale(1.5) translateZ(0);
  filter: blur(var(--blur-05)) saturate(1.5);
  opacity: 0.16;
  -webkit-backface-visibility: hidden;
  backface-visibility: hidden;
}

.player-backdrop-image :deep(svg) {
  display: block;
  width: 100%;
  height: 100%;
}

/* One veil rather than a brightness filter: no second filter pass over a
   full-screen blur. */
.player-backdrop::after {
  content: '';
  position: absolute;
  inset: 0;
  background: var(--color-backdrop-veil);
}

/* The halo centred on the cover spreads over the whole panel here, faint,
   where the light theme keeps it to a glow around the cover. Being centred
   on the cover, it has to reach the panel edge farthest from it, plus two
   blur radii, the width over which the blur fades its own edge out: at a
   fixed 116vw it stopped short of the right edge on the kiosk layout, which
   puts the cover on the left. --halo-reach is that distance, per layout. */
.connect-player--backdrop .artwork-blur {
  /* On the phone the cover spans the width, centred: half the width. */
  --halo-reach: calc(50vw + 2 * var(--blur-05));

  top: 50%;
  left: 50%;
  right: auto;
  bottom: auto;
  width: calc(2 * var(--halo-reach));
  height: calc(2 * var(--halo-reach));
  transform: translate(-50%, -50%) translateZ(0);
  filter: blur(var(--blur-05)) saturate(1.5);
  opacity: 0.12;
}

/* Beside the column, the cover is as tall as the panel less equal top and
   left paddings, so its centre sits half the panel's height in from the left:
   the right edge is 100vw - 50vh away, the top and bottom 50vh. */
@media not ((max-aspect-ratio: 4/3) and (max-width: 1023px)) {
  .connect-player--backdrop .artwork-blur {
    --halo-reach: calc(max(100vw - 50vh, 50vh) + 2 * var(--blur-05));
  }
}

.now-playing {
  /* The top row's margin: the right padding, the gap to the cover, and the
     buttons' distance from the top edge. */
  --edge: var(--space-06);
  /* The source bar's center line, where the top row's buttons (a medium
     IconButton, 48px) are centered: --edge below the top, past the padding. */
  --source-line: calc(var(--edge) - var(--space-05) + 24px);
  /* The panel's bottom padding, which the body's own bottom padding adds to. */
  --bottom-edge: var(--space-05);
  display: flex;
  height: 100%;
  /* Measured from the glass the bezel leaves visible; the backdrop stays at the
     panel's edge. */
  padding:
    calc(var(--space-05) + var(--screen-inset))
    calc(var(--edge) + var(--screen-inset))
    calc(var(--bottom-edge) + var(--screen-inset))
    calc(var(--space-05) + var(--screen-inset));
  gap: var(--edge);
}

/* Behind an open modal or Lyrics the player steps back on the modal's own curve, and
   comes forward as it leaves, as the navigation does (AudioSourceLayout). The
   content scales, not .connect-player: the panel's fill and the dark theme's
   backdrop stay welded to the screen edges, so no edge comes inboard. It is
   `scale`, not `transform`: .now-playing is a .source-motion part, whose rise
   animates its transform (utils/sourceMotion), and the two compose. */
.now-playing {
  transition: scale var(--transition-modal-leave);
}

.connect-player--receded .now-playing {
  scale: 0.94;
  transition: scale var(--transition-modal);
}

@media (prefers-reduced-motion: reduce) {
  .now-playing,
  .connect-player--receded .now-playing {
    transition: none;
  }
}

/* The transport as far below the progress bar as it is above the screen's
   bottom edge: the body's bottom padding plus the panel's. */
.now-playing :deep(.player-body--full > .player-body-bottom) {
  gap: var(--space-06);
}

@media not ((max-aspect-ratio: 4/3) and (max-width: 1023px)) {
  .now-playing :deep(.player-body--full > .player-body-bottom) {
    gap: var(--space-05);
  }
}

/* The body's top padding puts the source bar (a 24px row) on that line. */
.now-playing :deep(.player-body--full > .player-body-info) {
  padding-top: calc(var(--source-line) - 12px);
}

/* Artwork */
.artwork-section {
  flex-shrink: 0;
  aspect-ratio: 1;
  order: 1;
  z-index: 2;
  pointer-events: none;
}

/* Content Section */
.content-section {
  flex: 1;
  display: flex;
  flex-direction: column;
  min-width: 0;
  min-height: 0;
  order: 2;
  z-index: 1;
}

/* The top row takes no height: its buttons are centred on the source bar's
   line, over the body, so the bar sits where it does without them. */
.player-topbar {
  position: relative;
  z-index: 3;
  height: 0;
  top: var(--source-line);
}

/* What replaces the body (CD's tracklist) starts --edge below the buttons. */
.has-top-row .content-replace {
  padding-top: calc(var(--source-line) + 24px + var(--edge));
}

/* Content replacement (e.g., CD tracklist) */
.content-replace {
  flex: 1;
  display: flex;
  flex-direction: column;
  min-height: 0;
}

/* === PLAYER SWAP TRANSITION === */
/* Leave: quick fade out */
.player-swap-leave-active {
  transition: opacity var(--transition-fast-leave);
}

.player-swap-leave-to {
  opacity: 0;
}

/* Enter: no parent animation — PlayerBody staggers its own parts. */

/* Container for the two stacked cover arts */
.artwork-container {
  position: relative;
  width: 100%;
  height: 100%;
}

/* The halo's layer: two of them overlap while one cover fades into the next. */
.artwork-halo {
  position: absolute;
  inset: 0;
  z-index: 2;
}

/* The light theme's glow: the cover again, blurred, spilling an eighth of its
   side past each edge and fading out beyond it. */
.artwork-blur {
  position: absolute;
  inset: -12%;
  z-index: 2;
  background-size: cover;
  background-position: center;
  filter: blur(var(--blur-05)) saturate(1.5);
  transform: scale(1.1) translateZ(0);
  opacity: .18;
  will-change: transform;
  -webkit-backface-visibility: hidden;
  backface-visibility: hidden;
  contain: strict;
}

/* Main cover art with border radius */
.artwork {
  position: relative;
  z-index: 3;
  width: 100%;
  height: 100%;
  border-radius: var(--radius-04);
  overflow: hidden;
  box-shadow: var(--shadow-artwork);
  pointer-events: none;
}

/* The outgoing cover, out of the flow so the two share the box while they
   fade. The incoming one, inserted after it, paints over it. */
/* Under the incoming cover, which a static element would otherwise paint
   below; .artwork's z-index keeps the -1 inside it. */
.artwork > .cover-reveal-leave-active {
  position: absolute;
  inset: 0;
  z-index: -1;
}

/* Block, or the line box adds a descender under it and the cover runs 4px
   taller than wide where its height follows its content (the phone). */
.artwork img {
  display: block;
  width: 100%;
  height: 100%;
  object-fit: cover;
}

/* Inline-SVG station avatar fills its wrapper like the real artwork. */
.artwork-avatar,
.artwork-avatar :deep(svg) {
  display: block;
  width: 100%;
  height: 100%;
}

/* Bundled placeholder. It is transparent by design — the same file sits on
   cards of two different colours elsewhere — so it needs a ground of its own,
   or the blurred backdrop shows through it. */
.artwork-placeholder {
  background: var(--color-fill-faint);
}

/* Decodes the incoming cover out of sight. Deliberately not `display: none`,
   which lets a browser skip the fetch — and the load event it fires is the
   whole mechanism. */
.artwork-preload {
  position: absolute;
  width: 1px;
  height: 1px;
  opacity: 0;
  pointer-events: none;
}

/* The way back to the navigation. */
.artwork.is-link {
  pointer-events: auto;
  cursor: pointer;
}

@media (max-aspect-ratio: 4/3) and (max-width: 1023px) {
  .now-playing {
    /* The body's own top padding, and half the bar's row. */
    --source-line: calc(var(--space-06) + 12px);
    --bottom-edge: var(--space-06);
    padding-left: var(--space-05);
    padding-right: var(--space-05);
    padding-top: var(--top-line);
    padding-bottom: max(var(--bottom-edge), env(safe-area-inset-bottom, 0px));

    flex-direction: column;
    gap: 0;
  }

  .content-replace {
    margin-bottom: calc(-1 * max(var(--space-06), env(safe-area-inset-bottom, 0px)));
  }

  /* As far below the buttons' line as the line is from the top. */
  .has-top-row .content-replace {
    padding-top: calc(2 * var(--source-line));
  }

  /* The column dissolves into the page's one column, so the top row can sit
     right under the cover — beside it, as on the kiosk where it heads the
     column next to the cover — rather than over it: the source bar is text,
     which a cover would not leave legible. */
  .content-section {
    display: contents;
  }

  .player-topbar {
    order: 2;
  }

  .player-info,
  .content-replace {
    order: 3;
  }

  /* The tracklist takes the cover's place: the cover rises by its own height
     until only a strip of its bottom is left, bringing the top row under it up
     with it. A percentage margin resolves against the column's width, which is
     the square cover's side. */
  .artwork-section {
    transition: margin-top 400ms var(--easeInOutCubic);
  }

  .artwork-section.art-collapsed {
    margin-top: calc(-100% + var(--space-09));
  }

  .artwork-blur {
    transform: scale(1) translateZ(0);
  }
}
</style>
