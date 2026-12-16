<!-- frontend/src/components/settings/categories/multiroom/ClientEdit.vue -->
<!-- Form for editing a single client's settings -->
<template>
  <SectionStack>
    <!-- Rebooting State (after audio card change) -->
    <MessageContent
      v-if="isRebooting"
      icon="multiroom"
      :loading="!rebootTimedOut"
      :loading-delay="0"
      :title="t('multiroom.pending.rebootingMessage')"
      :subtitle="rebootTimedOut ? t('multiroom.pending.rebootTimeout') : t('multiroom.pending.rebootingDescription')"
    />

    <!-- Offline State -->
    <MessageContent
      v-else-if="isOffline"
      icon="multiroom"
      :title="t('multiroom.systemOffline', { name: clientDisplayName })"
      :subtitle="t('multiroom.systemOfflineDescription', { ip: client?.ip || t('common.unknown') })"
      :details="deleteDetails"
      :cta-label="deleteLabel"
      cta-variant="important"
      :cta-click="handleDelete"
    />

    <!-- Online State - Settings -->
    <template v-else>
      <!-- Its update, remote access and reboot are refused to this server. -->
      <NoticeBox v-if="client?.other_server" kind="warning">
        {{ t('multiroom.otherServer.notice', { name: clientDisplayName }) }}
      </NoticeBox>

      <!-- Speaker Name Input -->
      <SectionCard :title="t(client?.is_local ? 'multiroom.systemNameMain' : 'multiroom.systemNameRemote')">
        <InputText v-model="clientName" :placeholder="client?.host" :maxlength="16"
          @blur="saveClientName" />
      </SectionCard>

      <!-- Audio Card Selection (remote clients only) -->
      <SectionCard v-if="!client?.is_local && (isLoadingAudio || audioCards.length > 0)" :title="t('multiroom.pending.audioCard')">
        <SettingItem :label="t('hardwareSettings.audioCardModel')" inline>
          <div v-if="isLoadingAudio" class="skeleton-dropdown">
            <span class="skeleton-dropdown__text shimmer"></span>
          </div>
          <Dropdown
            v-else
            :model-value="selectedAudioId"
            :options="audioCards"
            :disabled="isApplying"
            @change="selectAudioCard"
          />
        </SettingItem>
        <!-- Volume management toggle (DAC cards only) -->
        <ListItemButton
          v-if="isDacCard"
          :title="t('volumeSettings.volumeManagement')"
          action="toggle"
          :model-value="volumeControl"
          @click="toggleVolumeControl"
        />

        <NoticeBox v-if="client?.audio_card_missing" kind="warning">
          {{ t('multiroom.audioCardMissing', { card: client.audio_card_missing }) }}
        </NoticeBox>
        <NoticeBox v-if="audioRefusal !== null" :detail="audioRefusal">{{ t('multiroom.pending.errorGeneric') }}</NoticeBox>
      </SectionCard>

      <!-- Speaker Type Selection -->
      <SectionCard :title="t('multiroom.systemType')">
        <div class="speaker-types">
          <ListItemButton v-for="type in speakerTypes" :key="type.value" :title="type.label"
            action="radio" icon-variant="standard" :model-value="selectedSpeakerType === type.value"
            @click="selectSpeakerType(type.value)">
            <template #icon>
              <SvgIcon :name="type.icon" :size="28" />
            </template>
          </ListItemButton>
        </div>

        <!-- Crossover Info Section -->
        <div v-if="showCrossoverInfo" class="crossover-info">
          <!-- Case 1: Subwoofer not in zone -->
          <template v-if="isSubwoofer && !isInZone">
            <p class="text-mono-medium">
              {{ t('multiroom.crossover.subwooferNotInZone') }}
            </p>
          </template>

          <!-- Case 2: Subwoofer in zone -->
          <template v-else-if="isSubwoofer && isInZone">
            <h3 class="info-title heading-4">{{ t('multiroom.crossover.lowpassActive') }}</h3>
            <ListItemButton :title="t('multiroom.crossover.autoFrequency')" action="toggle"
              :model-value="crossoverAuto" @click="toggleCrossoverAuto" />
            <RangeSlider v-if="!crossoverAuto" :label="t('multiroom.crossover.crossoverFrequency')" v-model="crossoverFrequency" :min="40" :max="200" :step="5" unit="Hz"
              @change="handleCrossoverChange" />
            <p v-else class="text-mono-medium">
              {{ t('multiroom.crossover.highpassDescription', { frequency: formatUnit(zoneCrossoverFrequency, 'Hz') }) }}
            </p>
            <p class="crossover-warning text-mono-medium">{{ t('multiroom.crossover.disablePhysicalCrossover') }}</p>
          </template>

          <!-- Case 3: Non-subwoofer in zone with subwoofer -->
          <template v-else-if="!isSubwoofer && isInZone && zoneHasSubwoofer">
            <h3 class="info-title heading-4">{{ t('multiroom.crossover.highpassActive') }}</h3>
            <p class="text-mono-medium">{{ t('multiroom.crossover.highpassDescription', { frequency: formatUnit(zoneCrossoverFrequency, 'Hz') }) }}</p>
          </template>
        </div>
      </SectionCard>

      <!-- Multiroom tuning (multiroom only): independent EQ + level trim + playback delay -->
      <template v-if="multiroomEnabled">
        <!-- EQ independence — toggle only, zone members only -->
        <ToggleSection
          v-if="isInZone"
          :title="t('multiroom.tuning.eqIndependent')"
          :enabled="eqIndependent"
          @change="toggleEqIndependent"
        />

        <!-- Level trim — every speaker Milō attenuates, never a DAC client,
             whose amp owns its level. Toggle expands the slider (0 = aligned) -->
        <ToggleSection
          v-if="canTrim"
          :title="t('multiroom.tuning.gain')"
          :enabled="gainEnabled"
          @change="handleGainToggle"
        >
          <RangeSlider :label="t('multiroom.tuning.gainHint')" :model-value="shownGain" @update:model-value="gainDb = $event" :min="-12" :max="0" :step="0.5" unit="dB"
            @change="handleGainChange" />
        </ToggleSection>

        <!-- Playback delay — toggle expands to the delay slider (0 = off) -->
        <ToggleSection
          :title="t('multiroom.tuning.delay')"
          :enabled="delayEnabled"
          @change="handleDelayToggle"
        >
          <RangeSlider :label="t('multiroom.tuning.delayHint')" :model-value="shownDelay" @update:model-value="delayMs = $event" :min="1" :max="100" :step="1" unit="ms"
            @change="handleDelayChange" />
        </ToggleSection>
      </template>

      <!-- SSH (remote clients only): a satellite has no UI of its own and its
           image ships with SSH off, so this is the one way to open it. The
           address is the IP: every satellite answers to milo-client.local. -->
      <template v-if="!client?.is_local">
        <SshSection v-if="sshState" :state="sshState" :host="client?.ip || ''" :user="sshState.loginUser" :busy="sshBusy"
          :error="sshError" :description="t('multiroom.ssh.description')"
          :factory-password-notice="t('multiroom.ssh.factoryPassword')" opens-on-own-password
          :no-account-notice="t('multiroom.ssh.noAccount')"
          @toggle="handleSshToggle" @open-password="emit('open-password')" />
        <SectionCard v-else-if="sshReadError !== null" :title="t('system.ssh.title')">
          <NoticeBox :detail="sshReadError">{{ t('settings.readFailed') }}</NoticeBox>
        </SectionCard>
      </template>

      <!-- Its system (remote A/B clients only): this server's release written
           into the speaker's spare system slot, downloaded and verified by the
           speaker itself. The offer beside the factory reset is the server's:
           an update while the speaker's system is older, else a repair. -->
      <SectionCard v-if="!client?.is_local && satelliteSystem" :title="t('multiroom.system.title')"
        :description="t('multiroom.system.description')">
        <div class="system-actions">
          <Button v-if="satelliteSystem.offer" variant="tinted" size="small"
            :loading="systemOrdering" :disabled="systemOrdering"
            @click="pressSystem(satelliteSystem.offer)">
            {{ systemLabel(satelliteSystem.offer) }}
          </Button>
          <Button variant="important" size="small" :loading="systemOrdering" :disabled="systemOrdering"
            @click="pressSystem('factory_reset')">
            {{ systemLabel('factory_reset') }}
          </Button>
        </div>
        <NoticeBox v-if="systemFailure" :detail="systemFailure.detail">{{ t('multiroom.system.failed') }}</NoticeBox>
        <SettingsRefusal :detail="startRefusal">{{ t('settings.actionFailed') }}</SettingsRefusal>
      </SectionCard>

      <!-- Client Info -->
      <SectionCard :title="t('multiroom.systemInfo')">
        <div class="info-grid">
          <!-- A satellite on both links can lose its cable: the server hands
               every satellite its own WiFi, and these two say whether it holds. -->
          <template v-if="networkState">
            <div class="info-item">
              <span class="info-label text-mono-medium">{{ t('network.ethernet') }}</span>
              <span class="info-value text-mono-medium">
                {{ networkState.ethernet ? t('network.connected') : t('network.notConnected') }}
              </span>
            </div>
            <div class="info-item">
              <span class="info-label text-mono-medium">{{ t('network.wifi') }}</span>
              <span class="info-value text-mono-medium">
                {{ networkState.wifi ? (networkState.wifi.ssid || t('network.connected')) : t('network.notConnected') }}
              </span>
            </div>
          </template>
          <div class="info-item">
            <span class="info-label text-mono-medium">{{ t('clientDetails.hostname') }}</span>
            <span class="info-value text-mono-medium">{{ client?.host }}</span>
          </div>
          <div class="info-item">
            <span class="info-label text-mono-medium">{{ t('clientDetails.ipAddress') }}</span>
            <span class="info-value text-mono-medium">{{ client?.ip || t('common.unknown') }}</span>
          </div>
        </div>
      </SectionCard>

    </template>

    <!-- What the server refused (a setting put back, the delete of an offline
         speaker) and Apply and reboot (two-step confirm, only when the audio card
         changed), in one sticky footer: two at bottom 0 would overlap. -->
    <div v-if="!isRebooting" class="sticky-footer">
      <SettingsRefusal
        :detail="refusal"
        :kind="refusalMessage === 'settings.writeDeferred' ? 'warning' : 'error'"
      >{{ t(refusalMessage) }}</SettingsRefusal>
      <Button
        v-if="!isOffline && isAudioDirty"
        :variant="confirmReboot ? 'important' : 'brand'"
        size="medium"
        class="apply-button" floating
        :loading="isApplying"
        :disabled="isApplying"
        @click="handleApply"
      >
        {{ applyButtonLabel }}
      </Button>
    </div>

  </SectionStack>
