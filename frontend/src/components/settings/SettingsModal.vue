<!-- frontend/src/components/settings/SettingsModal.vue -->
<template>
  <div class="settings-modal">
    <!-- Single NavigationHeader outside transition -->
    <NavigationHeader ref="navHeaderRef" :title="headerTitle" icon="settings" :show-back="canGoBack" :actions-key="currentView"
      @back="back">
      <template v-if="hasHeaderActions" #actions>
        <button v-if="showPowerToggle" ref="powerToggleRef" v-press class="power-toggle"
          :aria-expanded="showPowerMenu" @click="togglePowerMenu">
          <SvgIcon name="power" size="large" color="var(--color-text)"
            class="power-toggle__icon" :class="{ 'power-toggle__icon--hidden': showPowerMenu }" />
          <SvgIcon name="caretUp" size="large" color="var(--color-text)"
            class="power-toggle__icon" :class="{ 'power-toggle__icon--hidden': !showPowerMenu }" />
        </button>
        <Toggle v-if="showMultiroomToggle" :model-value="unifiedStore.multiroomTarget"
          :disabled="unifiedStore.systemState.switching || multiroomStore.isTransitioning" @change="handleMultiroomToggle" />
        <Toggle v-if="showBtRemoteToggle" :model-value="settingsStore.btRemote.enabled"
          @change="handleBtRemoteToggle" />
        <Toggle v-if="showIrRemoteToggle" :model-value="settingsStore.irRemote.enabled"
          @change="handleIrRemoteToggle" />
        <IconButton v-if="stationActionIcon" :icon="stationActionIcon"
          @click="toggleStationActionMenu" />
        <Button v-if="showZoneDelete" variant="important" size="small"
          :disabled="zoneEditRef.deleteState === 'deleting'" :loading="zoneEditRef.deleteState === 'deleting'"
          @click="zoneEditRef.handleDelete()">
          {{ zoneEditRef.deleteLabel }}
        </Button>
      </template>
    </NavigationHeader>

    <!-- Power menu: drops from the power button, over the content under it. -->
    <div class="power-menu-anchor">
      <Transition name="power-menu">
        <div v-if="showPowerMenu" ref="powerMenuRef" class="power-menu glass-menu" role="menu">
          <button v-for="action in POWER_ACTIONS" :key="action.key" v-press type="button" role="menuitem"
            class="power-menu__item" @click="runPowerAction(action)">
            <span class="power-menu__icon" v-html="SETTINGS_ICONS[action.icon]"></span>
            <span class="power-text-crossfade text-body-medium">
              <span class="power-text" :class="{ 'power-text--active': !powerState[action.key].confirming && !powerState[action.key].running }">{{ t(action.labels.idle) }}</span>
              <span class="power-text" :class="{ 'power-text--active': powerState[action.key].confirming && !powerState[action.key].running }">{{ t(action.labels.confirm) }}</span>
              <span class="power-text power-text--light" :class="{ 'power-text--active': powerState[action.key].running }">{{ t(action.labels.running) }}</span>
            </span>
          </button>
          <NoticeBox v-if="powerRefusal !== null" class="power-menu__refusal" :detail="powerRefusal">
            {{ t('settings.actionFailed') }}
          </NoticeBox>
        </div>
      </Transition>
    </div>

    <!-- Content area (wrapper provides positioning context for cross-fade overlay) -->
    <div class="swap-stack">
    <Transition name="fade-slide" @before-leave="onBeforeLeave" @enter="onEnter" @after-leave="onAfterLeave">
      <div v-if="currentView === 'home'" key="home" class="view-content home-view">
        <SectionCard class="home-card">
          <div v-for="section in visibleSections" :key="section.key" class="home-group">
            <span class="text-body-medium settings-home-section-title">{{ t(section.titleKey) }}</span>
            <div class="settings-nav-grid">
              <ListItemButton v-for="row in section.rows" :key="row.view"
                :title="t(row.titleKey)" action="caret" @click="push(row.view)">
                <template #icon>
                  <span class="settings-tile-frame">
                    <span class="settings-tile" v-html="SETTINGS_ICONS[row.icon]"></span>
                    <span v-if="row.view === 'updates' && updatesStore.updateAvailable" class="settings-tile__dot"></span>
                  </span>
                </template>
              </ListItemButton>
            </div>
          </div>
        </SectionCard>
      </div>


      <DockSettings v-else-if="currentView === 'apps'" key="apps" class="view-content"
        @open-volume="push('dock-volume')" />

      <DockVolumeSettings v-else-if="currentView === 'dock-volume'" key="dock-volume" class="view-content" />

      <VolumeSettings v-else-if="currentView === 'volume'" key="volume" class="view-content" />

      <ScreenSettings v-else-if="currentView === 'screen'" key="screen" class="view-content" />

      <NetworkSettings v-else-if="currentView === 'network'" key="network" class="view-content" />

      <HardwareSettings v-else-if="currentView === 'hardware'" key="hardware" class="view-content" />

      <AudioPlaybackSettings v-else-if="currentView === 'audio-playback'" key="audio-playback" class="view-content" />

      <RemoteControlsSettings v-else-if="currentView === 'remote-controls'" key="remote-controls" class="view-content"
        @open-bt-remote="push('bt-remote')" @open-ir-remote="push('ir-remote')" />

      <BtRemoteSettings v-else-if="currentView === 'bt-remote'" key="bt-remote" class="view-content"
        :toggle-refusal="toggleRefusal" />

      <IrRemoteSettings v-else-if="currentView === 'ir-remote'" key="ir-remote" class="view-content"
        :toggle-refusal="toggleRefusal" @open-hardware="push('hardware')" />

      <MultiroomSettings v-else-if="currentView === 'multiroom'" key="multiroom" class="view-content"
        :toggle-refusal="toggleRefusal" @edit-zone="handleEditZone" @create-zone="handleCreateZone" @edit-client="handleEditClient"
        @configure-system="handleConfigureSystem" />

      <ZoneEdit v-else-if="currentView === 'multiroom-zone-edit'" ref="zoneEditRef" key="multiroom-zone-edit" class="view-content"
        :group-id="zoneGroupId" @back="handleZoneSaved" />

      <ClientEdit v-else-if="currentView === 'multiroom-client-edit'" key="multiroom-client-edit" class="view-content"
        :mac-id="macIdToEdit" @back="handleClientSaved" @open-password="push('multiroom-client-password')" />

      <!-- Only with a satellite named: an absent macId would mean the server's own password. -->
      <SystemPasswordSettings v-else-if="currentView === 'multiroom-client-password' && macIdToEdit"
        key="multiroom-client-password"
        class="view-content" :mac-id="macIdToEdit" @back="back" />

      <!-- Multiroom configure pending speaker view -->
      <ConfigureSystem v-else-if="currentView === 'multiroom-configure-system'" key="multiroom-configure-system"
        class="view-content"
        :mac-id="macIdToEdit"
        :mode="hotspotToAdopt ? 'wifi' : 'ethernet'"
        :hotspot-ssid="hotspotToAdopt?.ssid ?? null"
        @back="handleConfigureSystemBack" />

      <RadioSettings v-else-if="currentView === 'radio'" key="radio" class="view-content"
        @go-to-add-station="push('radio-add')" @edit-station="handleEditStation" />

      <ManageStation v-else-if="currentView === 'radio-add'" key="radio-add" class="view-content" mode="add"
        @success="handleRadioStationAdded" />

      <ManageStation v-else-if="currentView === 'radio-edit'" key="radio-edit" class="view-content" mode="edit"
        :station="stationToEdit" :show-action-menu="showStationActionMenu" :action-refusal="stationRefusal"
        @confirm-action="handleStationActionConfirm" />

      <MacSettings v-else-if="currentView === 'macos'" key="macos" class="view-content" />

      <SpotifySettings v-else-if="currentView === 'spotify'" key="spotify" class="view-content" />

      <QobuzSettings v-else-if="currentView === 'qobuz'" key="qobuz" class="view-content" />

      <MusicLibrarySettings v-else-if="currentView === 'music-library'" key="music-library" class="view-content"
        @add-share="handleAddShare" @edit-share="handleEditShare" @edit-usb="handleEditUsb" />

      <WizardServer v-else-if="currentView === 'music-library-share-add'" key="music-library-share-add" class="view-content"
        @select="handleWizardSelect" @manual="handleWizardManual" />

      <WizardBrowse v-else-if="currentView === 'music-library-share-browse' && shareWizardServer" key="music-library-share-browse"
        class="view-content" :server="shareWizardServer" @success="handleShareSaved"
        @phase-change="shareWizardPhase = $event" />

      <ManageShare v-else-if="currentView === 'music-library-share-manual'" key="music-library-share-manual" class="view-content"
        mode="add" @success="handleShareSaved" />

      <ManageShare v-else-if="currentView === 'music-library-share-edit'" key="music-library-share-edit" class="view-content"
        mode="edit" :share="shareToEdit" @success="handleShareSaved" />

      <ManageUsb v-else-if="currentView === 'music-library-usb-edit' && usbToEdit" key="music-library-usb-edit"
        class="view-content" :device="usbToEdit" @success="handleShareSaved" />

      <UpdateManager v-else-if="currentView === 'updates'" key="updates" class="view-content" />

      <SystemSettings v-else-if="currentView === 'system'" key="system" class="view-content"
        @open-hardware="push('hardware')" @open-advanced="push('system-advanced')" />

      <SystemAdvancedSettings v-else-if="currentView === 'system-advanced'" key="system-advanced" class="view-content"
        @open-password="push('system-password')" />


      <SystemPasswordSettings v-else-if="currentView === 'system-password'" key="system-password" class="view-content"
        @back="back" />

    </Transition>
    </div>
    <!-- A write a screen sent as it left, refused once it was gone. -->
    <SettingsRefusal :detail="settingsStore.leftScreenRefusal" />
  </div>
