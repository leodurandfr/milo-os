import { ref, onUnmounted } from 'vue';
import { useTimer } from '@/composables/useTimer';
import { markTouchRegion, holdScroll } from '@/utils/touchScroll';

// === Event coordinate helpers ===
// `??`, not `||`: 0 is a real coordinate (the screen's left or top edge), and a
// TouchEvent has no clientX/clientY of its own to fall back on.
export const getEventY = (e) => e.type.includes('touch') || e.pointerType === 'touch'
  ? (e.touches?.[0]?.clientY ?? e.changedTouches?.[0]?.clientY ?? e.clientY) : e.clientY;

export const getEventX = (e) => e.type.includes('touch') || e.pointerType === 'touch'
  ? (e.touches?.[0]?.clientX ?? e.changedTouches?.[0]?.clientX ?? e.clientX) : e.clientX;

/**
 * Dock drag/gesture composable — handles all pointer events for:
 * - Main dock show/hide via vertical swipe (velocity-adaptive threshold)
 * - Scroll-away: the page scrolled by hand under the open dock
 * - Additional-apps panel swipe-to-close
 * - Click-outside detection
 * - Gesture movement tracking (shared with volume hold)
 *
 * @param {Object} options
 * @param {import('vue').Ref<HTMLElement>} options.dragZone - drag zone template ref
 * @param {import('vue').Ref<HTMLElement>} options.dock - dock inner element ref
 * @param {import('vue').Ref<HTMLElement>} options.dockContainer - dock container ref (for click-outside)
 * @param {import('vue').Ref<HTMLElement>} options.additionalAppsContainer - additional apps scroller ref (the panel's inner list, which is what scrolls)
 * @param {import('vue').Ref<boolean>} options.isVisible - dock visibility (picks the swipe's direction)
 * @param {import('vue').Ref<boolean>} options.showAdditionalApps - additional panel visibility
 * @param {Function} options.onShow - called when swipe-up opens the dock
 * @param {Function} options.onHide - called when swipe-down closes the dock
 * @param {Function} options.onTapOutside - called on every click outside the dock and the overlays, whether the dock is open or not
 * @param {Function} options.onScrollAway - called when a hand scrolls the page under the open dock
 * @param {Function} options.onCloseAdditionalApps - called when additional panel swiped down
 * @param {Function} options.onVolumeHoldEnd - called when movement exceeds threshold, and on every pointerup
 * @param {Function} options.onHoldCancel - called on every pointercancel: the browser took the pointer, so the press is abandoned
 * @param {Function} options.onResetHideTimer - called after drag-end to restart auto-hide
 */
