// frontend/src/composables/useSourcePlaybackVisibility.js
// Playback state detection + player visibility for audio source components.
//
// Visibility follows whether the source has something to show, which the
// backend publishes: a source that stops with something to resume keeps its
// identity in its details and its resume point (the station a press would
// re-tune, the episode and the second it stopped at, the saved queue). So the
// pane stays up on a stop and goes down on an ending.
//
// It also goes down once the auto-stop delay has passed, paused or stopped
// (`resume.idle`): what was playing can still be resumed, by a remote or an
// app, but the screen no longer keeps a player for it until something plays.
// The backend says it rather than a timer here, so a page opened or reloaded
// later does not bring the pane back.
//
// It used to hide on the READY transition, which forced each source to keep a
// sticky copy of what it had just lost: displayStation in RadioSource.vue for
// `auto_stop_delay`, displayEpisode and displayTrack in their stores for the
// length of a fade. Three copies of one fact, on three lifetimes, none of them
// the published state — and none surviving a reload. The state carries it now.
//
// A pause alone never hides the pane: this is keyed on neither the phase nor a
// timer.
//
// What the three copies DID legitimately buy is the leave animation: the pane
// takes time to go, and binding it straight to the live value blanks its
// artwork and title mid-fade on the endings that publish nothing — an episode
// played out, a queue finished, a source switched away. So the latch stays, in
// one place instead of three, and is released by the player's own
// `@after-hide` rather than by a 600 ms guess at how long its transition runs.
import { ref, computed, watch } from 'vue';
import { useUnifiedAudioStore } from '@/stores/unifiedAudioStore';
import { useLoadingIndicator } from '@/composables/useLoadingIndicator';

/**
 * @param {string} source - Audio source identifier (e.g. 'radio', 'podcast')
 * @param {Object} options
 * @param {Function} options.content - Getter for what this source would draw
 *   right now, or a falsy value when it has nothing. Lives in the caller
 *   because only it knows what that is — the station, the episode, the queue
 *   entry — and each already reads its own store for the rest.
 */
export function useSourcePlaybackVisibility(source, { content }) {
  const unifiedStore = useUnifiedAudioStore();
  const shouldShowPlayer = ref(false);
  const displayed = ref(null);

  const phase = computed(() => {
    if (unifiedStore.systemState.source !== source) return null;
    return unifiedStore.systemState.session?.phase ?? null;
  });

  const isPlaying = computed(() => phase.value === 'playing');
  // The spinner, not the phase: held back so a track change never flashes it.
  const isBuffering = useLoadingIndicator(phase);

  // What the pane draws now: nothing once what it would resume is put away.
  const current = () => {
    const { session, resume } = unifiedStore.systemState;
    return !session && resume?.idle ? null : content();
  };

  const hasSomethingToShow = computed(() => {
    if (unifiedStore.systemState.source !== source) return false;
    return !!current();
  });

  // Latched: takes every new value, drops none until the pane has finished
  // leaving. `onAfterHide` is what empties it.
  watch(
    current,
    (value) => {
      if (value) displayed.value = value;
    },
    { immediate: true }
  );

  // A source opened with something to draw already (a station, an episode, a
  // paused track) has its pane from its first render: it comes in with the
  // page, in the page's own rise, rather than sliding in a second animation
  // after it, with the column beside it laid out again for it. What arrives
  // once the source is open slides in.
  let opening = true;
  watch(
    hasSomethingToShow,
    (present) => {
      if (!present) {
        shouldShowPlayer.value = false;
        return;
      }
      if (opening) {
        shouldShowPlayer.value = true;
        return;
      }
      // Two frames so the enter transition has a painted "before" to run from;
      // a single one still lands inside the same paint on this panel.
      requestAnimationFrame(() => {
        requestAnimationFrame(() => {
          shouldShowPlayer.value = hasSomethingToShow.value;
        });
      });
    },
    { immediate: true }
  );
  opening = false;

  /** Wire to AudioPlayer's `@after-hide`. Guarded because a stop→replay inside
   *  the leave re-shows the pane, and clearing then would blank a live one. */
  function onAfterHide() {
    if (!shouldShowPlayer.value) displayed.value = null;
  }

  return {
    isPlaying,
    isBuffering,
    shouldShowPlayer,
    displayed,
    onAfterHide
  };
}
