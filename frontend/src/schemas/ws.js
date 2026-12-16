// frontend/src/schemas/ws.js
/**
 * Zod schemas for WebSocket event payloads, consumed via
 * `parsedOn(category, type, schema, handler)` — handlers MUST NOT read
 * `event.data.x` directly. Each entry maps a `(category, type)` pair
 * (key format: `category.type`) to the schema for its `event.data` shape.
 *
 * Admission rule — a `(category, type)` earns an entry here IFF:
 *   (a) more than one app consumes it (e.g. Milo-Mac + frontend), or
 *   (b) it has already caused a shape bug.
 * This partiality is by design, NOT an unfinished migration: pairs meeting
 * neither test stay on raw `on(...)` dispatch — schematizing them would be
 * churn with no payoff. Do NOT bulk-schematize the remaining pairs.
 *
 * This registry is not the only validation seam. The two highest-traffic
 * payloads are already validated by their own schemas in unifiedAudioStore.js
 * — `source/state` and `system/initial_state`'s `state` (AudioStateSchema) and
 * `volume_changed` state (VolumeStateSchema) — so they need no entry here.
 *
 * To add a schema (when the rule above is met): declare it below, expose it
 * via `wsEventRegistry`, and switch the consumer to `parsedOn(...)`.
 *
 * Backend-side shapes are the typed WsEvent classes in
 * backend/core/models/ws_events.py — each entry names its class. Cross-checked
 * field-by-field against those models on 2026-07-02 (WS contract phase 6).
 */
import { z } from 'zod';
import { ALL_AUDIO_SOURCES } from '@/constants/audioSources';
import { PositionAnchorSchema } from '@/schemas/api';

// Backend: backend/core/equalizer/service.py — CamillaDspState enum.
const CamillaDspStateSchema = z.enum([
  'disconnected', 'inactive', 'running', 'paused',
]);

// Backend: backend/core/multiroom/models.py CompressorSettings.to_dict().
const CompressorPayloadSchema = z.object({
  enabled: z.boolean(),
  threshold: z.number(),
  ratio: z.number(),
  attack: z.number(),
  release: z.number(),
  makeup_gain: z.number(),
});

// Backend: backend/core/multiroom/models.py LoudnessSettings.to_dict().
const LoudnessPayloadSchema = z.object({
  enabled: z.boolean(),
  low_boost: z.number(),
  high_boost: z.number(),
});

// Backend: backend/core/multiroom/models.py EqFilter.to_wire_dict() — the WS/HTTP
// wire shape (freq/type), NOT the persistence shape (frequency/filter_type).
const EqFilterWireSchema = z.object({
  id: z.string(),
  freq: z.number().optional(),
  gain: z.number().optional(),
  q: z.number().optional(),
  type: z.string().optional(),
  enabled: z.boolean().optional(),
});

// Backend: backend/api/programs.py _create_background_update — progress events
// carry {program|mac_id, status}; completion events carry {program|mac_id, success},
// plus {verdict, detail} for a satellite's app push.
// Backend: the phases of a Milō app update (GET /api/programs `milo_update.phase`).
const MiloUpdatePhaseSchema = z.enum([
  'download', 'install', 'restart', 'verify', 'dependencies', 'satellites',
]);
// A `milo` update's progress also says where it stands, with the fields of
// GET /api/programs' `milo_update`; every other program sends none of them.
// `item`/`index`/`total` name the program or the room being updated, 1-based,
// during the two post-commit phases only.
const ProgramUpdateProgressSchema = z.object({
  program: z.string(),
  status: z.string(),
  phase: MiloUpdatePhaseSchema.nullable().optional(),
  from_version: z.string().nullable().optional(),
  to_version: z.string().nullable().optional(),
  item: z.string().nullable().optional(),
  index: z.number().int().nullable().optional(),
  total: z.number().int().nullable().optional(),
  // Backend: MiloUpdateAction — a new release, or the one that runs reinstalled.
  action: z.enum(['update', 'repair', 'factory_reset']).nullable().optional(),
});
// `error` is the failed update's own line, which updatesStore keeps on the row.
const ProgramUpdateCompleteSchema = z.object({
  program: z.string(),
  success: z.boolean(),
  error: z.string().nullable().optional(),
});
const SatelliteUpdateProgressSchema = z.object({
  mac_id: z.string(),
  status: z.string(),
});
// Backend: SatelliteUpdateVerdict — how one update of a satellite ended, its
// app, its snapclient or its CamillaDSP alike.
const SatelliteUpdateVerdictSchema = z.enum([
  'committed', 'rolled_back', 'did_not_return', 'rejected',
]);
// Each of the three says how it ended and why; updatesStore keeps a failure on
// the satellite's row.
const SatelliteUpdateCompleteSchema = z.object({
  mac_id: z.string(),
  success: z.boolean(),
  verdict: SatelliteUpdateVerdictSchema.nullable().optional(),
  detail: z.string().nullable().optional(),
});

