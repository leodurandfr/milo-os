<!-- frontend/src/components/system/HostnameConflictView.vue -->
<!--
  Full-screen takeover shown when another Milō server is on the local network
  — on both of them: the one Avahi renamed `milo-N.local`, and the one holding
  `milo.local` once it sees the other. Blocks the rest of the UI until the
  conflict is gone: one of the two becomes a speaker of the other (a setup
  reset, over Ethernet), this device is shut down, or the periodic re-check
  (every 5 minutes) finds the other one gone.

  The choice is which of the two stays the server, and it is made the same way
  from either screen: one card per device, each with what it holds and the
  button that makes it a speaker. The other device is reset through this one
  (`/api/system/other-milo/reset-setup`), so the owner need not find the other
  screen first.
-->
<template>
  <div class="hostname-conflict-view">
    <Logo position="top" :visible="true" />

    <!-- One card, in the setup wizard's frame: the logo alone sits outside. -->
    <div class="conflict-card">
      <header class="conflict-card__header">
        <p class="text-mono-medium conflict-card__eyebrow">
          <SvgIcon name="network" :size="20" />
          {{ t('system.hostnameConflict.title') }}
        </p>
        <h1 class="heading-2 conflict-card__title">{{ t('system.hostnameConflict.chooseTitle') }}</h1>
        <p class="text-body-small conflict-card__subtitle">{{ t('system.hostnameConflict.subtitle') }}</p>
      </header>

      <!-- The other device's facts are its own answer over the LAN
           (GET /api/system/other-milo); one that does not answer can be
           neither described nor reset from here. The in-service date is not
           the uptime, which every update resets (core/system/identity.py). -->
      <div class="conflict-card__body">
        <div class="units" :class="{ 'units--single': units.length === 1 }">
          <article v-for="unit in units" :key="unit.role" class="unit" :class="`unit--${unit.role}`">
            <!-- The name first, the age beside it; which device and its
                 address on one line under it. -->
            <header class="unit-header">
              <p class="heading-4 unit-name">{{ unit.name }}</p>
              <!-- Green on the older one: the server in use until the other arrived,
                   most often the one to keep. A hint, never a choice made. -->
              <Badge v-if="unit.age" :tone="unit.older ? 'success' : 'brand'">{{ unit.age }}</Badge>
            </header>
            <p class="text-mono-small unit-meta">
              <span>{{ unit.label }}</span>
              <span v-if="unit.ip">{{ unit.ip }}</span>
            </p>

            <ul v-if="unit.facts.length" class="unit-facts">
              <li v-for="fact in unit.facts" :key="fact.id" class="text-body-small unit-fact">
                <SvgIcon :name="fact.icon" :size="20" class="unit-fact-icon" />
                <span>{{ fact.text }}</span>
              </li>
            </ul>

            <!-- Becoming a speaker is the setup reset: at the reboot
                 milo-first-boot finds the remaining server's `_milo._tcp` and
                 converts the card. Over Ethernet only: role detection probes
                 nothing without a wired link, and a WiFi-only unit keeps its
                 saved network through the reset, so it would come back a
                 server, on this same screen, its settings gone. Red from the
                 first press, as in Settings: the reset is destructive whether
                 or not it is confirmed yet. -->
            <footer class="unit-footer">
              <p v-if="unit.silent" class="text-body-small unit-note">
                {{ t('system.hostnameConflict.noAnswer') }}
              </p>
              <p v-else-if="!unit.wired" class="text-body-small unit-note">
                {{ t('system.hostnameConflict.needsCable') }}
              </p>
              <template v-else>
                <Button variant="important" size="small" class="unit-button" :loading="unit.reset.running.value"
                  :disabled="unit.reset.running.value" @click="press(unit)">
                  {{ speakerLabel(unit) }}
                </Button>
              </template>
              <!-- In the card it acts on: a button under the cards left the
                   owner to guess which device it turns off. -->
              <Button v-if="!unit.silent" variant="control" size="small" left-icon="power" class="unit-button"
                :disabled="unit.reset.running.value || shutdowns[unit.role].sent" @click="pressShutdown(unit.role)">
                {{ shutdownLabel(unit.role) }}
              </Button>
              <NoticeBox v-if="unit.reset.stillServer?.value">
                {{ t('system.hostnameConflict.stillServer') }}
              </NoticeBox>
              <NoticeBox v-if="unit.reset.error.value !== null" :detail="unit.reset.error.value">
                {{ t('settings.actionFailed') }}
              </NoticeBox>
            </footer>
          </article>
        </div>
      </div>

      <!-- About the network, not one device: looks again for the other Milō. -->
      <footer class="conflict-card__footer">
        <Button variant="control" left-icon="arrowClockwise" :loading="systemStore.rechecking" @click="handleRecheck">
          {{ t('system.hostnameConflict.recheck') }}
        </Button>
      </footer>
    </div>
  </div>
</template>

