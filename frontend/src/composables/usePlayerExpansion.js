// frontend/src/composables/usePlayerExpansion.js
// Whether a browser source (radio, podcast, music library, Spotify) shows its
// navigation or its full player. Module state, because the screen has one
// answer: the shell that draws the two views (BrowserSourceViews) and the
// automatic expansion after inactivity (useAutoPlayer) read the same flag.
//
// It holds "expanded or not" for the selected source: another source opens on
// its own default view, so a change of source drops it. Besides the full
// player's cover (or its pull down on a touch screen) and the source's own icon in
// the Dock, only a player with nothing left to show does (BrowserSourceViews):
// an ending with nothing to resume, or the auto-stop delay passed. A pause or a
// stop short of that delay leaves it on screen.
//
// One exception to the change of source: coming back within RETURN_WINDOW_MS
// to the source whose full player was open is taken for a source picked by
// mistake, and opens that player again — once the source is started and still
// has something to show (a session, or what it would resume). Nothing plays
// by itself: the player opens on what the source kept.
import { computed, effectScope, readonly, ref, watch } from 'vue';
import { useUnifiedAudioStore } from '@/stores/unifiedAudioStore';

export const RETURN_WINDOW_MS = 30_000;

const expanded = ref(false);

// { source, at }: the source left with its full player open, and when.
let leftExpanded = null;
// The source being returned to within the window, until it has settled.
let returningTo = null;

function expand() {
  expanded.value = true;
}

function collapse() {
  expanded.value = false;
}

// The source-change rule, held once for the whole app in a detached scope, so
// it neither multiplies with the callers nor dies with one of them. Bound to
// the store it was first asked with; a test that installs a fresh Pinia gets it
// bound again to that one.
let ruleScope = null;
let ruleStore = null;

function holdSourceRule(store) {
  if (store === ruleStore) return;
  ruleScope?.stop();
  ruleStore = store;
  leftExpanded = null;
  returningTo = null;
  ruleScope = effectScope(true);
  ruleScope.run(() => watch(() => store.systemState, followSource));
}

function followSource(state, previous) {
  if (state.source !== previous?.source) {
    const now = Date.now();
    const back = leftExpanded?.source === state.source && now - leftExpanded.at < RETURN_WINDOW_MS;
    returningTo = back ? state.source : null;
    leftExpanded = expanded.value && previous ? { source: previous.source, at: now } : null;
    collapse();
  }
  // The selection is published before the source has started, with nothing
  // to show yet; what it kept arrives with the first state that settles it.
  if (returningTo === state.source && !state.switching) {
    if (state.service === 'running' && (state.session || (state.resume && !state.resume.idle))) expand();
    returningTo = null;
  }
}

/**
 * @returns {{
 *   expanded: import('vue').Ref<boolean>,
 *   expand: () => void,
 *   collapse: () => void
 * }}
 */
export function usePlayerExpansion() {
  holdSourceRule(useUnifiedAudioStore());
  return { expanded: readonly(expanded), expand, collapse };
}

/**
 * The view one browser source draws: true for its full player. It follows the
 * flag only while that source is the selected one; on the way out — another
 * source, which drops the flag at once, or a switch that hands the screen to
 * the status card — it keeps the view it had until the source has left, rather
 * than cross-fading back to the navigation mid-leave.
 *
 * @param {string} source - the browser source drawing the two views
 * @returns {import('vue').Ref<boolean>}
 */
export function useExpandedView(source) {
  const unifiedStore = useUnifiedAudioStore();
  const selected = computed(() => unifiedStore.systemState.source === source);
  const shown = ref(expanded.value && selected.value);
  holdSourceRule(unifiedStore);
  watch([expanded, selected], ([isExpanded, isSelected]) => {
    if (isSelected) shown.value = isExpanded;
  });
  return shown;
}

/**
 * Provided by BrowserSourceViews to the players it mounts: the way back to the
 * navigation (the full player's cover and pull down), the same way back
 * leaving down (`drop`, the kiosk's swipe), the pull down under way
 * (`pull({ progress, timing } | null)`, so the navigation draws itself under the
 * player), whether the title (the album) has a page to open there, and the
 * artist line's names (`{ name, link }`). A full player with nothing provided
 * has none of it — it is the only view of its source.
 * `{ back, drop, pull, canOpenAlbum, artists }`, the last two as refs.
 */
export const PLAYER_NAVIGATION = Symbol('playerNavigation');

/**
 * Provided by BrowserSourceViews to the bar in its navigation: the selector of
 * the layer the phone's mini-bar is teleported to, between the navigation and
 * the full player, so the player comes and goes over it. A bar with nothing
 * provided (a lone gallery item) goes to <body>.
 */
export const BAR_LAYER = Symbol('barLayer');
