<!-- frontend/src/components/ui/Modal.vue -->
<template>
  <div v-if="isVisible" ref="modalOverlay" class="modal-overlay"
    @pointerdown.capture="backdrop.onPointerdown" @click="backdrop.onClick">
    <div ref="modalWrapper" class="modal-wrapper">
      <div ref="closeButtonWrapper" class="close-btn-wrapper">
        <IconButton ref="closeButton" icon="close" variant="glass-pane" size="large"
          :aria-label="t('common.close')" @click="close" />
      </div>

      <div ref="modalShell" class="modal-shell solid-scope">
        <!-- Clip carries the animated (spring) height; masks the scroller. -->
        <div ref="modalClip" class="modal-clip">
          <!-- Scroller has an explicit px height (= final target, never animated). -->
          <div ref="modalScroller" class="modal-scroller">
            <div ref="contentInner" class="modal-content-inner">
              <slot></slot>
            </div>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup>
import { ref, onMounted, onUnmounted, watch, nextTick, provide } from 'vue';
import IconButton from './IconButton.vue';
import { useAnimatedHeight } from '@/composables/useAnimatedHeight';
import { useTimer } from '@/composables/useTimer';
import { useBackdropDismiss } from '@/composables/useBackdropDismiss';
import { useI18n } from '@/services/i18n';
import { useModalPresence } from '@/composables/useModalPresence';
import { useScreenInset } from '@/composables/useScreenInset';

const props = defineProps({
  isOpen: {
    type: Boolean,
    required: true
  }
});

const emit = defineEmits(['close']);

const { t } = useI18n();

const modalShell = ref(null);
const modalClip = ref(null);
const modalScroller = ref(null);
const modalOverlay = ref(null);
const closeButton = ref(null);
const closeButtonWrapper = ref(null);
const contentInner = ref(null);
const modalWrapper = ref(null);

// Animated height: observe contentInner, write clip + scroller through one writer.
const { setTargetHeight, resetFirstResize, endFirstResize, requestHeightDelta, springClipDelta } = useAnimatedHeight(contentInner, {
  clipRef: modalClip,
  scrollerRef: modalScroller,
  threshold: 2,
  skipFirstResize: true,
  getExtraHeight: () => {
    if (!modalScroller.value) return 0;
    const style = getComputedStyle(modalScroller.value);
    return parseFloat(style.paddingTop) + parseFloat(style.paddingBottom);
  },
  // The clip reaches the screen's edges (its negative margins), so a long
  // content scrolls out of sight at the top and bottom of the screen rather
  // than being cut at the modal's: it may be as tall as the overlay itself,
  // the overlay's padding becoming the scroller's (getExtraHeight).
  getMaxHeight: () => (modalOverlay.value ? modalOverlay.value.clientHeight : Infinity)
});

const isVisible = ref(false);
const isAnimating = ref(false);

// The bezel inset moves the overlay's padding, which getMaxHeight reads, but
// resizes no content: nothing else would clamp the shell again while the inset
// is set from the Screen settings, inside this very modal.
const { insetPx } = useScreenInset();
watch(insetPx, () => {
  if (isVisible.value) setTargetHeight();
});

// Nor does the screen's own size: the clip may be as tall as the overlay
// (getMaxHeight), so a window resized or a phone turned or its browser bar
// folding away must clamp it again, or the modal keeps the old screen's
// height. The first callback, on observe, finds the height already set.
let overlayResize = null;
watch(modalOverlay, (el) => {
  overlayResize?.disconnect();
  overlayResize = null;
  if (!el) return;
  let first = true;
  overlayResize = new ResizeObserver(() => {
    if (first) { first = false; return; }
    // Immediate: the clip follows the screen, it does not spring to it.
    setTargetHeight(null, { immediate: true });
  });
  overlayResize.observe(el);
});

// The scroller is the single scroll container + the scrollElRef for navigation.
provide('modalContentRef', modalScroller);