</template>

<script setup>
import { ref, computed, onMounted, watch } from 'vue';
import { storeToRefs } from 'pinia';
import { useTimer } from '@/composables/useTimer';
import { useI18n } from '@/services/i18n';
import { useSnapcastStore } from '@/stores/snapcastStore';
import { useMultiroomStore } from '@/stores/multiroomStore';
import { useEqualizerStore } from '@/stores/equalizerStore';
import { useUnifiedAudioStore } from '@/stores/unifiedAudioStore';
import { useHardwareConfig } from '@/composables/useHardwareConfig';
import { needsHardwareRead, volumeControlForCard } from '@/utils/clientHardware';
import { RECORDED_NOT_APPLIED } from '@/constants/multiroomWrites';
import { leavingDeletesZone } from '@/utils/multiroomZone';
import { logger } from '@/services/logger';
import InputText from '@/components/ui/InputText.vue';
import ListItemButton from '@/components/ui/ListItemButton.vue';
import RangeSlider from '@/components/ui/RangeSlider.vue';
import ToggleSection from '@/components/ui/ToggleSection.vue';
import Button from '@/components/ui/Button.vue';
import Dropdown from '@/components/ui/Dropdown.vue';
import SvgIcon from '@/components/ui/SvgIcon.vue';
import MessageContent from '@/components/ui/MessageContent.vue';
import SectionStack from '@/components/ui/SectionStack.vue';
import SectionCard from '@/components/ui/SectionCard.vue';
import SettingItem from '@/components/settings/SettingItem.vue';
import NoticeBox from '@/components/ui/NoticeBox.vue';
import SettingsRefusal from '@/components/settings/SettingsRefusal.vue';
import SshSection from '@/components/settings/categories/SshSection.vue';
import { useUpdatesStore } from '@/stores/updatesStore';
import { useHeldWhileClosed } from '@/composables/useHeldWhileClosed';