</template>

<script setup>
import { ref, reactive, computed, onMounted, onBeforeUnmount, inject, watch } from 'vue';
import { useI18n } from '@/services/i18n';
import { i18n } from '@/services/i18n';
import { useSettingsStore } from '@/stores/settingsStore';
import { useUnifiedAudioStore } from '@/stores/unifiedAudioStore';
import { useMultiroomStore } from '@/stores/multiroomStore';
import { useSnapcastStore } from '@/stores/snapcastStore';
import { useMacLinkStore } from '@/stores/macLinkStore';
import { useRadioStore } from '@/stores/radioStore';
import { useUpdatesStore } from '@/stores/updatesStore';
import { useSystemStore } from '@/stores/systemStore';
import { useNavigationStack } from '@/composables/useNavigationStack';
import { useLeftScreenRefusal } from '@/composables/useLeftScreenRefusal';
import { useViewTransition } from '@/composables/useViewTransition';
import { logger } from '@/services/logger';
import { apiCall } from '@/services/apiCall';
import NavigationHeader from '@/components/ui/NavigationHeader.vue';
import Toggle from '@/components/ui/Toggle.vue';
import IconButton from '@/components/ui/IconButton.vue';
import Button from '@/components/ui/Button.vue';
import ListItemButton from '@/components/ui/ListItemButton.vue';
import SvgIcon from '@/components/ui/SvgIcon.vue';
import NoticeBox from '@/components/ui/NoticeBox.vue';
import SettingsRefusal from '@/components/settings/SettingsRefusal.vue';
import { SETTINGS_ICONS } from '@/components/settings/settingsIcons';
import SectionCard from '@/components/ui/SectionCard.vue';