<script setup>
import { computed, onMounted, reactive, ref } from 'vue';
import { useSystemStore } from '@/stores/systemStore';
import { useI18n } from '@/services/i18n';
import { apiCall } from '@/services/apiCall';
import Logo from '@/components/ui/Logo.vue';
import Button from '@/components/ui/Button.vue';
import Badge from '@/components/ui/Badge.vue';
import SvgIcon from '@/components/ui/SvgIcon.vue';
import NoticeBox from '@/components/ui/NoticeBox.vue';
import { useSetupReset } from '@/composables/useSetupReset';
import { useOtherMiloConversion } from '@/composables/useOtherMiloConversion';
import { preloadNetworkStatus, useNetwork } from '@/composables/useNetwork';
import { bcp47For } from '@/constants/countries';
import { identityFacts, olderOfTwo } from '@/utils/miloIdentity';

const { t, currentLanguage } = useI18n();
const systemStore = useSystemStore();

// Read on mount and at every re-check; nothing about them is broadcast.
const ownIdentity = ref(null);
const otherMilo = ref(null);

async function loadIdentities() {
  const [own, other] = await Promise.all([
    apiCall.get('/api/system/identity', { category: 'system', message: 'Failed to read this unit\'s identity' }),
    apiCall.get('/api/system/other-milo', { category: 'system', message: 'Failed to read the other Milō' }),
  ]);
  if (own.ok) ownIdentity.value = own.data.data;
  if (other.ok) otherMilo.value = other.data.data;
}

// Kept live by `network/status_changed` (App.vue): a cable plugged in while the
// screen is up brings this device's button.
const { status: networkStatus } = useNetwork();
onMounted(() => {
  preloadNetworkStatus({ force: true });
  loadIdentities();
});

// One reset per card: this device's own route, and the other's through it —
// followed until the other is settled, since its reboot takes this page nowhere.
// Gone (a speaker now), the re-check clears the conflict.
const resets = {
  self: useSetupReset(),
  other: useOtherMiloConversion({ onGone: () => handleRecheck() }),
};

function press(unit) {
  // Arming one card disarms the other: a confirmation stays on one device.
  resets[unit.role === 'self' ? 'other' : 'self'].disarm();
  unit.reset.press();
}

function speakerLabel(unit) {
  if (unit.reset.running.value) {
    return t(unit.role === 'self' ? 'system.hostnameConflict.speakerRunning' : 'system.hostnameConflict.otherRunning');
  }
  if (unit.reset.armed.value) return t('system.hostnameConflict.speakerConfirm');
  return t('system.hostnameConflict.makeSpeaker');
}

const units = computed(() => {
  const locale = bcp47For(currentLanguage.value);
  const other = otherMilo.value;
  const older = other ? olderOfTwo(ownIdentity.value, other.identity) : null;
  const ageOf = (role) => {
    if (!older) return null;
    return t(older === role ? 'system.hostnameConflict.older' : 'system.hostnameConflict.newer');
  };
  const list = [{
    role: 'self',
    label: t('system.hostnameConflict.thisDevice'),
    name: systemStore.advertisedName || '?',
    ip: systemStore.localIp,
    age: ageOf('self'),
    older: older === 'self',
    facts: identityFacts(ownIdentity.value, { t, locale }),
    wired: networkStatus.value.ethernet.connected,
    silent: false,
    reset: resets.self,
  }];
  if (other) {
    list.push({
      role: 'other',
      label: t('system.hostnameConflict.otherDevice'),
      name: other.name,
      ip: other.ip,
      age: ageOf('other'),
      older: older === 'other',
      facts: identityFacts(other.identity, { t, locale }),
      // While its restart is followed, the other answers nothing for a while:
      // the card keeps its running button rather than turning silent.
      wired: other.identity?.ethernet === true || resets.other.running.value,
      silent: other.identity === null && !resets.other.running.value,
      reset: resets.other,
    });
  }
  return list;
});

async function handleRecheck() {
  await systemStore.recheckHostname();
  loadIdentities();
}

// Two presses, as the reset: from here it can turn off either device.
const SHUTDOWN_URLS = { self: '/api/system/shutdown', other: '/api/system/other-milo/shutdown' };
const shutdowns = reactive({ self: { armed: false, sent: false }, other: { armed: false, sent: false } });

function pressShutdown(role) {
  const state = shutdowns[role];
  if (!state.armed) {
    shutdowns[role === 'self' ? 'other' : 'self'].armed = false;
    state.armed = true;
    return;
  }
  state.armed = false;
  state.sent = true;
  apiCall.post(SHUTDOWN_URLS[role], null, { category: 'system', message: 'Error during shutdown' })
    .then((result) => { if (!result.ok) state.sent = false; });
}

function shutdownLabel(role) {
  const state = shutdowns[role];
  if (state.sent) return t('system.hostnameConflict.shutdownRunning');
  return t(state.armed ? 'system.hostnameConflict.shutdownConfirm' : 'system.hostnameConflict.shutdown');
}
</script>

