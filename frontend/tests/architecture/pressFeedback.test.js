// frontend/tests/architecture/pressFeedback.test.js
/**
 * Structural guardrail over the app's single press affordance, `v-press`.
 *
 * Milō is driven by finger on a kiosk, and `v-press` is the only thing that
 * tells the user a tap registered: it shrinks the element, holds the state for
 * 150 ms so a quick tap is still visible, and drops it as soon as anything
 * scrolls; activation is left to the browser's native click. Every `ui/`
 * component applies it internally, so a feature that builds its tap target out
 * of a native `<button>` or `<div>` is the only way to end up with a control
 * that does nothing when pressed. That is how the podcast
 * grid ended up as the one grid in the app whose tiles stayed still, while
 * `AlbumCard`, `MediaRow`, `StationCard` and `EpisodeCard` all pressed.
 *
 * The rule concerns NATIVE elements only. A component tag owns its own feedback;
 * asking about `<Button @click>` here would just restate what `Button.vue` does.
 *
 * Two exemptions are mechanical, and need no entry below:
 *   - a `@click` with no handler (`@click.stop`, `@click.self` used bare) is a
 *     propagation guard on a container, not a tap target;
 *   - an element already carrying `v-press`.
 *
 * Everything else is listed, with a reason. The list is split in two because the
 * honest state of this surface is split in two: elements that are legitimately
 * not press surfaces, and elements that look like buttons and carry no feedback
 * **by decision**.
 *
 * That second list used to be called UNDECIDED, and it was: whether a
 * `.zone-header` should shrink was an eye-on-the-kiosk call. It was reviewed on
 * 2026-07-28 and the answer is that the existing affordance — shrink 4 px, fade
 * to 60 %, hold 150 ms — was the app's whole press vocabulary, and these
 * fifteen stayed as they are: a list row and a large surface got no
 * acknowledgement, because that verb scales them out of their grid. Since
 * 2026-10-10 a second verb exists for exactly that case, `v-press.flat` (the
 * fade without the shrink), worn by the track row. The entries below were
 * decided before it existed and are open to it; until one is revisited it
 * stays here.
 *
 * Both lists are checked for staleness: an entry matching nothing fails, the way
 * a `.stylelintrc.cjs` whitelist entry for a deleted file did.
 */
import { describe, it, expect } from 'vitest';
import { readFileSync, readdirSync, statSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join, resolve, relative } from 'node:path';
import { stripComments } from '../helpers/stripComments';

const HERE = dirname(fileURLToPath(import.meta.url));
const SRC_DIR = resolve(HERE, '../../src');

/** Native tap targets that are legitimately not press surfaces. */
const NOT_A_PRESS_SURFACE = {
  'components/audio/AudioPlayer.vue::audio-player':
    'the mini-player itself — a swipe surface (touchstart/move/end); a shrink would fight the drag',
  'components/audio/AudioPlayerFull.vue::connect-player':
    'the full player itself — a pull-down surface; its @click.capture only swallows the click a drag leaves',
  'components/audio/AudioPlayer.vue::player-artwork-frame':
    'the cover, a way into the full player: the view changing is the acknowledgement, and a shrink first read as a delay',
  'components/audio/AudioPlayerFull.vue::artwork':
    'the cover, the way back to the navigation: the view changing is the acknowledgement, and a shrink first read as a delay',
  'components/audio/PlayerBody.vue::body-progress':
    'a propagation guard made conditional: it keeps a seek from reaching the card, except on the phone\'s mini-bar, where the bar is a readout and the tap opens the full player',
  'components/audio/DetailHeader.vue::detail-header-subtitle':
    'an inline text link (tap the artist name), not a button — same treatment as EpisodeCard',
  'components/podcasts/EpisodeCard.vue::podcast-name':
    'an inline text link inside a card that presses as a whole',
  'components/lyrics/LyricsPlaybackBar.vue::lyrics-bar-swipe-hint':
    'the swipe affordance for the lyrics bar — a gesture hint, and pressing it is a fallback',
  'components/ui/Modal.vue::modal-overlay':
    'the modal scrim, @click.self to dismiss',
  'components/volume/VolumeOverlay.vue::modal-overlay':
    'the Volume panel\'s scrim, a backdrop tap dismisses it — the same scrim as Modal.vue\'s',
  'components/ui/VolumeBar.vue::volume-bar':
    'the volume overlay: any tap dismisses it, there is nothing to acknowledge',
  'components/ui/Dock.vue::dock-indicator':
    'the dock drag handle; the dock animates its own press and drag states',
  'components/ui/VirtualKeyboard.vue::keyboard-key':
    'the keyboard draws its own press and accent popups (components/ui/keyboard/geometry.js)',
  'views/MainView.vue::SettingsAccess':
    'the invisible five-tap hotspot that opens Settings — it must stay invisible',
  'views/ComponentsView.vue::gallery__scrim':
    'the gallery nav-drawer scrim (mobile layout), @click to dismiss — nothing to acknowledge',
};