// A header drawn in a modal takes the modal's look (NavigationHeader).
provide('inModal', true);

// AddToPlaylist's create form pre-announces its intra-view height change
// through this so the clip springs in lock-step.
provide('modalRequestHeightDelta', requestHeightDelta);

// Collapse (every ToggleSection), multiroom zones and the Network card's WiFi row, expand AND collapse: the item animates its own height 0 ↔ full on the
// same curve as the clip, so both stay equal at every frame while this keeps the
// scroller matched to the live reflow. One mechanism for both directions; the curve is
// the caller's (it springs on expand, and passes a monotone one for the collapse, which
// lands on 0 where a spring's overshoot cannot exist — see MultiroomItem).
provide('modalSpringHeightDelta', springClipDelta);

// contentInner ref so children can measure exact height deltas.
provide('modalContentInnerRef', contentInner);

// Navigation height writer for useViewTransition: measures the live stacked
// content, writes scroller height + reflow, runs the scrollTop restore (beforeClip),
// then springs the clip — the mandated order height → reflow → scrollTop → clip.
provide('modalSetNavHeight', (beforeClip) => setTargetHeight(null, { beforeClip }));

// Variables to cancel ongoing timeouts
const timer = useTimer();
let animationTimeouts = [];
let inactivityTimer = null;

// A tap inside the modal means the next height change is user-driven, not late-settling
// content, so it ends the open-height snap window — the hook for controls that only
// reflow the content (multiroom toggle) instead of pre-announcing a delta.
let releaseSnapWindow = null;

function armSnapWindowRelease() {
  disarmSnapWindowRelease();
  if (!modalOverlay.value) return;
  releaseSnapWindow = () => {
    endFirstResize();
    disarmSnapWindowRelease();
  };
  // Capture: fires even if a control stops propagation on its own pointerdown.
  modalOverlay.value.addEventListener('pointerdown', releaseSnapWindow, { capture: true, passive: true });
}

function disarmSnapWindowRelease() {
  if (!releaseSnapWindow) return;
  modalOverlay.value?.removeEventListener('pointerdown', releaseSnapWindow, { capture: true });
  releaseSnapWindow = null;
}

function clearAllTimeouts() {
  animationTimeouts.forEach(timeout => timer.clear(timeout));
  animationTimeouts = [];
}

function clearInactivityTimer() {
  if (inactivityTimer) {
    timer.clear(inactivityTimer);
    inactivityTimer = null;
  }
}

function resetInactivityTimer() {
  clearInactivityTimer();

  // Start a new 120-second timer
  inactivityTimer = timer.setTimeout(() => {
    close();
  }, 120000); // 120 seconds before auto-close
}

// The page and the modal are never both seen for long: the veil covers the
// page quickly, before the modal has faded in, and on the way out the modal
// fades first, before the veil lets the page through again. Only the motion
// (the modal rising, the page stepping back) keeps its long curve.
const ANIMATION_TIMINGS = {
  // Opening delays
  overlayDelay: 0,
  containerDelay: 60,
  closeButtonDelay: 160,

  // Opening durations
  overlayDuration: 220,
  // --transition-modal, which the shell and the close button move on.
  containerDuration: 600,
  containerFadeDuration: 240,
  closeButtonDuration: 300,

  // Closing delays
  closeOverlayDelay: 100,
  closeContainerDelay: 0,
  closeButtonDelayOut: 0,

  // Closing durations
  closeOverlayDuration: 220,
  // --transition-modal-leave.
  closeContainerDuration: 320,
  closeContainerFadeDuration: 140,
  closeButtonDurationOut: 140
};

function close() {
  emit('close');
}

// The veil shows through the modal's own boxes too — the room above, below
// and beside its sections, which no shell covers any more.
const backdrop = useBackdropDismiss(close, (event) => [
  modalOverlay.value, modalWrapper.value, modalShell.value, modalClip.value,
  modalScroller.value, contentInner.value
].includes(event.target));