import DockSettings from '@/components/settings/categories/DockSettings.vue';
import DockVolumeSettings from '@/components/settings/categories/DockVolumeSettings.vue';
import VolumeSettings from '@/components/settings/categories/VolumeSettings.vue';
import ScreenSettings from '@/components/settings/categories/ScreenSettings.vue';
import AudioPlaybackSettings from '@/components/settings/categories/AudioPlaybackSettings.vue';
import RemoteControlsSettings from '@/components/settings/categories/RemoteControlsSettings.vue';
import BtRemoteSettings from '@/components/settings/categories/BtRemoteSettings.vue';
import IrRemoteSettings from '@/components/settings/categories/IrRemoteSettings.vue';
import MultiroomSettings from './categories/multiroom/MultiroomSettings.vue';
import ZoneEdit from './categories/multiroom/ZoneEdit.vue';
import ClientEdit from './categories/multiroom/ClientEdit.vue';
import ConfigureSystem from './categories/multiroom/ConfigureSystem.vue';
import RadioSettings from '@/components/settings/categories/radio/RadioSettings.vue';
import ManageStation from '@/components/settings/categories/radio/ManageStation.vue';
import MacSettings from '@/components/settings/categories/MacSettings.vue';
import SpotifySettings from '@/components/settings/categories/SpotifySettings.vue';
import QobuzSettings from '@/components/settings/categories/QobuzSettings.vue';
import MusicLibrarySettings from '@/components/settings/categories/music-library/MusicLibrarySettings.vue';
import ManageShare from '@/components/settings/categories/music-library/ManageShare.vue';
import ManageUsb from '@/components/settings/categories/music-library/ManageUsb.vue';
import WizardServer from '@/components/settings/categories/music-library/WizardServer.vue';
import WizardBrowse from '@/components/settings/categories/music-library/WizardBrowse.vue';
import HardwareSettings from '@/components/settings/categories/HardwareSettings.vue';
import UpdateManager from '@/components/settings/categories/UpdateManager.vue';
import SystemSettings from '@/components/settings/categories/SystemSettings.vue';
import SystemAdvancedSettings from '@/components/settings/categories/SystemAdvancedSettings.vue';
import SystemPasswordSettings from '@/components/settings/categories/SystemPasswordSettings.vue';
import NetworkSettings from '@/components/settings/categories/NetworkSettings.vue';
import { preloadNetworkStatus } from '@/composables/useNetwork';
import { preloadHardwareConfig, useHardwareConfig } from '@/composables/useHardwareConfig';

const { hardwareConfig } = useHardwareConfig();
const props = defineProps({
  initialView: {
    type: String,
    default: 'home'
  }
});

const { t } = useI18n();
const settingsStore = useSettingsStore();
const unifiedStore = useUnifiedAudioStore();
const multiroomStore = useMultiroomStore();
const snapcastStore = useSnapcastStore();
const macLinkStore = useMacLinkStore();
const radioStore = useRadioStore();
const updatesStore = useUpdatesStore();
const systemStore = useSystemStore();

// Inject modal refs: the scroller (scroll el) and the navigation height writer.
const modalContentRef = inject('modalContentRef', null);
const modalSetNavHeight = inject('modalSetNavHeight', null);
const modalContentInnerRef = inject('modalContentInnerRef', null);

// Persistent header — faded (not popped) when a scroll-reset nav crosses its height.
const navHeaderRef = ref(null);

// Navigation with scroll save/restore
const { currentView, canGoBack, push: navPush, back: navBack, reset, goTo, pendingScrollRestore } =
  useNavigationStack('home', { scrollElRef: modalContentRef });
