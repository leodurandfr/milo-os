// frontend/tests/schemas/ws.test.js
/**
 * Structural guardrail over the WS payload schemas.
 *
 * Every entry of `wsEventRegistry` is checked against the backend model that
 * produces it (backend/core/models/ws_events.py) — the payloads are derived from
 * those models, never hand-written, so backend drift surfaces here instead of at
 * runtime as a silently dropped event.
 *
 * Nothing is mounted and no markup is involved: this stays green through any UI
 * refactor and only goes red when the wire contract actually moves.
 */
import { describe, it, expect } from 'vitest';
import { wsEventRegistry } from '@/schemas/ws';
import {
  parseWsEventModels,
  samplePayload,
  requiredKeys,
  literalAliases,
  literalValues,
  zodEnumOptions,
  backendValues,
  WS_EVENTS_PATH,
} from '../helpers/wsEventModels';

const backendEvents = parseWsEventModels();
const registryEntries = Object.entries(wsEventRegistry);

// Closed sets the events carry as a plain `str`, each read where the backend
// declares it.
const FAN_MODES = () => backendValues('hardware/fan.py', /^VALID_MODES = \(([^)]*)\)/m);
const STR_VOCABULARIES = {
  'EqualizerStateChanged.state': () =>
    backendValues('core/equalizer/service.py', /^class CamillaDspState\(str, Enum\):\n((?: {4}.*\n)+)/m),
  'MultiroomEqualizerChanged.target_type': () =>
    backendValues('core/models/ws_events.py', /^class MultiroomEqualizerChanged[\s\S]*?target_type: str\s+#(.*)$/m),
  'FanConfigChanged.mode': FAN_MODES,
  'FanStatusChanged.mode': FAN_MODES,
  'SourcePosition.source': () =>
    backendValues('core/models/audio_state.py', /^class AudioSource\(Enum\):\n((?: {4}.*\n)+)/m),
};

describe('WS schema registry ↔ backend ws_events.py', () => {
  it('extracts a non-trivial event surface from the backend', () => {
    // Guards the extractor itself: a broken parse must fail loudly rather than
    // let every check below pass vacuously on an empty map.
    expect(backendEvents.size).toBeGreaterThan(20);
    expect(backendEvents.has('equalizer.levels')).toBe(true);
  });

  it('registry is not empty', () => {
    expect(registryEntries.length).toBeGreaterThan(0);
  });

  describe.each(registryEntries)('%s', (eventKey, schema) => {
    const model = backendEvents.get(eventKey);

    it('is still broadcast by a backend event model', () => {
      // A missing model means the frontend validates an event nobody sends —
      // every `parsedOn` for it is dead code.
      expect(model, `no WsEvent subclass declares ${eventKey} in ${WS_EVENTS_PATH}`)
        .toBeDefined();
    });

    it('accepts the payload the backend model declares', () => {
      const payload = samplePayload(model, schema);
      const result = schema.safeParse(payload);

      expect(
        result.success,
        `${model.className} payload rejected: ${JSON.stringify(result.error?.issues)}`,
      ).toBe(true);
    });

    it('requires nothing the backend does not send', () => {
      const backendFields = new Set(model.fields.map(f => f.name));
      const missing = requiredKeys(schema).filter(key => !backendFields.has(key));

      // A required key the backend never emits would reject every real event.
      expect(missing, `${eventKey} requires fields absent from ${model.className}`).toEqual([]);
    });

    it('covers every field the backend declares', () => {
      const schemaKeys = new Set(Object.keys(schema.shape));
      const uncovered = model.fields
        .map(f => f.name)
        // `source` is the envelope discriminator, carried outside `data` as
        // `origin`; a schema may legitimately ignore it.
        .filter(name => name !== 'source' && !schemaKeys.has(name));

      // Zod strips unknown keys: a new backend field nobody added here is
      // silently invisible to the store that consumes the event.
      expect(uncovered, `${eventKey} ignores fields of ${model.className}`).toEqual([]);
    });

    it('rejects a payload missing a required field', () => {
      const required = requiredKeys(schema);
      if (required.length === 0) return; // fully-optional payload (partial updates)

      for (const key of required) {
        const payload = samplePayload(model, schema);
        delete payload[key];

        expect(schema.safeParse(payload).success, `${eventKey} accepted without ${key}`)
          .toBe(false);
      }
    });

    it('rejects a wrong type in any one field', () => {
      // One at a time: spoiled together, a single typed field was enough.
      const payload = samplePayload(model, schema);
      for (const key of Object.keys(schema.shape)) {
        const spoiled = { ...payload, [key]: Symbol.for('not-a-wire-value') };
        expect(schema.safeParse(spoiled).success, `${eventKey}.${key} is untyped`).toBe(false);
      }
    });

    it('lists the values the backend can send, no fewer', () => {
      // One the schema does not list refuses the whole event: an update whose
      // new phase is unknown stops being followed.
      for (const field of model.fields) {
        const options = zodEnumOptions(schema.shape[field.name]);
        if (!options) continue;
        const values = literalValues(field.type) ?? STR_VOCABULARIES[`${model.className}.${field.name}`]?.();
        expect(values, `${model.className}.${field.name}: a closed set here, a plain str there; say where its values are declared`)
          .toBeDefined();
        expect([...options].sort(), `${eventKey}.${field.name}`).toEqual([...values].sort());
      }
    });
  });
});

describe('WS payload semantics', () => {
  it('equalizer.levels keeps both peaks number arrays', () => {
    const schema = wsEventRegistry['equalizer.levels'];
    const levels = { available: true, signal_peak: [-6.5, -8], output_peak: [-52.5, -54] };

    expect(schema.safeParse(levels).success).toBe(true);
    expect(schema.safeParse({ ...levels, output_peak: ['-12.5'] }).success).toBe(false);
    // The meter draws signal_peak: an event without it is refused, not drawn as silence.
    expect(schema.safeParse({ available: true, output_peak: [-52.5, -54] }).success).toBe(false);
  });

  it('multiroom.equalizer_changed accepts a partial settings dict', () => {
    // Two producers: a full record forward and a single-key partial update.
    const schema = wsEventRegistry['multiroom.equalizer_changed'];

    expect(schema.safeParse({
      target_type: 'zone',
      target_id: 'z1',
      equalizer_settings: { compressor: { enabled: true, threshold: -20, ratio: 4, attack: 10, release: 100, makeup_gain: 0 } },
    }).success).toBe(true);

    expect(schema.safeParse({
      target_type: 'client',
      target_id: 'dc:a6:32:7e:d3:43',
      equalizer_settings: {},
    }).success).toBe(true);
  });

  it('programs.program_update_progress keeps every other program\'s event as it was', () => {
    // The update fields are Milō's alone: required, they would refuse every
    // dependency update's progress, and its button would never spin.
    const schema = wsEventRegistry['programs.program_update_progress'];

    expect(schema.safeParse({ program: 'shairport-sync', status: 'updating' }).success).toBe(true);
    expect(schema.safeParse({
      program: 'milo', status: 'updating', phase: 'satellites', from_version: 'v0.1.4', to_version: 'v0.1.5',
      item: 'Canapé', index: 1, total: 2,
    }).success).toBe(true);
  });

  it('multiroom.equalizer_changed rejects an unknown target_type', () => {
    const schema = wsEventRegistry['multiroom.equalizer_changed'];

    expect(schema.safeParse({
      target_type: 'group',
      target_id: 'z1',
      equalizer_settings: {},
    }).success).toBe(false);
  });

  it('multiroom.equalizer_changed keeps filters on the freq/type wire shape', () => {
    // The persistence shape (frequency/filter_type) must never reach the wire.
    const schema = wsEventRegistry['multiroom.equalizer_changed'];
    const parsed = schema.safeParse({
      target_type: 'client',
      target_id: 'mac',
      equalizer_settings: {
        filters: [{ id: 'eq_band_00', frequency: 31, filter_type: 'Peaking' }],
      },
    });

    expect(parsed.success).toBe(true);
    expect(parsed.data.equalizer_settings.filters[0]).toEqual({ id: 'eq_band_00' });
  });

  it('source.position only accepts a known source and a whole anchor', () => {
    const schema = wsEventRegistry['source.position'];
    const position = { ms: 1000, at: 1_750_000_000.25, rate: 1 };

    expect(schema.safeParse({ source: 'spotify', session_id: 's1', position }).success).toBe(true);
    expect(schema.safeParse({ source: 'gramophone', session_id: 's1', position }).success).toBe(false);
    expect(schema.safeParse({ source: 'spotify', session_id: 's1', position: { ms: 1000 } }).success).toBe(false);
  });

  it('settings.fan_*_changed only accepts the two fan modes', () => {
    const base = {
      available: true, enabled: true, mode: 'target', manual_percent: 50,
      target_temp_c: 55, temp_c: 42.5,
      rpm: 2400, pwm_percent: 30,
    };
    const schema = wsEventRegistry['settings.fan_status_changed'];

    expect(schema.safeParse(base).success).toBe(true);
    expect(schema.safeParse({ ...base, mode: 'turbo' }).success).toBe(false);
    expect(schema.safeParse({ ...base, mode: 'auto' }).success).toBe(false);
  });

  it.each([
    'programs.satellite_app_update_complete',
    'programs.satellite_update_complete',
    'programs.satellite_camilladsp_update_complete',
    'programs.satellite_system_update_complete',
  ])('%s knows exactly the verdicts the backend sends', (key) => {
    // A verdict the schema lacks rejects the whole completion: the spinner is
    // never cleared and the satellite's failure never reaches its row. One it
    // keeps after the backend dropped it is a cause the row can never show.
    const verdicts = /^Literal\[(.+)\]$/.exec(literalAliases().SatelliteUpdateVerdict ?? '');
    expect(verdicts, `no SatelliteUpdateVerdict alias in ${WS_EVENTS_PATH}`).not.toBeNull();
    const backend = verdicts[1].split(',').map(v => v.trim().replace(/^["']|["']$/g, ''));
    expect(backend.length).toBeGreaterThan(1);

    const verdict = wsEventRegistry[key].shape.verdict;
    expect(verdict, `${key} carries no verdict`).toBeDefined();
    expect([...verdict.unwrap().unwrap().options].sort()).toEqual([...backend].sort());
  });
});