// === ANIMATIONS ===
async function openModal() {
  clearAllTimeouts();
  resetFirstResize(); // Reset animated height to skip first animation

  isAnimating.value = true;
  isVisible.value = true;

  await nextTick();

  if (!modalShell.value || !modalOverlay.value || !closeButtonWrapper.value) return;

  // Initial overlay state (invisible)
  modalOverlay.value.style.transition = 'none';
  modalOverlay.value.style.opacity = '0';

  // Initial shell state (invisible and scaled down)
  modalShell.value.style.transition = 'none';
  modalShell.value.style.opacity = '0';
  modalShell.value.style.transform = 'translateY(12px) scale(0.98)';

  // Initial close button state (invisible and higher position)
  closeButtonWrapper.value.style.transition = 'none';
  closeButtonWrapper.value.classList.remove('visible');
  closeButton.value.$el.style.transition = 'none';
  closeButton.value.$el.style.opacity = '0';

  // Force reflow
  modalShell.value.offsetHeight;

  armSnapWindowRelease();

  // Overlay enter animation (immediate)
  const overlayTimeout = timer.setTimeout(() => {
    if (!modalOverlay.value) return;
    modalOverlay.value.style.transition = `opacity ${ANIMATION_TIMINGS.overlayDuration}ms var(--easeOutCubic)`;
    modalOverlay.value.style.opacity = '1';
  }, ANIMATION_TIMINGS.overlayDelay);
  animationTimeouts.push(overlayTimeout);

  // Shell enter animation: rises and grows into place on the sheet curve,
  // fading in over most of it. Height is owned by the clip (its own CSS
  // spring), never by the shell.
  const containerTimeout = timer.setTimeout(() => {
    if (!modalShell.value) return;
    modalShell.value.style.transition = `transform var(--transition-modal), opacity ${ANIMATION_TIMINGS.containerFadeDuration}ms var(--easeOutCubic)`;
    modalShell.value.style.opacity = '1';
    modalShell.value.style.transform = 'none';
  }, ANIMATION_TIMINGS.containerDelay);
  animationTimeouts.push(containerTimeout);

  // Delayed close button animation (wrapper slides, button fades independently)
  const closeButtonTimeout = timer.setTimeout(() => {
    if (!closeButtonWrapper.value || !closeButton.value) return;
    closeButtonWrapper.value.style.transition = 'transform var(--transition-modal)';
    closeButtonWrapper.value.classList.add('visible');
    // Inline, this replaces .interactive-press's transition, so it carries the
    // press curve too — without it the tap scale snaps instead of easing.
    closeButton.value.$el.style.transition = `var(--transition-press), opacity ${ANIMATION_TIMINGS.closeButtonDuration}ms var(--easeOutCubic)`;
    closeButton.value.$el.style.opacity = '1';
  }, ANIMATION_TIMINGS.closeButtonDelay);
  animationTimeouts.push(closeButtonTimeout);

  // Wait for the end of the animation
  const totalDuration = Math.max(
    ANIMATION_TIMINGS.closeButtonDelay + ANIMATION_TIMINGS.closeButtonDuration,
    ANIMATION_TIMINGS.containerDelay + ANIMATION_TIMINGS.containerDuration,
    ANIMATION_TIMINGS.overlayDelay + ANIMATION_TIMINGS.overlayDuration
  );

  const finalTimeout = timer.setTimeout(() => {
    isAnimating.value = false;
    endFirstResize();
    disarmSnapWindowRelease();
    // Add activity listeners and start the inactivity timer
    addActivityListeners();
    resetInactivityTimer();
  }, totalDuration);
  animationTimeouts.push(finalTimeout);
}