// A write a screen sent as it left and the server refused, said under the
// view that came next.
useLeftScreenRefusal(currentView);

const stationToEdit = ref(null);
const shareToEdit = ref(null);
const usbToEdit = ref(null);
const shareWizardServer = ref(null);
// Mirrors WizardBrowse's internal phase so the header can name the current
// action (sign-in vs folder pick) instead of just repeating the NAS name.
const shareWizardPhase = ref('');
const zoneGroupId = ref(null);
const macIdToEdit = ref(null);
const hotspotToAdopt = ref(null);
const showPowerMenu = ref(false);
const powerMenuRef = ref(null);
const powerToggleRef = ref(null);

// A press anywhere but the menu and its button closes the menu, as a dropdown
// does. Bound in the capture phase only while open: a control that stops its
// own pointerdown (a slider thumb) still closes it.
function dismissPowerMenuOutside(event) {
  if (powerMenuRef.value?.contains(event.target) || powerToggleRef.value?.contains(event.target)) return;
  showPowerMenu.value = false;
}
watch(showPowerMenu, (open) => {
  const method = open ? 'addEventListener' : 'removeEventListener';
  document[method]('pointerdown', dismissPowerMenuOutside, true);
});
onBeforeUnmount(() => document.removeEventListener('pointerdown', dismissPowerMenuOutside, true));

// The two power actions differ by endpoint, icon and labels only — the arm-then-
// send behaviour and its three-way label cross-fade are one mechanism.
const POWER_ACTIONS = [
  {
    key: 'restart',
    icon: 'reboot',
    labels: { idle: 'settings.restart', confirm: 'settings.confirmRestart', running: 'settings.restartInProgress' },
  },
  {
    key: 'shutdown',
    icon: 'shutdown',
    labels: { idle: 'settings.shutdown', confirm: 'settings.confirmShutdown', running: 'settings.shutdownInProgress' },
  },
];

const powerState = reactive(
  Object.fromEntries(POWER_ACTIONS.map(a => [a.key, { confirming: false, running: false }]))
);

// The server's detail when Restart or Shut down was refused, said in the menu.
const powerRefusal = ref(null);

function resetPowerActions() {
  for (const action of POWER_ACTIONS) {
    powerState[action.key].confirming = false;
    powerState[action.key].running = false;
  }
  powerRefusal.value = null;
}

// Scroll-aware view transition (shared with AudioSourceLayout via composable)
const { prepareNavigation, onBeforeLeave, onEnter, onAfterLeave } = useViewTransition({
  scrollElRef: modalContentRef,
  pendingScrollRestore,
  onScrollRestored: () => { pendingScrollRestore.value = null; },
  setNavHeight: modalSetNavHeight,
  headerRef: navHeaderRef,
  contentElRef: modalContentInnerRef,
});

// Wrap push/back to prepare the cross-fade. Called AFTER the nav mutation so
// pendingScrollRestore is set, but BEFORE Vue re-renders the DOM (batched to the
// next tick), so prepareNavigation captures the pre-patch height.
function push(view, params) {
  showPowerMenu.value = false;
  resetPowerActions();
  if (navPush(view, params)) prepareNavigation();
}
function back() { navBack(); prepareNavigation(); }

// One declaration per home-screen category: the grid row it renders, the section
// it sits in, when it is offered, and the header title of the view it pushes.
// Adding a category is this row plus its component import and mount — the title
// and the section gate are derived, so they cannot fall out of step with it.
// `visible` reads stores, so the table is built here rather than in a module.
const HOME_SECTIONS = [
  {
    key: 'interface',
    titleKey: 'settings.section.interface',
    rows: [
      // Offered on every unit: the theme it carries is every browser's, a
      // phone driving a unit with no screen included. Only its kiosk settings
      // are gated, inside the view.
      { view: 'screen', titleKey: 'settings.screen', icon: 'display' },
      { view: 'apps', titleKey: 'settings.dock', icon: 'dock' },
    ],
  },
  {
    key: 'audio',
    titleKey: 'settings.section.audio',
    rows: [
      { view: 'volume', titleKey: 'settings.volume', icon: 'volume',
        visible: () => unifiedStore.volumeState.any_volume_control },
      { view: 'audio-playback', titleKey: 'settings.audioPlayback', icon: 'audioPlayback' },
      // The remotes only ever drive the audio (playback, the volume step);
      // their wiring (the IR receiver's pins) stays in Hardware.
      { view: 'remote-controls', titleKey: 'settings.remoteControls', icon: 'remoteControls' },
      { view: 'multiroom', titleKey: 'audioSources.multiroom', icon: 'multiroom',
        visible: () => settingsStore.dockApps.multiroom },
    ],
  },
  {
    key: 'sources',
    titleKey: 'settings.section.sources',
    rows: [
      { view: 'macos', titleKey: 'audioSources.macOS', icon: 'mac',
        visible: () => settingsStore.dockApps.mac },
      { view: 'radio', titleKey: 'audioSources.radio', icon: 'radio',
        visible: () => settingsStore.dockApps.radio },
      { view: 'spotify', titleKey: 'audioSources.spotify', icon: 'spotify',
        visible: () => settingsStore.dockApps.spotify },
      { view: 'qobuz', titleKey: 'audioSources.qobuz', icon: 'qobuz',
        visible: () => settingsStore.dockApps.qobuz },
      { view: 'music-library', titleKey: 'audioSources.musicLibrary', icon: 'musicLibrary',
        visible: () => settingsStore.dockApps.music_library },
    ],
  },
  {
    key: 'device',
    titleKey: 'settings.section.device',
    rows: [
      { view: 'network', titleKey: 'settings.network', icon: 'network' },
      { view: 'updates', titleKey: 'settings.updates', icon: 'updates' },
      // What is set once, at setup, or reached for when something goes wrong
      // sits inside System: language and timezone as its second card, Hardware
      // and the advanced settings (SSH, troubleshooting, reset) as two rows.
      { view: 'system', titleKey: 'settings.system', icon: 'system' },
    ],
  },
];

