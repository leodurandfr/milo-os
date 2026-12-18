<!-- frontend/src/components/multiroom/MultiroomItem.vue -->
<template>
  <div class="multiroom-item" :class="{ 'is-zone': isZone, 'is-expanded': isExpanded, 'glass-shell': glass }">
    <!-- ZONE/CLIENT HEADER ROW (always visible) -->
    <div class="item-header">
      <!-- Icon column: expand button (zones) OR speaker icon (standalone clients) -->
      <div class="icon-column">
        <!-- Skeleton shimmer -->
        <div
          class="icon-skeleton shimmer"
          :class="{ 'visible': isLoading }"
        ></div>

        <!-- Real content -->
        <div
          class="icon-content"
          :class="{ 'visible': !isLoading }"
        >
          <!-- Expand button (zones only) -->
          <button
            v-if="canExpand"
            type="button"
            class="expand-button"
            :class="{ 'expanded': isExpanded }"
            @click="toggleExpand"
          >
            <SvgIcon name="caretDown" :size="24" />
          </button>

          <!-- Speaker icon (standalone clients only) -->
          <div
            v-else-if="!isZone"
            class="client-icon"
            :class="{ 'muted': client.equalizerMuted, 'offline': !client.online }"
          >
            <SvgIcon :name="getSpeakerIcon(clientSpeakerType)" :size="24" />
          </div>
        </div>
      </div>

      <!-- CLIENT NAME -->
      <div class="client-name-wrapper" :class="{ 'is-zone': isZone }">
        <!-- Skeleton wrapper -->
        <div
          class="client-name-skeletons"
          :class="{ 'visible': isLoading }"
        >
          <div class="item-name-skeleton shimmer"></div>
        </div>

        <!-- Real content -->
        <div
          class="client-name heading-3"
          :class="{
            'visible': !isLoading,
            'muted': client.equalizerMuted,
            'offline': isOffline
          }"
        >
          <span class="item-name">{{ client.name }}</span>
        </div>
      </div>

      <!-- VOLUME CONTROL (zone average or single client) -->
      <div class="volume-wrapper">
        <!-- Skeleton shimmer -->
        <div
          class="volume-skeleton shimmer"
          :class="{ 'visible': isLoading }"
        ></div>

        <!-- Real content: the loading cross-fade is this layer's, the swap
             between its three states (a client coming online) the Transition's -->
        <div class="volume-content" :class="{ 'visible': !isLoading }">
          <Transition name="swap">
            <!-- Offline indicator (offline clients, zones with no member reachable) -->
            <div v-if="isOffline" class="client-offline text-mono-small">
              {{ t('multiroom.offline') }}
            </div>

            <!-- External volume indicator (DAC clients or all-DAC zones) -->
            <div v-else-if="isExternalVolume" class="client-external-volume text-mono-small">
              {{ t('multiroom.externalVolume') }}
            </div>

            <!-- Online clients or zones -->
            <div v-else class="volume-control">
              <RangeSlider
                :model-value="displayVolume"
                :min="sliderMin"
                :max="sliderMax"
                :step="1"
                :disabled="isLoading"
                :muted="client.equalizerMuted"
                unit="dB"
                follow
                @input="handleVolumeInput"
                @drag-end="handleVolumeRelease"
              />
            </div>
          </Transition>
        </div>
      </div>

      <!-- TOGGLE CONTROL -->
      <div class="toggle-wrapper">
        <!-- Skeleton shimmer -->
        <div
          class="toggle-skeleton shimmer"
          :class="{ 'visible': isLoading }"
        ></div>

        <!-- Real content -->
        <div
          class="control-toggle"
          :class="{ 'visible': !isLoading }"
        >
          <Transition name="swap">
            <Toggle
              v-if="!isOffline"
              :model-value="!client.equalizerMuted"
              variant="secondary"
              :disabled="isLoading"
              @change="handleMuteToggle"
            />
            <div v-else class="toggle-offline-placeholder"></div>
          </Transition>
        </div>
      </div>
    </div>

    <!-- EXPANDED CLIENT LIST - height wrapper: px while it animates, then
         auto (see toggleExpand) -->
    <div
      ref="expandedWrapperRef"
      class="expanded-wrapper"
      @transitionend.self="onWrapperTransitionEnd"
      @transitioncancel.self="onWrapperTransitionCancel"
    >
      <!-- Content always rendered when data exists (for measurement), visibility controlled by CSS -->
      <div
        v-if="zoneClientDetails?.length > 1"
        ref="expandedContentRef"
        class="expanded-clients"
        :class="{ 'is-visible': isExpanded }"
      >
        <div
          v-for="(zoneClient, index) in zoneClientDetails"
          :key="zoneClient.mac_id"
          class="client-row"
          :style="{ '--row-delay': `${Math.round(index * rowDelayStep)}ms` }"
        >
          <!-- Speaker icon -->
          <div class="client-icon" :class="{ 'muted': zoneClient.equalizerMuted, 'offline': !zoneClient.online }">
            <SvgIcon :name="getSpeakerIcon(zoneClient.speakerType)" :size="24" />
          </div>

          <!-- Client name -->
          <span
            class="client-row-name heading-3"
            :class="{ 'muted': zoneClient.equalizerMuted, 'offline': !zoneClient.online }"
          >
            {{ zoneClient.name }}
          </span>

          <!-- One grid cell each, its states stacked in it, so a swap
               cross-fades without moving the row's columns -->
          <div class="client-volume-cell">
            <Transition name="swap">
              <!-- Offline indicator (when offline) -->
              <div v-if="!zoneClient.online" class="client-offline text-mono-small">
                {{ t('multiroom.offline') }}
              </div>

              <!-- Volume not managed indicator (DAC client) -->
              <div v-else-if="zoneClient.volume_control === false" class="client-external-volume text-mono-small">
                {{ t('multiroom.externalVolume') }}
              </div>

              <!-- Client volume slider (when online) -->
              <div v-else class="client-volume">
                <RangeSlider
                  :model-value="getClientDisplayVolume(zoneClient.mac_id, zoneClient.equalizerVolume)"
                  :min="sliderMin"
                  :max="sliderMax"
                  :step="1"
                  :disabled="isLoading"
                  :muted="zoneClient.equalizerMuted"
                  unit="dB"
                  follow
                  @input="(v) => handleClientVolumeInput(zoneClient.mac_id, v)"
                  @drag-end="handleClientVolumeRelease(zoneClient.mac_id)"
                />
              </div>
            </Transition>
          </div>

          <!-- Client mute toggle (online) or offline placeholder -->
          <div class="client-toggle-cell">
            <Transition name="swap">
              <Toggle
                v-if="zoneClient.online"
                :model-value="!zoneClient.equalizerMuted"
                variant="secondary"
                :disabled="isLoading"
                @change="(enabled) => handleClientMuteToggle(zoneClient.mac_id, !enabled)"
              />
              <div v-else class="toggle-offline-placeholder"></div>
            </Transition>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup>
