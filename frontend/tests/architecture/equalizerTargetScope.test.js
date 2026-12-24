// frontend/tests/architecture/equalizerTargetScope.test.js
/**
 * Structural guardrail over equalizerStore's target scoping — the concept its
 * `git log` says keeps breaking (5 of 9 `fix` commits: "make EQ enabled/preset
 * target-aware", "stop flashing local preset name when selecting a remote
 * client", "flash of flat EQ", "skip zone routing", "zone_enabled_changed").
 *
 * The page shows exactly one target at a time — the local DAC, a satellite, or a
 * zone — and every piece of state it renders belongs to that target. Four ways
 * to get that wrong recurred:
 *
 *   1. A WS handler adopts a payload without asking which target it describes.
 *      `handleEnabledChanged` did, and equalizer/enabled_changed is the *local*
 *      bypass with no target field, so a satellite or a zone was reported as
 *      bypassed when it was not.
 *   2. A second reader of the per-target record appears beside loadStatus(),
 *      diverges from it, and the two disagree about what is on screen.
 *      loadEnabledState() was that reader: it re-fetched the whole record to
 *      take one field loadStatus() had just set from the same response.
 *   3. A second representation of "which target is selected" appears. The tab
 *      strip held one, in its own `zone:<mac1>,<mac2>` grammar against the API's
 *      `zone:<zoneId>`, and the two could never compare equal. The WS handlers
 *      held another, `selectedTarget` + `getZoneForClient`, blind to the three
 *      axes `targetRef()` resolves — the 'local' sentinel the backend echoes, a
 *      member that detached its EQ (eq_independent), multiroom off — so the echo
 *      of a local edit was dropped and a zone's record shown where it never
 *      landed. A payload's address is now compared to `targetRef()` itself
 *      (`isAddressedToSelection`).
 *   4. A field write re-posts state the screen holds beside the field it
 *      changed. The compressor and loudness sliders sent `enabled` from the
 *      store with every drag, so a screen that missed a toggle turned it back.
 *
 * These rules are STRUCTURAL on purpose. A behavioural test only covers the
 * handler someone thought to write one for; these fail on the *next* handler
 * added, because they know which refs are target-scoped and nothing about which
 * function is supposed to write them.
 *
 * Known limit, stated rather than papered over: rule 2 asks whether a handler has
 * *any* notion of its target, not whether an existing check actually gates. Delete
 * `handleEqualizerChanged`'s `isAddressedToSelection` return and it still passes,
 * since `target_id` remains in the destructure. Proving that would need dataflow;
 * the gating is covered behaviourally instead (equalizerStore.test.js applies/
 * ignores a change × client/zone/'local'/eq_independent/multiroom off, red on that
 * mutation). Structure catches the missing concept and a comparison against the
 * raw `selectedTarget`; behaviour catches any other wrong comparison.
 *
 * Every extraction asserts it found a plausible surface first — a broken parse
 * must fail loudly, not pass on an empty set.
 */
import { describe, it, expect } from 'vitest';
import { readFileSync, readdirSync, statSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join, resolve, relative } from 'node:path';
import { stripComments } from '../helpers/stripComments.js';

const HERE = dirname(fileURLToPath(import.meta.url));
const SRC_DIR = resolve(HERE, '../../src');
const EQ_STORE = join(SRC_DIR, 'stores/equalizerStore.js');
const PARAMETRIC_EQ = join(SRC_DIR, 'components/equalizer/ParametricEQ.vue');
const EQ_BAND = join(SRC_DIR, 'components/equalizer/EQBand.vue');
const EQ_MODAL = join(SRC_DIR, 'components/equalizer/EqualizerModal.vue');

/**
 * Anything that builds, tests or takes apart the `zone:<id>` API token: built
 * (`zone:${id}`), concatenated ('zone:' + id, `zone:` + id), in the middle of
 * a URL (/target/zone:${id}/crossover) or anchored in a regex (/^zone:/).
 */