async function closeModal() {
  clearAllTimeouts();
  clearInactivityTimer();
  removeActivityListeners();
  disarmSnapWindowRelease();

  isAnimating.value = true;

  if (!modalShell.value || !modalOverlay.value || !closeButtonWrapper.value) return;

  // Exit animation with ease-out for closing
  const overlayCloseTimeout = timer.setTimeout(() => {
    if (!modalOverlay.value) return;
    modalOverlay.value.style.transition = `opacity ${ANIMATION_TIMINGS.closeOverlayDuration}ms var(--easeOutCubic)`;
    modalOverlay.value.style.opacity = '0';
  }, ANIMATION_TIMINGS.closeOverlayDelay);
  animationTimeouts.push(overlayCloseTimeout);

  const containerCloseTimeout = timer.setTimeout(() => {
    if (!modalShell.value) return;
    modalShell.value.style.transition = `transform var(--transition-modal-leave), opacity ${ANIMATION_TIMINGS.closeContainerFadeDuration}ms var(--easeOutCubic)`;
    modalShell.value.style.opacity = '0';
    modalShell.value.style.transform = 'translateY(8px) scale(0.98)';
  }, ANIMATION_TIMINGS.closeContainerDelay);
  animationTimeouts.push(containerCloseTimeout);

  const closeButtonCloseTimeout = timer.setTimeout(() => {
    if (!closeButtonWrapper.value) return;
    closeButtonWrapper.value.style.transition = 'none';
    closeButtonWrapper.value.classList.remove('visible');
  }, ANIMATION_TIMINGS.closeButtonDelayOut);
  animationTimeouts.push(closeButtonCloseTimeout);

  // Wait for the end of the animation
  const totalCloseDuration = Math.max(
    ANIMATION_TIMINGS.closeOverlayDelay + ANIMATION_TIMINGS.closeOverlayDuration,
    ANIMATION_TIMINGS.closeContainerDelay + ANIMATION_TIMINGS.closeContainerDuration,
    ANIMATION_TIMINGS.closeButtonDelayOut + ANIMATION_TIMINGS.closeButtonDurationOut
  );

  const finalCloseTimeout = timer.setTimeout(() => {
    isVisible.value = false;
    isAnimating.value = false;
  }, totalCloseDuration);
  animationTimeouts.push(finalCloseTimeout);
}

// User activity handler (throttled - auto-close is 120s so 1s granularity is plenty)
let lastModalActivity = 0;
const MODAL_ACTIVITY_THROTTLE_MS = 1000;

function handleUserActivity() {
  const now = Date.now();
  if (now - lastModalActivity < MODAL_ACTIVITY_THROTTLE_MS) return;
  lastModalActivity = now;
  resetInactivityTimer();
}

// Escape handling
function handleKeydown(event) {
  if (event.key === 'Escape' && props.isOpen) {
    close();
  }
}

// Block body scroll when modal is open. `holdsScrollLock` says whether this
// instance set it, so an unmount clears only its own lock, never an open one's.
let holdsScrollLock = false;
function toggleBodyScroll(isOpen) {
  holdsScrollLock = isOpen;
  if (isOpen) {
    document.body.style.overflow = 'hidden';
  } else {
    document.body.style.overflow = '';
  }
}

// What counts as activity is heard on the whole document, not on the veil: the
// virtual keyboard (App-level, above every modal) and a Dropdown's menu
// (teleported to <body>) both sit outside it, and a phone's own keyboard types
// without a pointer at all. While a modal is open, the veil covers everything
// else, so whatever the document hears is someone using this modal: a key, a
// tap on the virtual keyboard, a character input.
const ACTIVITY_EVENTS = ['pointerdown', 'wheel', 'touchstart', 'keydown', 'input'];

function addActivityListeners() {
  ACTIVITY_EVENTS.forEach((type) =>
    document.addEventListener(type, handleUserActivity, { capture: true, passive: true }));
}

function removeActivityListeners() {
  ACTIVITY_EVENTS.forEach((type) =>
    document.removeEventListener(type, handleUserActivity, { capture: true }));
}