import { ref, computed, watch, inject } from 'vue';
import RangeSlider from '@/components/ui/RangeSlider.vue';
import Toggle from '@/components/ui/Toggle.vue';
import SvgIcon from '@/components/ui/SvgIcon.vue';
import { useSettingsStore } from '@/stores/settingsStore';
import { useEqualizerStore } from '@/stores/equalizerStore';
import { useVolumeThrottle, useVolumeThrottleMap } from '@/composables/useVolumeThrottle';
import { useTimer } from '@/composables/useTimer';
import { useI18n } from '@/services/i18n';
import { useModalGlass } from '@/composables/useModalGlass';
import { moveZoneTo } from '@/utils/multiroomZone';
import { COLLAPSE_FOLLOW_MS } from '@/constants/collapse';

const { t } = useI18n();
const glass = useModalGlass();
const timer = useTimer();
const settingsStore = useSettingsStore();
const equalizerStore = useEqualizerStore();

const props = defineProps({
  client: {
    type: Object,
    default: () => ({})
  },
  isLoading: {
    type: Boolean,
    default: false
  },
  // Whether this item represents a zone (multiple linked clients)
  isZone: {
    type: Boolean,
    default: false
  },
  // Detailed client list for expanded view
  // [{mac_id, name, equalizerVolume, equalizerMuted, speakerType, online}]
  zoneClientDetails: {
    type: Array,
    default: null
  }
});

const emit = defineEmits([
  'volume-change',
  'mute-toggle',
  'client-volume-change',
  'client-mute-toggle'
]);

// Modal height coordination (null outside a Modal). Both directions run the SAME
// mechanism: the wrapper animates its own height 0 ↔ full while the modal clip moves by
// the same delta on the same curve, so frame and content are equal at every frame. The
// curve itself is per-direction — see COLLAPSE_TRANSITION.
const springHeightDelta = inject('modalSpringHeightDelta', null);

