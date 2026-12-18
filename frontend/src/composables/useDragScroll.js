// frontend/src/composables/useDragScroll.js
// A sideways scroller a mouse can drag, as a finger does. A touch, a pen and a
// trackpad already scroll it natively: only a mouse's primary button is taken.
//
// The row snaps (scroll-snap-type: x mandatory), and a mandatory snap answers
// every programmatic scroll with a snap — so the snap is lifted while the
// pointer holds the row, and on release the row glides to the card the drag
// was heading for (its speed carried a little past where it let go), then the
// snap is given back once that glide ends.
//
// A drag is not a click: once the pointer has moved past DRAG_THRESHOLD_PX,
// the click that follows the release is swallowed before a card hears it.
import { onMounted, onBeforeUnmount } from 'vue';
import { useTimer } from '@/composables/useTimer';

const DRAG_THRESHOLD_PX = 5;
// How far ahead of the release the drag's speed is projected to pick a card.
const MOMENTUM_MS = 200;
// Moves older than this say nothing about the speed at release.
const VELOCITY_WINDOW_MS = 100;
// The snap comes back after the glide even where `scrollend` never fires.
const SNAP_RESTORE_FALLBACK_MS = 800;

export function useDragScroll(elRef) {
  const timer = useTimer();
  let pointerId = null;
  let startX = 0;
  let startScroll = 0;
  let dragging = false;
  let suppressClick = false;
  let samples = [];
  let restoreHandle = null;

  const el = () => elRef.value;

  function liftSnap(row) {
    if (restoreHandle !== null) {
      timer.clear(restoreHandle);
      restoreHandle = null;
    }
    row.removeEventListener('scrollend', restoreSnap);
    row.style.scrollSnapType = 'none';
    row.style.scrollBehavior = 'auto';
  }

  function restoreSnap() {
    const row = el();
    if (restoreHandle !== null) {
      timer.clear(restoreHandle);
      restoreHandle = null;
    }
    if (!row) return;
    row.removeEventListener('scrollend', restoreSnap);
    row.style.scrollSnapType = '';
    row.style.scrollBehavior = '';
  }

  // The scroll positions the row snaps to: each child's start, measured
  // against the row's own scroll padding, within what the row can scroll.
  function snapTarget(row, projected) {
    const max = row.scrollWidth - row.clientWidth;
    const rowLeft = row.getBoundingClientRect().left;
    const padding = parseFloat(getComputedStyle(row).scrollPaddingLeft) || 0;
    let best = Math.min(Math.max(projected, 0), max);
    let bestDistance = Infinity;
    for (const child of row.children) {
      const position = Math.min(
        Math.max(row.scrollLeft + child.getBoundingClientRect().left - rowLeft - padding, 0),
        max,
      );
      const distance = Math.abs(position - projected);
      if (distance < bestDistance) {
        best = position;
        bestDistance = distance;
      }
    }
    return best;
  }

  function onPointerDown(event) {
    const row = el();
    if (!row || event.pointerType !== 'mouse' || event.button !== 0) return;
    if (row.scrollWidth <= row.clientWidth) return;
    pointerId = event.pointerId;
    startX = event.clientX;
    startScroll = row.scrollLeft;
    dragging = false;
    suppressClick = false;
    samples = [{ x: event.clientX, t: event.timeStamp }];
  }

  function onPointerMove(event) {
    const row = el();
    if (!row || event.pointerId !== pointerId) return;
    const dx = event.clientX - startX;
    if (!dragging) {
      if (Math.abs(dx) < DRAG_THRESHOLD_PX) return;
      dragging = true;
      suppressClick = true;
      liftSnap(row);
      row.setPointerCapture(pointerId);
      row.classList.add('drag-scrolling');
      window.getSelection()?.removeAllRanges();
    }
    row.scrollLeft = startScroll - dx;
    samples.push({ x: event.clientX, t: event.timeStamp });
    while (samples.length > 2 && event.timeStamp - samples[0].t > VELOCITY_WINDOW_MS) samples.shift();
  }

  function onPointerUp(event) {
    const row = el();
    if (!row || event.pointerId !== pointerId) return;
    pointerId = null;
    if (!dragging) return;
    dragging = false;
    row.classList.remove('drag-scrolling');
    if (row.hasPointerCapture(event.pointerId)) row.releasePointerCapture(event.pointerId);

    const first = samples[0];
    const last = samples[samples.length - 1];
    const elapsed = last.t - first.t;
    // Pixels of scroll per millisecond: a drag to the left scrolls forward.
    const velocity = elapsed > 0 && event.timeStamp - last.t < VELOCITY_WINDOW_MS
      ? -(last.x - first.x) / elapsed
      : 0;
    const target = snapTarget(row, row.scrollLeft + velocity * MOMENTUM_MS);
    if (Math.abs(target - row.scrollLeft) < 1) {
      restoreSnap();
      return;
    }
    row.addEventListener('scrollend', restoreSnap);
    restoreHandle = timer.setTimeout(restoreSnap, SNAP_RESTORE_FALLBACK_MS);
    row.scrollTo({ left: target, behavior: 'smooth' });
  }

  // The click a drag ends on reaches the row first (capture) and stops there.
  function onClickCapture(event) {
    if (!suppressClick) return;
    suppressClick = false;
    event.preventDefault();
    event.stopPropagation();
  }

  // An image or a link dragged by a mouse would start the browser's own drag
  // and drop, which takes the pointer away from the row.
  function onDragStart(event) {
    if (pointerId !== null) event.preventDefault();
  }

  onMounted(() => {
    const row = el();
    if (!row) return;
    row.addEventListener('pointerdown', onPointerDown);
    row.addEventListener('pointermove', onPointerMove);
    row.addEventListener('pointerup', onPointerUp);
    row.addEventListener('pointercancel', onPointerUp);
    row.addEventListener('click', onClickCapture, true);
    row.addEventListener('dragstart', onDragStart);
  });

  onBeforeUnmount(() => {
    const row = el();
    if (!row) return;
    row.removeEventListener('pointerdown', onPointerDown);
    row.removeEventListener('pointermove', onPointerMove);
    row.removeEventListener('pointerup', onPointerUp);
    row.removeEventListener('pointercancel', onPointerUp);
    row.removeEventListener('click', onClickCapture, true);
    row.removeEventListener('dragstart', onDragStart);
    row.removeEventListener('scrollend', restoreSnap);
  });
}