const presence = useModalPresence();

// Immediate: a Modal can be mounted already open — a picker whose store kept
// its track while the source view was unmounted and mounted again — and would
// otherwise stay invisible until isOpen went false and back.
watch(() => props.isOpen, async (newValue, oldValue) => {
  // Mounted closed: there is nothing to close, and the page's scroll lock, if
  // any, is another modal's.
  if (!newValue && oldValue === undefined) return;
  presence.setOpen(newValue);
  if (newValue) {
    toggleBodyScroll(true);
    await openModal();
  } else {
    await closeModal();
    toggleBodyScroll(false);
  }
}, { immediate: true });

onMounted(() => {
  document.addEventListener('keydown', handleKeydown, { passive: true });
});

onUnmounted(() => {
  overlayResize?.disconnect();
  document.removeEventListener('keydown', handleKeydown);
  if (holdsScrollLock) toggleBodyScroll(false);
  // Pending animation timeouts and the inactivity timer are auto-cleared by useTimer.
  removeActivityListeners();
  disarmSnapWindowRelease();
});
</script>

<style scoped>
::-webkit-scrollbar {
  display: none;
}

.modal-overlay {
  position: fixed;
  top: 0;
  left: 0;
  right: 0;
  bottom: 0;
  background: var(--color-overlay-deep);
  backdrop-filter: blur(var(--blur-04));
  -webkit-backdrop-filter: blur(var(--blur-04));
  display: flex;
  align-items: flex-start;
  justify-content: center;
  z-index: 5000;
  /* Named, because the clip reaches past them to the screen's edges and the
     scroller takes them back as its own padding. */
  --modal-pad-top: calc(var(--space-07) + var(--screen-inset));
  /* As much room below the last pane, once scrolled to the end, as above
     the first: the same value, so the two stay equal on every screen. */
  --modal-pad-bottom: var(--modal-pad-top);
  /* Room for the panes' half-pixel ring (.glass-pane, which has no drop),
     which the scroller would otherwise cut at its sides and end. */
  --modal-bleed: 1px;
  padding:
    var(--modal-pad-top)
    calc(var(--space-04) + var(--screen-inset))
    var(--modal-pad-bottom);
  opacity: 0;
  /* Every glass inside (a section, the close button) would blur
     only this veil and paint it twice: in Chromium, light theme, the close
     button read 160/255 with its own blur and 179 without. */
  --glass-backdrop: none;
}

.modal-wrapper {
  position: relative;
  width: 100%;
  max-width: 768px;
  max-height: 100%;
}

/* Shell: no material of its own — the header and the sections laid in it are
   each glass (useModalGlass), over the deep veil; it is the opaque scope of
   what lies between them, and carries the open/close scale+opacity. Does NOT
   scroll and does NOT carry the animated height — it wraps the clip and
   tracks its height. */
.modal-shell {
  position: relative;
  /* Its content's layers (the settings' raised header) stay among
     themselves, under the close button, now that the shell rests with no
     transform to contain them. */
  isolation: isolate;
  width: 100%;
  display: flex;
  flex-direction: column;
  opacity: 0;
}

/* Clip: carries the animated (spring) height and masks the scroller beneath it.
   May overshoot harmlessly — it only over-reveals/over-masks a few px.
   It reaches past the shell to the screen's top and bottom edges, so what
   scrolls is cut there, not at the modal's first and last section. */
.modal-clip {
  flex: 0 0 auto;
  margin: calc(-1 * var(--modal-pad-top)) calc(-1 * var(--modal-bleed)) calc(-1 * var(--modal-pad-bottom));
  overflow: hidden;
  transition: height var(--transition-spring-light);
}