<style scoped>
/* The setup wizard's frame (SetupWizard.vue): the ground, one solid card with
   its outline and shadow, a header, a body that scrolls under a fade, a
   footer. Wider than the wizard's 380 px on a desktop, for two devices side
   by side; under the logo rather than over it. */
.hostname-conflict-view {
  position: fixed;
  inset: 0;
  z-index: 10000;
  background: var(--color-ground);
  display: flex;
  align-items: center;
  justify-content: center;
  padding: calc(var(--space-08) + var(--space-04) + var(--screen-inset)) calc(var(--space-07) + var(--screen-inset)) calc(var(--space-06) + var(--screen-inset));
}

.conflict-card {
  width: 100%;
  max-width: 760px;
  max-height: 100%;
  background: var(--color-surface-solid);
  border-radius: var(--radius-06);
  outline: 1.5px solid var(--color-border);
  box-shadow: var(--shadow-03);
  display: flex;
  flex-direction: column;
  overflow: hidden;
}

.conflict-card__header {
  flex-shrink: 0;
  padding: var(--space-06) var(--space-06) var(--space-02);
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: var(--space-02);
  text-align: center;
}

.conflict-card__eyebrow {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: var(--space-02);
  margin: 0 0 var(--space-02);
  color: var(--color-text-secondary);
  text-transform: uppercase;
}

.conflict-card__title,
.conflict-card__subtitle {
  margin: 0;
}

.conflict-card__subtitle {
  max-width: 560px;
  color: var(--color-text-secondary);
}

.conflict-card__body {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: var(--space-05) var(--space-06);
}

.conflict-card__footer {
  position: relative;
  flex-shrink: 0;
  display: flex;
  gap: var(--space-03);
  padding: var(--space-02) var(--space-06) var(--space-06);
  background: var(--color-surface-solid);
}

.conflict-card__footer::before {
  content: '';
  position: absolute;
  left: 0;
  right: 0;
  bottom: 100%;
  height: var(--space-05);
  background: linear-gradient(to top, var(--color-surface-solid), transparent);
  pointer-events: none;
}

.conflict-card__footer {
  justify-content: center;
}

.units {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: var(--space-04);
}

.units--single {
  grid-template-columns: minmax(0, 1fr);
}

.unit {
  background: var(--color-inset);
  border-radius: var(--radius-05);
  padding: var(--space-05);
  display: flex;
  flex-direction: column;
  min-width: 0;
}

.unit--self {
  box-shadow: inset 0 0 0 2px var(--color-brand);
}

.unit-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-03);
}

.unit-name,
.unit-meta {
  margin: 0;
  overflow-wrap: anywhere;
}

.unit-meta {
  display: flex;
  justify-content: space-between;
  gap: var(--space-03);
  margin-top: var(--space-01);
  color: var(--color-text-secondary);
}

.unit-facts {
  list-style: none;
  margin: var(--space-05) 0 0;
  padding: var(--space-04) 0 0;
  border-top: 1px solid var(--color-border);
  display: flex;
  flex-direction: column;
  gap: var(--space-03);
}

.unit-fact {
  display: flex;
  align-items: center;
  gap: var(--space-03);
}

.unit-fact-icon {
  flex-shrink: 0;
  color: var(--color-text-secondary);
}

/* Pushed to the bottom, so the two buttons sit on one line whatever each
   card lists above them. */
.unit-footer {
  margin-top: auto;
  padding-top: var(--space-05);
  display: flex;
  flex-direction: column;
  gap: var(--space-02);
}

.unit-button {
  width: 100%;
}

.unit-note {
  margin: 0;
}

.unit-note {
  color: var(--color-text-secondary);
}


/* The phone: as the wizard, the card is the page — no frame, the solid
   ground to the edges, the logo still above it. */
@media (max-aspect-ratio: 4/3) and (max-width: 1023px) {
  .hostname-conflict-view {
    padding: calc(var(--space-09) + var(--space-05) + env(safe-area-inset-top, 0px)) 0 0;
    background: var(--color-surface-solid);
  }

  .conflict-card {
    max-width: 100%;
    height: 100%;
    border-radius: 0;
    outline: none;
    box-shadow: none;
  }

  .conflict-card__header {
    padding: 0 calc(var(--space-06) + env(safe-area-inset-right, 0px)) var(--space-02) calc(var(--space-06) + env(safe-area-inset-left, 0px));
  }

  .conflict-card__body {
    padding: var(--space-04) calc(var(--space-06) + env(safe-area-inset-right, 0px)) var(--space-05) calc(var(--space-06) + env(safe-area-inset-left, 0px));
  }

  .conflict-card__footer {
    flex-direction: column;
    padding: 0 calc(var(--space-06) + env(safe-area-inset-right, 0px)) calc(var(--space-06) + env(safe-area-inset-bottom, 0px)) calc(var(--space-06) + env(safe-area-inset-left, 0px));
  }

  .units {
    grid-template-columns: minmax(0, 1fr);
  }
}
</style>