// === LOCAL STATE ===
const isExpanded = ref(false);
const localDisplayVolume = ref(null);
const clientLocalVolumes = ref({});
// Where a zone drag puts each member (macId -> dB), shown on the members'
// sliders while the zone's own thumb is local: the zone sends a target every
// 80 ms and each member's level only comes back with its echo, so the members
// stepped one round trip behind the finger. Each input moves them from where
// the previous one left them, as each send moves them on the server.
const zonePreview = ref(null);
// The gesture that moved this row last, 'zone' or 'client': after a member's
// drag the zone's thumb shows the average the members' thumbs make, computed
// here at each input, rather than the server's average, which comes back one
// echo behind and moved the zone's thumb in steps.
const lastGesture = ref(null);

// Ref for measuring expanded content height
const expandedContentRef = ref(null);
// The wrapper's height is written here, not bound: px while it animates, since
// a spring needs two numbers, and `auto` once it has landed open.
const expandedWrapperRef = ref(null);

// A released value waits for the server to confirm it — unless a gesture that
// moves it came after: a zone move shifts every client, a client move shifts
// the zone's average (never another client's level). The echo that would
// confirm it then never comes, and the slider stayed pinned until the 2s
// fallback. Superseded, it gives way to the first level the server announces
// for it.
let zoneSuperseded = false;
const clientsSuperseded = new Set();

// Clear local volume when backend confirms the update (via WebSocket)
watch(
  () => props.client.equalizerVolume,
  (newServerVolume) => {
    // If we have a pending local value and server now matches (within 1dB
    // tolerance) — never mid-drag: an echo lags the thumb.
    if (localDisplayVolume.value !== null && !zoneDragging && newServerVolume != null) {
      const diff = Math.abs(newServerVolume - localDisplayVolume.value);
      if (diff <= 1 || zoneSuperseded) {
        // Backend confirmed our value, clear local state
        localDisplayVolume.value = null;
      }
    }
  }
);

// === THROTTLE MANAGEMENT (unified via composable) ===
// Zone header slider: MEDIUM preset (80ms throttle, 300ms final)
const { throttledFn: throttledZoneVolume, flush: flushZoneVolume } = useVolumeThrottle(
  (volumeDb) => {
    if (!props.isLoading) {
      // Use mac_id as the unique identifier (id is undefined for all clients)
      emit('volume-change', props.client.mac_id, volumeDb, { isZone: props.isZone });
    }
  },
  'MEDIUM'
);

// Individual client sliders: use throttle map with FAST preset (50ms throttle, 150ms final)
const { getThrottledFn: getClientThrottledFn, flush: flushClientVolume } = useVolumeThrottleMap(
  (clientMacId) => (value) => {
    emit('client-volume-change', clientMacId, value);
  },
  'FAST'
);

// === COMPUTED ===
// Check if zone can be expanded (has client details with multiple clients)
const canExpand = computed(() => props.isZone && props.zoneClientDetails?.length > 1);

// A zone with no member reachable has no level and no mute the server counts.
const isOffline = computed(() => {
  if (props.isZone) return props.client.zoneLevel === 'offline';
  return !props.client.online;
});

// DAC mode: external amplifier manages volume
const isExternalVolume = computed(() => {
  if (props.isZone) return props.client.zoneLevel === 'external';
  return props.client.volume_control === false;
});

// Slider configuration - always in dB, respecting volume limits
const sliderMin = computed(() => settingsStore.volumeLimits.min_db);
const sliderMax = computed(() => settingsStore.volumeLimits.max_db);

// Per-row delay of the expand stagger. 60ms reads as a stagger where 40 did not, but
// the TOTAL is what must stay bounded: the reveal is over at ~170ms, so a zone with
// many clients compresses the step rather than pushing its last rows into an already
// open box — the exact defect a flat `index * 90ms` produced.
const rowDelayStep = computed(() => {
  const count = props.zoneClientDetails?.length || 0;
  return count > 1 ? Math.min(60, 180 / (count - 1)) : 0;
});

// Speaker type for standalone client (not zone)
const clientSpeakerType = computed(() => {
  if (props.isZone) return null;
  return equalizerStore.getClientSpeakerType(props.client.mac_id) || 'bookshelf';
});

// The zone's average as the members' thumbs show it, while a member's local
// value (held by a finger, or waiting for its echo) is among them: null else.
const clientDragAverage = computed(() => {
  if (!props.isZone || lastGesture.value !== 'client') return null;
  if (Object.keys(clientLocalVolumes.value).length === 0) return null;
  const levels = Object.entries(zoneMemberLevels())
    .map(([macId, serverVolume]) => clientLocalVolumes.value[macId] ?? zonePreview.value?.[macId] ?? serverVolume);
  if (levels.length === 0) return null;
  return levels.reduce((sum, db) => sum + db, 0) / levels.length;
});