.close-btn-wrapper {
  position: absolute;
  /* Above the clip, which now covers the room it sits in on mobile. */
  z-index: 1;
  /* Centered on the header beside it: the header's top (the scroller's
     extra pixel) and its height (NavigationHeader's min-height). */
  top: 1px;
  height: 72px;
  display: flex;
  align-items: center;
  right: calc(-1 * var(--space-04) - 60px);
  transform: translateY(-12px);
  visibility: hidden;
}

.close-btn-wrapper.visible {
  transform: none;
  visibility: visible;
}

/* Scroller: the single scroll container. Its height is set explicitly in px
   (= final target, transition:none) so clientHeight is independent of the clip
   spring — that is what keeps maxScroll exact and scrollTop writes un-clamped.
   overflow-y is permanently auto; it is never toggled. */
.modal-scroller {
  overflow-y: auto;
  /* The overlay's padding, given back where the clip reached past it, and
     the bleed at the sides and the end, so the panes' ring is drawn whole
     rather than cut by the scroller. */
  padding:
    calc(var(--modal-pad-top) + 1px)
    var(--modal-bleed)
    calc(var(--modal-pad-bottom) + var(--modal-bleed));
  display: flex;
  flex-direction: column;
  touch-action: pan-y;
  transition: none;
  /* Scrolled on the compositor. Left to itself, Chromium kept this scroller
     on the main thread (a transparent scroller, for its text's subpixel
     antialiasing) and repainted the page at every frame of a scroll, the
     panes' rims and all. Measured on the kiosk, a wheel gesture down a long
     settings page: Updates lost 36-43 frames of ~92, Multiroom 16-21 of ~64,
     Web radio 7-13 of ~81, Display 5-7 of ~86 — and none on any of them
     since. */
  will-change: scroll-position;
}

.modal-content-inner {
  display: flex;
  flex-direction: column;
}

/* Responsive */
@media (max-aspect-ratio: 4/3) and (max-width: 1023px) {
  ::-webkit-scrollbar {
    display: none;
  }

  /* Here it floats over the content, which scrolls up under it: centered by
     a full-width row, which lets taps through beside the button. */
  .close-btn-wrapper {
    top: calc(-1 * var(--space-03) - 52px);
    height: auto;
    left: 0;
    right: 0;
    justify-content: center;
    pointer-events: none;
  }

  .close-btn-wrapper > * {
    pointer-events: auto;
  }

  /* Mostly covering, in the tone a pane takes on the veil, over a blur of
     what scrolls under it (--color-pane-float says why both). */
  .close-btn-wrapper {
    --pane-backdrop: blur(var(--blur-03));
  }

  .close-btn-wrapper .glass-pane {
    background: var(--color-pane-float);
  }

  .close-btn-wrapper.visible {
    transform: none;
  }

  .modal-overlay {
    align-items: flex-start;
    --modal-pad-top: calc(76px + env(safe-area-inset-top, 0px) - min(env(safe-area-inset-top, 0px), var(--space-03)));
    /* Not the top's: that one makes room for the close button floating over
       it, which the bottom has none of. Scrolled to the end, the last pane
       stops just above the home indicator rather than a whole button's height
       of empty veil higher. */
    --modal-pad-bottom: calc(var(--space-04) + env(safe-area-inset-bottom, 0px));
    padding: var(--modal-pad-top) var(--space-02) var(--modal-pad-bottom) var(--space-02);
  }

  .modal-wrapper {
    max-width: none;
  }

}

/* A home-screen web app on iOS draws under the status bar, where iOS blurs
   its scroll edge: the close button starts below it, as the top line does
   (design-system.css). The min() leaves a web app with no status bar inset
   (Android) where it was. LyricsView's close button follows. */
@media (max-aspect-ratio: 4/3) and (max-width: 1023px) and (display-mode: standalone) {
  .modal-overlay {
    --modal-pad-top: calc(76px + env(safe-area-inset-top, 0px) - min(env(safe-area-inset-top, 0px), var(--space-03)) + min(env(safe-area-inset-top, 0px), var(--space-05-fixed)));
  }
}
</style>