const props = defineProps({
  macId: {
    type: String,
    required: true
  }
});

const emit = defineEmits(['back', 'open-password']);

const { t, formatUnit } = useI18n();
const timer = useTimer();
const snapcastStore = useSnapcastStore();
const multiroomClientStore = useMultiroomStore();
const equalizerStore = useEqualizerStore();
const audioStore = useUnifiedAudioStore();
const { loadHardwareConfig } = useHardwareConfig();

const clientName = ref('');
const originalClientName = ref('');
const selectedSpeakerType = ref('bookshelf');
const volumeControl = ref(true);
const eqIndependent = ref(false);
const delayMs = ref(0);
const gainDb = ref(0);
// Applied the first time the trim is enabled; also remembers the last non-zero
// value so toggling OFF then ON restores the user's choice (mirror of the delay).
const DEFAULT_GAIN_DB = -3;
const lastGain = ref(DEFAULT_GAIN_DB);
// Unlike the delay, whose slider starts at 1, this one has 0 in the middle of
// its travel — so the section cannot derive "open" from the value, or crossing
// 0 mid-drag would collapse it under the finger. Seeded from the record instead.
const gainEnabled = ref(false);
// Default applied the first time the delay is enabled; also remembers the last
// non-zero value so toggling OFF then ON restores the user's choice.
const DEFAULT_DELAY_MS = 20;
const lastDelay = ref(DEFAULT_DELAY_MS);
// 'idle' → 'confirming' → 'deleting': two steps, like a zone's delete — the
// offline screen also shows for the seconds a speaker restarts, and a delete
// takes its equalizer, its delay and its place in its zone with it (the zone
// itself when it had two members).
const deleteState = ref('idle');
const crossoverFrequency = ref(80);
// null until the satellite answered; a satellite whose app predates the route
// answers with an error that says to update it, folded in place of the switch.
const sshState = ref(null);
const sshBusy = ref(false);
const sshError = ref(null);
const sshReadError = ref(null);
// The server's detail for the last write of this panel it refused, and the
// sentence that says which kind it was: a setting put back, a setting recorded
// that a speaker has not taken yet, or a delete that did not happen.
const refusal = ref(null);
const refusalMessage = ref('settings.writeRefused');