// Backend: backend/hardware/fan.py FanController.get_status() — config + telemetry.
const FanStatusSchema = z.object({
  available: z.boolean(),
  enabled: z.boolean(),
  mode: z.enum(['target', 'manual']),
  manual_percent: z.number(),
  target_temp_c: z.number(),
  temp_c: z.number(),
  rpm: z.number(),
  pwm_percent: z.number(),
});

export const wsEventRegistry = {
  // Backend: EqualizerStateChanged → {state: CamillaDspState.value}.
  'equalizer.state_changed': z.object({
    state: CamillaDspStateSchema,
  }),
  // Backend: EqualizerLevels — pushed at ~4 Hz while an EQ view holds the
  // levels-monitor keepalive.
  'equalizer.levels': z.object({
    available: z.boolean(),
    signal_peak: z.array(z.number()),
    output_peak: z.array(z.number()),
  }),
  // Backend: MultiroomEqualizerChanged — equalizer_settings is a PARTIAL wire
  // dict by design, three producers:
  //  - multiroom/client_registry.py registry forward → a remote client's full
  //    record (to_wire_dict): enabled/filters/compressor/loudness/active_preset/
  //    mono/custom_gains.
  //  - equalizer/multiroom_service.py apply_equalizer → the local unit's or a
  //    zone's full record read back, without enabled (announced by its own
  //    events).
  //  - equalizer/multiroom_service.py _apply_partial_update → only the changed
  //    sub-object ({filters,active_preset} | {compressor} | {loudness} | {mono}).
  // Hence every equalizer_settings field is optional; filters use the freq/type
  // wire shape (Pitfall #18 — one canonical key).
  'multiroom.equalizer_changed': z.object({
    target_type: z.enum(['client', 'zone']),
    target_id: z.string(),
    equalizer_settings: z.object({
      enabled: z.boolean().optional(),
      filters: z.array(EqFilterWireSchema).optional(),
      compressor: CompressorPayloadSchema.optional(),
      loudness: LoudnessPayloadSchema.optional(),
      active_preset: z.string().nullable().optional(),
      mono: z.boolean().optional(),
      custom_gains: z.array(z.number()).optional(),
    }),
  }),
  // Backend: FanConfigChanged/FanStatusChanged (payload = FanController.
  // get_status(), config edit vs telemetry tick). Same shape; the store routes
  // config vs telemetry to separate slices.
  'settings.fan_config_changed': FanStatusSchema,
  'settings.fan_status_changed': FanStatusSchema,
  // Backend: the ProgramsProgressEvent/ProgramsCompleteEvent subclasses —
  // local program + satellite update progress/completion (updatesStore).
  'programs.program_update_progress': ProgramUpdateProgressSchema,
  'programs.program_update_complete': ProgramUpdateCompleteSchema,
  'programs.satellite_update_progress': SatelliteUpdateProgressSchema,
  'programs.satellite_update_complete': SatelliteUpdateCompleteSchema,
  'programs.satellite_app_update_progress': SatelliteUpdateProgressSchema,
  'programs.satellite_app_update_complete': SatelliteUpdateCompleteSchema,
  'programs.satellite_camilladsp_update_progress': SatelliteUpdateProgressSchema,
  'programs.satellite_camilladsp_update_complete': SatelliteUpdateCompleteSchema,
  'programs.satellite_system_update_progress': SatelliteUpdateProgressSchema,
  'programs.satellite_system_update_complete': SatelliteUpdateCompleteSchema,
  // Backend: SourcePosition — the playhead's anchor alone moved (a seek, a
  // drift past 2 s). Read by Milo-Mac's store as well as ours.
  'source.position': z.object({
    source: z.enum(['none', ...ALL_AUDIO_SOURCES]),
    session_id: z.string(),
    position: PositionAnchorSchema,
  }),
};