// Volume is always in dB (zone average or single client)
const displayVolume = computed(() => {
  if (clientDragAverage.value !== null) {
    return clampToSlider(clientDragAverage.value);
  }
  if (localDisplayVolume.value !== null) {
    return localDisplayVolume.value;
  }

  return clampToSlider(props.client.equalizerVolume);
});

// === HELPERS ===
// A level the server sends is within the limits; a default drawn before it
// arrives (DEFAULT_VOLUME_DB) may not be, and the thumb must stay on the track.
function clampToSlider(volumeDb) {
  return Math.max(sliderMin.value, Math.min(sliderMax.value, Math.round(volumeDb)));
}

function getSpeakerIcon(speakerType) {
  const iconMap = {
    satellite: 'speakerSatellite',
    bookshelf: 'speakerShelf',
    tower: 'speakerColumn',
    subwoofer: 'speakerSub'
  };
  return iconMap[speakerType] || 'speakerShelf';
}

// Get display volume for individual client (uses local value during drag)
function getClientDisplayVolume(macId, serverVolume) {
  if (clientLocalVolumes.value[macId] !== undefined) {
    return clientLocalVolumes.value[macId];
  }
  const previewed = zonePreview.value?.[macId];
  return clampToSlider(previewed ?? serverVolume);
}

// The members the server's average counts, at their current levels: the base a
// zone drag's first input moves.
function zoneMemberLevels() {
  return Object.fromEntries((props.zoneClientDetails || [])
    .filter(zoneClient => zoneClient.online && zoneClient.volume_control !== false)
    .map(zoneClient => [zoneClient.mac_id, zoneClient.equalizerVolume]));
}

// === ZONE HEADER HANDLERS ===
// A height that LANDS on 0 cannot render an overshooting spring: CSS clamps the negative
// lobe away, so the rows are already gone ~170ms in while the curve still has 650ms to
// run — and the modal clip, whose own height stays positive, plays that lobe for real
// (it dips ~7% of the rows' height below its target, holds, then springs back up). Hence
// a monotone curve for the collapse, written identically on the wrapper (CSS below) and
// on the clip; only the expand, where both sides can overshoot, keeps the bounce.
const COLLAPSE_TRANSITION = 'height var(--transition-medium)';
// Follow window (COLLAPSE_FOLLOW_MS): the 300ms collapse plus a margin. Nothing wobbles
// afterwards, so there is no reason to hold the clip away from the observer for the
// spring's full 900ms.

function toggleExpand() {
  const wrapper = expandedWrapperRef.value;
  if (!canExpand.value || !expandedContentRef.value || !wrapper) return;

  // Measure BEFORE mutating: the rows sit at their natural height either way (the
  // wrapper clips them, it doesn't compress them). The delta is the rows height and
  // nothing else — the item's own box is the same expanded or not, so there is no
  // padding correction to apply here.
  const fullHeight = expandedContentRef.value.offsetHeight;
  const opening = !isExpanded.value;

  // Settled open, the height is `auto`, which no transition starts from: pin what
  // is on screen (mid-animation included) and commit it before the new target.
  wrapper.style.height = `${wrapper.offsetHeight}px`;
  wrapper.getBoundingClientRect();

  springHeightDelta?.(
    opening ? fullHeight : -fullHeight,
    opening ? {} : { transition: COLLAPSE_TRANSITION, durationMs: COLLAPSE_FOLLOW_MS }
  );
  isExpanded.value = opening;
  wrapper.style.height = opening ? `${fullHeight}px` : '0px';
}

// Landed open, the height goes back to CSS (auto), as Collapse.vue does: a px
// height kept from the click cut the last member rows when they grew later — a
// phone turned across MOBILE_QUERY puts each row on two lines — and hid a
// member added from another screen until the zone was folded and unfolded.
function onWrapperTransitionEnd(event) {
  if (event.propertyName === 'height' && isExpanded.value) {
    expandedWrapperRef.value.style.height = 'auto';
  }
}

// A reversal cancels too, and keeps its new target; only a transition cut by the
// item leaving the screen would otherwise leave the px height for good.
function onWrapperTransitionCancel(event) {
  const wrapper = expandedWrapperRef.value;
  if (event.propertyName === 'height' && isExpanded.value && !wrapper.checkVisibility()) {
    wrapper.style.height = 'auto';
  }
}