// Clears the last refusal before a write, and names the sentence for its own.
function expectRefusal(messageKey) {
  refusal.value = null;
  refusalMessage.value = messageKey;
}

// A write the server recorded before a speaker refused it says so: the control
// keeps the new value, and the speaker takes it at its return. Only for the
// writes that record first (the crossover, EQ independence) — the trim and the
// delay are pushed first, and their refusal records nothing.
function sayRecordedOn(status) {
  if (status === RECORDED_NOT_APPLIED) refusalMessage.value = 'settings.writeDeferred';
}
// null until the satellite answered, and for good on one whose app predates the
// route (the rows stay hidden).
const networkState = ref(null);

const updatesStore = useUpdatesStore();
const { startRefusal } = storeToRefs(updatesStore);

// The speaker's system, as GET /api/programs/satellites reads it: shown only
// for a speaker on a card of two system slots.
const satelliteSystem = computed(() => {
  const row = updatesStore.satelliteByMacId[props.macId];
  if (!row?.system || ![5, 6].includes(row.system.root)) return null;
  return { offer: row.system_offer ?? null };
});
const systemOrdering = computed(() => updatesStore.isSatelliteSystemUpdating(props.macId));
const systemFailure = computed(() => updatesStore.satelliteSystemFailure(props.macId));
// Two presses, like every action that restarts a room: the first arms it.
const armedSystemAction = ref(null);
const SYSTEM_LABELS = {
  update: 'multiroom.system.update',
  repair: 'multiroom.system.repair',
  factory_reset: 'multiroom.system.factoryReset',
};
function systemLabel(action) {
  if (systemOrdering.value) return t('multiroom.system.running');
  return armedSystemAction.value === action ? t('multiroom.system.confirm') : t(SYSTEM_LABELS[action]);
}
async function pressSystem(action) {
  if (armedSystemAction.value !== action) {
    armedSystemAction.value = action;
    return;
  }
  armedSystemAction.value = null;
  await updatesStore.startSatelliteSystemOrder(props.macId, action);
}

const client = computed(() =>
  snapcastStore.clients.find(c => c.mac_id === props.macId)
);

// Audio card state
const isLoadingAudio = ref(false);
let hardwareReadInFlight = false;
const audioCards = ref([]);
const selectedAudioId = ref('');
const savedAudioId = ref('');
const confirmReboot = ref(false);
const audioRefusal = ref(null);
const isApplying = ref(false);
const isRebooting = ref(false);
const rebootTimedOut = ref(false);
let rebootTimeoutId = null;
const REBOOT_TIMEOUT_MS = 120000;

// Check if the selected audio card is a DAC (show volume control toggle)
const isDacCard = computed(() => {
  if (!selectedAudioId.value) return false;
  const card = audioCards.value.find(c => c.value === selectedAudioId.value);
  return card?.category === 'dac';
});

// Dirty check for audio card change
const isAudioDirty = computed(() =>
  selectedAudioId.value && savedAudioId.value && selectedAudioId.value !== savedAudioId.value
);

