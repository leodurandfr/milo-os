// frontend/src/composables/usePullToDismiss.js
// The touch screen's pull down on a full-screen view. With `slide` (the phone)
// the view follows the finger down from its first pixel, and on release either
// slides out of the screen (onDismiss) or springs back. Without it (the kiosk)
// nothing follows the finger: the move is taken as a swipe the moment it is
// confirmed downward (LOCK_PX), and the view drops at once — down by DROP_PX
// while it fades out (`dropping`), on a curve that starts fast — then
// onDismiss. Waiting for a longer move read as a gesture not answered.
import { computed, ref } from 'vue';
import { useTimer } from '@/composables/useTimer';

const LOCK_PX = 10;
const DISMISS_FRACTION = 0.25;
const FLICK_PX = 40;
const FLICK_PX_PER_MS = 0.5;
const SETTLE_MS = 300;
const DROP_PX = 96;
const DROP_MS = 220;
// A browser still fires a click after a drag that ended on a button.
const CLICK_GUARD_MS = 400;

/**
 * What a released pull does: past a quarter of the view, or a quick flick
 * past FLICK_PX, it dismisses; anything else springs back.
 *
 * @param {{ dy: number, durationMs: number, height: number }} pull
 * @returns {'dismiss' | 'cancel'}
 */
export function pullOutcome({ dy, durationMs, height }) {
  if (dy <= 0) return 'cancel';
  if (dy > height * DISMISS_FRACTION) return 'dismiss';
  if (dy > FLICK_PX && dy / Math.max(durationMs, 1) > FLICK_PX_PER_MS) return 'dismiss';
  return 'cancel';
}

/**
 * @param {{
 *   enabled: import('vue').Ref<boolean>,
 *   slide?: import('vue').Ref<boolean>,
 *   onDismiss: () => void
 * }} options
 */
export function usePullToDismiss({ enabled, slide = ref(true), onDismiss }) {
  const timer = useTimer();
  const offset = ref(0);
  const dragging = ref(false);
  const settling = ref(false);
  const height = ref(1);
  const dropping = ref(false);

  let tracking = false;
  let startX = 0;
  let startY = 0;
  let startTime = 0;
  let endedAt = 0;
  // Read once per touch, so a layout change mid-gesture cannot split it.
  let sliding = true;

  function onTouchStart(e) {
    if (!enabled.value || settling.value || dropping.value || e.defaultPrevented) return;
    const touch = e.touches[0];
    startX = touch.clientX;
    startY = touch.clientY;
    startTime = Date.now();
    height.value = e.currentTarget.offsetHeight || 1;
    sliding = slide.value;
    tracking = true;
  }

  function onTouchMove(e) {
    if (!tracking) return;
    const touch = e.touches[0];
    const dx = touch.clientX - startX;
    const dy = touch.clientY - startY;
    if (!dragging.value) {
      if (dy > LOCK_PX && dy > Math.abs(dx)) {
        if (!sliding) {
          // The swipe is the whole gesture: the rest of this touch is
          // ignored, and the click it may end on too.
          if (e.cancelable) e.preventDefault();
          tracking = false;
          endedAt = Date.now();
          drop();
          return;
        }
        dragging.value = true;
      } else {
        if (Math.abs(dx) > LOCK_PX || dy < -LOCK_PX) tracking = false;
        return;
      }
    }
    if (e.cancelable) e.preventDefault();
    offset.value = Math.max(0, dy);
  }

  function onTouchEnd(e) {
    if (!tracking) return;
    tracking = false;
    if (!dragging.value) return;
    dragging.value = false;
    endedAt = Date.now();
    const touch = e.changedTouches[0];
    const outcome = pullOutcome({
      dy: touch ? touch.clientY - startY : offset.value,
      durationMs: endedAt - startTime,
      height: height.value
    });
    settling.value = true;
    offset.value = outcome === 'dismiss' ? height.value : 0;
    timer.setTimeout(() => {
      // A dismissed view stays where it slid to: it leaves from off-screen.
      if (outcome === 'dismiss') {
        onDismiss();
        return;
      }
      settling.value = false;
    }, SETTLE_MS);
  }

  // Down and out, then the dismissal — once only.
  function drop() {
    if (dropping.value || !enabled.value) return;
    dropping.value = true;
    offset.value = DROP_PX;
    // Left faded where it went: the leave that follows has nothing to show.
    timer.setTimeout(onDismiss, DROP_MS);
  }

  function onClickCapture(e) {
    if (Date.now() - endedAt < CLICK_GUARD_MS) {
      e.stopPropagation();
      e.preventDefault();
    }
  }

  return {
    offset,
    // A dropping view uncovers what is under it whole, however little it moved.
    progress: computed(() => (dropping.value ? 1 : Math.min(1, offset.value / height.value))),
    dropping,
    active: computed(() => dragging.value || settling.value || dropping.value),
    timing: computed(() => {
      if (dropping.value) return `${DROP_MS}ms var(--easeOutCubic)`;
      return settling.value ? `${SETTLE_MS}ms var(--easeInOutCubic)` : null;
    }),
    onTouchStart,
    onTouchMove,
    onTouchEnd,
    onClickCapture
  };
}