// Released on `drag-end`, which every gesture ends with: `change` is emitted
// only when the thumb ends away from where it started, and a gesture waiting
// for it kept its local value — the slider pinned — for good.
let zoneDragging = false;

// Same for the zone slider, which gives way to the offline or external-volume label.
watch(() => isOffline.value || isExternalVolume.value, (labelled) => {
  if (labelled) {
    zoneDragging = false;
    localDisplayVolume.value = null;
  }
});

function handleVolumeInput(newDisplayVolume) {
  zoneDragging = true;
  lastGesture.value = 'zone';
  zoneSuperseded = false;
  for (const macId of Object.keys(clientLocalVolumes.value)) {
    if (!clientsDragging.has(macId)) clientsSuperseded.add(macId);
  }
  localDisplayVolume.value = newDisplayVolume;
  if (props.isZone) {
    zonePreview.value = moveZoneTo(zonePreview.value ?? zoneMemberLevels(), newDisplayVolume, {
      min: sliderMin.value, max: sliderMax.value,
    });
  }
  throttledZoneVolume(newDisplayVolume);
}

// The preview lives exactly as long as the zone's local value: until the
// server's average confirms the released one, when the members' echoes are in.
watch(localDisplayVolume, (local) => {
  if (local === null) zonePreview.value = null;
});

function handleVolumeRelease() {
  zoneDragging = false;
  // Keep showing the user's chosen value until the backend confirms it (the
  // watcher above). The released value reaches the parent once: either the
  // throttle already sent it (and the flush finds nothing left) or the flush
  // sends it. Never both.
  flushZoneVolume();
  // Fallback: clear local value after 2s if WebSocket didn't confirm
  const released = localDisplayVolume.value;
  timer.setTimeout(() => {
    if (localDisplayVolume.value === released) {
      localDisplayVolume.value = null;
    }
  }, 2000);
}

function handleMuteToggle(enabled) {
  if (!props.isLoading) {
    const newMuted = !enabled;
    // Use mac_id as the unique identifier (id is undefined for all clients)
    emit('mute-toggle', props.client.mac_id, newMuted, { isZone: props.isZone });
  }
}

// === INDIVIDUAL CLIENT HANDLERS (expanded view) ===
// The client sliders held by a finger: their local value stays whatever the
// server echoes meanwhile, since an echo lags the thumb.
const clientsDragging = new Set();

function handleClientVolumeInput(clientMacId, value) {
  // Update local display volume for smooth UI
  clientsDragging.add(clientMacId);
  clientsSuperseded.delete(clientMacId);
  lastGesture.value = 'client';
  if (localDisplayVolume.value !== null && !zoneDragging) zoneSuperseded = true;
  clientLocalVolumes.value[clientMacId] = value;
  getClientThrottledFn(clientMacId)(value);
}

function clearClientLocalVolume(clientMacId) {
  clientsSuperseded.delete(clientMacId);
  // Reassign the object to guarantee Vue 3 reactivity
  const { [clientMacId]: _, ...rest } = clientLocalVolumes.value;
  clientLocalVolumes.value = rest;
}

function handleClientVolumeRelease(clientMacId) {
  // Same as the zone slider: the released value is sent once (by the throttle
  // or by this flush), and shown until the server confirms it. Cleared at
  // once, the thumb jumped back to the last echo, then forward again.
  clientsDragging.delete(clientMacId);
  flushClientVolume(clientMacId);
  const released = clientLocalVolumes.value[clientMacId];
  timer.setTimeout(() => {
    if (clientLocalVolumes.value[clientMacId] === released) clearClientLocalVolume(clientMacId);
  }, 2000);
}

// A client's local value leaves once the server's level has caught up with it
// — or at once when its slider is gone (offline, DAC, out of the zone): a
// slider that leaves while nobody holds it sends no `drag-end` to clear it,
// and the value left would be shown against every echo when it comes back.
watch(
  () => props.zoneClientDetails,
  (details, previous) => {
    // The rows are rebuilt on every volume event: "moved" is this client's
    // level differing from the previous build, not the watcher firing.
    const before = clientsSuperseded.size
      ? new Map((previous || []).map(zoneClient => [zoneClient.mac_id, zoneClient.equalizerVolume]))
      : null;
    const shown = new Set((details || [])
      .filter(zoneClient => zoneClient.online && zoneClient.volume_control !== false)
      .map(zoneClient => zoneClient.mac_id));
    for (const macId of Object.keys(clientLocalVolumes.value)) {
      if (!shown.has(macId)) {
        clientsDragging.delete(macId);
        clearClientLocalVolume(macId);
      }
    }
    for (const zoneClient of details || []) {
      const macId = zoneClient.mac_id;
      const local = clientLocalVolumes.value[macId];
      if (local === undefined || clientsDragging.has(macId)) continue;
      const confirmed = Math.abs(zoneClient.equalizerVolume - local) <= 1;
      const movedSinceSuperseded = clientsSuperseded.has(macId) && before?.has(macId)
        && before.get(macId) !== zoneClient.equalizerVolume;
      if (confirmed || movedSinceSuperseded) clearClientLocalVolume(macId);
    }
  }
);