export function useDockDrag({
  dragZone,
  dock,
  dockContainer,
  additionalAppsContainer,
  isVisible,
  showAdditionalApps,
  onShow,
  onHide,
  onTapOutside,
  onScrollAway,
  onCloseAdditionalApps,
  onVolumeHoldEnd,
  onHoldCancel,
  onResetHideTimer,
}) {
  const MOVE_THRESHOLD = 10;
  // How far around the open dock a swipe down still closes it.
  const NEAR_DOCK_MARGIN_PX = 24;
  // How far a hand scrolls the page before the open dock gets out of the way —
  // under the swipe's own 30 px, so a pull started in the margin, which
  // scrolls the page as it goes, ends the same way whichever comes first.
  const SCROLL_AWAY_PX = 24;

  // Reactive state (used in template bindings)
  const isDragging = ref(false);
  const gestureHasMoved = ref(false);
  const gestureStartPosition = ref({ x: 0, y: 0 });
  const timer = useTimer();

  // Plain variables (not reactive — only used inside event handlers)
  let dragStartY = 0;
  let dragCurrentY = 0;
  let dragStartTime = 0;
  let dragActionTaken = false;
  let dragGraceTimeout = null;
  let startedInBand = false;
  // Set once a drag has acted, so the click a mouse sends at the end of it is
  // not read as a tap (with no source, a tap outside brings the dock back).
  // Cleared by the next gesture's start, never by a clock: a drag held past
  // any delay still ends in that click, and a touch swipe sends none at all.
  let suppressNextClick = false;

  // Additional-apps drag state
  let isDraggingAdditional = false;
  let additionalDragStartY = 0;
  let additionalGestureOriginY = 0;
  let additionalDragMoved = false;

  let unmarkBand = null;

  // === Gesture state ===
  const resetGestureState = () => {
    gestureHasMoved.value = false;
    gestureStartPosition.value = { x: 0, y: 0 };
  };

  // === Additional-apps drag ===
  const onAdditionalDragStart = (e) => {
    if (!showAdditionalApps.value) return;
    isDraggingAdditional = true;
    additionalDragMoved = false;
    additionalDragStartY = getEventY(e);
    additionalGestureOriginY = additionalDragStartY;
  };

  const setupAdditionalDragEvents = () => {
    const el = additionalAppsContainer.value;
    if (el) {
      el.addEventListener('mousedown', onAdditionalDragStart);
      el.addEventListener('touchstart', onAdditionalDragStart, { passive: false });
      // On the panel itself, not on document: only a touch starting in the
      // panel may have to cancel its scroll (see utils/touchScroll.js).
      el.addEventListener('touchmove', onAdditionalDragMove, { passive: false });
    }
  };

  const removeAdditionalDragEvents = () => {
    const el = additionalAppsContainer.value;
    if (el) {
      el.removeEventListener('mousedown', onAdditionalDragStart);
      el.removeEventListener('touchstart', onAdditionalDragStart);
      el.removeEventListener('touchmove', onAdditionalDragMove);
    }
  };

  // === Main drag handlers ===
  const onDragStart = (e) => {
    isDragging.value = true;
    dragStartY = getEventY(e);
    dragCurrentY = dragStartY;
    dragStartTime = Date.now();
    dragActionTaken = false;
    startedInBand = false;

    if (dragGraceTimeout) {
      timer.clear(dragGraceTimeout);
      dragGraceTimeout = null;
    }

    // Only reset gesture state if volume hold is not tracking a pointer
    // (volume hold sets gestureStartPosition on pointerdown)
    if (gestureStartPosition.value.x === 0 && gestureStartPosition.value.y === 0) {
      resetGestureState();
    }
  };

  // Did the gesture start inside the bottom drag band? The band's geometry is
  // defined in CSS (.swipe-reveal-band, responsive, shared with the Lyrics bar)
  // — we read its rect rather than duplicate the sizing here. The element stays
  // pointer-events:none, used only as a coordinate marker, so it never
  // intercepts taps.
  const pointInBand = (e) => {
    const zone = dragZone.value;
    if (!zone) return false;
    const rect = zone.getBoundingClientRect();
    const x = getEventX(e);
    const y = getEventY(e);
    return x >= rect.left && x <= rect.right && y >= rect.top && y <= rect.bottom;
  };

  // Is the gesture within reach of the open dock? Its box grown by
  // NEAR_DOCK_MARGIN_PX on the sides and above, and down to the bottom edge —
  // the gap the dock rides above (--dock-raise) is where a swipe down starts
  // most often, and nothing else answers a touch there.
  const pointNearDock = (e) => {
    const el = dock.value;
    if (!el) return false;
    const rect = el.getBoundingClientRect();
    const x = getEventX(e);
    const y = getEventY(e);
    return x >= rect.left - NEAR_DOCK_MARGIN_PX && x <= rect.right + NEAR_DOCK_MARGIN_PX
      && y >= rect.top - NEAR_DOCK_MARGIN_PX;
  };

  // === Scroll away ===
  // The page scrolled by a hand while the dock is open puts the dock away, as a
  // browser's toolbar does: the scroll is never held for it. Only a scroll that
  // follows a touch or a wheel outside the dock counts — a programmatic one
  // (a list brought into view, the player bar's carousel) is not the user's.
  // Measured per scroller, from where it stood at its first scroll event since
  // the hand came down.
  let scrollArmed = false;
  let scrollOrigins = new WeakMap();

  // Armed once per hand: a trackpad sends a stream of wheel events, and each
  // re-arming would move the origins along with the scroll. The next touch or
  // click disarms it first (onDocumentDragStart).
  const armScrollAway = (e) => {
    if (scrollArmed || !isVisible.value) return;
    if (dockContainer.value?.contains(e.target)) return;
    scrollArmed = true;
    scrollOrigins = new WeakMap();
  };

  const onPageScroll = (e) => {
    if (!scrollArmed || !isVisible.value) return;
    const el = e.target === document ? document.scrollingElement : e.target;
    if (!el || dockContainer.value?.contains(el)) return;
    const origin = scrollOrigins.get(el);
    if (!origin) {
      scrollOrigins.set(el, { top: el.scrollTop, left: el.scrollLeft });
      return;
    }
    const moved = Math.max(Math.abs(el.scrollTop - origin.top), Math.abs(el.scrollLeft - origin.left));
    if (moved >= SCROLL_AWAY_PX) {
      scrollArmed = false;
      onScrollAway();
    }
  };

  // Document-level gesture start. No preventDefault / stopPropagation, so a plain
  // tap flows through to whatever is underneath; only a touch starting in the
  // band (outside the dock itself) has its scroll held until the finger lifts
  // (holdScroll).
  const onDocumentDragStart = (e) => {
    suppressNextClick = false;
    scrollArmed = false;
    // Document-level detection sees through z-index stacking, so ignore gestures
    // over an open modal (z 5000, above the dock) — otherwise a swipe inside one
    // would open the dock behind it and hijack the modal's own scroll. Mirrors
    // the guard in onClickOutside. Lyrics is a full-screen slot (not a modal)
    // that repurposes the same swipe-up/down gesture for its own playback bar,
    // so it gets the same exclusion.
    if (e.target.closest('.modal-overlay, .modal-shell, .modal-scroller, .lyrics-view')) return;

    armScrollAway(e);

    if (isVisible.value) {
      // Dock open: a swipe down closes it from three places — the dock itself,
      // the band that opened it (so the gesture closes where it opened), and a
      // margin around the dock reaching down to the glass, where a thumb aiming
      // under the dock lands. Never from the overflow panel, which runs its
      // own gesture stream.
      if (e.target.closest('.additional-apps-panel')) return;
      const onDock = !!dock.value?.contains(e.target);
      const inBand = !onDock && pointInBand(e);
      if (onDock || inBand || pointNearDock(e)) {
        onDragStart(e);
        // The band holds the page still, as it does when it opens the dock;
        // the margin does not: it is the page's, and a scroll begun there
        // hides the dock anyway (onPageScroll).
        if (inBand) {
          startedInBand = true;
          if (e.type === 'touchstart') holdScroll();
        }
      }
      return;
    }
    // Dock hidden: only a gesture starting in the bottom band can open it, and
    // the page under the band holds still while it does.
    if (pointInBand(e)) {
      onDragStart(e);
      startedInBand = true;
      if (e.type === 'touchstart') holdScroll();
    }
  };

  const onAdditionalDragMove = (e) => {
    if (!isDraggingAdditional) return;
    const y = getEventY(e);
    if (Math.abs(y - additionalGestureOriginY) > 5 && !additionalDragMoved) {
      // The overflow panel uses its own gesture stream (it doesn't touch the
      // shared gestureHasMoved), so cancel any pending app-hold explicitly on
      // the first swipe to avoid a misfired close.
      onVolumeHoldEnd();
      additionalDragMoved = true;
    }
    // A panel holding more entries than the screen fits scrolls, and while it
    // does the browser owns the gesture — preventDefault here would freeze
    // it. Swipe-to-close is only what pulls down from the top, as on a bottom
    // sheet, so the close anchor follows the finger until the list is back at
    // its top: the distance travelled scrolling never counts as a pull-down.
    const el = additionalAppsContainer.value;
    if ((el && el.scrollTop > 0) || y < additionalDragStartY) {
      additionalDragStartY = y;
      return;
    }
    const deltaY = y - additionalDragStartY;
    if (deltaY <= 5) return;
    if (e.cancelable) e.preventDefault();
    if (deltaY >= 20) {
      onCloseAdditionalApps();
      isDraggingAdditional = false;
    }
  };

  const onDragMove = (e) => {
    // A touch on the overflow panel is followed by the panel's own listener.
    if (isDraggingAdditional) {
      if (e.type === 'mousemove') onAdditionalDragMove(e);
      return;
    }

    if (!isDragging.value) return;

    // A touch is held by holdScroll() from its touchstart.
    if (startedInBand && e.type === 'mousemove') e.preventDefault();

    const currentY = getEventY(e);
    const currentX = getEventX(e);

    // Check movement to cancel volume hold
    if (!gestureHasMoved.value) {
      const deltaX = Math.abs(currentX - gestureStartPosition.value.x);
      const deltaY = Math.abs(currentY - gestureStartPosition.value.y);

      if (deltaX > MOVE_THRESHOLD || deltaY > MOVE_THRESHOLD) {
        gestureHasMoved.value = true;
        onVolumeHoldEnd();
      }
    }

    // Velocity-adaptive drag threshold
    dragCurrentY = currentY;
    const deltaY = dragStartY - dragCurrentY;
    const dragDuration = Date.now() - dragStartTime;
    const velocity = Math.abs(deltaY) / Math.max(dragDuration, 1);

    let threshold = 30;
    if (velocity >= 0.5) {
      threshold = Math.max(20, 30 - (velocity * 10));
    }

    if (Math.abs(deltaY) >= threshold && !dragActionTaken) {
      dragActionTaken = true;

      suppressNextClick = true;

      if (deltaY > 0 && !isVisible.value) {
        onShow();
      } else if (deltaY < 0 && isVisible.value) {
        onHide();
      }

      dragGraceTimeout = timer.setTimeout(() => {
        isDragging.value = false;
        dragActionTaken = false;
        resetGestureState();
      }, 200);
    }
  };

  const onDragEnd = () => {
    if (isDraggingAdditional) {
      isDraggingAdditional = false;
      // Scrolling the overflow panel is interaction with the dock too: a list
      // long enough to need scrolling takes longer than the 10 s auto-hide,
      // which would collapse the dock under the finger.
      onResetHideTimer();
      return;
    }

    if (!dragActionTaken) {
      isDragging.value = false;
      resetGestureState();
    }

    onResetHideTimer();
  };

  const onDocumentClickCapture = (event) => {
    if (!suppressNextClick) return;
    suppressNextClick = false;
    event.preventDefault();
    event.stopPropagation();
  };

  // === Click-outside ===
  const onClickOutside = (event) => {
    if ((dockContainer.value && dockContainer.value.contains(event.target)) ||
      event.target.closest('.modal-overlay, .modal-shell, .modal-scroller, .lyrics-view')) {
      return;
    }
    onTapOutside();
  };

  // === Lifecycle ===
  const setupDragEvents = () => {
    // Gesture start is detected at the document level and gated by region
    // (bottom band when hidden, dock element when visible). The
    // .swipe-reveal-band element is pointer-events:none and captures nothing,
    // so taps fall through to the content beneath it.
    document.addEventListener('mousedown', onDocumentDragStart);
    document.addEventListener('touchstart', onDocumentDragStart, { passive: true });

    document.addEventListener('mousemove', onDragMove);
    document.addEventListener('mouseup', onDragEnd);
    // Passive: a non-passive touchmove on document makes every touch on the
    // page wait for the main thread before it may scroll. The one gesture that
    // must cancel the scroll, a swipe up from the band, marks the band instead.
    document.addEventListener('touchmove', onDragMove, { passive: true });
    if (dragZone.value) unmarkBand = markTouchRegion(dragZone.value);
    document.addEventListener('touchend', onDragEnd);
    document.addEventListener('wheel', armScrollAway, { passive: true });
    // Capture: a scroll event does not bubble, and the page's scrollers are
    // its elements as often as the document.
    document.addEventListener('scroll', onPageScroll, { capture: true, passive: true });
    document.addEventListener('click', onDocumentClickCapture, true);
    document.addEventListener('click', onClickOutside);
    document.addEventListener('pointerup', onVolumeHoldEnd);
    document.addEventListener('pointercancel', onHoldCancel);
  };

  const removeDragEvents = () => {
    removeAdditionalDragEvents();

    document.removeEventListener('mousedown', onDocumentDragStart);
    document.removeEventListener('touchstart', onDocumentDragStart);
    document.removeEventListener('mousemove', onDragMove);
    document.removeEventListener('mouseup', onDragEnd);
    document.removeEventListener('touchmove', onDragMove);
    document.removeEventListener('touchend', onDragEnd);
    document.removeEventListener('wheel', armScrollAway);
    document.removeEventListener('scroll', onPageScroll, { capture: true });
    document.removeEventListener('click', onDocumentClickCapture, true);
    document.removeEventListener('click', onClickOutside);
    document.removeEventListener('pointerup', onVolumeHoldEnd);
    document.removeEventListener('pointercancel', onHoldCancel);
    unmarkBand?.();
    unmarkBand = null;
  };

  const cleanup = () => {
    removeDragEvents();
    if (dragGraceTimeout) {
      timer.clear(dragGraceTimeout);
      dragGraceTimeout = null;
    }
    resetGestureState();
  };

  onUnmounted(cleanup);

  return {
    // Reactive state for template bindings
    isDragging,
    gestureHasMoved,
    gestureStartPosition,

    // Additional-apps drag state
    get additionalDragMoved() { return additionalDragMoved; },
    resetAdditionalDragMoved() { additionalDragMoved = false; },

    // Event coordinate helpers (shared with volume hold)
    getEventX,
    getEventY,

    // Gesture state
    resetGestureState,

    // Additional-apps drag lifecycle
    setupAdditionalDragEvents,
    removeAdditionalDragEvents,

    // Main lifecycle
    setupDragEvents,
    removeDragEvents,
    cleanup,
  };
}
