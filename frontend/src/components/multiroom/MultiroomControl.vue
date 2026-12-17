<!-- frontend/src/components/multiroom/MultiroomControl.vue -->
<template>
  <div class="clients-container">
    <!-- Toggling multiroom swaps the message and the rows with the views'
         fade-slide; the rows' own skeletons then hand over in place (MultiroomItem). -->
    <div class="clients-list swap-stack">
      <Transition name="fade-slide">
        <!-- MESSAGE: Multiroom disabled or error -->
        <MessageContent v-if="showMessage" key="message" :icon="messageIcon" :title="messageTitle" />

        <!-- CLIENTS: Skeletons OR real items -->
        <div v-else key="clients" class="clients-wrapper">
          <MultiroomItem
            v-for="client in displayClients"
            :key="client.mac_id || client.id"
            :client="client"
            :is-loading="delayedLoading"
            :is-zone="client.isZone || false"
            :zone-client-details="client.zoneClientDetails || null"
            @volume-change="handleVolumeChange"
            @mute-toggle="handleMuteToggle"
            @client-volume-change="handleClientVolumeChange"
            @client-mute-toggle="handleClientMuteToggle"
          />
        </div>
      </Transition>
    </div>
  </div>
</template>

<script setup>
import { ref, computed, onMounted, watch } from 'vue';
import { useI18n } from '@/services/i18n';
import { useUnifiedAudioStore } from '@/stores/unifiedAudioStore';
import { useMultiroomStore } from '@/stores/multiroomStore';
import { useSnapcastStore } from '@/stores/snapcastStore';
import { useEqualizerStore } from '@/stores/equalizerStore';
import { DEFAULT_VOLUME_DB } from '@/constants/volume';
import { zoneLevelState } from '@/utils/multiroomZone';
import { logger } from '@/services/logger';
import MultiroomItem from './MultiroomItem.vue';
import MessageContent from '@/components/ui/MessageContent.vue';

const { t } = useI18n();
const unifiedStore = useUnifiedAudioStore();
const multiroomStore = useMultiroomStore();
const snapcastStore = useSnapcastStore();
const equalizerStore = useEqualizerStore();

// === COMPUTED ===
const isMultiroomActive = computed(() => unifiedStore.systemState.multiroom_enabled);

const linkedGroups = computed(() => multiroomStore.zoneList);

// Get zone info for a client (returns zone object if linked, null otherwise)
const getZoneForClient = (client) => multiroomStore.getZoneForClient(client.mac_id);

// Check if a client is the "primary" of its zone (first online in the list)
function isZonePrimary(client) {
  const zone = getZoneForClient(client);
  if (!zone) return true; // Not in a zone, show it

  // Find the first online client in the zone
  const firstOnlineId = zone.client_ids.find(macId =>
    snapcastStore.clients.some(c => c.mac_id === macId)
  );

  return firstOnlineId === client.mac_id;
}

// A zone's figures are the server's, computed over the members it counts.
// Recomputing them here counted another set. A zone the volume state does not
// hold yet (created a moment before its first broadcast) sits where the
// server puts a zone with no member to count: DEFAULT_VOLUME_DB.
function getZoneAverageVolume(zone) {
  return unifiedStore.volumeState.zones[zone.id]?.average_volume_db ?? DEFAULT_VOLUME_DB;
}

function getZoneMuted(zone) {
  return unifiedStore.getZoneMute(zone.id);
}

const showMessage = computed(() => {
  // Show message when:
  // - Error state
  // - Disabling (show "disabled" message immediately)
  // - Multiroom is off and not enabling
  if (multiroomStore.transitionState === 'error') {
    return true;
  }
  if (multiroomStore.transitionState === 'disabling') {
    return true;
  }
  if (multiroomStore.transitionState === 'enabling') {
    return false;
  }
  // The switch's position, not the state's: multiroom_ready ends 'enabling'
  // while the PUT is still in flight, and the state carries the new mode only
  // once it answers. Read from the state, the message came back between the
  // two and the rows swapped in a second time.
  return !unifiedStore.multiroomTarget;
});

const messageIcon = computed(() => {
  return multiroomStore.transitionState === 'error' ? 'stop' : 'multiroom';
});