function handleClientMuteToggle(clientMacId, muted) {
  emit('client-mute-toggle', clientMacId, muted);
}

// Note: Cleanup handled automatically by useVolumeThrottle and useVolumeThrottleMap composables
</script>

<style scoped>
/* The bottom padding lives on the header (and on .expanded-clients), never on the item
   itself: the item's box must not change when the zone expands, or the height delta and
   the spring would have to carry a correction that silently tracks --space-04. */
.multiroom-item {
  display: flex;
  flex-direction: column;
  border-radius: var(--radius-06);
  padding: var(--space-04) var(--space-04) 0;
  background: var(--color-surface);
  /* One name column for every row, zone, client or skeleton alike: a width
     read from the names changed under the skeletons as the real rows came in,
     and differed from one row to the next. About 13 characters fit; a longer
     name fades out over its last few (below). */
  --name-column: 140px;
}

/* Laid straight on a modal's veil: a pane of glass (useModalGlass). */
.multiroom-item.glass-shell {
  background: var(--color-shell);
}

/* === ITEM HEADER (zone/client row) === */
.item-header {
  display: grid;
  grid-template-columns: 40px var(--name-column) 1fr auto;
  align-items: center;
  gap: var(--space-04);
  min-height: 40px;
  padding-bottom: var(--space-04);
}

/* === ICON COLUMN === */
.icon-column {
  width: 40px;
  height: 40px;
  flex-shrink: 0;
  position: relative;
}

/* Skeleton for icon column */
.icon-skeleton {
  position: absolute;
  inset: 0;
  width: 40px;
  height: 40px;
  border-radius: var(--radius-03);
  opacity: 0;
  transition: opacity var(--transition-reveal);
  pointer-events: none;
}

.icon-skeleton.visible {
  opacity: 1;
  transition: opacity var(--transition-reveal);
}

/* Real icon content */
.icon-content {
  opacity: 0;
  transition: opacity var(--transition-reveal);
}

.icon-content.visible {
  opacity: 1;
  transition: opacity var(--transition-reveal);
}

/* === EXPAND BUTTON === */
.expand-button {
  width: 40px;
  height: 40px;
  display: flex;
  align-items: center;
  justify-content: center;
  background: var(--color-inset);
  border: none;
  cursor: pointer;
  color: var(--color-text-secondary);
  flex-shrink: 0;
  border-radius: var(--radius-03);
}

.expand-button :deep(svg) {
  transition: transform var(--transition-fast);
}

.expand-button.expanded :deep(svg) {
  transform: rotate(180deg);
}

/* === CLIENT NAME WRAPPER === */
.client-name-wrapper {
  min-width: 0;
  min-height: 24px;
  position: relative;
  display: flex;
  align-items: center;
}

.client-name-wrapper.is-zone {
  min-height: 42px;
}

/* Skeleton wrapper for name */
.client-name-skeletons {
  position: absolute;
  inset: 0;
  display: flex;
  flex-direction: column;
  justify-content: center;
  opacity: 0;
  transition: opacity var(--transition-reveal);
  pointer-events: none;
}

.client-name-skeletons.visible {
  opacity: 1;
  transition: opacity var(--transition-reveal);
}

.item-name-skeleton {
  height: 20px;
  width: 64%;
  border-radius: var(--radius-full);
}

/* Real name content */
/* A name cut by its column (--name-column) fades out over its last few
   characters rather than ending on an ellipsis. */
.client-name {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 0;
  color: var(--color-text);
  overflow: hidden;
  width: 100%;
  opacity: 0;
  transition: opacity var(--transition-fast), color var(--transition-fast);
}

/* Only a name that overflows: the element's own scroll timeline is active only
   when it has something to scroll, and an inactive timeline applies no
   keyframe — so a name that fits is never faded. Where scroll-driven
   animations are missing, a cut name is clipped plain. */
