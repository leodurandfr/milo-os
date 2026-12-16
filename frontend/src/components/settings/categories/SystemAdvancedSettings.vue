<!-- frontend/src/components/settings/categories/SystemAdvancedSettings.vue -->
<!-- Settings › System › Maintenance: what is reached for at install or when
     something goes wrong, kept one level below System so it does not sit in
     everyday view. How to reach the unit (SSH, with the account password one
     level down; SSH stays closed on the factory password), how to see what
     went wrong (the logs page, a page of its own at /logs, with how long the
     journal it reads is kept; then the report to send), then the system's
     repair, the setup reset and, last, the factory reset.
     Each card's one action sits beside its title. -->
<template>
  <SectionStack>
    <SshSection :state="ssh" host="milo.local" user="milo" :busy="sshBusy" :error="sshError"
      opens-on-own-password
      :description="t('system.ssh.description')"
      :factory-password-notice="t('system.ssh.factoryPassword')"
      @toggle="handleSshToggle" @open-password="$emit('open-password')" />

    <!-- The logs page drops the app's chrome, so this modal closes as it
         opens. The retention bounds the periods that page offers, and is
         applied by the server before it is stored. -->
    <SectionCard :description="t('system.logs.description')">
      <template #header>
        <SectionHeader :title="t('system.logs.title')">
          <template #actions>
            <Button size="small" variant="tinted" @click="router.push({ name: 'logs' })">
              {{ t('system.logs.open') }}
            </Button>
          </template>
        </SectionHeader>
      </template>

      <SettingItem :label="t('system.logs.retention')" :hint="t('system.logs.retentionDescription')">
        <ButtonGroup :model-value="settingsStore.logRetention.log_retention_days"
          :options="retentionOptions" @change="setRetention" />
      </SettingItem>
      <SettingsRefusal :detail="refusal" />
    </SectionCard>

    <!-- The same read as the logs page, as a report to send. -->
    <SectionCard :description="t('system.diagnostic.description')">
      <template #header>
        <SectionHeader :title="t('system.diagnostic.title')">
          <template #actions>
            <Button size="small" variant="tinted" :loading="generating" :disabled="generating"
              @click="generateReport">
              {{ t('system.diagnostic.generate') }}
            </Button>
          </template>
        </SectionHeader>
      </template>

      <NoticeBox v-if="diagnosticError !== null" :detail="diagnosticError">{{ t('settings.actionFailed') }}</NoticeBox>

      <template v-if="report">
        <!-- Download and Copy are both here because neither one reaches
             everybody: on the Pi's own screen a download lands in a filesystem
             the user cannot open, and from a phone the page is served over
             plain http, where the clipboard API does not exist. -->
        <div class="diagnostic-actions">
          <Button variant="control" @click="downloadReport">
            {{ t('system.diagnostic.download') }}
          </Button>
          <Button variant="control" @click="copyReport">
            {{ copied ? t('system.diagnostic.copied') : t('system.diagnostic.copy') }}
          </Button>
        </div>

        <NoticeBox v-if="copyError">{{ copyError }}</NoticeBox>

        <NoticeBox v-if="unavailable.length" kind="warning">
          <ul class="diagnostic-missing text-mono-small">
            <li class="diagnostic-missing__title">{{ t('system.diagnostic.notCollected') }}</li>
            <li v-for="item in unavailable" :key="item.section">{{ item.section }} — {{ item.reason }}</li>
          </ul>
        </NoticeBox>

        <button v-press type="button" class="diagnostic-disclosure text-mono-medium"
          @click="showPreview = !showPreview">
          {{ showPreview ? t('system.diagnostic.hidePreview') : t('system.diagnostic.showPreview') }}
        </button>
        <pre v-if="showPreview" class="diagnostic-preview text-mono-small">{{ report }}</pre>
      </template>
    </SectionCard>

    <!-- The release that runs, written again into the card's other system
         slot: what a unit that misbehaves is given before a new card. Both
         hand over to the update screen once they start. -->
    <SectionCard :title="t('system.repair.title')" :description="t('system.repair.description')">
      <Button variant="tinted" :loading="repairing" :disabled="repairing" @click="handleRepair">
        {{ repairLabel }}
      </Button>
      <NoticeBox v-if="repairError !== null" :detail="repairError">{{ t('settings.actionFailed') }}</NoticeBox>
    </SectionCard>

    <SectionCard :title="t('system.reset.title')" :description="t('system.reset.description')">
      <!-- Red from the first press, not only once armed: the action is
           destructive whether or not it is confirmed yet, and the two-step is
           carried by the label. -->
      <Button variant="important" :loading="resetting"
        :disabled="resetting" @click="handleReset">
        {{ resetLabel }}
      </Button>
      <NoticeBox v-if="resetError !== null" :detail="resetError">{{ t('settings.actionFailed') }}</NoticeBox>
    </SectionCard>

    <SectionCard :title="t('system.factoryReset.title')" :description="t('system.factoryReset.description')">
      <Button variant="important" :loading="factoryResetting" :disabled="factoryResetting"
        @click="handleFactoryReset">
        {{ factoryResetLabel }}
      </Button>
      <NoticeBox v-if="factoryResetError !== null" :detail="factoryResetError">
        {{ t('settings.actionFailed') }}
      </NoticeBox>
    </SectionCard>
  </SectionStack>
</template>