// The main unit is never "offline" in the sense this screen means. Its
// snapclient can drop (the buffer-config route restarts it), and the registry
// says offline for those seconds — but the unit is right here, its settings are
// still editable, and the offline screen's only action is Delete, which the
// backend now refuses for it anyway.
const isOffline = computed(() => {
  if (!client.value) return true;
  return !client.value.online && !client.value.is_local;
});

// Display name for offline message
const clientDisplayName = computed(() =>
  client.value?.name || client.value?.host || t('common.unknown')
);

const clientZone = computed(() => {
  return multiroomClientStore.getZoneForClient(props.macId);
});

const isInZone = computed(() => !!clientZone.value);

// EQ independence, level trim and delay are multiroom-only tuning.
const multiroomEnabled = computed(() => audioStore.systemState.multiroom_enabled);

// Who can be trimmed: any speaker whose level Milō actually manages, the main
// unit included. A DAC client's external amp owns its level — the backend
// refuses that one.
const canTrim = computed(() => !!client.value && volumeControl.value);

// The delay is "enabled" whenever a non-zero delay is set (mirror of auto-stop).
const delayEnabled = computed(() => delayMs.value > 0);

// OFF writes 0 in the tick the section starts closing: the sliders hold the
// value they showed until it is out of sight.
const shownGain = useHeldWhileClosed(gainEnabled, gainDb);
const shownDelay = useHeldWhileClosed(delayEnabled, delayMs);

const isSubwoofer = computed(() => selectedSpeakerType.value === 'subwoofer');

const zoneHasSubwoofer = computed(() => {
  if (!clientZone.value?.id) return false;
  return multiroomClientStore.hasOnlineSubwoofer(clientZone.value.id);
});

// A zone with no pinned frequency is in auto; the backend still sends the
// resolved number alongside, so nothing here re-derives it.
const crossoverAuto = computed(() => clientZone.value?.crossover_auto !== false);

// Get zone crossover frequency for display (non-subwoofer clients)
const zoneCrossoverFrequency = computed(() => {
  return clientZone.value?.crossover_frequency || 80;
});

// Sync crossover frequency ref from zone data
watch(
  () => clientZone.value?.crossover_frequency,
  (newFreq) => {
    if (newFreq != null) {
      crossoverFrequency.value = newFreq;
    }
  },
  { immediate: true }
);

// Keep the tuning controls in step with the client record (e.g. eq_independent
// is reset by the backend when the client leaves its zone).
watch(
  () => client.value?.eq_independent,
  (v) => {
    if (v !== undefined) eqIndependent.value = v === true;
  }
);
watch(
  () => client.value?.gain_db,
  (v) => {
    if (v == null) return;
    gainDb.value = v;
    if (v !== 0) {
      lastGain.value = v;
      gainEnabled.value = true;
    }
  }
);
watch(
  () => client.value?.delay_ms,
  (v) => {
    if (v != null) {
      delayMs.value = v;
      if (v > 0) lastDelay.value = v;
    }
  }
);

// Watch client coming back online after reboot
watch(
  () => client.value?.online,
  (online) => {
    if (isRebooting.value && online) {
      isRebooting.value = false;
      rebootTimedOut.value = false;
      if (rebootTimeoutId) timer.clear(rebootTimeoutId);
      // Update saved audio id to reflect the new card
      savedAudioId.value = selectedAudioId.value;
    }
  }
);

// Show crossover info when relevant
const showCrossoverInfo = computed(() => {
  // Always show for subwoofer (different message if not in zone)
  if (isSubwoofer.value) return true;
  // Show for non-subwoofer in zone with subwoofer
  if (isInZone.value && zoneHasSubwoofer.value) return true;
  return false;
});

const speakerTypes = computed(() => [
  { value: 'satellite', label: t('multiroom.systemTypes.satellite'), icon: 'speakerSatellite' },
  { value: 'bookshelf', label: t('multiroom.systemTypes.bookshelf'), icon: 'speakerShelf' },
  { value: 'tower', label: t('multiroom.systemTypes.tower'), icon: 'speakerColumn' },
  { value: 'subwoofer', label: t('multiroom.systemTypes.subwoofer'), icon: 'speakerSub' }
]);

// Apply button label (two-step confirm)
const applyButtonLabel = computed(() => {
  if (isApplying.value) return t('multiroom.pending.applying');
  if (confirmReboot.value) return t('multiroom.pending.confirmReboot');
  return t('multiroom.pending.applyAndReboot');
});