const ZONE_TOKEN = /\bzone:(?:\$\{|['"`]\s*\+)|[/'"`^]zone:/;

function sourceFiles(dir) {
  return readdirSync(dir).flatMap((entry) => {
    const full = join(dir, entry);
    return statSync(full).isDirectory()
      ? sourceFiles(full)
      : /\.(js|vue)$/.test(full) ? [full] : [];
  });
}

/**
 * State that describes the selected target, and must therefore never be written
 * from a payload whose target was not checked. `state` is the connection of the
 * CamillaDSP that serves the target — the local one for the DAC and a zone, the
 * satellite's own for a remote client — so equalizer/state_changed, which only
 * speaks for the local one, is target-scoped too. `signalPeak` and `outputPeak`
 * (aggregates the caller chooses the clients for) are deliberately absent: they
 * are not per-target.
 */
const TARGET_SCOPED_REFS = [
  'filters', 'compressor', 'loudness', 'mono',
  'activePreset', 'customGains', 'isPresetEdited', 'originalPresetGains',
  'isEqualizerEffectsEnabled', 'state',
];

/**
 * Anything that establishes which target a payload or a read is about, in the
 * address the store writes to. `getZoneForClient(selectedTarget…)` is not one:
 * it misses the 'local' sentinel, an eq_independent member and multiroom off.
 */
const SCOPE_CHECKS = [
  'targetRef(', 'getSelectedZoneId(', 'isAddressedToSelection(',
  'target_id', 'zone_id',
];

/**
 * `selectsRemoteClient()` says whether the screen reads the local CamillaDSP,
 * never which satellite it shows, so it scopes the local daemon's own state and
 * nothing else: a satellite's filters gated by it would land on another one.
 */
const LOCAL_DSP_CHECK = 'selectsRemoteClient(';
const LOCAL_DSP_REFS = ['state'];

const source = readFileSync(EQ_STORE, 'utf8');

/**
 * Split the store into its top-level functions. Pinia setup stores declare them
 * at two-space indentation, so the next such declaration ends the previous body.
 */
function topLevelFunctions() {
  const starts = [...source.matchAll(/^ {2}(?:async )?function (\w+)\s*\(/gm)];
  if (starts.length < 15) {
    throw new Error(`only ${starts.length} functions parsed out of equalizerStore — the extractor is broken`);
  }
  return starts.map((m, i) => ({
    name: m[1],
    body: source.slice(m.index, i + 1 < starts.length ? starts[i + 1].index : source.length),
  }));
}


// The two anchors the last rule reads out of EQBand.vue's template.
const PRINTED_GAIN_CLASS = 'gain-value';
const GAIN_SLIDER_CLASS = 'gain-slider';

/** What to do when a class rename, not a regression, is what broke the rule. */
const ANCHOR_LOST = (className, shape) =>
  `EQBand.vue has no .${className} element ${shape ? `${shape} ` : ''}any more. `
  + `If it was renamed, update ${className === PRINTED_GAIN_CLASS ? 'PRINTED_GAIN_CLASS' : 'GAIN_SLIDER_CLASS'} `
  + 'here and the comment in EQBand.vue that names it — nothing has regressed. '
  + 'If the gain moved out of the template instead, this rule has to be rewritten '
  + 'against wherever it is rendered now: it exists because a band drawing 0.0 dB '
  + 'before the store answers is a lie about the hardware.';

const FUNCTIONS = topLevelFunctions();
const WS_HANDLERS = FUNCTIONS.filter(f => /^handle[A-Z]/.test(f.name));

describe('equalizerStore target scoping', () => {
  it('parsed a plausible surface', () => {
    // Guards every rule below: an empty handler list would make them vacuous.
    expect(WS_HANDLERS.length).toBeGreaterThanOrEqual(4);
    expect(FUNCTIONS.map(f => f.name)).toContain('loadStatus');
    expect(FUNCTIONS.map(f => f.name)).toContain('targetRef');
    // The zone-token pattern must match where the token legitimately lives —
    // in the store's CODE, not in the prose describing it — or rule 5 would
    // pass by finding nothing anywhere.
    expect(ZONE_TOKEN.test(stripComments(source))).toBe(true);
  });

  it('every WS handler that writes target-scoped state checks the target first', () => {
    const offenders = [];

    for (const handler of WS_HANDLERS) {
      const body = stripComments(handler.body);
      const written = TARGET_SCOPED_REFS.filter(ref =>
        new RegExp(`\\b${ref}\\.value\\s*(?:=|\\.)|Object\\.assign\\(${ref}\\.value`).test(body)
        // filters is mutated through the band objects it holds, not reassigned.
        || (ref === 'filters' && /\bfilter\.(freq|gain|q|type)\s*=/.test(body)),
      );
      if (written.length === 0) continue;

      const checksTarget = SCOPE_CHECKS.some(check => body.includes(check))
        || (body.includes(LOCAL_DSP_CHECK) && written.every(ref => LOCAL_DSP_REFS.includes(ref)));
      if (!checksTarget) offenders.push(`${handler.name} writes ${written.join(', ')}`);
    }

    expect(offenders).toEqual([]);
  });

  it('no WS handler compares a payload to the raw selection', () => {
    // `selectedTarget` is a MAC or null, while the backend echoes the address
    // it was written to — 'local', a MAC, a zone id — which only targetRef()
    // resolves the selection to. Comparing the two dropped every local echo
    // and adopted zone records on members the zone never reaches.
    const offenders = WS_HANDLERS
      .filter(handler => /\bselectedTarget\b/.test(stripComments(handler.body)))
      .map(handler => handler.name);

    expect(offenders).toEqual([]);
  });

  it('only loadStatus reads the per-target record', () => {
    // A second reader is how the master toggle and the sliders came to disagree.
    const readers = FUNCTIONS
      .filter(f => stripComments(f.body).includes('fetchTargetRecord('))
      .map(f => f.name);

    // The other readers are a refused effect or mono write reading back what the
    // target still holds (the view wrote the dragged value into the store before
    // the write). Each may take its own field and nothing else, an effect through
    // loadStatus' merge, so the two cannot disagree about any other field.
    expect(readers).toEqual(['fetchTargetRecord', 'loadStatus', '_updateEffect', 'updateMono']);
    const readBack = (name) => [
      ...stripComments(FUNCTIONS.find(f => f.name === name).body).matchAll(/\brecord\b[^\s;)]*/g),
    ].map(m => m[0]);
    expect(readBack('_updateEffect')).toEqual(['record', 'record?.[name]', 'record[name]']);
    expect(readBack('updateMono')).toEqual(['record', 'record?.mono']);
  });

  it('the pattern catches the shapes it exists for', () => {
    // A bypass of the store would most naturally build the URL itself, so the
    // rule below is only as good as what this pattern sees.
    const missed = [
      'apiCall.put(`/api/equalizer/target/zone:${zone.id}/crossover`, {})',
      '`zone:` + id',
      "'zone:' + id",
      "const u = 'http://a'; const t = `zone:${id}`",
      'const m = target.match(/^zone:(.+)$/)',
    ].filter(s => !ZONE_TOKEN.test(stripComments(s)));
    expect(missed).toEqual([]);
    // Near misses: the one src/ really holds (LanguageSettings), and a word
    // that merely ends in "zone".
    const flagged = ['timezone: `${area}/${loc}`', '`${date} timezone:${tz}`']
      .filter(s => ZONE_TOKEN.test(stripComments(s)));
    expect(flagged).toEqual([]);
  });

  it('spells the zone target in exactly one place', () => {
    // ItemSelector kept its own tab value, `zone:<mac1>,<mac2>`, beside the
    // API's `zone:<zoneId>` — two grammars for "which target is selected",
    // reconciled by three watchers. The mirror could never equal a zone tab's
    // value, so "does the selected tab still exist?" was permanently false and
    // the strip re-selected the zone's first client on every render.
    const offenders = sourceFiles(SRC_DIR)
      .filter(file => file !== EQ_STORE)
      .filter(file => ZONE_TOKEN.test(stripComments(readFileSync(file, 'utf8'))))
      .map(file => relative(SRC_DIR, file));

    expect(offenders).toEqual([]);
  });

  it('no band renders a gain the store has not loaded', () => {
    // cleanup() zeroes the gains so the previous target's curve cannot leak into
    // the next one. But the band section is on screen before the record lands —
    // on a target switch, a re-opening, and since the modal stopped holding the
    // first opening on "Connecting…", on that one too — so it paints the zeroed
    // values as a flat curve until the record arrives. Measured on the unit
    // (2026-07-27): 3/6 target switches, 6/8 bypass-then-enable, 4/5 re-openings,
    // 59-650 ms each. Flat is indistinguishable from a real `flat` preset, so the
    // fix is to render no gain at all until `filtersLoaded`.
    const cleanup = FUNCTIONS.find(f => f.name === 'cleanup');
    const cleanupBody = stripComments(cleanup.body);
    expect(cleanupBody).toMatch(/filtersLoaded\.value\s*=\s*false/);
    expect(cleanupBody).toMatch(/\.gain\s*=\s*0/);

    const parametric = stripComments(readFileSync(PARAMETRIC_EQ, 'utf8'));
    const bandTag = parametric.match(/<EQBand[\s\S]*?\/>/);
    expect(bandTag, 'no <EQBand> found in ParametricEQ — the extractor is broken').not.toBeNull();
    expect(bandTag[0]).toMatch(/:loaded="filtersLoaded"/);

    const band = stripComments(readFileSync(EQ_BAND, 'utf8'));
    // The printed figure, and the slider whose thumb position is a figure too.
    // The printed figure is the `{{ }}` interpolation alone: a `:class` on the
    // same element mentioning `loaded` must not satisfy this (a surviving mutation
    // proved it would).
    //
    // Both are anchored on class names, which in a UI this repo refactors often
    // is a red waiting to happen for no regression at all. Renaming either class
    // is legal — it lands here with the message below, and EQBand.vue carries a
    // comment saying the two names are read from here.
    const printed = band.match(
      new RegExp(`<div class="${PRINTED_GAIN_CLASS}[\\s\\S]*?>\\s*(\\{\\{[\\s\\S]*?\\}\\})`),
    );
    // The slider is the RangeSlider inside that div, held to its bare track.
    const gainSlider = band.match(
      new RegExp(`<div class="${GAIN_SLIDER_CLASS}"[^>]*>\\s*(<RangeSlider[\\s\\S]*?\\/>)`),
    );
    expect(printed, ANCHOR_LOST(PRINTED_GAIN_CLASS, 'with an interpolation in it')).not.toBeNull();
    expect(gainSlider, ANCHOR_LOST(GAIN_SLIDER_CLASS, 'wrapping a <RangeSlider>')).not.toBeNull();
    expect(printed[1]).toMatch(/\bloaded\b/);
    expect(gainSlider[1]).toMatch(/:placeholder="[^"]*\bloaded\b[^"]*"/);
  });

  it('a field write sends only the field it changed', () => {
    // The compressor and loudness sliders sent `enabled` read from the store
    // with every value, so a screen that had missed a toggle made on another
    // one turned the effect back with its first drag. The backend merges a
    // partial write: the field alone is the whole intent.
    const modal = stripComments(readFileSync(EQ_MODAL, 'utf8'));
    const writers = [...modal.matchAll(
      /function (handle\w+Change)\s*\(\s*field\s*,\s*value\s*\)\s*\{([\s\S]*?)\n\}/g,
    )];
    expect(writers.map(m => m[1]), 'no field handler parsed out of EqualizerModal — the extractor is broken')
      .toEqual(expect.arrayContaining(['handleLoudnessChange', 'handleCompressorChange']));

    for (const [, name, body] of writers) {
      const sent = body.match(/equalizerStore\.update\w+\(\s*(\{[\s\S]*?\})\s*\)/);
      expect(sent, `${name} writes nothing through equalizerStore — the extractor is broken`).not.toBeNull();
      expect(sent[1].replace(/\s+/g, ''), `${name} sends more than the field it changed`)
        .toMatch(/^\{\[field\]:[^,]+\}$/);
    }
  });

  it('the EQ store addresses no volume endpoint', () => {
    // Per-client volume/mute is unifiedAudioStore's — it owns volumeState, and
    // /api/volume/* is not an equalizer surface however the attenuation is done.
    expect(stripComments(source)).not.toMatch(/['"`]\/api\/volume/);
  });
});