<script setup>
import { ref, computed, onMounted } from 'vue';
import { storeToRefs } from 'pinia';
import { useRouter } from 'vue-router';
import { useI18n } from '@/services/i18n';
import { apiCall } from '@/services/apiCall';
import { useTimer } from '@/composables/useTimer';
import { useSystemStore } from '@/stores/systemStore';
import { useSettingsStore } from '@/stores/settingsStore';
import { useSettingsAPI } from '@/composables/useSettingsAPI';
import { useSetupReset } from '@/composables/useSetupReset';
import { writeToClipboard } from '@/utils/clipboard';
import ButtonGroup from '@/components/ui/ButtonGroup.vue';
import SettingItem from '@/components/settings/SettingItem.vue';
import SettingsRefusal from '@/components/settings/SettingsRefusal.vue';
import SectionStack from '@/components/ui/SectionStack.vue';
import SectionCard from '@/components/ui/SectionCard.vue';
import SectionHeader from '@/components/ui/SectionHeader.vue';
import NoticeBox from '@/components/ui/NoticeBox.vue';
import Button from '@/components/ui/Button.vue';
import SshSection from '@/components/settings/categories/SshSection.vue';

defineEmits(['open-password']);

const { t, formatUnit } = useI18n();
const router = useRouter();
const timer = useTimer();
const systemStore = useSystemStore();
const { ssh } = storeToRefs(systemStore);
const settingsStore = useSettingsStore();
// The store is drawn as it is, so a refused write needs no resync of its own.
const { updateSetting, refusal } = useSettingsAPI();

// The three periods the server takes (system.log_retention_days).
const retentionOptions = computed(() => [7, 15, 30]
  .map(days => ({ value: days, label: formatUnit(days, 'd', { unitDisplay: 'long' }) })));

function setRetention(days) {
  settingsStore.updateLogRetention({ log_retention_days: days });
  updateSetting('log-retention', { log_retention_days: days });
}

const sshBusy = ref(false);
const sshError = ref(null);

// The same reset the "Another Milō detected" screen sends to make a unit a speaker.
const { armed: confirmReset, running: resetting, error: resetError, press: handleReset } = useSetupReset();
const {
  armed: confirmRepair, running: repairing, error: repairError, press: handleRepair,
} = useSetupReset('/api/programs/milo/repair', { message: 'Failed to start the repair', holdUntilGone: false });
const {
  armed: confirmFactoryReset, running: factoryResetting, error: factoryResetError, press: handleFactoryReset,
} = useSetupReset('/api/programs/milo/factory-reset', {
  message: 'Failed to start the factory reset', holdUntilGone: false,
});

const report = ref(null);
const unavailable = ref([]);
const generating = ref(false);
const showPreview = ref(false);
const copied = ref(false);
const copyError = ref(null);
const diagnosticError = ref(null);

const repairLabel = computed(() => {
  if (repairing.value) return t('system.repair.running');
  if (confirmRepair.value) return t('system.repair.confirm');
  return t('system.repair.action');
});

const factoryResetLabel = computed(() => {
  if (factoryResetting.value) return t('system.factoryReset.running');
  if (confirmFactoryReset.value) return t('system.factoryReset.confirm');
  return t('system.factoryReset.action');
});

const resetLabel = computed(() => {
  if (resetting.value) return t('system.reset.running');
  if (confirmReset.value) return t('system.reset.confirm');
  return t('system.reset.action');
});

/** The report is built server-side and handed back whole; nothing about it is
 *  stored or broadcast, so there is no store and no WS event to keep in sync. */
async function generateReport() {
  generating.value = true;
  diagnosticError.value = null;
  copyError.value = null;

  const result = await apiCall.post('/api/system/diagnostic', null, {
    category: 'system',
    message: 'Failed to generate the diagnostic report',
    errorRef: diagnosticError,
    // The server caps itself at 20 s; this only has to outlast that.
    timeout: 30000
  });
  generating.value = false;

  if (!result.ok) return;
  report.value = result.data.data.report;
  unavailable.value = result.data.data.unavailable;
  showPreview.value = false;
}

function downloadReport() {
  const stamp = new Date().toISOString().slice(0, 19).replace(/[:T]/g, '-');
  const url = URL.createObjectURL(new Blob([report.value], { type: 'text/plain' }));
  const link = document.createElement('a');
  link.href = url;
  link.download = `milo-diagnostic-${stamp}.txt`;
  link.click();
  URL.revokeObjectURL(url);
}

async function copyReport() {
  copyError.value = null;
  if (await writeToClipboard(report.value)) {
    copied.value = true;
    timer.setTimeout(() => { copied.value = false; }, 3000);
  } else {
    copyError.value = t('system.diagnostic.copyFailed');
  }
}

async function handleSshToggle(enabled) {
  sshBusy.value = true;
  sshError.value = null;
  await systemStore.setSshEnabled(enabled, { errorRef: sshError });
  sshBusy.value = false;
}

onMounted(systemStore.loadSsh);
</script>

<style scoped>
.diagnostic-actions {
  display: flex;
  gap: var(--space-03);
}

.diagnostic-missing {
  display: flex;
  flex-direction: column;
  gap: var(--space-01);
  margin: 0;
  padding: 0;
  list-style: none;
}

.diagnostic-missing__title {
  color: var(--color-text-secondary);
}

.diagnostic-disclosure {
  align-self: flex-start;
  padding: 0;
  border: none;
  background: none;
  color: var(--color-text-secondary);
  cursor: pointer;
}

.diagnostic-preview {
  max-height: 40vh;
  margin: 0;
  padding: var(--space-03);
  overflow: auto;
  border-radius: var(--radius-04);
  background: var(--color-inset);
  color: var(--color-text-secondary);
  white-space: pre;
}
</style>
