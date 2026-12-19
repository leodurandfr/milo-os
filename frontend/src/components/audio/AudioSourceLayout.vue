<template>
  <div class="audio-source-frame">
    <!-- Background gradient (Radio/Podcast only). It hangs from the frame
         rather than from the scroller below, because a touch rubber-band
         translates every layer inside the scroll flow and WebKit paints nothing
         above the content origin — a gradient living in there just detaches
         from the top edge on drag-down. syncGradientToScroll() gives it back
         the scroll offset it loses by sitting out here. -->
    <div v-if="gradient" class="gradient-clip">
      <div
        ref="gradientRef"
        class="background-gradient"
        :class="`gradient-${gradient}`"
      />
    </div>

    <!-- Steps back while a modal or Lyrics is open, as iOS draws a sheet: the
         content only, never the gradient behind it, whose edges would show. -->
    <div class="audio-source-layout" :class="{ 'audio-source-layout--receded': overlayOpen }" ref="layoutRef">
      <!-- Content area: scrollable views. What the source swap rises
           (source-motion) is its header, then its page 40 ms later, then the
           player beside them (.player-wrapper, 80 ms): one spring, staggered
           (data-rise-delay, utils/sourceMotion). .audio-source-layout is the
           scroll clip and .background-gradient hangs off the frame, so those
           two stay welded to the screen edges instead. -->
      <div
        ref="contentRef"
        class="content-container"
        :class="{ 'has-player': showPlayer }"
      >
        <!-- Back-to-top threshold marker. Absolute so it takes no row in the flex
             column (a zero-height item would still claim the container's gap), and
             outside .swap-stack so a view swap never re-creates it. -->
        <div ref="scrollSentinel" class="scroll-top-sentinel"></div>

        <NavigationHeader
          ref="headerRef"
          class="source-motion"
          :title="headerTitle"
          :subtitle="headerSubtitle"
          :show-back="headerShowBack"
          :icon="headerIcon"
          :actions-key="headerActionsKey"
          :title-muted="headerTitleMuted"
          pane
          @back="$emit('header-back')"
        >
          <template #actions>
            <slot name="header-actions" />
          </template>
        </NavigationHeader>

        <div class="swap-stack source-motion" data-rise-delay="40">
          <!-- #pages: a source with a navigation stack hands in its own keyed
               page, in a KeepAlive, so a page gone back to is shown again
               rather than built anew — a wrapper keyed here would be rebuilt
               with the cache inside it. Its shell's element (.nav-page) is
               the transition's. #content: plain content, keyed here. -->
          <!-- No `appear`: on the source's opening the column rises whole
               (sourceMotion), its header and its page together. Played on
               appear too, the page faded and slid in a beat later on its own,
               and only the header was left to show the rise. -->
          <Transition name="fade-slide" @before-leave="onBeforeLeave" @enter="onEnter" @after-leave="onAfterLeave"
            @leave-cancelled="leaveEnded">
            <slot v-if="$slots.pages" name="pages" :is-mobile="isMobile" />
            <div v-else :key="contentKey" class="content-inner">
              <slot name="content" :is-mobile="isMobile" />
            </div>
          </Transition>
        </div>
      </div>

      <!-- Player wrapper: animates width on desktop, transparent on mobile.
           Marked source-motion so the sticky pane leaves with the column beside it
           rather than standing still while it rises. Inert on mobile, where the
           wrapper is display: contents and the player is teleported out of it
           (BrowserSourceViews' bar layer). -->
      <div
        ref="playerRef"
        :class="['player-wrapper source-motion', { 'has-player': showPlayer }]"
        data-rise-delay="80"
      >
        <slot name="player" :is-mobile="isMobile"></slot>
      </div>

      <!-- Back to top. The anchor owns the horizontal position (it tracks the
           content column as the player opens); the button owns the entrance. -->
      <div :class="['scroll-top-anchor', { 'has-player': showPlayer }]">
        <Transition name="scroll-top">
          <IconButton
            v-if="scrollTopVisible"
            class="scroll-top-button"
            icon="caretUp"
            variant="glass"
            size="large"
            :aria-label="t('common.backToTop')"
            @click="scrollToTop"
          />
        </Transition>
      </div>
    </div>
  </div>
</template>

<script setup>
import { ref, computed, watch, onBeforeUpdate, onMounted, onBeforeUnmount } from 'vue'
import NavigationHeader from '@/components/ui/NavigationHeader.vue'
import IconButton from '@/components/ui/IconButton.vue'
import { useIsMobile } from '@/composables/useIsMobile'
import { useOverlayOpen } from '@/composables/useOverlayOpen'
import { useViewTransition } from '@/composables/useViewTransition'
import { whenPageReady } from '@/composables/useNavigationStack'
import { useScrollToTop } from '@/composables/useScrollToTop'
import { useI18n } from '@/services/i18n'

const { t } = useI18n()

const layoutRef = ref(null)
const headerRef = ref(null)
const contentRef = ref(null)
const playerRef = ref(null)
const gradientRef = ref(null)
const overlayOpen = useOverlayOpen()

// The scroll container, for the callers that save and restore a scroll position
// across navigation. Exposed by name because the root element is the frame, not
// the scroller: $el would hand them a box whose scrollTop is always 0, and a
// restore that silently lands at the top is how music-library's lost its own.
defineExpose({
  get scrollElement() {
    return layoutRef.value
  },
})

const props = defineProps({
  /**
   * Controls layout animation (shows/hides player space)
   */
  showPlayer: {
    type: Boolean,
    default: false
  },
  /**
   * Background gradient variant — the audio source id, so it reads the same as
   * headerIcon on the same call site. Its own tint token, per source.
   */
  gradient: {
    type: String,
    default: null,
    validator: (value) => [null, 'radio', 'podcast', 'music_library', 'spotify'].includes(value)
  },
  /**
   * Header title
   */
  headerTitle: {
    type: String,
    default: ''
  },
  /**
   * Header subtitle (optional)
   */
  headerSubtitle: {
    type: String,
    default: null
  },
  /**
   * Show back button in header
   */
  headerShowBack: {
    type: Boolean,
    default: false
  },
  /**
   * Render the header title in the secondary (muted) text color
   */
  headerTitleMuted: {
    type: Boolean,
    default: false
  },
  /**
   * Header icon
   */
  headerIcon: {
    type: String,
    default: null
  },
  /**
   * Key for header actions transition
   */
  headerActionsKey: {
    type: String,
    default: 'default'
  },
  /**
   * Key for content transition (triggers crossfade on change). With #pages,
   * the key the page itself carries.
   */
  contentKey: {
    type: String,
    default: 'default'
  },
  /**
   * Height of the mobile player (for padding-bottom)
   */
  playerMobileHeight: {
    type: Number,
    default: 144
  },
  /**
   * Scroll position to restore after the entering transition completes.
   * Provided by the parent when navigating back to a previously scrolled view.
   * Null means forward navigation — scroll resets to 0 after the enter animation.
   */
  pendingScrollRestore: {
    type: Number,
    default: null
  }
})

const emit = defineEmits(['header-back', 'scroll-restored', 'pages-settled'])

// Scroll-aware view transition (shared with SettingsModal via composable)
const pendingScrollRef = computed(() => props.pendingScrollRestore)
const { prepareNavigation, onBeforeLeave: baseOnBeforeLeave, onEnter, onAfterLeave: baseOnAfterLeave } = useViewTransition({
  scrollElRef: layoutRef,
  pendingScrollRestore: pendingScrollRef,
  onScrollRestored: () => {
    syncToScroll()
    emit('scroll-restored')
  },
  headerRef,
  contentElRef: contentRef,
  // A page navigated to mounts its content a few frames after it enters
  // (useNavigationStack): the destination is measured once it holds it.
  whenReady: whenPageReady,
})

// The gradient hangs off the frame, so the scroll offset it used to inherit is
// applied here. Clamped at zero on purpose: a touch rubber-band drives scrollTop
// negative, and refusing that one direction of travel is what welds the gradient
// to the top edge while the content bounces away from it. CSS cannot do it —
// measured on iOS, WebKit paints nothing above the content origin during a
// bounce, so a layer inside the scroll flow detaches whatever is drawn behind it.
function syncGradientToScroll() {
  const el = gradientRef.value
  if (!el) return
  const offset = Math.max(0, layoutRef.value?.scrollTop || 0)
  el.style.transform = `translate3d(0, ${-offset}px, 0)`
}

// The column and the player card beside it recede as one, about the middle of
// what is on screen, wherever the page is scrolled to
// (.audio-source-layout--receded). Each scales on its own element, so each is
// given that one point in its own box: about its own center, the card drew in
// towards itself while the column drew in towards the screen, and the gap
// between them opened. Offsets, not rects: a rect would read the scale already
// applied. The card is sticky and as tall as the screen, so the middle of the
// screen is its own middle, vertically.
//
// Only the column's vertical origin follows the scroll; everything else moves
// with the player's slide alone (the two are centered together), so it is
// measured then — once a slide has ended, on a resize, and as an overlay opens —
// and a scroll costs what it did before: two reads that need no layout of
// their own, and one write to one element, never the subtree a custom property
// would restyle.
let contentOriginX = 0
let contentTop = 0

function syncContentOrigin() {
  const layout = layoutRef.value
  const content = contentRef.value
  if (!layout || !content) return
  content.style.transformOrigin = `${contentOriginX}px ${layout.scrollTop + layout.clientHeight / 2 - contentTop}px`
}

function measureRecedeOrigin() {
  const layout = layoutRef.value
  const content = contentRef.value
  if (!layout || !content) return
  // Every read before any write, so none of them waits on a restyle.
  const x = layout.clientWidth / 2
  contentOriginX = x - content.offsetLeft
  contentTop = content.offsetTop
  const player = playerRef.value
  const playerOriginX = player ? x - player.offsetLeft : 0
  syncContentOrigin()
  if (player) player.style.transformOrigin = `${playerOriginX}px 50%`
}

function onWidthSettled(event) {
  if (event.propertyName === 'width' && (event.target === contentRef.value || event.target === playerRef.value)) {
    measureRecedeOrigin()
  }
}

let resizeObserver = null

watch(overlayOpen, (open) => {
  if (open) measureRecedeOrigin()
}, { flush: 'pre' })

function syncToScroll() {
  syncGradientToScroll()
  syncContentOrigin()
}

onMounted(() => {
  layoutRef.value?.addEventListener('scroll', syncToScroll, { passive: true })
  layoutRef.value?.addEventListener('transitionend', onWidthSettled)
  if (layoutRef.value && typeof ResizeObserver !== 'undefined') {
    resizeObserver = new ResizeObserver(measureRecedeOrigin)
    resizeObserver.observe(layoutRef.value)
  }
  syncGradientToScroll()
  measureRecedeOrigin()
})

onBeforeUnmount(() => {
  layoutRef.value?.removeEventListener('scroll', syncToScroll)
  layoutRef.value?.removeEventListener('transitionend', onWidthSettled)
  resizeObserver?.disconnect()
})

// Gradient fade on navigation when scroll position crosses the visibility boundary
let gradientNeedsFadeIn = false
let gradientNeedsFadeOut = false

// The leaves in flight. Unmounting a page its KeepAlive held (dropped from the
// stack) runs the leave hooks once more, on an element already out of the
// document: no navigation, and treating it as one wrote the scroll a back had
// just restored to 0. Once none is in flight, the pages are settled: the
// source's cache may drop what was popped, which mid-leave would cut it short.
const leaving = new WeakSet()
let leavesInFlight = 0

function leaveEnded(el) {
  if (leaving.delete(el) && --leavesInFlight === 0) emit('pages-settled')
}

function onBeforeLeave(el) {
  if (!el.isConnected || leaving.has(el)) return
  leaving.add(el)
  leavesInFlight++
  const isForwardNav = pendingScrollRef.value === null
  const targetScroll = pendingScrollRef.value ?? 0
  const scrollEl = layoutRef.value
  const currentScroll = scrollEl?.scrollTop || 0

  // A kept scroll moves nothing, so the gradient stays as it is
  const scrollMoves = baseOnBeforeLeave(el) === 'move'

  // Forward nav from scrolled position → fade gradient in after scroll reset
  gradientNeedsFadeIn = scrollMoves && isForwardNav && !!props.gradient && currentScroll > 16

  // Back nav to scrolled position while gradient is visible → fade out during transition
  gradientNeedsFadeOut = scrollMoves && !isForwardNav && !!props.gradient && currentScroll <= 16 && targetScroll > 16

  if (gradientNeedsFadeOut) {
    const gradientEl = gradientRef.value
    if (gradientEl) {
      gradientEl.style.opacity = '0'
    }
  }
}

function onAfterLeave(el) {
  if (!leaving.has(el)) return
  baseOnAfterLeave(el)

  if (gradientNeedsFadeIn) {
    const gradientEl = gradientRef.value
    if (gradientEl) {
      gradientEl.style.opacity = '0'
      gradientEl.style.transition = 'none'
      gradientEl.offsetHeight
      gradientEl.style.transition = ''
      gradientEl.style.opacity = ''
    }
    gradientNeedsFadeIn = false
  }

  if (gradientNeedsFadeOut) {
    // Gradient already faded out, scroll restored — reset inline styles
    // (gradient is scrolled out of view, so instant reset is invisible)
    const gradientEl = gradientRef.value
    if (gradientEl) {
      gradientEl.style.transition = 'none'
      gradientEl.style.opacity = ''
      gradientEl.offsetHeight
      gradientEl.style.transition = ''
    }
    gradientNeedsFadeOut = false
  }

  leaveEnded(el)
}

// Auto-detect navigation: onBeforeUpdate fires after props have new values
// but BEFORE Vue patches the DOM, so prepareNavigation runs ahead of the cross-fade.
let prevContentKey = props.contentKey
onBeforeUpdate(() => {
  if (props.contentKey !== prevContentKey) {
    prepareNavigation()
    prevContentKey = props.contentKey
  }
})

// Back to top: shown once three quarters of a screenful have been scrolled
// past — a fixed distance for a given screen, never a share of the page's
// length. Every view hosted here gets it, so no source view opts in.
const { sentinelRef: scrollSentinel, isVisible: scrollTopVisible, scrollToTop } = useScrollToTop(layoutRef)

// Mobile detection for padding-bottom
const { isMobile } = useIsMobile()

// Computed padding for mobile player
const mobilePlayerPadding = computed(() => `${props.playerMobileHeight}px`)
</script>

<style scoped>
/* The non-scrolling frame. Same box as the scroller it holds, and the only
   reason it exists: it gives .background-gradient a parent a bounce cannot
   move. It must not clip — an `overflow` here would make it a scroll container,
   and the scroller's overscroll would chain into it instead of rubber-banding. */
.audio-source-frame {
  position: relative;
  width: 100%;
  height: 100%;
}

/* Holds the gradient's travel once the view is scrolled. A sibling of the
   scroller rather than its parent, for the reason just above: this one clips,
   and sits outside the scroll chain where that costs nothing. */
.gradient-clip {
  position: absolute;
  inset: 0;
  overflow: hidden;
  pointer-events: none;
}

/* Layout wrapper */
.audio-source-layout {
  /* The player keeps its width on the kiosk whatever the interface scale:
     only the gap before it follows the zoom. */
  --audio-player-wrapper-width: calc((380px - var(--space-06)) / var(--kiosk-zoom, 1) + var(--space-06));
  /* The frame's side padding, from the glass the bezel leaves visible. */
  --layout-gutter: calc(var(--space-07) + var(--screen-inset));
  position: relative;
  isolation: isolate;
  display: flex;
  justify-content: center;
  align-items: flex-start;
  width: 100%;
  height: 100%;
  padding: 0 var(--layout-gutter);
  overflow-y: auto;
  /* A row bleeds to the screen's edge, and while the player opens its bleed
     is already the final one but the column is not yet narrowed: for that
     moment it runs past the edge, which must clip rather than scroll. */
  overflow-x: hidden;
  /* Hide the scrollbar (Firefox) so a scrollbar appearing/disappearing never
     reflows the content-box width — otherwise .content-container's percentage
     width resolves differently and its width transition animates the shift. */
  scrollbar-width: none;
}

/* Same, WebKit — keeps content width independent of scrollbar presence. */
.audio-source-layout::-webkit-scrollbar {
  display: none;
}

/* Background gradient (Radio/Podcast) */
.background-gradient {
  position: absolute;
  top: 0;
  left: 0;
  width: 100%;
  height: 66%;
  pointer-events: none;
  z-index: 0;
  transition: opacity 400ms ease-out;
}

.gradient-radio {
  background: var(--gradient-source-radio);
}

.gradient-podcast {
  background: var(--gradient-source-podcast);
}

.gradient-music_library {
  background: var(--gradient-source-music-library);
}

.gradient-spotify {
  background: var(--gradient-source-spotify);
}

/* Content container: animates width to make space for player, on the
   curve the player leaves on (--transition-player-slide), never a spring. A width in
   motion lays the column out again at every frame; the 1.28 s spring, overshoot
   included, held the player's arrival at ~25 fps beside the Spotify home on
   the Pi. At 600 ms on this curve it ran at 54-60 of 72 frames in 1.2 s; the rest is the
   player's blur and glass and the screen colour filter (each removed, measured:
   72 of 72). */
.content-container {
  /* How far a row may run past this column, into the frame's side space and
     no further: the frame's padding plus the column's own margin, 8% of the
     frame on each side. Read in a margin or a padding, a percentage resolves
     against the column's width, of which 8% of the frame is 8/84. */
  --content-bleed-start: calc(var(--layout-gutter) + 100% * 8 / 84);
  --content-bleed-end: var(--content-bleed-start);
  position: relative;
  z-index: 1;
  width: 84%;
  height: auto;
  min-height: 100%;
  display: flex;
  flex-direction: column;
  padding: calc(var(--space-07) + var(--screen-inset)) 0 calc(var(--space-09) + var(--screen-inset)) 0;
  gap: var(--space-06);
  flex-shrink: 0;
  touch-action: pan-y;
  transition: width var(--transition-player-slide), scale var(--transition-modal-leave);
}

/* Behind an open modal or Lyrics the content steps back on the modal's own
   curve, and comes forward as it leaves; under the full player too
   (BrowserSourceViews). The column scales, not the scroller: the scroller's own
   edges would show, cutting the page short of the screen's bottom. It scales,
   with the player card, about the middle of what is on screen
   (measureRecedeOrigin sets the origin), so content from past the fold comes into
   view rather than an edge. `scale`, not `transform`: the card is a
   .source-motion part, whose rise animates its transform as Lyrics leave
   (utils/sourceMotion), and the two compose; the column takes the same
   property so the two move as one. none at rest, not a scale of 1: a scale
   makes the column the containing block of what is fixed in it. */
.audio-source-layout--receded > .content-container {
  scale: 0.94;
  transition: width var(--transition-player-slide), scale var(--transition-modal);
}

@media (prefers-reduced-motion: reduce) {
  .content-container,
  .audio-source-layout--receded > .content-container {
    transition: width var(--transition-player-slide);
  }
}

/* The page under the header, which the source swap rises (.source-motion,
   utils/sourceMotion): its scale has to shrink towards the top rather than the
   default centre. It is top-anchored and taller than the screen, so a centred
   origin pushes the top back down by half the overshoot while the translate
   pulls it up — the header rose 19px of the 32 it was given when the whole
   column was the part, and the leave read as a zoom-out about the middle
   instead of a departure upwards. AudioPlayerFull needs no such thing: its
   moving element is exactly the viewport, so its centre and the screen's are
   the same point. */
.content-container > .swap-stack {
  transform-origin: 50% 0;
}

.content-container.has-player {
  /* The column starts at the frame's padding; a row runs on to the screen's
     edge, under the player, which paints over it. */
  --content-bleed-start: var(--layout-gutter);
  --content-bleed-end: calc(var(--audio-player-wrapper-width) + var(--layout-gutter));
  /* Under the player a row recedes, from the column's edge, so a card there
     does not compete with it. Lengths, never a percentage: a mask would
     resolve one against the row's width. Toward the screen's edge, and with
     no player at all, a row stays solid. */
  --content-solid-end: var(--content-bleed-end);
  --content-fade-end: var(--space-09);
  width: calc(100% - var(--audio-player-wrapper-width));
}

/* Inner wrapper for content transition */
.content-inner {
  display: flex;
  flex-direction: column;
  min-height: 0;
  width: 100%;
}

/* Player wrapper: animates width to create space for player */
.player-wrapper {
  box-sizing: border-box;
  z-index: 1;
  width: 0;
  height: 100%;
  max-width: var(--audio-player-wrapper-width);
  padding-left: 0;
  padding-top: calc(var(--space-07) + var(--screen-inset));
  padding-bottom: calc(var(--space-07) + var(--screen-inset));
  opacity: 0;
  flex-shrink: 0;
  position: sticky;
  top: 0;
  transition:
    width var(--transition-player-slide),
    padding-left var(--transition-player-slide),
    opacity var(--transition-player-slide),
    scale var(--transition-modal-leave);
  pointer-events: none;
}

/* The player card beside the column recedes with it (.content-container),
   about the same point, so the two draw in as one page. */
.audio-source-layout--receded > .player-wrapper {
  scale: 0.94;
  transition:
    width var(--transition-player-slide),
    padding-left var(--transition-player-slide),
    opacity var(--transition-player-slide),
    scale var(--transition-modal);
}

@media (prefers-reduced-motion: reduce) {
  .player-wrapper,
  .audio-source-layout--receded > .player-wrapper {
    transition:
      width var(--transition-player-slide),
      padding-left var(--transition-player-slide),
      opacity var(--transition-player-slide);
  }
}

.player-wrapper.has-player {
  width: var(--audio-player-wrapper-width);
  max-width: var(--audio-player-wrapper-width);
  padding-left: var(--space-06); /* 32px spacing (animated with width) */
  opacity: 1;
  pointer-events: all;
}

/* A row bleeds on past the player to the screen's edge, through the frame's
   padding the player leaves bare: this strip takes the clicks there, so a
   card showing beside the player cannot be opened. */
@media not ((max-aspect-ratio: 4/3) and (max-width: 1023px)) {
  .player-wrapper.has-player::after {
    content: '';
    position: absolute;
    top: 0;
    bottom: 0;
    left: 100%;
    width: var(--layout-gutter);
  }
}

/* Back-to-top threshold marker — geometry only, never painted. */
.scroll-top-sentinel {
  position: absolute;
  top: 0;
  left: 0;
  width: 1px;
  height: 1px;
  pointer-events: none;
}

/* Anchor: fixed, so it neither scrolls nor takes a slot in the layout's flex
   row. It sits where the NavigationHeader rests, which is what the button
   stands in for once the header has scrolled away. The X offset tracks the
   content column on the curve .content-container uses for its width, so pill
   and content move together when the player opens or closes. */
.scroll-top-anchor {
  position: fixed;
  top: calc(var(--space-07) + var(--screen-inset));
  left: 50%;
  z-index: 3;
  transform: translateX(-50%);
  transition: transform var(--transition-player-slide);
  pointer-events: none;
}

.scroll-top-anchor.has-player {
  transform: translateX(calc(-50% - var(--audio-player-wrapper-width) / 2));
}

.scroll-top-button {
  pointer-events: auto;
}

/* Same entrance as Modal's close button: a snappy spring down from -24px with
   the opacity fading in on its own ease-out curve. The exit is that entrance
   reversed on the standard leave timing — Modal has no exit of its own there,
   its overlay takes the button with it. */
.scroll-top-enter-active {
  transition:
    transform var(--transition-spring-snappy),
    opacity 350ms var(--easeOutCubic);
}

.scroll-top-leave-active {
  transition:
    transform var(--transition-fast-leave),
    opacity var(--transition-fast-leave);
}

.scroll-top-enter-from,
.scroll-top-leave-to {
  opacity: 0;
  transform: translateY(-24px);
}

/* Mobile: full width content + fixed player (wrapper transparent) */
@media (max-aspect-ratio: 4/3) and (max-width: 1023px) {
  .audio-source-layout {
    padding: 0 var(--space-05);
  }

  .content-container,
  .content-container.has-player {
    --content-bleed-start: var(--space-05);
    --content-bleed-end: var(--space-05);
  }

  .content-container {
    width: 100%;
    max-width: none;
    padding-top: var(--top-line);
    padding-bottom: var(--space-08);
  }

  .content-container.has-player {
    width: 100%;
    margin-right: 0;
    padding-bottom: calc(v-bind(mobilePlayerPadding) + env(safe-area-inset-bottom, 0px));
  }

  .player-wrapper {
    display: contents;
    width: auto;
    opacity: 1;
  }

  .player-wrapper.has-player {
    width: auto;
    opacity: 1;
  }

  /* The content is full width here (the player is a fixed bottom bar), so there
     is no column to offset against — the pill stays centred in both states. */
  .scroll-top-anchor,
  .scroll-top-anchor.has-player {
    top: var(--top-line);
    transform: translateX(-50%);
  }
}

:deep(.navigation-header) {
  position: relative;
  z-index: 2;
  transition: padding var(--transition-fast), opacity var(--transition-in-out);
}
</style>
