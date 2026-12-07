<!-- PlayingBars.vue - Music playing: four rounded bars rising and falling about
     their middle. Each bar rides its own period, so the four never fall back
     into step and the motion reads as sound rather than as a loop. Drawn in
     currentColor in a `size` × `size` box, so it stands in for an icon of the
     same size (a track row's, a device's in the SourceBar). Milo-Mac draws the
     same four bars from the same table (PlayingBars in MiloMenuRows.swift).
     Nothing here follows the audio itself: what a device elsewhere plays never
     passes through Milō. -->
<template>
  <span ref="rootRef" class="playing-bars" :style="boxStyle" aria-hidden="true">
    <span v-for="bar in PLAYING_BARS" :key="bar.period" class="playing-bars-bar"
      :style="{ height: `${bar.rest * 100}%` }" />
  </span>
</template>

<script>
/**
 * Each bar: its period (ms), where it starts in it (a fraction), the two
 * heights it moves between, and the one it stands at when nothing moves it
 * (fractions of the box). Periods of 1–1.6 s, none a multiple of another,
 * keep the four out of step for well over a minute.
 */
export const PLAYING_BARS = [
  { period: 1300, phase: 0.0, low: 0.35, high: 0.85, rest: 0.6 },
  { period: 1010, phase: 0.4, low: 0.3, high: 1.0, rest: 1.0 },
  { period: 1570, phase: 0.15, low: 0.4, high: 0.75, rest: 0.45 },
  { period: 1160, phase: 0.65, low: 0.3, high: 0.9, rest: 0.8 },
];

// Stepped INDICATOR_HZ times a second rather than animated every frame, as
// TrackRow's indicator was: a CSS animation makes Chromium compose a frame per
// vsync for as long as it is on screen. Each bar holds a paused animation the
// browser evaluates on its own curve; the tick only moves its clock, so the
// component never re-renders for it. Ten steps a second read as a stutter on
// bars this small (seen on the kiosk, 2026-12-07); thirty read as motion, at
// half the frames a CSS animation would ask for. Not measured on the Pi yet.
const INDICATOR_HZ = 30;
</script>

<script setup>
import { computed, ref, watch, onUnmounted } from 'vue';
import { useTimer } from '@/composables/useTimer';

const props = defineProps({
  /** The box's side, in px: the bars' full height, and their row's width. */
  size: {
    type: Number,
    default: 16
  }
});

// Four bars of 5/32 of the box with gaps of 1/8 fill it edge to edge.
const boxStyle = computed(() => ({
  width: `${props.size}px`,
  height: `${props.size}px`,
  gap: `${props.size / 8}px`,
  '--bar-width': `${(props.size * 5) / 32}px`
}));

const timer = useTimer();
const rootRef = ref(null);
let running = null;

function stop() {
  if (!running) return;
  timer.clear(running.interval);
  running.animations.forEach((animation) => animation.cancel());
  running = null;
}

// Reduced motion asked for: the bars stand at their rest heights, still saying
// that something plays.
const reducedMotion = typeof window !== 'undefined'
  && window.matchMedia?.('(prefers-reduced-motion: reduce)').matches;

watch(rootRef, (el) => {
  stop();
  // No Web Animations (a test DOM): the bars stand at their rest heights.
  if (!el || typeof el.animate !== 'function' || reducedMotion) return;
  const start = performance.now();
  const animations = [...el.children].map((bar, i) => {
    const { period, low, high } = PLAYING_BARS[i];
    const animation = bar.animate(
      [
        { height: `${low * 100}%`, easing: 'ease-in-out' },
        { height: `${high * 100}%`, easing: 'ease-in-out' },
        { height: `${low * 100}%` }
      ],
      { duration: period, iterations: Infinity }
    );
    animation.pause();
    return animation;
  });
  const tick = () => {
    const elapsed = performance.now() - start;
    animations.forEach((animation, i) => {
      const { period, phase } = PLAYING_BARS[i];
      animation.currentTime = elapsed + phase * period;
    });
  };
  tick();
  running = { animations, interval: timer.setInterval(tick, 1000 / INDICATOR_HZ) };
}, { flush: 'post' });

onUnmounted(stop);
</script>

<style scoped>
.playing-bars {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
}

.playing-bars-bar {
  display: block;
  width: var(--bar-width);
  border-radius: calc(var(--bar-width) / 2);
  background: currentColor;
}
</style>