// A section is offered iff it still has a row — so a heading with nothing under
// it is unrepresentable rather than guarded by a second, hand-kept condition.
const visibleSections = computed(() =>
  HOME_SECTIONS
    .map(section => ({ ...section, rows: section.rows.filter(row => row.visible?.() ?? true) }))
    .filter(section => section.rows.length > 0)
);

const HOME_TITLE_KEYS = Object.fromEntries(
  HOME_SECTIONS.flatMap(section => section.rows.map(row => [row.view, row.titleKey]))
);

// Views reached from somewhere other than the home grid, so they have no row.
const headerTitle = computed(() => {
  const homeKey = HOME_TITLE_KEYS[currentView.value];
  if (homeKey) return t(homeKey);

  const titles = {
    'home': t('settings.title'),
    'dock-volume': t('settings.volume'),
    'hardware': t('settings.hardware'),
    'system-advanced': t('settings.maintenance'),
    'bt-remote': t('settings.btRemote'),
    'ir-remote': t('settings.irRemote'),
    'multiroom-zone-edit': zoneGroupId.value
      ? t('equalizer.zones.editZone')
      : t('equalizer.zones.createZone'),
    'multiroom-client-edit': t('multiroom.editSystem'),
    'multiroom-configure-system': t('multiroom.pending.configureTitle'),
    'radio-add': t('radio.manageStation.addStationTitle'),
    'radio-edit': t('radio.manageStation.editStationTitle'),
    'music-library-share-add': t('musicLibrary.shares.addTitle'),
    'music-library-share-browse': shareWizardPhase.value === 'auth'
      ? t('musicLibrary.shares.wizard.authTitle')
      : t('musicLibrary.shares.wizard.browseTitle'),
    'music-library-share-manual': t('musicLibrary.shares.wizard.manualTitle'),
    'music-library-share-edit': t('musicLibrary.shares.editTitle'),
    'music-library-usb-edit': t('musicLibrary.usb.renameTitle'),
    'system-password': t('system.password.title'),
    'multiroom-client-password': t('system.password.title'),
  };
  return titles[currentView.value] || t('settings.title');
});

// Multiroom tuning is staged in the snapcast store, which outlives this modal:
// an analysis run and left alone is a proposal, not a setting, and came back on
// the sliders — Apply button and measurement cards included — on the next
// visit. It is dropped on the way out of the multiroom views, by name, so a
// detour into a speaker or a zone keeps it: nothing there could re-stage it,
// since only a run the user started stages a result.
const isMultiroomView = (view) => view.startsWith('multiroom');

watch(currentView, (view, previous) => {
  if (isMultiroomView(previous) && !isMultiroomView(view)) {
    snapcastStore.discardUnappliedTuning();
  }
  // The Mac link's edits and proposal live in macLinkStore the same way.
  if (previous === 'macos' && view !== 'macos') {
    macLinkStore.discardUnapplied();
  }
});

// Closing the modal is leaving too — but only the panel on screen. Every client
// receives every analysis's result, so a modal closed from any other view
// discarded, backend included, a proposal someone else was still weighing.
onBeforeUnmount(() => {
  if (isMultiroomView(currentView.value)) snapcastStore.discardUnappliedTuning();
  if (currentView.value === 'macos') macLinkStore.discardUnapplied();
});

// Navigate away from the volume views when no device manages volume anymore
// (Dock › Volume's own row is hidden then too)
watch(() => unifiedStore.volumeState.any_volume_control, (hasControl) => {
  if (!hasControl && ['volume', 'dock-volume'].includes(currentView.value)) back();
});

// Watch initialView prop for direct navigation (e.g., deep-link into a settings view)
watch(() => props.initialView, (newView) => {
  if (newView && newView !== 'home') {
    goTo(newView);
  } else {
    reset();
  }
}, { immediate: true });

// === Radio edit-view header action (Restore / Delete) ===
// Tapping the header IconButton toggles a confirm drawer (same pattern as the
// home power-menu). Tapping the ListItemButton in the drawer fires the action.

const showStationActionMenu = ref(false);
// The server's detail when the drawer's Restore or Delete was refused, said by
// the edit form under it.
const stationRefusal = ref(null);