.client-name,
.client-row-name {
  animation: fadeOverflowingName linear both;
  animation-timeline: scroll(self inline);
}

@keyframes fadeOverflowingName {
  from,
  to {
    mask-image: linear-gradient(to right, black calc(100% - var(--space-07)), transparent);
  }
}

.client-name.visible {
  opacity: 1;
}

.client-name.muted,
.client-name.offline {
  color: var(--color-text-secondary);
}

.item-name {
  white-space: nowrap;
}

/* === VOLUME WRAPPER === */
.volume-wrapper {
  min-width: 0;
  height: 40px;
  position: relative;
  display: flex;
  align-items: center;
}

/* Skeleton for volume: the rail's box (see the stand-ins below), centered in
   the 40px wrapper as the slider is. */
.volume-skeleton {
  position: absolute;
  inset: 0;
  margin-block: auto;
  opacity: 0;
  transition: opacity var(--transition-reveal);
  pointer-events: none;
}

.volume-skeleton.visible {
  opacity: 1;
  transition: opacity var(--transition-reveal);
}

/* Real volume content */
.volume-content {
  position: absolute;
  inset: 0;
  opacity: 0;
  transition: opacity var(--transition-reveal);
}

.volume-content.visible {
  opacity: 1;
}

.volume-control {
  position: absolute;
  inset: 0;
  display: flex;
  align-items: center;
}

/* === TOGGLE WRAPPER === */
.toggle-wrapper {
  width: 72px;
  height: 32px;
  position: relative;
  display: flex;
  align-items: center;
  justify-content: center;
}

/* Skeleton for toggle */
.toggle-skeleton {
  position: absolute;
  width: 72px;
  height: 32px;
  border-radius: var(--radius-full);
  opacity: 0;
  transition: opacity var(--transition-reveal);
  pointer-events: none;
}

.toggle-skeleton.visible {
  opacity: 1;
  transition: opacity var(--transition-reveal);
}

/* Real toggle content */
.control-toggle {
  position: absolute;
  display: grid;
  place-items: center;
  opacity: 0;
  transition: opacity var(--transition-reveal);
}

.control-toggle.visible {
  opacity: 1;
  transition: opacity var(--transition-reveal);
}

/* === EXPANDED CLIENTS SECTION === */
/* Both directions ride the SAME curve as the Modal clip (see toggleExpand), so content
   and frame are equal at every frame: no gap, nothing cut early. overflow:hidden is what
   hides the rows at height 0.
   Expand springs — the overshoot is above the target, renderable on both sides.
   Collapse does NOT: its target IS 0, where the spring's negative lobe is clamped away
   on this wrapper but not on the clip. Kept in sync with COLLAPSE_TRANSITION. */
.expanded-wrapper {
  height: 0;
  overflow: hidden;
  transition: height var(--transition-spring-light);
}

.multiroom-item:not(.is-expanded) .expanded-wrapper {
  transition: height var(--transition-medium);
}

.expanded-clients {
  display: flex;
  flex-direction: column;
  padding-top: var(--space-03);
  padding-bottom: var(--space-04); /* The item has none — see .multiroom-item */
  border-top: 1px solid var(--color-border);
  opacity: 0;
  transition: opacity var(--transition-medium);
}

.expanded-clients.is-visible {
  opacity: 1;
}

/* Individual client row in expanded zone */
.client-row {
  display: grid;
  grid-template-columns: 40px var(--name-column) 1fr auto;
  align-items: center;
  gap: var(--space-04);
  padding: var(--space-03) 0;
}

.client-row:first-child {
  padding-top: 0;
}

.client-row:last-child {
  padding-bottom: 0;
}

.client-row:not(:last-child) {
  border-bottom: 1px solid var(--color-border);
}

.client-icon {
  width: 40px;
  height: 40px;
  display: flex;
  align-items: center;
  justify-content: center;
  background: var(--color-inset);
  border-radius: var(--radius-03);
  color: var(--color-text-secondary);
  flex-shrink: 0;
  transition: color var(--transition-fast);
}

.client-icon.muted,
.client-icon.offline {
  color: var(--color-text-tertiary);
}

.client-row-name {
  color: var(--color-text);
  overflow: hidden;
  white-space: nowrap;
  min-width: 0;
  transition: color var(--transition-fast);
}

.client-row-name.muted,
.client-row-name.offline {
  color: var(--color-text-secondary);
}

.client-volume {
  min-width: 0;
}

