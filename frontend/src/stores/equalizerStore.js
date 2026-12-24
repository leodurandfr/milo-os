// frontend/src/stores/equalizerStore.js
/**
 * Pinia store for CamillaDSP parametric equalizer
 * Manages equalizer state, filters, and presets
 */
import { defineStore } from 'pinia';
import { ref, computed } from 'vue';
import { useUnifiedAudioStore } from './unifiedAudioStore';
import { useMultiroomStore } from './multiroomStore';
import { apiCall } from '@/services/apiCall';

// Default 10-band parametric EQ frequencies
const DEFAULT_FREQUENCIES = [31, 63, 125, 250, 500, 1000, 2000, 4000, 8000, 16000];

// Throttle settings for real-time updates
const THROTTLE_DELAY = 50;
// How long a released band keeps ignoring echoes of the values it sent.
const RELEASE_GUARD_MS = 300;

// Uniform per-target EQ API tokens (mirror backend api/equalizer.py::_resolve_target):
//   'local'      → the local DAC (addressable without a registry entry)
//   '<mac>'      → a remote client
//   'zone:<id>'  → a zone (EQ derived from its members)
const LOCAL_TARGET = 'local';
const ZONE_PREFIX = 'zone:';

export const useEqualizerStore = defineStore('equalizer', () => {
  // === STATE ===
  const filters = ref([]);
  const builtinPresets = ref([]); // Array of { id, gains } objects
  const customGains = ref([0, 0, 0, 0, 0, 0, 0, 0, 0, 0]);
  const activePreset = ref('flat'); // Preset ID ('flat' default, 'custom' or builtin ID)
  // disconnected, inactive, running, paused — or null while no record has said
  // it for the selected target: unknown is not disconnected. A reload of the
  // same target keeps the last answer; only cleanup() (a switch, a close)
  // forgets it, as it forgets the rest of the target's record.
  const state = ref(null);
  const filtersLoaded = ref(false);
  // True from the first loadStatus() onwards — `filtersLoaded` flips back to
  // false during a reload, so it cannot answer "has this store ever loaded?"
  const hasEverLoaded = ref(false);
  // A record of the selected target is what the controls hold. cleanup() (a
  // switch, a close) clears it; a reload of the same target does not, unlike
  // `filtersLoaded`, since what is on screen is still that target's record.
  const hasRecord = ref(false);
  // The last read of the selected target's record failed (a satellite whose
  // app is restarting answers 503): nothing is on its way, so the controls'
  // skeleton would wait forever. Cleared by cleanup() and by a read that lands.
  const loadFailed = ref(false);

  // Equalizer effects enabled state (persisted in settings)
  // Note: Volume always works via CamillaDSP, this controls EQ/compressor/loudness
  const isEqualizerEffectsEnabled = ref(true);
  const isTogglingEnabled = ref(false);

  // Audio levels (for meters): the music before the volume, which the bar
  // draws, and what reaches the DAC, which alone can clip.
  const signalPeak = ref([-80, -80]);
  const outputPeak = ref([-80, -80]);
  // Set while every selected client is muted: the monitor is not armed then,
  // but one armed before keeps pushing for its TTL and must not reach the meters.
  let metersSilenced = false;

  // Advanced equalizer settings
  const compressor = ref({
    enabled: false,
    threshold: -20,
    ratio: 4,
    attack: 10,
    release: 100,
    makeup_gain: 0
  });

  // Same defaults as the backend's LoudnessSettings and the satellite's cache.
  const loudness = ref({
    enabled: false,
    low_boost: 8,
    high_boost: 5
  });

  const mono = ref(false);

  // Multi-client equalizer support
  // selectedTarget is the MAC address of the target client (e.g., "dc:a6:32:7e:d3:43")
  // Initialized to null - will be auto-selected to local client when registry loads
  const selectedTarget = ref(null);

  // Client registry store - single source of truth for clients and zones
  const registryStore = useMultiroomStore();
  const audioStore = useUnifiedAudioStore();

  // Available equalizer targets - computed from multiroomStore (single source of truth)
  const availableTargets = computed(() => {
    return registryStore.clientList.map(client => ({
      id: client.mac_id,
      name: client.name,
      host: client.host,
      ip: client.ip,
      online: client.online,
      is_local: client.is_local
    }));
  });

  // AbortController for cancelling ongoing requests
  let loadAbortController = null;

  // Throttling management: the drag guard per band, and the writers per band URL
  const filterThrottleMap = new Map();
  const bandWriters = new Map();

  // === COMPUTED ===
  const isConnected = computed(() => state.value !== 'disconnected');

  // Custom mode: active when preset is 'custom' or no preset selected
  const isCustomMode = computed(() => {
    return activePreset.value === 'custom' || !activePreset.value;
  });

  // Edited state: true when gains have been modified from the loaded preset
  const isPresetEdited = ref(false);
  // Snapshot of the gains when a preset was loaded (for edit detection)
  const originalPresetGains = ref(null);

  // Format frequency for display
  const formatFrequency = (freq) => {
    if (freq >= 1000) {
      return `${(freq / 1000).toFixed(freq % 1000 === 0 ? 0 : 1)}k`;
    }
    return freq.toString();
  };

  // === INITIALIZATION ===
  function initializeFilters() {
    // Initialize with default 10-band EQ if no filters loaded
    if (filters.value.length === 0) {
      filters.value = DEFAULT_FREQUENCIES.map((freq, index) => ({
        id: `eq_band_${index.toString().padStart(2, '0')}`,
        freq,
        gain: 0,
        q: 1.41,
        type: 'Peaking',
        enabled: true,
        displayName: formatFrequency(freq)
      }));
    }
  }

  // === API HELPERS ===
  /**
   * Resolve the uniform per-target token for the EQ API.
   * @returns {string} 'local' | '<mac>' | 'zone:<id>'
   */
  function targetRef() {
    // A zone member resolves to its zone (multiroom-gated inside getSelectedZoneId).
    const zoneId = getSelectedZoneId();
    if (zoneId) return `${ZONE_PREFIX}${zoneId}`;
    // The local client has no MAC to address when multiroom is off → the sentinel.
    const target = selectedTarget.value;
    if (!target || registryStore.isClientLocal(target)) return LOCAL_TARGET;
    // A standalone remote client.
    return target;
  }

  /** Base path for every per-target EQ read/write: /api/equalizer/target/{target}. */
  function targetBase() {
    return `/api/equalizer/target/${targetRef()}`;
  }

  /**
   * Get the zone ID if the selected target is part of a zone.
   * @returns {string|null} Zone ID or null if standalone client
   */
  function getSelectedZoneId() {
    // Zone routing only applies when multiroom is enabled

    if (!audioStore.systemState.multiroom_enabled) return null;

    // A zone member that detached its EQ addresses its own MAC, not the zone.
    if (registryStore.isClientEqIndependent(selectedTarget.value)) return null;

    const zone = registryStore.getZoneForClient(selectedTarget.value);
    return zone ? zone.id : null;
  }

  /**
   * Whether a WS payload describes the target on screen, compared in the
   * address the store writes to: the backend echoes `target_id` as written, so
   * the local unit arrives as the 'local' sentinel (or its MAC), and a zone
   * reaches neither a detached member nor anything while multiroom is off.
   */
  function isAddressedToSelection(targetType, targetId) {
    const address = targetType === 'zone'
      ? `${ZONE_PREFIX}${targetId}`
      : (registryStore.isClientLocal(targetId) ? LOCAL_TARGET : targetId);
    return address === targetRef();
  }

  /**
   * Whether the selection addresses one satellite on its own — the only target
   * whose record is read from the satellite itself; the local DAC and a zone
   * read the local CamillaDSP (api/equalizer.py::get_target_equalizer).
   */
  function selectsRemoteClient() {
    const address = targetRef();
    return address !== LOCAL_TARGET && !address.startsWith(ZONE_PREFIX);
  }

  // === WRITE TOKENS ===
  // A write's answer belongs to the target it was sent to, and only while the
  // editor still shows that target as it was. Tabs stay live during a request,
  // and a slow satellite answers after the local DSP does: applied on arrival,
  // a preset loaded on one speaker landed on the tab selected since. So each
  // write takes a token — its target, the view it was sent from (cleanup()
  // opens a new one: a switch, a close) and its rank among the writes of its
  // kind, a later one superseding it unless the target refused it — and
  // applies its answer only if all three still hold.
  let viewEpoch = 0;
  // The view the last record read was asked for: equal to `viewEpoch` once the
  // editor shows a target again after a close or a switch.
  let readEpoch = 0;
  const writeLogs = {};
  // Edits made in the editor, counted: a preset write remembers how many there
  // were when it left, so leaving the editor can tell the edits it carried from
  // those made while it was on its way.
  let editCount = 0;

  function claimWrite(kind) {
    writeLogs[kind] ??= { seq: 0, pending: new Set(), refused: new Set() };
    const log = writeLogs[kind];
    const target = targetRef();
    const epoch = viewEpoch;
    const seq = ++log.seq;
    log.pending.add(seq);
    // A refused write changed nothing, so it replaces nothing either: an
    // earlier one the target took is still what it holds.
    const superseded = () => {
      for (let later = seq + 1; later <= log.seq; later++) {
        if (!log.refused.has(later)) return true;
      }
      return false;
    };
    return {
      /** The editor still shows the view this write was sent from, as it was. */
      current: () => targetRef() === target && viewEpoch === epoch && !superseded(),
      /**
       * The editor was left and now shows the same target again (closed and
       * reopened, or switched away and back), and has read its record since.
       * That read may have been served before this write landed: an accepted
       * answer is then the truth the view lacks, and nothing else brings it — a
       * satellite's record changes broadcast nothing.
       */
      reshown: () => targetRef() === target && viewEpoch !== epoch
        && readEpoch === viewEpoch && !superseded(),
      /** An earlier write of the same kind is still on its way. */
      earlierPending: () => [...log.pending].some(other => other < seq),
      settle(ok) {
        log.pending.delete(seq);
        if (!ok) log.refused.add(seq);
      },
    };
  }

  // === API CALLS ===
  /**
   * Fetch the complete EQ record for the current target (one GET, one record).
   * Returns null when cancelled / failed.
   */
  async function fetchTargetRecord(signal = null) {
    const result = await apiCall.get(targetBase(), {
      category: 'store',
      message: 'Error fetching equalizer record',
      signal,
    });
    return result.ok ? result.data : null;
  }

  async function fetchPresets() {
    // The builtin preset catalog (labels + gains) is global, not per-target.
    // Per-target custom gains / active preset come from the target record itself.
    const result = await apiCall.get('/api/equalizer/presets', {
      category: 'store',
      message: 'Error fetching equalizer presets',
    });
    if (!result.ok) return [];
    builtinPresets.value = result.data.presets || [];
    return builtinPresets.value;
  }

  async function setEnabledState(enabled) {
    const result = await apiCall.put(`${targetBase()}/enabled`, { enabled }, {
      category: 'store',
      message: 'Error setting equalizer enabled state',
      checkStatus: true,
    });
    return result.ok;
  }

  // === ACTIONS ===
  async function loadStatus() {
    if (loadAbortController) {
      loadAbortController.abort();
    }
    // Held locally as well: after the awaits, `loadAbortController` may already
    // belong to a newer loadStatus, and only identity tells the two apart.
    const ctrl = new AbortController();
    loadAbortController = ctrl;
    const signal = ctrl.signal;
    readEpoch = viewEpoch;

    hasEverLoaded.value = true;
    filtersLoaded.value = false;

    let loaded = false;
    await apiCall('store', 'Error loading equalizer data', async () => {
      // One GET returns the complete record (state, filters, compressor, loudness,
      // mono, active_preset, enabled, custom_gains) for whatever the target is —
      // local DAC, remote client, or zone. No cross-source reconciliation.
      const [record] = await Promise.all([
        fetchTargetRecord(signal),
        fetchPresets(),  // builtin catalog only (labels + gains)
      ]);

      // Cancelled or failed, or superseded while the presets were still in
      // flight — the record then describes a target that is no longer shown.
      // Superseded by a newer load is not failed: that one answers for the
      // target shown. Aborted by cleanup() (controller nulled) applied nothing.
      if (loadAbortController !== ctrl) {
        loaded = loadAbortController !== null;
        return;
      }
      if (record === null) {
        loadFailed.value = true;
        return;
      }

      loadFailed.value = false;
      state.value = record.state || 'disconnected';
      isEqualizerEffectsEnabled.value = record.enabled ?? true;

      // Filters (already in freq/type wire shape from the API).
      if (Array.isArray(record.filters) && record.filters.length > 0) {
        filters.value = record.filters.map(f => ({
          ...f,
          displayName: formatFrequency(f.freq)
        }));
      } else {
        initializeFilters();
      }

      // Advanced settings (preserve defaults for any missing field).
      if (record.compressor) {
        compressor.value = { ...compressor.value, ...record.compressor };
      }
      if (record.loudness) {
        loudness.value = { ...loudness.value, ...record.loudness };
      }
      if (record.mono !== undefined) {
        mono.value = record.mono;
      }
      if (Array.isArray(record.custom_gains)) {
        customGains.value = record.custom_gains;
      }
      activePreset.value = record.active_preset || 'flat';

      // Volume data comes from unifiedAudioStore.volumeState via WebSocket
      // No need to update local cache here

      filtersLoaded.value = true;
      hasRecord.value = true;

      // Snapshot current preset gains for edit detection
      _snapshotPresetGains(activePreset.value);
      // Normally false — leaving the editor discards what was never saved. It is
      // not after a reload took the page away mid-edit, and the record then names
      // a preset the gains no longer match: say so rather than print the preset's
      // name over someone else's curve.
      isPresetEdited.value = _gainsDivergeFromPreset();
      loaded = true;
    });

    // Only this call's own controller is ours to drop. Nulling a newer one
    // leaves cleanup() with nothing to abort on the next target switch.
    if (loadAbortController === ctrl) loadAbortController = null;
    return loaded;
  }

  function updateFilterValue(filterId, field, value) {
    const filter = filters.value.find(f => f.id === filterId);
    if (filter) {
      filter[field] = value;
      if (field === 'freq') {
        filter.displayName = formatFrequency(value);
      }
    }
  }

  // One band write in flight per band and target. A drag asks every 50 ms,
  // and sent as they came the writes raced to the target: one answered late
  // landed after the release and left the DSP on an older gain than the slider.
  // What arrives while one is in flight replaces what is waiting, and leaves
  // when it returns. Keyed by URL, taken when the value is: a target switch
  // neither redirects a waiting value nor drops it, and a drag that starts
  // again after cleanup() joins the writer still running for that band.
  function writeBand(filterId, filterData) {
    const url = `${targetBase()}/filter/${filterId}`;
    let writer = bandWriters.get(url);
    if (!writer) {
      writer = { pending: null, inFlight: null };
      bandWriters.set(url, writer);
    }
    writer.pending = filterData;
    // Started only with something pending, so the drain always reaches its
    // first request before it can finish, and is assigned before that.
    if (!writer.inFlight) writer.inFlight = drainBandWrites(url, writer);
    return writer.inFlight;
  }

  async function drainBandWrites(url, writer) {
    while (writer.pending) {
      const data = writer.pending;
      writer.pending = null;
      await apiCall.put(url, data, {
        category: 'store',
        message: 'Error updating filter',
        checkStatus: true,
      });
    }
    bandWriters.delete(url);
  }

  function throttleStateFor(filterId) {
    let throttleState = filterThrottleMap.get(filterId);
    if (!throttleState) {
      throttleState = { moves: 0 };
      filterThrottleMap.set(filterId, throttleState);
    }
    // A band taken again inside its release guard is being dragged, not released.
    clearTimeout(throttleState.removeTimer);
    clearTimeout(throttleState.throttleTimeout);
    return throttleState;
  }

  function handleFilterThrottled(filterId, filterData) {
    const now = Date.now();
    const throttleState = throttleStateFor(filterId);
    throttleState.moves += 1;

    if (!throttleState.lastRequestTime || (now - throttleState.lastRequestTime) >= THROTTLE_DELAY) {
      writeBand(filterId, filterData);
      throttleState.lastRequestTime = now;
    } else {
      throttleState.throttleTimeout = setTimeout(() => {
        writeBand(filterId, filterData);
        throttleState.lastRequestTime = Date.now();
      }, THROTTLE_DELAY - (now - throttleState.lastRequestTime));
    }
  }

  function clearThrottleForFilter(filterId, throttleState) {
    // Kept a moment after the release so stale echoes of the drag are still
    // ignored; removed only if no later drag has taken the entry over.
    clearTimeout(throttleState.removeTimer);
    throttleState.removeTimer = setTimeout(() => {
      if (filterThrottleMap.get(filterId) === throttleState) filterThrottleMap.delete(filterId);
    }, RELEASE_GUARD_MS);
  }

  function clearAllThrottles() {
    filterThrottleMap.forEach(throttleState => {
      clearTimeout(throttleState.throttleTimeout);
      clearTimeout(throttleState.removeTimer);
    });
    filterThrottleMap.clear();
  }

  async function updateFilter(filterId, field, value) {
    updateFilterValue(filterId, field, value);
    editCount += 1;

    // Track edit state: mark as edited when any filter parameter changes from loaded preset
    if (!isPresetEdited.value && activePreset.value) {
      if (field === 'gain' && originalPresetGains.value) {
        const currentGains = filters.value.map(f => f.gain);
        const edited = currentGains.some((g, i) => g !== originalPresetGains.value[i]);
        if (edited) {
          isPresetEdited.value = true;
        }
      } else if (field !== 'gain') {
        // Freq, Q, or type changes always count as edits
        isPresetEdited.value = true;
      }
    }

    const filter = filters.value.find(f => f.id === filterId);
    if (filter) {
      handleFilterThrottled(filterId, {
        freq: filter.freq,
        gain: filter.gain,
        q: filter.q,
        filter_type: filter.type
      });
    }
  }

  async function finalizeFilterUpdate(filterId) {
    const filter = filters.value.find(f => f.id === filterId);
    if (filter) {
      const throttleState = throttleStateFor(filterId);
      const written = writeBand(filterId, {
        freq: filter.freq,
        gain: filter.gain,
        q: filter.q,
        filter_type: filter.type
      });
      const moves = throttleState.moves;
      // Resolves once the released value is the last one the target received.
      await written;
      // Taken again while the release was being written: that drag's own
      // release clears the entry.
      if (throttleState.moves === moves) clearThrottleForFilter(filterId, throttleState);
    }
  }

  // === PRESET MANAGEMENT ===
  // One uniform route for every target; the response carries the resolved gains.
  const _postPreset = (presetId, message, base = targetBase()) =>
    apiCall.post(`${base}/preset`, { preset_id: presetId }, {
      category: 'store',
      message,
      checkStatus: true,
    });

  // The last preset write (a preset loaded, the custom curve saved) to each
  // target base, while it is in flight: the preset it establishes, the edit
  // count when it left, and whether the target took it.
  const presetWrites = new Map();

  function trackPresetWrite(base, presetId, request) {
    const entry = { presetId, edits: editCount, done: request.then(r => r.ok, () => false) };
    presetWrites.set(base, entry);
    entry.done.then(() => {
      if (presetWrites.get(base) === entry) presetWrites.delete(base);
    });
    return request;
  }

  /** Resolves once every band write already on its way to `base` has landed. */
  function settleBandWrites(base) {
    const prefix = `${base}/filter/`;
    return Promise.all([...bandWriters]
      .filter(([url]) => url.startsWith(prefix))
      .map(([, writer]) => writer.inFlight));
  }

  /**
   * Bring a preset write's answer to the view, through its token. Accepted, it
   * is applied where the view is still the one it left from; where the same
   * target is shown again since, it is applied and the record read back,
   * replacing a read that may predate it. Refused, it supersedes nothing: an
   * earlier preset write still on its way answers for the target, and with
   * none the record is read back — an earlier answer this one superseded while
   * it was in flight was dropped, and the view would show a preset no target
   * holds.
   */
  async function settlePresetWrite(write, result, apply) {
    write.settle(result.ok);
    if (result.ok) {
      if (write.current()) {
        apply();
      } else if (write.reshown()) {
        apply();
        await loadStatus();
      }
    } else if (write.current() && !write.earlierPending()) {
      await loadStatus();
    }
    return result.ok;
  }

  async function loadPreset(presetId) {
    const write = claimWrite('preset');
    const base = targetBase();
    const result = await trackPresetWrite(base, presetId, _postPreset(presetId, 'Error loading preset', base));
    return settlePresetWrite(write, result, () => _applyResponseGains(presetId, result.data.gains));
  }

  /**
   * Drop edits the user never saved, by re-posting the preset they diverged from.
   *
   * An edit is a live preview: every drag is written to the target as it happens,
   * so it survives in the record while `active_preset` still names the preset it
   * left behind. Reopening the editor then read "Acoustic" over gains that are
   * not Acoustic's. Called when the editor is left — closed, or pointed at
   * another target — so the answer is deliberately NOT applied locally: by the
   * time it lands, the state it would write belongs to nobody.
   *
   * A preset write still on its way ("Save", or a preset picked, then the editor
   * left at once) is what the target keeps: `activePreset` and the edited flag
   * only move when it answers, so re-posting the preset they still name would
   * land behind it and undo it. The restore waits for it instead, and drops only
   * the edits made since it left — back to the preset it established — or, if
   * the target refused it, the edits it failed to save.
   */
  async function discardPresetEdits() {
    // Read now: both callers run cleanup() and may switch target right after.
    const base = targetBase();
    const write = presetWrites.get(base);
    const edits = editCount;
    let presetId = isPresetEdited.value ? activePreset.value : null;
    if (!write && !presetId) return false;
    clearAllThrottles();
    if (write && await write.done) {
      presetId = edits !== write.edits ? write.presetId : null;
    }
    if (!presetId) return false;
    // A band write cannot be recalled once sent: the restore waits for them,
    // so it is the last write the target sees.
    await settleBandWrites(base);
    const result = await _postPreset(presetId, 'Error discarding unsaved equalizer edits', base);
    return result.ok;
  }

  /**
   * True when the loaded gains are not the ones the named preset defines.
   * Answers false when there is nothing to compare against (an unknown preset
   * leaves no snapshot): unknown is not edited.
   */
  function _gainsDivergeFromPreset() {
    const reference = originalPresetGains.value;
    if (!reference || reference.length !== filters.value.length) return false;
    return filters.value.some((f, i) => f.gain !== reference[i]);
  }

  /**
   * Apply gains from API response. Updates customGains if needed before applying.
   */
  function _applyResponseGains(presetId, gains) {
    if (presetId === 'custom' && gains) {
      customGains.value = gains;
    }
    activePreset.value = presetId;
    isPresetEdited.value = false;
    _snapshotPresetGains(presetId);
    _applyPresetGains(presetId);
  }

  /**
   * Save current filter gains as the "custom" preset.
   * Posts to the save-custom endpoint, which persists the gains the target
   * holds and sets active_preset — so the band writes on their way go first.
   * The store records the curve on screen when "Save" was pressed; a drag that
   * joins a band write still draining lands before the save too, so the target
   * may keep a little more than that. The view then reads as edited, and
   * leaving the editor re-posts "custom", which is the curve the target saved.
   */
  async function saveCustomPreset() {
    const write = claimWrite('preset');
    const base = targetBase();
    const gains = filters.value.map(f => f.gain);
    const request = settleBandWrites(base).then(() => apiCall.post(`${base}/save-custom`, null, {
      category: 'store',
      message: 'Error saving custom preset',
      checkStatus: true,
    }));
    const result = await trackPresetWrite(base, 'custom', request);
    return settlePresetWrite(write, result, () => {
      activePreset.value = 'custom';
      customGains.value = gains;
      originalPresetGains.value = [...gains];
      // A band moved while the save was on its way is an edit of what it saved.
      isPresetEdited.value = _gainsDivergeFromPreset();
    });
  }

  /**
   * Snapshot the gains for the currently loaded preset (for edit detection).
   * @param {string} presetId - Preset ID
   */
  function _snapshotPresetGains(presetId) {
    if (presetId === 'custom') {
      originalPresetGains.value = [...customGains.value];
    } else {
      const preset = builtinPresets.value.find(p => p.id === presetId);
      if (preset) {
        originalPresetGains.value = [...preset.gains];
      } else {
        originalPresetGains.value = null;
      }
    }
  }

  /**
   * Apply preset gains to local filter values.
   * Used after loading a preset to update the UI immediately.
   */
  function _applyPresetGains(presetId) {
    let gains = null;
    if (presetId === 'custom') {
      gains = customGains.value;
    } else {
      const preset = builtinPresets.value.find(p => p.id === presetId);
      if (preset) {
        gains = preset.gains;
      }
    }

    if (gains && filters.value.length > 0) {
      for (let i = 0; i < gains.length && i < filters.value.length; i++) {
        const filterId = `eq_band_${i.toString().padStart(2, '0')}`;
        const filter = filters.value.find(f => f.id === filterId);
        if (filter) {
          filter.gain = gains[i];
        }
      }
    }
  }

  // === ADVANCED FEATURES ===

  /**
   * Write one effect's settings object to the current target, optimistically:
   * apply locally so the sliders answer the finger. A refusal reads back what
   * the target still holds — the view has already written the dragged value
   * into the store, and a fan-out that failed after the record was saved keeps
   * the new value — and the snapshot is restored only when nothing answers.
   * Nothing is applied once its token lapsed (claimWrite): the target changed
   * or a later write to the same effect is on its way or was taken. `name` is
   * both the path segment and the log noun.
   */
  async function _updateEffect(settingsRef, name, settings) {
    const write = claimWrite(name);
    const previous = { ...settingsRef.value };
    Object.assign(settingsRef.value, settings);

    const result = await apiCall.put(`${targetBase()}/${name}`, settings, {
      category: 'store',
      message: `Error updating ${name}`,
      checkStatus: true,
    });
    write.settle(result.ok);
    if (result.ok) return true;

    if (!write.current()) return false;
    const record = await fetchTargetRecord();
    if (!write.current()) return false;
    if (record?.[name]) {
      settingsRef.value = { ...settingsRef.value, ...record[name] };
    } else {
      Object.assign(settingsRef.value, previous);
    }
    return false;
  }

  const updateCompressor = (settings) => _updateEffect(compressor, 'compressor', settings);
  const updateLoudness = (settings) => _updateEffect(loudness, 'loudness', settings);

  async function updateMono(enabled) {
    const write = claimWrite('mono');
    const previous = mono.value;
    mono.value = enabled;

    const result = await apiCall.put(`${targetBase()}/mono`, { enabled }, {
      category: 'store',
      message: 'Error updating mono',
      checkStatus: true,
    });
    write.settle(result.ok);
    if (result.ok) return true;
    // Only on the view it was taken from: elsewhere `previous` is another
    // target's value, or one a later toggle the target took has already
    // replaced. Read back as _updateEffect does: a satellite that did not take
    // it leaves the new value in the record, resent when it answers again.
    if (!write.current()) return false;
    const record = await fetchTargetRecord();
    if (write.current()) mono.value = record?.mono ?? previous;
    return false;
  }

  // === TARGET MANAGEMENT ===

  async function loadTargets() {
    // availableTargets is a computed delegating to multiroomStore: make sure it
    // has fetched at least once before deriving targets from an empty registry.
    if (!registryStore.isInitialized && !(await registryStore.resync())) return false;

    if (availableTargets.value.length === 0) return true;

    // The selected target survives the modal closing, so it can name a client
    // that has since been forgotten, a zone that was dissolved, or a satellite
    // that went offline. Every read and write is addressed through targetRef():
    // a stale MAC 404s the whole page — and the record GET failing silently
    // leaves the previous target's EQ on screen — while an offline satellite's
    // record reads `disconnected`, which holds the modal on its spinner. Drop
    // it here, where a valid target is this function's job. A zone is kept
    // whoever represents it: it reads the local DSP. A resync can drop it under
    // an open modal, so the drop is a target switch: what is still throttled
    // for the old target goes with it rather than through the new one.
    const selected = availableTargets.value.find(t => t.id === selectedTarget.value);
    if (selectedTarget.value && (!selected || (!selected.online && selectsRemoteClient()))) {
      cleanup();
      selectedTarget.value = null;
    }

    // Auto-select local client if no target selected
    if (!selectedTarget.value) {
      const localTarget = availableTargets.value.find(t => t.is_local);
      if (localTarget) {
        selectedTarget.value = localTarget.id;
      }
    }
    return true;
  }

  async function selectTarget(targetId) {
    if (targetId === selectedTarget.value) return;

    // Addressed to the outgoing target, which is still the selected one here;
    // not awaited, so the tab switch does not wait on a write nobody reads.
    discardPresetEdits();

    cleanup();
    selectedTarget.value = targetId;

    // The record is the source of truth: one GET reflects the selected target,
    // the master toggle included. (Satellites are kept in sync by writes +
    // reconnect re-push, not a restore-on-select.)
    await loadStatus();
  }

  // === SPEAKER TYPE / CROSSOVER MANAGEMENT ===

  /**
   * Get the speaker type for a client
   * @param {string} clientId - Client ID (mac_id)
   * @returns {string} Speaker type: 'satellite', 'bookshelf', 'tower', or 'subwoofer'
   */
  function getClientSpeakerType(clientId) {
    const client = registryStore.clientList.find(c => c.mac_id && c.mac_id === clientId);
    return client?.speaker_type || 'bookshelf';
  }

  /**
   * Update crossover frequency for a zone. The new value comes back to the UI
   * on the zone itself: the backend writes it through the registry, which
   * broadcasts `multiroom.zone_changed` with the enriched zone.
   * @param {string} zoneId - Zone ID
   * @param {number|null} frequency - Crossover frequency in Hz (40-200), or
   *   null to hand the zone back to auto (derived from its speaker types)
   * @returns {Promise<{ok: boolean, status: number|null}>} The verdict, and the
   *   HTTP status of a refusal: a 502 is a member that did not take a pin the
   *   zone has recorded (it is applied at that member's next reconnection), so
   *   the screen says "saved" rather than "not saved" (ClientEdit). null when
   *   no HTTP answer came.
   */
  async function setZoneCrossoverFrequency(zoneId, frequency, { errorRef } = {}) {
    // Explicit zone token rather than targetBase(): the caller names the zone,
    // which is not necessarily the currently selected target.
    const url = `/api/equalizer/target/${ZONE_PREFIX}${zoneId}/crossover`;
    const result = await apiCall.put(url, { frequency }, {
      category: 'store',
      message: 'Error setting zone crossover',
      errorRef,
    });
    return { ok: result.ok, status: result.error?.status ?? null };
  }

  // === WEBSOCKET HANDLERS ===

  /**
   * Handle equalizer changed events from multiroom category.
   * Updates local equalizer state when the event is addressed to the target on
   * screen (isAddressedToSelection).
   * Consumes the validated payload from parsedOn (schema: multiroom.equalizer_changed).
   * @param {{ target_type: "zone"|"client", target_id: string,
   *   equalizer_settings: { filters?, compressor?, loudness?, mono?, active_preset?,
   *   enabled?, custom_gains? } }} payload
   */
  function handleEqualizerChanged(payload) {
    const { target_type, target_id, equalizer_settings } = payload;
    if (!equalizer_settings) return;
    if (!isAddressedToSelection(target_type, target_id)) return;

    // A remote client's master flag lives in its record. The local unit's and a
    // zone's are announced by enabled_changed / zone_enabled_changed instead.
    if (equalizer_settings.enabled !== undefined
        && target_type === 'client' && targetRef() !== LOCAL_TARGET) {
      isEqualizerEffectsEnabled.value = equalizer_settings.enabled;
    }

    // Update local equalizer state from received settings
    if (equalizer_settings.filters && Array.isArray(equalizer_settings.filters)) {
      for (const filterData of equalizer_settings.filters) {
        // Skip if this specific filter is being actively edited (avoids echo conflicts)
        if (filterThrottleMap.has(filterData.id)) continue;

        const filter = filters.value.find(f => f.id === filterData.id);
        if (filter) {
          // Only update if values actually changed (avoids unnecessary reactivity triggers)
          if (filterData.freq !== undefined && filter.freq !== filterData.freq) {
            filter.freq = filterData.freq;
            filter.displayName = formatFrequency(filterData.freq);
          }
          if (filterData.gain !== undefined && filter.gain !== filterData.gain) filter.gain = filterData.gain;
          if (filterData.q !== undefined && filter.q !== filterData.q) filter.q = filterData.q;
          if (filterData.type !== undefined && filter.type !== filterData.type) filter.type = filterData.type;
        }
      }
    }

    if (equalizer_settings.compressor) {
      Object.assign(compressor.value, equalizer_settings.compressor);
    }

    if (equalizer_settings.loudness) {
      Object.assign(loudness.value, equalizer_settings.loudness);
    }

    if (equalizer_settings.mono !== undefined) {
      mono.value = equalizer_settings.mono;
    }

    // Before the preset: "custom" is snapshotted from these gains. A save over
    // "custom" keeps the name, so the block below skips it: snapshot it here.
    if (Array.isArray(equalizer_settings.custom_gains)) {
      customGains.value = equalizer_settings.custom_gains;
      if (activePreset.value === 'custom') _snapshotPresetGains('custom');
    }

    // Update active preset if it actually changed (avoid resetting edit state on echo)
    if (equalizer_settings.active_preset !== undefined && equalizer_settings.active_preset !== activePreset.value) {
      activePreset.value = equalizer_settings.active_preset;
      isPresetEdited.value = false;
      _snapshotPresetGains(equalizer_settings.active_preset);
    }
  }

  /**
   * `equalizer/state_changed` is the LOCAL CamillaDSP's connection and carries
   * no target. It speaks for the local DAC and a zone, which read that daemon,
   * never for a satellite, whose state comes from its own status
   * (api/equalizer.py::get_target_equalizer).
   */
  function handleStateChanged(payload) {
    if (selectsRemoteClient()) return;
    state.value = payload.state;
  }

  /**
   * Handle pushed level samples while the monitor is armed.
   * Schema in @/schemas/ws.js → 'equalizer.levels'.
   * @param {{available: boolean, signal_peak: number[], output_peak: number[]}} payload
   */
  function handleLevelsChanged(payload) {
    if (metersSilenced) return;
    signalPeak.value = payload.available ? payload.signal_peak : [-80, -80];
    outputPeak.value = payload.available ? payload.output_peak : [-80, -80];
  }

  /**
   * The clients the meters aggregate for a selection: its unmuted members (a
   * client with no volume state yet counts as unmuted), or null when every one
   * of them is muted. Never [] for a non-empty selection — the backend reads an
   * empty list as the local DAC.
   * @param {string[]} selectedIds
   * @returns {string[] | null}
   */
  function meterClientIds(selectedIds) {
    const audible = selectedIds.filter(id => !audioStore.volumeState.clients[id]?.mute);
    return selectedIds.length > 0 && audible.length === 0 ? null : audible;
  }

  /**
   * Keepalive for the backend levels monitor (WS push, ~4 Hz). Open meter
   * views re-call this every few seconds; the backend stops sampling ~15 s
   * after the last call. A selection whose every client is muted arms nothing
   * and holds the meters at the floor.
   * @param {string[]} selectedIds - the selected clients, muted ones included
   */
  async function keepLevelsMonitorAlive(selectedIds = []) {
    const clientIds = meterClientIds(selectedIds);
    metersSilenced = clientIds === null;
    if (metersSilenced) {
      signalPeak.value = [-80, -80];
      outputPeak.value = [-80, -80];
      return;
    }
    await apiCall.post('/api/equalizer/levels/monitor', { client_ids: clientIds }, {
      category: 'equalizer',
      message: 'Error arming levels monitor',
      logLevel: 'debug',
    });
  }

  // === CLEANUP ===
  function cancelPending() {
    if (loadAbortController) {
      loadAbortController.abort();
      loadAbortController = null;
    }
    clearAllThrottles();
  }

  function cleanup() {
    cancelPending();
    // Every write's answer still on its way now belongs to a view that is gone.
    viewEpoch += 1;
    filtersLoaded.value = false;
    hasRecord.value = false;
    loadFailed.value = false;
    state.value = null;

    // Reset equalizer state to defaults to prevent showing stale data while loading
    // This ensures users see flat/disabled state instead of previous zone's settings
    for (const filter of filters.value) {
      filter.gain = 0;
    }
    loudness.value = { enabled: false, low_boost: 8, high_boost: 5 };
    compressor.value = { enabled: false, threshold: -20, ratio: 4, attack: 10, release: 100, makeup_gain: 0 };
    mono.value = false;
    activePreset.value = 'flat';
    isPresetEdited.value = false;
    originalPresetGains.value = null;
  }

  // === EQUALIZER EFFECTS ENABLE/DISABLE ===
  async function toggleEqualizerEffectsEnabled(enabled) {
    if (isTogglingEnabled.value) return false;

    const previousState = isEqualizerEffectsEnabled.value;
    isTogglingEnabled.value = true;
    isEqualizerEffectsEnabled.value = enabled;

    // One uniform write for every target (local / remote / zone).
    const success = await setEnabledState(enabled);

    if (success) {
      if (enabled) {
        await loadStatus();
      } else {
        // The bypass leaves the record as it is, so the controls keep it: reset,
        // they snapped to the defaults while the view faded out, and came back
        // on them until the reload landed.
        cancelPending();
      }
    } else if (!(await loadStatus())) {
      // A refused zone toggle may still have moved some members, and the zone
      // reads as their conjunction: what holds is read back, not assumed. Only
      // when nothing answers is the write taken as never having landed.
      isEqualizerEffectsEnabled.value = previousState;
    }

    isTogglingEnabled.value = false;
    return success;
  }

  /**
   * `equalizer/enabled_changed` is the LOCAL DAC's master bypass (broadcast by
   * routing.py's set_equalizer_effects_enabled, also reached by toggling the
   * Equalizer dock app). It carries no target, so adopting it while a satellite
   * or a zone is displayed would report that target as bypassed when it is not:
   * a zone announces through `zone_enabled_changed`, a remote client through its
   * own record.
   */
  function handleEnabledChanged(event) {
    if (targetRef() !== LOCAL_TARGET) return;
    if (event.data && event.data.enabled !== undefined) {
      isEqualizerEffectsEnabled.value = event.data.enabled;
    }
  }

  function handleZoneEnabledChanged(event) {
    if (!event.data) return;
    const { zone_id, enabled } = event.data;
    if (enabled === undefined) return;

    // The zone's toggle leaves its detached members alone (eq_independent).
    if (isAddressedToSelection('zone', zone_id)) {
      isEqualizerEffectsEnabled.value = enabled;
    }
  }

  async function resync() {
    // Lazily loaded: EqualizerModal calls loadStatus() when it opens. Refetching
    // a store the user never opened costs two requests on every reconnect and
    // tab return, and heals nothing — same gate as radioStore/musicLibraryStore.
    if (!hasEverLoaded.value) return true;
    // Targets first, same order as the modal's own mount: a client forgotten or
    // a zone dissolved while we were away leaves selectedTarget naming something
    // that no longer exists, and every read below is addressed through it.
    if (!(await loadTargets())) return false;
    return loadStatus();
  }

  return {
    resync,
    // State
    filters,
    activePreset,
    filtersLoaded,
    hasRecord,
    loadFailed,
    signalPeak,
    outputPeak,

    // Equalizer Effects Enabled State
    isEqualizerEffectsEnabled,
    isTogglingEnabled,

    // Advanced Equalizer State
    compressor,
    loudness,
    mono,

    // Multi-client support
    selectedTarget,
    availableTargets,

    // Computed
    isConnected,

    // Actions
    initializeFilters,
    loadStatus,
    updateFilter,
    finalizeFilterUpdate,
    cleanup,

    // Equalizer Effects Enable/Disable
    toggleEqualizerEffectsEnabled,

    // Target Management
    loadTargets,
    selectTarget,

    // Speaker Type / Crossover Management
    getClientSpeakerType,
    setZoneCrossoverFrequency,

    // Preset Management
    builtinPresets,
    isCustomMode,
    isPresetEdited,
    loadPreset,
    discardPresetEdits,
    saveCustomPreset,

    // Advanced Features
    updateCompressor,
    updateLoudness,
    updateMono,

    // Levels monitor
    meterClientIds,
    keepLevelsMonitorAlive,

    // WebSocket Handlers
    handleEqualizerChanged,
    handleStateChanged,
    handleLevelsChanged,
    handleEnabledChanged,
    handleZoneEnabledChanged
  };
});