const stationActionIcon = computed(() => {
  if (currentView.value !== 'radio-edit' || !stationToEdit.value) return null;
  if (stationToEdit.value._canRestore) return 'arrowCounterClockwise';
  if (stationToEdit.value._canDelete) return 'trash';
  return null;
});

function toggleStationActionMenu() {
  showStationActionMenu.value = !showStationActionMenu.value;
}

function handleStationActionConfirm() {
  showStationActionMenu.value = false;
  if (stationToEdit.value?._canRestore) {
    handleRestoreStation();
  } else if (stationToEdit.value?._canDelete) {
    handleDeleteStation();
  }
}

// Close the drawer when leaving the edit view.
watch(currentView, (next) => {
  if (next !== 'radio-edit') {
    showStationActionMenu.value = false;
    stationRefusal.value = null;
  }
});

function handleEditStation(station) {
  stationToEdit.value = station;
  push('radio-edit');
}

// An answer that lands once its form is closed changes no page: the one open
// by then is another's.
const isEditing = (station) => currentView.value === 'radio-edit' && stationToEdit.value === station;

async function handleRestoreStation() {
  const station = stationToEdit.value;
  if (!station) return;

  const formData = new FormData();
  formData.append('station_id', station.id);

  stationRefusal.value = null;
  const result = await apiCall.post('/api/radio/favorites/restore-metadata', formData, {
    category: 'settings',
    message: 'Error restoring station',
    errorRef: stationRefusal
  });
  if (!isEditing(station)) {
    stationRefusal.value = null;
    return;
  }

  // The route raises on failure, so result.ok is the whole verdict.
  // The favorite_modified event carries the restored station, like an edit does.
  if (result.ok) {
    back();
    stationToEdit.value = null;
  }
}

async function handleDeleteStation() {
  const station = stationToEdit.value;
  if (!station) return;

  stationRefusal.value = null;
  // A refusal sets stationRefusal: the store answers with a verdict, never a throw.
  const success = await radioStore.removeCustomStation(station.id, { errorRef: stationRefusal });
  if (!isEditing(station)) stationRefusal.value = null;
  if (success) {
    logger.info('settings', 'Station deleted');
    await radioStore.loadRadioSettingsData();
    if (!isEditing(station)) return;
    back();
    stationToEdit.value = null;
  }
}

function handleRadioStationAdded(station) {
  logger.info('settings', 'Station added', station);
  radioStore.loadRadioSettingsData();
  back();
}

// === MUSIC LIBRARY NETWORK-SHARE HANDLERS ===
// Add flow is a wizard: list → server (discovery) → browse (connect + pick a
// folder). "Manual" and "edit" reuse the free-form ManageShare form.
function handleAddShare() {
  shareToEdit.value = null;
  shareWizardServer.value = null;
  shareWizardPhase.value = '';
  push('music-library-share-add');
}

function handleWizardSelect(server) {
  shareWizardServer.value = server;
  shareWizardPhase.value = '';
  push('music-library-share-browse');
}

function handleWizardManual() {
  push('music-library-share-manual');
}

function handleEditShare(share) {
  shareToEdit.value = share;
  push('music-library-share-edit');
}

// Naming a USB key is the same act as editing a server — a music origin gets a
// name — so it is the same depth in the stack, not a modal over this one.
function handleEditUsb(device) {
  usbToEdit.value = device;
  push('music-library-usb-edit');
}

// The store already refetched the list inside add/update/removeShare. Return
// straight to the shares list regardless of wizard depth (goTo resets the stack
// to [home, music-library]), with a cross-fade like push/back.
function handleShareSaved() {
  goTo('music-library');
  prepareNavigation();
  shareToEdit.value = null;
  usbToEdit.value = null;
  shareWizardServer.value = null;
  shareWizardPhase.value = '';
}

// === MULTIROOM ZONE/CLIENT HANDLERS ===
function handleEditZone(groupId) {
  zoneGroupId.value = groupId;
  push('multiroom-zone-edit');
}

function handleCreateZone() {
  zoneGroupId.value = null;
  push('multiroom-zone-edit');
}

function handleEditClient(macId) {
  macIdToEdit.value = macId;
  push('multiroom-client-edit');
}

function handleConfigureSystem(payload) {
  // payload: { source: 'ethernet'|'wifi', macId?, ssid?, signal? }
  if (payload?.source === 'wifi') {
    hotspotToAdopt.value = {
      ssid: payload.ssid,
      signal: payload.signal
    };
    macIdToEdit.value = null;
  } else {
    macIdToEdit.value = payload?.macId ?? null;
    hotspotToAdopt.value = null;
  }
  push('multiroom-configure-system');
}

function handleConfigureSystemBack() {
  macIdToEdit.value = null;
  hotspotToAdopt.value = null;
  back();
}

function handleZoneSaved() {
  zoneGroupId.value = null;
  back();
}

function handleClientSaved() {
  macIdToEdit.value = null;
  back();
}

const showPowerToggle = computed(() => currentView.value === 'home');