/**
 * Native tap targets with no feedback at all, and no `:active` style either, by
 * decision (2026-07-28 — see the header). Each looks like a button. Listed so a
 * new one cannot hide among them: adding to this list is a choice to ship a
 * control that does not acknowledge a tap, not a placeholder.
 */
const NO_PRESS_BY_DECISION = [
  'components/audio/AudioSourceStatus.vue::action-button',
  'components/multiroom/MultiroomItem.vue::expand-button',
  'components/network/NetworkSelector.vue::network-item',
  'components/settings/categories/multiroom/MultiroomSettings.vue::zone-header',
  'components/settings/categories/music-library/WizardBrowse.vue::wb-crumb',
  'components/setup/SetupWizard.vue::setup-card__back',
  'components/ui/Dropdown.vue::dropdown-item',
  'components/ui/NotificationBanner.vue::dismiss-btn',
];

function vueFiles(dir) {
  return readdirSync(dir).flatMap((entry) => {
    const full = join(dir, entry);
    return statSync(full).isDirectory()
      ? vueFiles(full)
      : full.endsWith('.vue') ? [full] : [];
  });
}

/**
 * Every native element carrying `@click`, keyed by file and first static class
 * (its handler expression when it has no class). Comments are stripped: a rule
 * must read code, never the prose above it.
 */
function clickableNatives() {
  const found = [];
  for (const file of vueFiles(SRC_DIR)) {
    const source = readFileSync(file, 'utf8');
    const end = source.lastIndexOf('</template>');
    if (end < 0) continue;
    const template = stripComments(source.slice(0, end));
    const tags = template.matchAll(/<([a-z][\w-]*)((?:"[^"]*"|'[^']*'|[^>"'])*?)\/?>/g);
    for (const [, tag, attrs] of tags) {
      const click = attrs.match(/@click[.\w]*(?:="([^"]*)")?/);
      if (!click) continue;
      const handler = click[1] ?? null;
      const staticClass = attrs.match(/(?:^|\s)class="([^"{]*)"/);
      const name = staticClass ? staticClass[1].trim().split(/\s+/)[0] : handler;
      found.push({
        key: `${relative(SRC_DIR, file)}::${name}`,
        tag,
        handler,
        pressed: /\bv-press\b/.test(attrs),
      });
    }
  }
  if (found.length < 40) {
    throw new Error(`parsed ${found.length} native @click elements — the extractor is broken`);
  }
  return found;
}

const NATIVES = clickableNatives();
const TAP_TARGETS = NATIVES.filter(el => el.handler !== null);
const UNPRESSED = [...new Set(TAP_TARGETS.filter(el => !el.pressed).map(el => el.key))].sort();
const LISTED = new Set([...Object.keys(NOT_A_PRESS_SURFACE), ...NO_PRESS_BY_DECISION]);

describe('press feedback on native tap targets', () => {
  it('parsed a plausible surface', () => {
    // Guards every rule below: an empty parse would make them vacuous.
    expect(TAP_TARGETS.length).toBeGreaterThanOrEqual(30);
    expect(TAP_TARGETS.filter(el => el.pressed).length).toBeGreaterThanOrEqual(15);
    expect(NATIVES.some(el => el.handler === null)).toBe(true);
  });

  it('every native tap target either presses or is listed with a reason', () => {
    // A new `<button @click>` with no press is the one way to ship a control
    // that does nothing when tapped on the kiosk.
    expect(UNPRESSED.filter(key => !LISTED.has(key))).toEqual([]);
  });

  it('carries no stale entry', () => {
    // An exemption for an element that no longer exists reads as a decision
    // someone made, and hides that the case is gone.
    const live = new Set(UNPRESSED);
    expect([...LISTED].filter(key => !live.has(key)).sort()).toEqual([]);
  });

  it('presses the tile a card or row component is', () => {
    // The concrete inconsistency this pass fixed: six components render one
    // tappable tile in a grid, and two of them stayed still under the finger.
    // Derived from the naming, so the next `*Card.vue` is covered without being
    // added here. Only the tile itself is asked about — the first clickable
    // native in the template — never the links and buttons nested inside it.
    const tiles = vueFiles(SRC_DIR).filter(f => /(Card|Row)\.vue$/.test(f));
    if (tiles.length < 5) {
      throw new Error(`found ${tiles.length} card/row components — the extractor is broken`);
    }
    const still = tiles.filter((file) => {
      const prefix = `${relative(SRC_DIR, file)}::`;
      const root = TAP_TARGETS.find(el => el.key.startsWith(prefix));
      return root && !root.pressed;
    });
    expect(still.map(f => relative(SRC_DIR, f))).toEqual([]);
  });
});
