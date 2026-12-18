<!-- frontend/src/components/ui/Modal.vue -->
<template>
  <div v-if="isVisible" ref="modalOverlay" class="modal-overlay"
    @pointerdown.capture="backdrop.onPointerdown" @click="backdrop.onClick">
    <div class="modal-wrapper">
      <div ref="closeButtonWrapper" class="close-btn-wrapper">
        <IconButton ref="closeButton" icon="close" variant="glass" size="large"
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
  getMaxHeight: () => {
    if (!modalOverlay.value) return Infinity;
    const style = getComputedStyle(modalOverlay.value);
    const paddingTop = parseFloat(style.paddingTop);
    const paddingBottom = parseFloat(style.paddingBottom);
    // Cosmetic breathing room at the viewport edge; no longer load-bearing for
    // scroll correctness (the scroller's explicit height keeps maxScroll exact).
    const bounceMargin = 24;
    return modalOverlay.value.clientHeight - paddingTop - paddingBottom - bounceMargin;
  }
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

const ANIMATION_TIMINGS = {
  // Opening delays
  overlayDelay: 0,
  containerDelay: 80,
  closeButtonDelay: 500,

  // Opening durations
  overlayDuration: 350,
  closeButtonDuration: 350,

  // Closing delays
  closeOverlayDelay: 0,
  closeContainerDelay: 0,
  closeButtonDelayOut: 0,

  // Closing durations
  closeOverlayDuration: 250,
  closeContainerDuration: 180,
  closeButtonDurationOut: 150
};

function close() {
  emit('close');
}

const backdrop = useBackdropDismiss(close);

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
  modalShell.value.style.transform = 'scale(0.95)';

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

  // Shell enter animation (scale via --transition-spring, opacity via ease-out).
  // Height is owned by the clip (its own CSS spring), never by the shell.
  const containerTimeout = timer.setTimeout(() => {
    if (!modalShell.value) return;
    modalShell.value.style.transition = 'transform var(--transition-spring-snappy), opacity 300ms var(--easeOutCubic)';
    modalShell.value.style.opacity = '1';
    modalShell.value.style.transform = 'scale(1)';
  }, ANIMATION_TIMINGS.containerDelay);
  animationTimeouts.push(containerTimeout);

  // Delayed close button animation (wrapper slides, button fades independently)
  const closeButtonTimeout = timer.setTimeout(() => {
    if (!closeButtonWrapper.value || !closeButton.value) return;
    closeButtonWrapper.value.style.transition = 'transform var(--transition-spring-snappy)';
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
    ANIMATION_TIMINGS.containerDelay + 860,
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
    modalShell.value.style.transition = `transform ${ANIMATION_TIMINGS.closeContainerDuration}ms var(--easeOutCubic), opacity ${ANIMATION_TIMINGS.closeContainerDuration}ms var(--easeOutCubic)`;
    modalShell.value.style.opacity = '0';
    modalShell.value.style.transform = 'scale(0.98)';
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
  padding:
    calc(var(--space-07) + var(--screen-inset))
    calc(var(--space-04) + var(--screen-inset))
    calc(var(--space-05) + var(--screen-inset));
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
  width: 100%;
  max-height: 100%;
  display: flex;
  flex-direction: column;
  opacity: 0;
  overflow: hidden;
}

/* Clip: carries the animated (spring) height and masks the scroller beneath it.
   May overshoot harmlessly — it only over-reveals/over-masks a few px. */
.modal-clip {
  flex: 0 0 auto;
  max-height: 100%;
  overflow: hidden;
  transition: height var(--transition-spring-light);
}

.close-btn-wrapper {
  position: absolute;
  top: 0;
  right: calc(-1 * var(--space-04) - 60px);
  transform: translateY(-24px);
  visibility: hidden;
}

.close-btn-wrapper.visible {
  transform: translateY(0);
  visibility: visible;
}

/* Scroller: the single scroll container. Its height is set explicitly in px
   (= final target, transition:none) so clientHeight is independent of the clip
   spring — that is what keeps maxScroll exact and scrollTop writes un-clamped.
   overflow-y is permanently auto; it is never toggled. */
.modal-scroller {
  overflow-y: auto;
  /* One pixel, so the clip keeps the half-pixel ring of the glass sections
     at its edges. */
  padding: 1px;
  display: flex;
  flex-direction: column;
  touch-action: pan-y;
  transition: none;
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

  .close-btn-wrapper {
    top: calc(-1 * var(--space-03) - 52px);
    left: 50%;
    right: auto;
    transform: translateX(-50%) translateY(-24px);
  }

  .close-btn-wrapper.visible {
    transform: translateX(-50%) translateY(0);
  }

  .modal-overlay {
    align-items: flex-start;
    padding: calc(76px + env(safe-area-inset-top, 0px) - min(env(safe-area-inset-top, 0px), var(--space-03))) var(--space-02) var(--space-02) var(--space-02);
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
    padding-top: calc(76px + env(safe-area-inset-top, 0px) - min(env(safe-area-inset-top, 0px), var(--space-03)) + min(env(safe-area-inset-top, 0px), var(--space-05-fixed)));
  }
}
</style>