/* The slider's stand-ins — the skeleton while loading, the offline and
   external-volume labels — take its rail's box: the rail's own height token
   (one value per viewport, shared with RangeSlider) and its pill ends. */
.volume-skeleton,
.client-offline,
.client-external-volume {
  height: var(--rail-height);
  border-radius: var(--radius-full);
}

/* Same ground as the rail it stands in for. */
.client-offline {
  display: flex;
  align-items: center;
  background: var(--color-fill-faint);
  color: var(--color-text-secondary);
  padding-left: var(--space-04);
  text-transform: uppercase;
}

.client-external-volume {
  display: flex;
  align-items: center;
  /* White text on the light secondary in both themes: the dark one is too
     light to carry it. */
  color-scheme: light;
  background: var(--color-text-secondary);
  color: var(--color-text-on-contrast);
  padding-left: var(--space-04);
}

/* In volume-wrapper context: stacked over the slider's place for the swap.
   margin-block: auto resolves the over-constrained inset+height box by centering it,
   so the pill sits exactly where the slider does inside the 40px wrapper. */
.volume-wrapper .client-offline,
.volume-wrapper .client-external-volume {
  position: absolute;
  inset: 0;
  margin-block: auto;
}

/* A member row's two cells: their states share one grid area, so the leaving
   one and the entering one overlap for the swap instead of taking two cells. */
.client-volume-cell,
.client-toggle-cell {
  display: grid;
  align-items: center;
}

.client-volume-cell {
  min-width: 0;
}

.client-volume-cell > *,
.client-toggle-cell > *,
.control-toggle > * {
  grid-area: 1 / 1;
}

/* A state that changes after the rows are drawn — a speaker coming online or
   leaving — cross-fades rather than being swapped in one frame. */
.swap-enter-active,
.swap-leave-active {
  transition: opacity var(--transition-fast);
}

.swap-enter-from,
.swap-leave-to {
  opacity: 0;
}

/* === TOGGLE OFFLINE PLACEHOLDER === */
/* The toggle's own box (Toggle.vue), so an offline row keeps the online rows' columns. */
.toggle-offline-placeholder {
  width: 72px;
  height: 32px;
  background: var(--color-fill-faint);
  border-radius: var(--radius-full);
}

/* Staggered fade-in for the rows, made perceptible through AMPLITUDE rather than through
   longer delays (see rowDelayStep): each row rises 8px out of the still-masked area while
   the reveal sweeps down over it. At 300ms the last row settles around 480ms, just as the
   container spring does — so the stagger reads as part of the opening, not after it.
   `backwards` holds the from-state during the delay; the fade-out is the parent's own
   opacity, so the rows need no resting state of their own. */
.expanded-clients.is-visible .client-row {
  animation: fadeInRow var(--transition-medium) backwards;
  animation-delay: var(--row-delay, 0ms);
}

@keyframes fadeInRow {
  from {
    opacity: 0;
    transform: translateY(8px);
  }
  to {
    opacity: 1;
    transform: translateY(0);
  }
}

/* === MOBILE ADJUSTMENTS === */
@media (max-aspect-ratio: 4/3) and (max-width: 1023px) {
  .multiroom-item {
    border-radius: var(--radius-05);
  }

  .item-header {
    display: grid;
    grid-template-columns: 40px 1fr auto;
    grid-template-rows: auto auto;
    align-items: center;
    gap: var(--space-03);
  }

  .icon-column {
    grid-column: 1;
    grid-row: 1;
  }

  .client-name-wrapper {
    grid-column: 2;
    grid-row: 1;
  }

  .toggle-wrapper {
    grid-column: 3;
    grid-row: 1;
    width: 63px;
    height: 28px;
    justify-self: end;
  }

  .toggle-skeleton {
    width: 63px;
    height: 28px;
  }

  .volume-wrapper {
    grid-column: 1 / -1;
    grid-row: 2;
  }

  /* Client row mobile layout */
  .client-row {
    grid-template-columns: 40px 1fr auto;
    grid-template-rows: auto auto;
    gap: var(--space-03);
  }

  .client-row .client-icon {
    grid-column: 1;
    grid-row: 1;
  }

  .client-row .client-row-name {
    grid-column: 2;
    grid-row: 1;
    align-self: center;
  }

  .client-row .client-toggle-cell {
    grid-column: 3;
    grid-row: 1;
  }

  .client-row .client-volume-cell {
    grid-column: 1 / -1;
    grid-row: 2;
  }

  .toggle-offline-placeholder {
    width: 63px;
    height: 28px;
  }
}
</style>