const messageTitle = computed(() => {
  if (multiroomStore.transitionState === 'error') {
    // transitionError holds a localized message resolved in the store.
    return multiroomStore.transitionError || t('multiroom.error');
  }
  return t('multiroom.disabled');
});

// Show loading skeletons during enabling or store loading
const shouldShowLoading = computed(() => {
  return multiroomStore.transitionState === 'enabling' || snapcastStore.isLoading;
});

// Delayed loading for per-element cross-fade: stays true one extra tick after data arrives,
// so items render with skeletons first, then isLoading toggles on existing elements,
// triggering the CSS opacity transitions on each skeleton/content pair in MultiroomItem
const delayedLoading = ref(shouldShowLoading.value);

watch(shouldShowLoading, (loading) => {
  if (loading) {
    delayedLoading.value = true;
  } else {
    // Double rAF ensures the browser paints the skeleton state before toggling,
    // so CSS opacity transitions have an initial state to animate from
    requestAnimationFrame(() => {
      requestAnimationFrame(() => { delayedLoading.value = false; });
    });
  }
});

// Rows drawn before the registry has ever answered, on a browser with no
// registry cache either.
const FIRST_LOAD_PLACEHOLDERS = [{ isZone: false }, { isZone: false }, { isZone: false }];

const displayClients = computed(() => {
  // During enabling or loading, one skeleton per row the panel will show. The
  // registry keeps its clients and zones across a toggle (and primes them from
  // its own cache at boot), so the rows are known already; keyed by the same
  // mac_id, each skeleton cross-fades into its own row.
  const loadingRows = multiroomStore.transitionState === 'enabling'
    || (snapcastStore.clients.length === 0 && snapcastStore.isLoading);
  if (loadingRows) {
    const rows = snapcastStore.clients.length > 0 ? realDisplayClients.value : FIRST_LOAD_PLACEHOLDERS;
    return rows.map((row, i) => ({
      id: `placeholder-${i}`,
      mac_id: row.mac_id || null,
      name: '',
      // The skeleton's slider needs a number to draw; it shows no value.
      equalizerVolume: DEFAULT_VOLUME_DB,
      equalizerMuted: false,
      isZone: row.isZone,
      zoneClientDetails: null
    }));
  }
  return realDisplayClients.value;
});

const realDisplayClients = computed(() => {
  // Force Vue to track volumeState.zones and volumeState.clients as dependencies
  // This ensures recomputation when zone averages or client volumes change
  void unifiedStore.volumeState.zones;
  void unifiedStore.volumeState.clients;

  // Add equalizerVolume and equalizerMuted from cache to each client
  // If there are linked groups, filter to show only zone primaries
  if (linkedGroups.value.length > 0) {
    return snapcastStore.clients
      .filter(client => isZonePrimary(client))
      .map(client => {
        const eqVol = unifiedStore.getClientVolume(client.mac_id);
        const eqMut = unifiedStore.getClientMute(client.mac_id);
        const zone = getZoneForClient(client);

        if (zone) {
          // This is a zone primary - use custom name or fallback to "Zone X"
          const zoneIndex = linkedGroups.value.indexOf(zone) + 1;
          const zoneName = zone.name || `Zone ${zoneIndex}`;
          // Filter from already-sorted clients list (local first, online first)
          const zoneClientIds = new Set(zone.client_ids);
          const zoneClientsFiltered = snapcastStore.clients.filter(c => zoneClientIds.has(c.mac_id));

          // Build detailed client list for expanded view
          const zoneClientDetails = zoneClientsFiltered.map(c => ({
            id: c.mac_id,
            mac_id: c.mac_id,
            name: c.name,
            equalizerVolume: unifiedStore.getClientVolume(c.mac_id),
            equalizerMuted: unifiedStore.getClientMute(c.mac_id),
            speakerType: equalizerStore.getClientSpeakerType(c.mac_id),
            online: c.online,
            is_local: c.is_local,
            volume_control: c.volume_control
          }));

          // Use arithmetic average of all clients in zone
          const zoneVolume = getZoneAverageVolume(zone);
          return {
            ...client,
            name: zoneName,
            equalizerVolume: zoneVolume,
            equalizerMuted: getZoneMuted(zone),
            zoneClientIds: zone.client_ids,
            isZone: true,
            zoneLevel: zoneLevelState(zoneClientDetails),
            zoneClientDetails
          };
        }
        return {
          ...client,
          equalizerVolume: eqVol,
          equalizerMuted: eqMut,
          isZone: false,
          zoneClientDetails: null
        };
      })
      .sort((a, b) => {
        // Zone online status: zone is online if ANY client is online
        const aOnline = a.isZone ? a.zoneLevel !== 'offline' : a.online;
        const bOnline = b.isZone ? b.zoneLevel !== 'offline' : b.online;

        // Online items first
        if (aOnline && !bOnline) return -1;
        if (!aOnline && bOnline) return 1;

        // Within same availability: zones before individual clients
        if (a.isZone && !b.isZone) return -1;
        if (!a.isZone && b.isZone) return 1;

        // Alphabetically (already sorted by store, but needed after zone grouping)
        return a.name.localeCompare(b.name, undefined, { sensitivity: 'base' });
      });
  }

  // No linked groups - just add equalizerVolume and equalizerMuted to each client
  // Sorting handled by multiroomStore (local first, online first, alphabetical)
  return snapcastStore.clients.map(client => {
    const eqVol = unifiedStore.getClientVolume(client.mac_id);
    const eqMut = unifiedStore.getClientMute(client.mac_id);
    return {
      ...client,
      equalizerVolume: eqVol,
      equalizerMuted: eqMut,
      isZone: false,
      zoneClientDetails: null
    };
  });
});