function togglePowerMenu() {
  showPowerMenu.value = !showPowerMenu.value;
  // Disarmed as the menu opens, not as it closes: a "confirm" label would
  // cross-fade back while the menu fades out.
  if (showPowerMenu.value) resetPowerActions();
}

// First tap arms the button, second sends. Arming one disarms the other: two
// buttons reading "confirm" at once say nothing about which the next tap fires.
// On success the unit goes down behind PowerOffView (App.vue), so only a
// failure has to put the button back.
async function runPowerAction(action) {
  const state = powerState[action.key];
  if (state.running) return;
  if (!state.confirming) {
    for (const other of POWER_ACTIONS) powerState[other.key].confirming = false;
    state.confirming = true;
    return;
  }
  state.running = true;
  powerRefusal.value = null;
  const ok = await systemStore.requestPower(action.key, { errorRef: powerRefusal });
  if (!ok) {
    state.running = false;
  }
}

const showMultiroomToggle = computed(() => currentView.value === 'multiroom');

// The three header switches below are refused where the view under them says
// it: the detail is handed to that view, and dropped when the view changes —
// an answer that lands after the view was left included (the multiroom switch
// waits for the reroute, seconds), or it would be said on the next view.
const toggleRefusal = ref(null);
watch(currentView, () => { toggleRefusal.value = null; });

async function sayRefusalWhereSent(send) {
  const view = currentView.value;
  toggleRefusal.value = null;
  await send();
  if (currentView.value !== view) toggleRefusal.value = null;
}

async function handleMultiroomToggle(enabled) {
  await sayRefusalWhereSent(() => unifiedStore.setMultiroomEnabled(enabled, { errorRef: toggleRefusal }));
}

// BT remote enable/disable (toggle lives in the navigation header for this view)
const showBtRemoteToggle = computed(() => currentView.value === 'bt-remote');

async function handleBtRemoteToggle(enabled) {
  await sayRefusalWhereSent(() => settingsStore.toggleBtRemote(enabled, { errorRef: toggleRefusal }));
}

// IR remote master toggle (nav header), shown whenever the receiver hardware is
// on — paired or not. Hardware off → the view shows the hardware-disabled redirect.
const irHardwareEnabled = computed(
  () => hardwareConfig.value?.current?.ir_remote?.enabled !== false
);
const showIrRemoteToggle = computed(
  () => currentView.value === 'ir-remote' && irHardwareEnabled.value
);

async function handleIrRemoteToggle(enabled) {
  await sayRefusalWhereSent(() => settingsStore.toggleIrRemote(enabled, { errorRef: toggleRefusal }));
}

// The header slot renders nothing at all unless one of its actions is showing,
// so its gate used to restate the five conditions below — in two spellings, an
// inline `currentView === 'x'` next to a `showXToggle` computed embedding the
// same test. One shape, declared once, and the gate derives from the list.
// A zone being edited (not created) is deleted from the header; the form under
// it keeps the two-step state and says a refusal.
const zoneEditRef = ref(null);
const showZoneDelete = computed(() =>
  currentView.value === 'multiroom-zone-edit' && !!zoneGroupId.value && !!zoneEditRef.value
);

const HEADER_ACTIONS = [
  showPowerToggle,
  showMultiroomToggle,
  showBtRemoteToggle,
  showIrRemoteToggle,
  stationActionIcon,
  showZoneDelete,
];

const hasHeaderActions = computed(() => HEADER_ACTIONS.some(action => action.value));

onMounted(async () => {
  // Preload all settings in parallel
  await Promise.all([
    i18n.initializeLanguage(),
    settingsStore.loadAllSettings()
  ]);

  // Preload radio settings data if radio is enabled (non-blocking)
  if (settingsStore.dockApps.radio) {
    radioStore.loadRadioSettingsData();
  }

  // Preload network status for instant NetworkSettings rendering (non-blocking)
  preloadNetworkStatus();

  // Preload hardware config for instant HardwareSettings rendering (non-blocking)
  preloadHardwareConfig();
});

</script>

<style scoped>
.settings-modal {
  position: relative;
  display: flex;
  flex-direction: column;
  gap: var(--space-03);
}

:deep(.navigation-header) {
  position: relative;
  z-index: 1;
  transition: padding var(--transition-fast), opacity var(--transition-in-out);
}

.view-content {
  display: flex;
  flex-direction: column;
  gap: var(--space-02);
}

.home-view {
  gap: 0;
}

/* Power toggle button.
   The box is pinned rather than derived from padding + glyph: NavigationHeader
   budgets exactly one IconButton for this slot (48px, 40 on mobile) and grows
   past its min-height for anything taller. Padding around a `large` glyph lands
   on 48 on desktop but on 44 on mobile — SvgIcon steps large 32→28 while
   IconButton steps both its padding and its icon — which made the whole bar 4px
   taller on the one view that shows this button. */
.power-toggle {
  display: grid;
  place-items: center;
  width: 48px;
  height: 48px;
  background: var(--color-fill-faint);
  border: none;
  border-radius: var(--radius-04);
  cursor: pointer;
  transition: var(--transition-press);
}