function selectAudioCard(audioId) {
  selectedAudioId.value = audioId;
  confirmReboot.value = false;
  audioRefusal.value = null;
  // The record's value is the saved one: with no card change pending, the
  // toggle writes it at once.
  volumeControl.value = volumeControlForCard({
    audioId,
    card: audioCards.value.find(c => c.value === audioId),
    savedAudioId: savedAudioId.value,
    savedVolumeControl: client.value?.volume_control !== false,
  });
}

async function toggleVolumeControl() {
  volumeControl.value = !volumeControl.value;
  // If no pending audio card change, save immediately via PATCH
  if (!isAudioDirty.value) {
    try {
      expectRefusal('settings.writeRefused');
      await multiroomClientStore.updateClient(props.macId, { volume_control: volumeControl.value }, { errorRef: refusal });
    } catch (error) {
      logger.error('multiroom', 'Error saving volume control', error);
      volumeControl.value = !volumeControl.value; // Revert on failure
    }
  }
}

async function toggleEqIndependent(enabled) {
  eqIndependent.value = enabled;
  expectRefusal('settings.writeRefused');
  const { ok, status } = await multiroomClientStore.setClientEqIndependent(props.macId, enabled, { errorRef: refusal });
  if (ok) return;
  sayRecordedOn(status);
  // The record's flag, not the one before the tap: a 502 means the flag was
  // saved but the speaker refused the zone's EQ, and client_state_changed may
  // already be in, so the watcher fires no more.
  eqIndependent.value = client.value?.eq_independent === true;
}

async function persistGain(value) {
  const previous = gainDb.value;
  try {
    expectRefusal('settings.writeRefused');
    await multiroomClientStore.setClientGain(props.macId, value, { errorRef: refusal });
  } catch (error) {
    logger.error('multiroom', 'Error saving client gain', error);
    // The backend pushes to the speaker before it records the value, so a
    // failure means nothing changed anywhere — show that.
    gainDb.value = client.value?.gain_db ?? previous;
    gainEnabled.value = gainDb.value !== 0;
  }
}

// Toggle ON restores the last (or default) trim; OFF realigns the speaker (0 dB).
function handleGainToggle(enabled) {
  gainEnabled.value = enabled;
  if (enabled) {
    gainDb.value = lastGain.value;
  } else {
    if (gainDb.value !== 0) lastGain.value = gainDb.value;
    gainDb.value = 0;
  }
  persistGain(gainDb.value);
}

function handleGainChange(value) {
  if (value !== 0) lastGain.value = value;
  gainDb.value = value;
  persistGain(value);
}

async function persistDelay(value) {
  try {
    expectRefusal('settings.writeRefused');
    await multiroomClientStore.setClientDelay(props.macId, value, { errorRef: refusal });
  } catch (error) {
    logger.error('multiroom', 'Error saving client delay', error);
    // Same order as the trim: snapserver is asked before the value is
    // recorded, so a failure means the room kept its delay — show that.
    delayMs.value = client.value?.delay_ms ?? 0;
  }
}

// Toggle ON restores the last (or default) delay; OFF sets it to 0 (disabled).
function handleDelayToggle(enabled) {
  if (enabled) {
    delayMs.value = lastDelay.value;
  } else {
    if (delayMs.value > 0) lastDelay.value = delayMs.value;
    delayMs.value = 0;
  }
  persistDelay(delayMs.value);
}

function handleDelayChange(value) {
  if (value > 0) lastDelay.value = value;
  delayMs.value = value;
  persistDelay(value);
}

function handleApply() {
  if (!confirmReboot.value) {
    confirmReboot.value = true;
    return;
  }
  applyAudioChange();
}

async function applyAudioChange() {
  if (!selectedAudioId.value || isApplying.value) return;

  isApplying.value = true;
  audioRefusal.value = null;
  try {
    await multiroomClientStore.configureClientAudio(props.macId, selectedAudioId.value, volumeControl.value,
      { errorRef: audioRefusal });
    isRebooting.value = true;
    rebootTimeoutId = timer.setTimeout(() => {
      rebootTimedOut.value = true;
    }, REBOOT_TIMEOUT_MS);
  } catch (e) {
    // apiCall has set audioRefusal; a throw that is not an HTTP failure has none.
    audioRefusal.value ??= '';
    logger.error('multiroom', 'Error configuring client audio', e);
  } finally {
    isApplying.value = false;
    confirmReboot.value = false;
  }
}