// === HANDLERS ===
async function handleVolumeChange(clientMacId, volumeDb, options = {}) {
  const { isZone = false } = options;

  // Find client by mac_id (unique identifier for all clients)
  const client = snapcastStore.clients.find(c => c.mac_id === clientMacId);
  if (!client) return;

  // Use explicit isZone flag instead of recalculating zone membership
  if (isZone) {
    const zone = getZoneForClient(client);
    if (zone && zone.client_ids.length > 1) {
      try {
        await unifiedStore.setZoneVolume(zone.id, volumeDb);
      } catch (error) {
        logger.error('multiroom', 'Failed to set zone volume', error);
      }
    }
  } else {
    // Standalone client - always use direct update
    await unifiedStore.setClientVolume(client.mac_id, volumeDb);
    // Volume state will be updated via WebSocket broadcast
  }
}

async function handleMuteToggle(clientMacId, muted, options = {}) {
  const { isZone = false } = options;

  // Find client by mac_id (unique identifier for all clients)
  const client = snapcastStore.clients.find(c => c.mac_id === clientMacId);
  if (!client) return;

  // Use explicit isZone flag instead of recalculating zone membership
  if (isZone) {
    const zone = getZoneForClient(client);
    if (zone && zone.client_ids.length > 1) {
      await unifiedStore.setZoneMute(zone.id, muted);
    }
  } else {
    // Standalone client - always use direct update
    await unifiedStore.setClientMute(client.mac_id, muted);
  }
}

// Handle individual client volume change (within expanded zone)
async function handleClientVolumeChange(clientEqId, volumeDb) {
  await unifiedStore.setClientVolume(clientEqId, volumeDb);
}

// Handle individual client mute toggle (within expanded zone)
async function handleClientMuteToggle(clientEqId, muted) {
  await unifiedStore.setClientMute(clientEqId, muted);
}

// === LIFECYCLE ===
onMounted(async () => {
  // Reset any stale error state from a previous session
  if (multiroomStore.transitionState === 'error') {
    multiroomStore.resetTransition();
  }

  if (isMultiroomActive.value) {
    await snapcastStore.loadClients();
  }

  // Load linked groups (zones are a multiroom feature, independent of equalizer effects)
  await equalizerStore.loadTargets();
});

// Reload clients when multiroom becomes ready after a transition
watch(() => multiroomStore.transitionState, (newState, oldState) => {
  if (newState === 'idle' && (oldState === 'enabling' || oldState === 'disabling')) {
    snapcastStore.loadClients();
  }
});

// Watch for deactivation completion — reset store transition as safety net
watch(isMultiroomActive, (newValue, oldValue) => {
  if (!newValue && oldValue) {
    multiroomStore.resetTransition();
  }
});
</script>

<style scoped>
.clients-wrapper {
  display: flex;
  flex-direction: column;
  gap: var(--space-02);
}
</style>