.power-toggle__icon {
  grid-row: 1;
  grid-column: 1;
  transition: opacity var(--transition-fast);
}

.power-toggle__icon--hidden {
  opacity: 0;
}

/* Power menu: a menu dropping from the power button (.glass-menu, the
   material of Dropdown's), floated over the view under it so opening it moves
   nothing. The anchor is a zero-height line under the header; its negative
   margin takes back the gap the column puts after it. */
.power-menu-anchor {
  position: relative;
  z-index: 2;
  height: 0;
  margin-bottom: calc(-1 * var(--space-03));
}

.power-menu {
  position: absolute;
  top: calc(-1 * var(--space-02));
  right: var(--space-03);
  min-width: 240px;
  max-width: calc(100% - 2 * var(--space-03));
  padding: var(--space-02);
  border-radius: var(--radius-05);
  display: flex;
  flex-direction: column;
  gap: var(--space-01);
  transform-origin: top right;
}

.power-menu__item {
  display: flex;
  align-items: center;
  gap: var(--space-03);
  min-height: 48px;
  padding: var(--space-02) var(--space-04) var(--space-02) var(--space-02);
  background: none;
  border: none;
  border-radius: var(--radius-03);
  color: var(--color-text);
  text-align: left;
  cursor: pointer;
  transition: background-color var(--transition-fast), var(--transition-press);
}

.power-menu__item:active {
  background: var(--color-fill-faint);
}

@media (hover: hover) {
  .power-menu__item:hover {
    background: var(--color-fill-faint);
  }
}

/* The settings tile, smaller: the glyph fills it, as in a row's icon slot. */
.power-menu__icon {
  display: flex;
  flex-shrink: 0;
  width: 32px;
  height: 32px;
  border-radius: var(--radius-02);
  overflow: hidden;
  background: var(--color-tile);
  color: var(--color-text-secondary);
}

.power-menu__icon :deep(svg) {
  display: block;
  width: 100%;
  height: 100%;
  fill: currentColor;
}

.power-menu__refusal {
  margin-top: var(--space-01);
}

/* Open: fades in and settles from the button on the spring; close: fades
   back without one (Dropdown's motion). */
.power-menu-enter-active {
  transition: opacity var(--transition-fast), transform var(--transition-spring-light);
}

.power-menu-leave-active {
  transition: opacity 150ms var(--easeInCubic), transform 150ms var(--easeInCubic);
}

.power-menu-enter-from,
.power-menu-leave-to {
  opacity: 0;
  transform: translateY(-6px) scale(0.96);
}

/* Power button text crossfade */
.power-text-crossfade {
  display: grid;
}

.power-text {
  grid-row: 1;
  grid-column: 1;
  opacity: 0;
  transition: opacity var(--transition-fast);
}

.power-text--active {
  opacity: 1;
}

.power-text--light {
  color: var(--color-text-secondary);
}

/* The tile is drawn here and its glyph (settingsIcons.js) paints in
   currentColor, so both follow the theme through their tokens. The tile fills
   the icon slot, whose own radius and clipping give it its corners, and whose
   own rule sizes the glyph. */
.settings-tile {
  display: flex;
  width: 100%;
  height: 100%;
  background: var(--color-tile);
  color: var(--color-text-secondary);
}

.settings-tile :deep(svg) {
  display: block;
  fill: currentColor;
}

/* The home rows' icon slot lets the dot overhang it: the tile carries the
   slot's rounded corners itself (border-radius: inherit, which also follows
   the slot's mobile radius), so nothing else needs the clip. */
.settings-nav-grid :deep(.list-item-button__icon) {
  overflow: visible;
}

/* Positions the dot over the tile, filling the icon slot as the tile does. */
.settings-tile-frame {
  position: relative;
  display: flex;
  width: 100%;
  height: 100%;
  border-radius: inherit;
}

.settings-tile-frame .settings-tile {
  border-radius: inherit;
}

/* An update is offered (updatesStore.updateAvailable). Centred on the tile's
   rounded corner, half over the tile and half over the row: 2 px out from the
   box puts its centre 3 px in, on the corner's arc at both radii (12 px,
   8 px on mobile). */
.settings-tile__dot {
  position: absolute;
  top: -2px;
  right: -2px;
  width: 10px;
  height: 10px;
  border-radius: 50%;
  background: var(--color-brand);
  /* A ring of the row's own background (the inset row), cutting the dot out
     of the tile's corner. */
  box-shadow: 0 0 0 2px var(--color-inset);
}

/* Override SectionCard's default 16px gap to 24px for the denser home grid */
.home-card {
  gap: var(--space-05);
}

.home-group {
  display: flex;
  flex-direction: column;
  gap: var(--space-03);
}

.settings-home-section-title {
  color: var(--color-text-secondary);
}

/* Navigation Grid */
.settings-nav-grid {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: var(--space-01);
}

/* Responsive */
@media (max-aspect-ratio: 4/3) and (max-width: 1023px) {
  .settings-nav-grid {
    grid-template-columns: 1fr;
  }

  .power-toggle {
    width: 40px;
    height: 40px;
  }
}
</style>