async function handleCrossoverChange(frequency) {
  if (!clientZone.value?.id) return;
  expectRefusal('settings.writeRefused');
  const { ok, status } = await equalizerStore.setZoneCrossoverFrequency(clientZone.value.id, frequency, { errorRef: refusal });
  if (ok) return;
  sayRecordedOn(status);
  // The slider follows the zone record again: a 502 is a pin the zone kept (its
  // zone_changed may already be in, so the watcher fires no more), any other
  // refusal left the record as it was.
  crossoverFrequency.value = zoneCrossoverFrequency.value;
}

// Leaving auto pins whatever auto had just resolved to, so the sound does not
// jump on the toggle; entering it sends null and lets the speaker types decide.
async function toggleCrossoverAuto() {
  if (!clientZone.value?.id) return;
  expectRefusal('settings.writeRefused');
  const { status } = await equalizerStore.setZoneCrossoverFrequency(
    clientZone.value.id,
    crossoverAuto.value ? zoneCrossoverFrequency.value : null,
    { errorRef: refusal },
  );
  sayRecordedOn(status);
}

async function selectSpeakerType(type) {
  if (type === selectedSpeakerType.value) return;

  selectedSpeakerType.value = type;

  if (type === 'subwoofer' && clientZone.value?.crossover_frequency != null) {
    crossoverFrequency.value = clientZone.value.crossover_frequency;
  }

  // Save immediately via PATCH /api/multiroom/clients/{mac_id}; a refusal puts
  // back the type the record holds.
  try {
    expectRefusal('settings.writeRefused');
    await multiroomClientStore.updateClient(props.macId, { speaker_type: type }, { errorRef: refusal });
  } catch (error) {
    logger.error('multiroom', 'Error saving speaker type', error);
    selectedSpeakerType.value = equalizerStore.getClientSpeakerType(props.macId);
  }
}

async function saveClientName() {
  const newName = clientName.value?.trim();
  if (!newName || newName === originalClientName.value) return;

  try {
    expectRefusal('settings.writeRefused');
    await multiroomClientStore.updateClient(props.macId, { name: newName }, { errorRef: refusal });
    originalClientName.value = newName;
  } catch (error) {
    logger.error('multiroom', 'Error saving client name', error);
    // The name the speaker keeps, unless the field was edited again since.
    if (clientName.value?.trim() === newName) clientName.value = originalClientName.value;
  }
}

// A zone of two cannot keep one member: deleting this speaker deletes the zone
// too (the registry's unregister_client), and the confirmation names it.
const deleteDetails = computed(() => {
  if (deleteState.value === 'idle') return null;
  if (leavingDeletesZone(clientZone.value)) {
    return t('multiroom.deleteSystemDetailsZone', { zone: clientZone.value.name });
  }
  return t('multiroom.deleteSystemDetails');
});

const deleteLabel = computed(() => {
  if (deleteState.value === 'confirming') return t('multiroom.confirmDeleteSystem');
  if (deleteState.value === 'deleting') return t('common.deleting');
  return t('multiroom.deleteSystem');
});

// A speaker that comes back mid-confirmation leaves the offline screen: the
// confirmation does not wait for its next absence.
watch(isOffline, () => {
  if (deleteState.value === 'confirming') deleteState.value = 'idle';
});

async function handleDelete() {
  if (deleteState.value === 'deleting') return;
  if (deleteState.value === 'idle') {
    deleteState.value = 'confirming';
    return;
  }

  deleteState.value = 'deleting';
  expectRefusal('settings.actionFailed');
  // A refusal sets refusal: the store answers with a verdict, never a throw.
  const success = await multiroomClientStore.deleteClient(props.macId, { errorRef: refusal });
  deleteState.value = 'idle';
  if (success) emit('back');
}

async function handleSshToggle(enabled) {
  sshBusy.value = true;
  sshError.value = null;
  const state = await multiroomClientStore.setClientSsh(props.macId, enabled, { errorRef: sshError });
  // A refused switch never moved on the satellite; re-read rather than trust the click.
  sshState.value = state ?? await multiroomClientStore.fetchClientSsh(props.macId) ?? sshState.value;
  sshBusy.value = false;
}

async function readHardware() {
  hardwareReadInFlight = true;
  if (!audioCards.value.length) isLoadingAudio.value = true;
  try {
    // A forced reload that fails clears the shared config, so only ask while
    // the cards are missing.
    const [config, hardware] = await Promise.all([
      audioCards.value.length ? null : loadHardwareConfig(true),
      multiroomClientStore.fetchClientHardware(props.macId).catch(() => null),
    ]);
    if (config?.options?.audio_cards) {
      audioCards.value = config.options.audio_cards;
    }
    if (hardware?.audio?.id) {
      savedAudioId.value = hardware.audio.id;
      // A card picked while the read was failing is the user's, not stale.
      if (!selectedAudioId.value) selectedAudioId.value = hardware.audio.id;
    }
  } finally {
    isLoadingAudio.value = false;
    hardwareReadInFlight = false;
  }
}

// Read whenever the satellite is (back) online with no state yet: the panel can
// open on a speaker that is rebooting, or before the client list arrived, and a
// failed hardware read is retried on the next return. The links are read again
// on every return: a satellite that lost its cable comes back on the WiFi, and
// that is exactly what the rows are there to show.
watch(
  () => !!client.value && !client.value.is_local && client.value.online,
  async (reachable) => {
    if (!reachable) return;
    await Promise.all([
      needsHardwareRead({
        reachable,
        cardsLoaded: audioCards.value.length > 0,
        savedAudioId: savedAudioId.value,
        inFlight: hardwareReadInFlight,
      }) && readHardware(),
      !sshState.value && (async () => {
        sshReadError.value = null;
        sshState.value = await multiroomClientStore.fetchClientSsh(props.macId, { errorRef: sshReadError });
      })(),
      (async () => {
        networkState.value = await multiroomClientStore.fetchClientNetwork(props.macId) ?? networkState.value;
      })(),
    ]);
  },
  { immediate: true }
);

onMounted(() => {
  // The System section reads the satellites' rows, loaded by the update
  // screen; a panel opened first loads them itself.
  if (!client.value?.is_local && updatesStore.satellites === null) updatesStore.loadSatellites();
  if (client.value) {
    clientName.value = client.value.name || client.value.host;
    originalClientName.value = clientName.value;
    selectedSpeakerType.value = equalizerStore.getClientSpeakerType(props.macId);
    volumeControl.value = client.value.volume_control !== false;
    eqIndependent.value = client.value.eq_independent === true;
    delayMs.value = client.value.delay_ms ?? 0;
    gainDb.value = client.value.gain_db ?? 0;
    gainEnabled.value = gainDb.value !== 0;
    if (gainDb.value !== 0) lastGain.value = gainDb.value;
    if (delayMs.value > 0) lastDelay.value = delayMs.value;
  }
});

</script>

<style scoped>
.system-actions {
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-02);
}

.skeleton-dropdown {
  flex: 1;
  display: flex;
  align-items: center;
  padding: var(--space-03) var(--space-04);
  border-radius: var(--radius-04);
  background: var(--color-surface);
  box-shadow: inset 0 0 0 2px var(--color-border);
}

.skeleton-dropdown::before {
  content: '\200b';
  font-family: 'Neue Montreal Medium', 'Noto Sans Devanagari', 'Noto Sans SC', sans-serif;
  font-size: var(--font-size-h3);
  line-height: var(--line-height-h3);
}

.skeleton-dropdown__text {
  width: 60%;
  height: var(--line-height-h3);
  border-radius: var(--radius-02);
}

.speaker-types {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: var(--space-01);
}

.crossover-info {
  background: var(--color-inset);
  border-radius: var(--radius-04);
  padding: var(--space-04);
  margin-top: var(--space-03);
  display: flex;
  flex-direction: column;
  gap: var(--space-04);
}

.crossover-info .info-title {
  color: var(--color-text);
  margin: 0;
}

/* The value pill is held by this inset, so it stands a step above it. */
.crossover-info :deep(.slider-value) {
  background: var(--color-tile);
}

.crossover-info p {
  color: var(--color-text-secondary);
  margin: 0;
}
.crossover-warning {
  padding-top: var(--space-01);
}

.info-grid {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: var(--space-02);
}

.info-item {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  padding: var(--space-03) var(--space-04);
  border-radius: var(--radius-04);
  background: var(--color-inset);
}

.info-label {
  color: var(--color-text-secondary);
}

.info-value {
  color: var(--color-text);
  text-align: right;
}

/* Sticky footer: the refusal and the apply button (as in HardwareSettings) */
.sticky-footer {
  position: sticky;
  bottom: 0;
  z-index: 10;
  display: flex;
  flex-direction: column;
  gap: var(--space-02);
}

.sticky-footer:empty {
  display: none;
}

.apply-button {
  width: 100%;
}

/* Mobile adjustments */
@media (max-aspect-ratio: 4/3) and (max-width: 1023px) {
  .speaker-types {
    grid-template-columns: 1fr;
  }

  .info-grid {
    grid-template-columns: 1fr;
  }
}
</style>
