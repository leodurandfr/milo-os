<!-- App.vue - Version with i18n WebSocket -->
<template>
  <!-- The sleep fade's duration sits here, on an element that stays: the
       shield leaving on a wake keeps the bindings it last rendered with. -->
  <div class="app-container" :style="{ '--sleep-fade-duration': `${settingsStore.screenSleepFadeMs}ms` }">
    <!-- Notification banner for connection issues and errors (shown after boot) -->
    <NotificationBanner
      :title="notificationTitle"
      :detail="notificationDetail"
      :dismissable="isNotificationDismissable"
      @dismiss="dismissNotification"
    />

    <!-- Milō replacing itself takes priority over everything: nothing behind it
         can be used until the new release has held, or the old one is back. -->
    <UpdateInProgressView
      v-if="isBootComplete && updatesStore.miloUpdateScreenPhase"
      :phase="updatesStore.miloUpdateScreenPhase"
      :from-version="updatesStore.miloUpdate.from_version"
      :to-version="updatesStore.miloUpdate.to_version"
      :action="updatesStore.miloUpdate.action ?? 'update'"
    />

    <!-- Hostname conflict takes priority over the rest (incl. setup wizard) -->
    <HostnameConflictView v-else-if="isBootComplete && systemStore.hostnameConflict" />

    <!-- Setup Wizard (blocks entire UI when setup not completed) -->
    <SetupWizard v-else-if="settingsStore.setupCompleted === false" />

    <!-- App content only renders after boot completes AND setup is done -->
    <template v-else-if="isBootComplete">
      <router-view />
      <VolumeBar :variant="isDarkSurface ? 'on-contrast' : 'default'" />
      <Dock
        v-if="showChrome"
        @open-volume="unifiedStore.openVolumePanel()"
        @open-equalizer="isEqualizerOpen = true"
        @open-multiroom="isMultiroomOpen = true"
        @open-lyrics="lyricsStore.open()"
        @open-settings="isSettingsOpen = true"
      />

      <!-- The modals are chrome too: a page that drops it is never covered
           by one, whoever opens it (a speaker asking to be admitted, a kiosk
           restart reopening Settings › Screen). -->
      <template v-if="showChrome">
        <Modal :is-open="isEqualizerOpen" @close="isEqualizerOpen = false">
          <EqualizerModal />
        </Modal>

        <Modal :is-open="isMultiroomOpen" @close="isMultiroomOpen = false">
          <MultiroomModal />
        </Modal>

        <Modal :is-open="isSettingsOpen" @close="closeSettings">
          <SettingsModal :initial-view="settingsInitialView" />
        </Modal>
      </template>

      <VolumeOverlay :variant="isDarkSurface ? 'on-contrast' : 'default'" />
    </template>

    <!-- Global Virtual Keyboard (available in wizard too) -->
    <VirtualKeyboard />

    <!-- Screen color: the panel's measured correction (screen registry) × the
         warm filter (screen settings), a filter on the root element (html.screen-color)
         so it reaches teleported elements (Dropdown menus) that are siblings of #app. -->
    <svg v-if="colorLayerGains" class="screen-color-defs" aria-hidden="true">
      <filter id="screen-color" color-interpolation-filters="sRGB">
        <feColorMatrix type="matrix" :values="colorMatrix" />
      </filter>
    </svg>

    <!-- The unit going down (Restart or Shut down, from this page or another):
         the app fades out into the panel's own splash. Above everything,
         modals and banners included — nothing behind it answers any more. -->
    <Transition name="power-fade">
      <PowerOffView v-if="systemStore.powerAction" :action="systemStore.powerAction" />
    </Transition>

    <!-- Sleep shield: intercepts touch when screen is off to prevent accidental UI
         interaction, and paints the panel black — with the backlight at 0 an LCD
         still shows its image under room light. It fades in while the backlight
         fades out, and out (much faster) while it comes back. -->
    <Transition name="sleep-fade">
      <div
        v-if="settingsStore.isScreenSleeping && settingsStore.setupCompleted !== false"
        class="sleep-shield"
        @touchstart.stop.prevent="handleScreenWake"
        @touchend.stop.prevent
        @pointerdown.stop.prevent="handleScreenWake"
        @pointerup.stop.prevent
        @click.stop.prevent
      />
    </Transition>

  </div>
</template>

<script setup>
import { ref, computed, watch, onMounted, onUnmounted, provide, defineAsyncComponent } from 'vue';
import { useRoute } from 'vue-router';
import VolumeBar from '@/components/ui/VolumeBar.vue';
import Dock from '@/components/ui/Dock.vue';
import Modal from '@/components/ui/Modal.vue';
import NotificationBanner from '@/components/ui/NotificationBanner.vue';
// Not a lazy chunk: it is on screen while the update swaps dist/, after which
// a chunk the running bundle never loaded is gone.
import UpdateInProgressView from '@/components/system/UpdateInProgressView.vue';
import PowerOffView from '@/components/system/PowerOffView.vue';

const EqualizerModal = defineAsyncComponent(() =>
  import('@/components/equalizer/EqualizerModal.vue')
);
const MultiroomModal = defineAsyncComponent(() =>
  import('@/components/multiroom/MultiroomModal.vue')
);
const SettingsModal = defineAsyncComponent(() =>
  import('@/components/settings/SettingsModal.vue')
);
const VolumeOverlay = defineAsyncComponent(() =>
  import('@/components/volume/VolumeOverlay.vue')
);
const VirtualKeyboard = defineAsyncComponent(() =>
  import('@/components/ui/VirtualKeyboard.vue')
);
const SetupWizard = defineAsyncComponent(() =>
  import('@/components/setup/SetupWizard.vue')
);
const HostnameConflictView = defineAsyncComponent(() =>
  import('@/components/system/HostnameConflictView.vue')
);

import { apiCall } from '@/services/apiCall';
import { useUnifiedAudioStore } from '@/stores/unifiedAudioStore';
import { useLyricsStore } from '@/stores/lyricsStore';
import { usePodcastStore } from '@/stores/podcastStore';
import { useRadioStore } from '@/stores/radioStore';
import { useMusicLibraryStore } from '@/stores/musicLibraryStore';
import { useSpotifyStore } from '@/stores/spotifyStore';
import { useSnapcastStore } from '@/stores/snapcastStore';
import { useMacLinkStore } from '@/stores/macLinkStore';
import { useSettingsStore } from '@/stores/settingsStore';
import { useMultiroomStore } from '@/stores/multiroomStore';
import { useEqualizerStore } from '@/stores/equalizerStore';
import { useSystemStore } from '@/stores/systemStore';
import { useFanStore } from '@/stores/fanStore';
import { useUpdatesStore } from '@/stores/updatesStore';
import { i18n, useI18n } from '@/services/i18n';
import { useDarkSurface } from '@/composables/useDarkSurface';
import { mountTheme } from '@/composables/useTheme';
import { mountScreenInset } from '@/composables/useScreenInset';
import useWebSocket from '@/services/websocket';
import { wsEventRegistry } from '@/schemas/ws';
import { logger } from '@/services/logger';
import { AUDIO_SOURCE_LABEL_KEYS } from '@/constants/audioSources';
import { SOURCE_ERROR_KEYS, SOURCE_ERROR_FALLBACK_KEY } from '@/constants/sourceErrors';
import { isKiosk } from '@/utils/kiosk';
import { screenColorGains } from '@/utils/screenColor';
import { useScreenActivity } from '@/composables/useScreenActivity';
import { useHardwareConfig } from '@/composables/useHardwareConfig';
import { useTimer } from '@/composables/useTimer';
import { handleNetworkStatusChanged, preloadNetworkStatus } from '@/composables/useNetwork';
import { adoptTimezone } from '@/composables/useTimezone';
import { createServerSync } from '@/services/serverSync';
import { isBackendRestart, isStaleBuild } from '@/utils/serverInstance';
import { clearRescueSince, isBackendDown, rescuePageUrl } from '@/utils/backendDown';
import { stripTagPrefix } from '@/utils/miloRelease';

// === Constants ===
const BOOT_TIMEOUT_MS = 2000;        // Show "connecting" after 2s (roughly when attempt 2 starts)
const BOOT_FAILED_MS = 12000;        // Show "unavailable" after 12s total
const DOM_REMOVE_DELAY = 400;
const DOCK_AUTO_SHOW_DELAY = 1000;
// How long the app waits on a backend it cannot reach — at boot, or with the
// connection lost — before it asks whether nginx says it is gone, and how
// often it asks again while it is not.
const RESCUE_PROBE_AFTER_MS = 30000;

// The boot screen only draws a logo on a remote browser's first load of the
// session. A refresh has already shown it, and the kiosk never does: there
// Plymouth carried the logo and the progress bar right up to this frame. With no
// logo there is nothing to choreograph, so the screen just clears.
const bootClasses = document.documentElement.classList;
const hasBootLogo = !bootClasses.contains('fast-boot') && !bootClasses.contains('kiosk-boot');
const LOGO_FADE_DELAY = hasBootLogo ? 400 : 0;
const SCREEN_FADE_DELAY = hasBootLogo ? 500 : 100;
// The kiosk keeps its boot screen until the settings and the panel's pitch have
// answered, so the bezel inset is in place on the first frame instead of moving
// it, and every client until the state of a Milō update has — for this long
// past the initial state at most, so a route that fails cannot hold the screen.
const BOOT_INSET_WAIT_MS = 1500;

const { t, formatList } = useI18n();
const route = useRoute();
const unifiedStore = useUnifiedAudioStore();
const lyricsStore = useLyricsStore();
const podcastStore = usePodcastStore();
const radioStore = useRadioStore();
const musicLibraryStore = useMusicLibraryStore();
const spotifyStore = useSpotifyStore();
const snapcastStore = useSnapcastStore();
const macLinkStore = useMacLinkStore();
const settingsStore = useSettingsStore();
const multiroomStore = useMultiroomStore();
const equalizerStore = useEqualizerStore();
const systemStore = useSystemStore();
const fanStore = useFanStore();
const updatesStore = useUpdatesStore();
const { on, parsedOn, onReconnect, onVisibilityChange, showDisconnectedBanner } = useWebSocket();

// The volume bar is fixed above every view, so it is the one component that
// cannot see what it is drawn on. The dark full-bleed surface (Lyrics)
// declares itself; the bar just takes the matching variant.
const { isDarkSurface } = useDarkSurface();
const { loadHardwareInfo, hardwareInfo } = useHardwareConfig();
const timer = useTimer();

// Enable screen activity detection (touch, mouse, keyboard)
useScreenActivity();

// The locale derives from settingsStore.language (single source of truth):
// every writer (WS language_changed, bulk load, resync) converges here.
// main.js seeds i18n before mount, so no immediate run is needed.
watch(() => settingsStore.language, (lang) => i18n.handleLanguageChanged(lang));

// === State ===
const isReady = ref(false);
const isBootComplete = ref(false);
const isInsetWaitOver = ref(false);
const currentError = ref(null);

// Light/dark on <html>, from screen.theme (auto = the sun at the timezone's
// coordinates).
mountTheme({ animate: isBootComplete });

// === Boot screen reference ===
let bootScreenEl = null;
let bootTimeoutId = null;
let bootFailedTimeoutId = null;

// The backend process the last initial_state came from (see isBackendRestart).
let serverInstance = null;

// A restart may be an in-app Milō update, which swapped dist/: a tab that keeps
// the old bundle finds every lazy chunk it never loaded gone (404, blank view).
async function reloadIfBuildChanged() {
  const { ok, data } = await apiCall.get('/', {
    category: 'boot',
    message: 'Could not read the served index after a backend restart',
    responseType: 'text',
    logLevel: 'warn',
  });
  const runningEntrySrc = document.querySelector('script[type="module"][src]')?.getAttribute('src');
  if (ok && isStaleBuild(runningEntrySrc, data)) window.location.reload();
}

// Shared handler for initial state (WebSocket event or HTTP fallback)
function processInitialState(event) {
  clearBootTimeout();
  unifiedStore.updateState(event);
  const backendRestarted = isBackendRestart(serverInstance, event.data?.server_instance);
  serverInstance = event.data?.server_instance ?? serverInstance;

  if (event.data?.setup_completed !== undefined) {
    settingsStore.updateSetupCompleted(event.data.setup_completed);
  }
  if (event.data?.hotspot_active !== undefined) {
    settingsStore.updateHotspotActive(event.data.hotspot_active);
  }
  systemStore.applyNotices(event.data?.notices);
  // Milō answered: the rescue page's clock, if it ran, is over.
  clearRescueSince();

  isReady.value = true;

  // A reconnect to the same backend leaves the dock as it is (a phone back
  // from the background must not get it thrown up); a restarted one reveals
  // it as the boot does.
  if (backendRestarted && isBootComplete.value) revealDockFn?.();
  // The unit a restart took down is back (a shut-down one, switched on again).
  if (backendRestarted) systemStore.clearPowerAction();
  if (backendRestarted && import.meta.env.PROD) reloadIfBuildChanged();
}

// Stores whose WS-fed state is delta-based: events missed while disconnected or
// backgrounded leave them stale until refetched. Each exposes a uniform resync();
// a new delta-based store MUST implement resync() and be listed here.
const deltaStores = [
  unifiedStore, multiroomStore, equalizerStore, systemStore, fanStore,
  radioStore, podcastStore, updatesStore, settingsStore,
  musicLibraryStore, snapcastStore, macLinkStore, spotifyStore,
];

// Every resync goes through serverSync, which retries what failed and folds
// requests that overlap: a boot that ran while the backend was still down is
// completed as soon as it answers, whoever asks first.
const serverSync = createServerSync([
  // The central mirror first and ALONE. Every source store's now-playing slice
  // is a view of unifiedStore.systemState, so it heals with the mirror; no
  // store's own resync() may run against the pre-resync one.
  [{ name: unifiedStore.$id, resync: () => unifiedStore.resync() }],
  [
    ...deltaStores
      .filter((store) => store !== unifiedStore)
      .map((store) => ({ name: store.$id, resync: () => store.resync() })),
    // Network status is a module-level singleton (useNetwork), not a store, but
    // its `status_changed` deltas are equally missable — heal it alongside.
    { name: 'network', resync: () => preloadNetworkStatus({ force: true }) },
    // Fixed until a reboot, so a no-op once loaded — here so a boot that could
    // not read it does not hide the screen settings for the whole session.
    { name: 'hardware', resync: () => loadHardwareInfo() },
  ],
]);

function resyncStores(reason) {
  return serverSync.request(reason);
}

// A network that comes back is as good a sign as a socket accepted.
function handleOnline() {
  resyncStores('online');
}

// === Boot timeout handling ===
function startBootTimeout() {
  clearBootTimeout();
  armRescueProbe();
  // Stage 1: Show "connecting" after first timeout
  bootTimeoutId = timer.setTimeout(async () => {
    if (!isReady.value) {
      showBootMessage(t('app.connecting'));
      // HTTP fallback for captive portal (macOS doesn't support WebSocket)
      const result = await apiCall.get('/api/initial-state', {
        category: 'boot',
        message: 'Initial-state HTTP fallback failed',
        logLevel: 'debug',
      });
      if (!isReady.value && result.ok && result.data?.status === 'success') {
        processInitialState({ category: 'system', type: 'initial_state', source: 'system', data: result.data });
      }
      // Stage 2: Show "unavailable" after more time
      bootFailedTimeoutId = timer.setTimeout(() => {
        if (!isReady.value) {
          showBootMessage(t('app.connectionUnavailable'));
        }
      }, BOOT_FAILED_MS - BOOT_TIMEOUT_MS);
    }
  }, BOOT_TIMEOUT_MS);
}

function clearBootTimeout() {
  if (bootTimeoutId) {
    timer.clear(bootTimeoutId);
    bootTimeoutId = null;
  }
  if (bootFailedTimeoutId) {
    timer.clear(bootFailedTimeoutId);
    bootFailedTimeoutId = null;
  }
}

// === Boot message helpers ===
function showBootMessage(message) {
  if (!bootScreenEl) return;

  const textEl = bootScreenEl.querySelector('.boot-message-text');
  if (textEl) textEl.textContent = message;

  bootScreenEl.classList.add('show-message');
}

function hideBootMessage() {
  if (!bootScreenEl) return;
  bootScreenEl.classList.remove('show-message');
}

// === Notification banner (connection issues and errors after boot) ===
// A source's display name is not derivable from its id (`mac` → macOS,
// `music_library` → Music Library), so it comes from the same table the source
// list reads. Anything that is not a source id (`system`, `audio`) has no label
// key and keeps its capitalised id.
const sourceLabel = (id) => {
  const key = AUDIO_SOURCE_LABEL_KEYS[id];
  if (key) return t(key);
  return id ? id.charAt(0).toUpperCase() + id.slice(1) : '';
};

// The grace delay that keeps a backgrounded app's wake from blinking this
// banner belongs to the WebSocket service, which owns both the socket and the
// visibility listener the delay has to agree with. Left here is what the
// service cannot know: the banner has nothing to say before boot, and the setup
// wizard runs over an HTTP fallback that needs no WebSocket at all.
// A socket lost under the update screen is the update's own restart, which the
// screen already says; under the power screen, the unit going down as asked.
const showConnectionLost = computed(() =>
  showDisconnectedBanner.value
  && isBootComplete.value
  && settingsStore.setupCompleted !== false
  && !updatesStore.miloUpdateScreenPhase
  && !systemStore.powerAction
);

// A restart that does not come back. The unit is off for about a minute, and
// nginx answers 502 for its backend for part of it: the rescue page is not
// asked for until long past that, and then says, as for any backend gone, that
// Milō no longer starts. A shutdown has no such end — the unit stays off.
const RESCUE_PROBE_AFTER_RESTART_MS = 3 * 60 * 1000;
const isRestartAwaited = computed(() =>
  showDisconnectedBanner.value && systemStore.powerAction === 'restart'
);

watch(showDisconnectedBanner, (lost) => {
  if (lost) updatesStore.handleBackendLost();
});

// === The rescue page (utils/backendDown.js) ===
// A backend that does not come back leaves the screen on "Connecting" or
// "Connection lost" for good, on the kiosk too, and nothing there says what to
// do. Once nginx answers for it — the unit is up, Milō is not — the app gives
// way to the static page that says so, which comes back here by itself.
// Never while a Milō update is on screen: its restarts are the update's own.
const isBackendUnreachable = () => !isReady.value || showConnectionLost.value || isRestartAwaited.value;
let rescueProbeTimer = null;

function armRescueProbe(delayMs = RESCUE_PROBE_AFTER_MS) {
  timer.clear(rescueProbeTimer);
  rescueProbeTimer = timer.setTimeout(async () => {
    rescueProbeTimer = null;
    if (!isBackendUnreachable()) return;
    const { error } = await apiCall.get('/api/health', {
      category: 'boot',
      message: 'Health probe while the backend is unreachable',
      logLevel: 'debug',
    });
    if (isBackendDown(error?.status) && isBackendUnreachable()) {
      // The language is the backend's to say; the one on screen goes along.
      window.location.replace(rescuePageUrl(i18n.isInitialized ? i18n.getCurrentLanguage() : null));
    } else {
      armRescueProbe();
    }
  }, delayMs);
}

watch(showConnectionLost, (lost) => {
  if (lost) armRescueProbe();
});

watch(isRestartAwaited, (awaited) => {
  if (awaited) armRescueProbe(RESCUE_PROBE_AFTER_RESTART_MS);
});

// What a Milō update says once it has left the screen: the dependency set and
// the satellites the arriving release finishes with, or the release that did
// not hold and was put back. Nothing when it went well.
// The banner of a repair or a factory reset that came back (backend
// milo_journal.ACTIONS): the release it reinstalled is the one that runs.
const REINSTALL_NOTICES = {
  repair: { title: 'miloUpdate.repairFailedTitle', detail: 'miloUpdate.repairFailedDetail' },
  factory_reset: { title: 'miloUpdate.factoryResetFailedTitle', detail: 'miloUpdate.factoryResetFailedDetail' },
};

const miloUpdateNotice = computed(() => {
  const banner = updatesStore.miloUpdateBanner;
  if (banner?.phase === 'dependencies') {
    return {
      title: t('miloUpdate.dependenciesTitle'),
      detail: t('miloUpdate.dependenciesDetail', { program: banner.item, index: banner.index, total: banner.total }),
      dismissable: false,
    };
  }
  if (banner?.phase === 'satellites') {
    return {
      title: t('miloUpdate.satellitesTitle'),
      detail: t('miloUpdate.satellitesDetail', { room: banner.item, index: banner.index, total: banner.total }),
      dismissable: false,
    };
  }
  const record = updatesStore.rollbackNotice;
  if (record) {
    const restored = record.outcome === 'rolled_back';
    // A journal the card could not read names no release: said without them.
    const named = record.to_version && record.from_version;
    const versions = { target: stripTagPrefix(record.to_version), origin: stripTagPrefix(record.from_version) };
    // A repair or a factory reset that came back reinstalled the release that
    // runs: there is no other version to name, and the data stayed.
    const reinstall = REINSTALL_NOTICES[record.action];
    if (restored && reinstall) {
      return { title: t(reinstall.title), detail: t(reinstall.detail, versions), dismissable: true };
    }
    let detail = 'miloUpdate.rollbackFailedDetailUnnamed';
    if (named) detail = restored ? 'miloUpdate.rolledBackDetail' : 'miloUpdate.rollbackFailedDetail';
    return {
      title: t(restored ? 'miloUpdate.rolledBackTitle' : 'miloUpdate.rollbackFailedTitle'),
      detail: t(detail, versions),
      dismissable: true,
    };
  }
  const fallback = updatesStore.systemFallback;
  if (fallback) {
    return {
      title: t('miloUpdate.fellBackTitle'),
      detail: t('miloUpdate.fellBackDetail', { count: fallback.failed_boots ?? 3 }),
      dismissable: true,
    };
  }
  return null;
});

// The files the backend could not read and set aside, each started again from
// its defaults (backend/core/system/notices.py). Kept until this banner is
// closed, so it outlives the boot it happened at — and the setup wizard a
// set-aside settings.json brings back, which is why it waits for setup.
const setAsideNotice = computed(() => {
  if (!isBootComplete.value || settingsStore.setupCompleted !== true) return null;
  const files = [...new Set(systemStore.notices.map((notice) => notice.file.split('/').pop()))];
  if (!files.length) return null;
  return {
    title: t('notification.setAsideTitle'),
    detail: t('notification.setAsideDescription', { files: formatList(files), count: files.length }),
  };
});

// A unit set up that lost its network (settingsStore.networkLost: its recovery
// AP rose, and no link came back since): a client of the AP can then only
// read, and save a network (backend/api/middleware.py::RecoveryAccessPointGuard).
// Said on every client, the AP up or down for a home-network try, until a link
// comes back; never dismissed.
const showWifiLost = computed(() => isBootComplete.value && settingsStore.networkLost);

// Connectivity is deliberately absent from this banner. A missing link is only
// worth telling the user about when it blocks the source they selected, and
// that judgement needs the source — which the status card has and the banner
// does not. The card says it (see useSourceStatusDisplay); raising it here as
// well fired while listening over Bluetooth or a CD, where nothing was wrong.
const notificationTitle = computed(() => {
  // Priority 1: Connection lost (WS to backend down — local UI is stale)
  if (showConnectionLost.value) {
    return t('notification.connectionLostTitle');
  }
  // Priority 2: transient system/source errors
  if (currentError.value?.title) return currentError.value.title;
  // Priority 3: a Milō update finishing, or put back
  if (miloUpdateNotice.value) return miloUpdateNotice.value.title;
  // Priority 4: the unit lost its network (its recovery AP rose, no link since)
  if (showWifiLost.value) return t('notification.wifiLostTitle');
  // Priority 5: files set aside at a boot nobody was watching
  if (setAsideNotice.value) return setAsideNotice.value.title;
  // Priority 6: the configured audio card is not there. Last because it is the
  // only one that does not go away: a wrong pick in the wizard is a unit with
  // no sound and nothing anywhere saying why, and the banner is what turns
  // that into a sentence naming the card and the page that fixes it.
  if (systemStore.audioCardMissing) {
    return t('notification.audioCardMissingTitle');
  }
  return null;
});

const notificationDetail = computed(() => {
  if (showConnectionLost.value) {
    return t('notification.connectionLostDescription');
  }
  if (currentError.value?.detail) return currentError.value.detail;
  // A transient error without a detail must not borrow the update's.
  if (currentError.value) return null;
  if (miloUpdateNotice.value) return miloUpdateNotice.value.detail;
  if (showWifiLost.value) return t('notification.wifiLostDescription');
  if (setAsideNotice.value) return setAsideNotice.value.detail;
  if (systemStore.audioCardMissing) {
    return t('notification.audioCardMissingDescription', { card: systemStore.audioCardMissing });
  }
  return null;
});

// Connection lost auto-resolves when the socket comes back, so it isn't
// dismissable. Transient command/system errors are — and so is the missing
// card, which the user may well have chosen on purpose while waiting for a
// board to arrive.
const isNotificationDismissable = computed(() => {
  if (showConnectionLost.value) return false;
  if (currentError.value !== null) return true;
  // The update's progress ends by itself; its rollback is closed once read.
  if (miloUpdateNotice.value) return miloUpdateNotice.value.dismissable;
  if (showWifiLost.value) return false;
  // Closing it acknowledges the notices it names, on every screen.
  if (setAsideNotice.value) return true;
  return !!systemStore.audioCardMissing;
});

// One button for whichever banner is drawn: closing a transient error must not
// also dismiss the card behind it, which the user has not seen yet.
function dismissNotification() {
  if (currentError.value !== null) {
    currentError.value = null;
  } else if (miloUpdateNotice.value) {
    if (updatesStore.rollbackNotice) updatesStore.dismissRollbackNotice();
    else updatesStore.dismissSystemFallback();
  } else if (setAsideNotice.value) {
    systemStore.acknowledgeNotices();
  } else {
    systemStore.dismissAudioCardMissing();
  }
}

// Auto-show transient notification on command failure (play/pause/next/prev)
let commandErrorTimer = null;
watch(() => unifiedStore.commandError, (err) => {
  if (!err) return;
  unifiedStore.commandError = null;
  if (commandErrorTimer) timer.clear(commandErrorTimer);
  const source = sourceLabel(err.source || 'audio');
  currentError.value = { title: `${source} · ${t('notification.commandFailed')}`, detail: err.command };
  commandErrorTimer = timer.setTimeout(() => {
    if (currentError.value?.detail === err.command) {
      currentError.value = null;
    }
  }, 4000);
});

// Auto-show generic transient notices ({ title, detail }) pushed by any feature
let transientNoticeTimer = null;
watch(() => unifiedStore.transientNotice, (notice) => {
  if (!notice) return;
  unifiedStore.transientNotice = null;
  if (transientNoticeTimer) timer.clear(transientNoticeTimer);
  currentError.value = { title: notice.title, detail: notice.detail || null };
  transientNoticeTimer = timer.setTimeout(() => {
    if (currentError.value?.title === notice.title) {
      currentError.value = null;
    }
  }, 4000);
});

// === Sleep shield: wake screen on first touch ===
let sleepShieldTimeout = null;
let wakeInProgress = false;
// A touch that woke the screen reveals the dock once the sleep flag clears (by
// the WS event or the fallback below) — not on the touchstart, while the
// backlight is still coming up. Other wakes don't.
let revealDockOnWake = false;

function handleScreenWake() {
  if (wakeInProgress || !settingsStore.isScreenSleeping) return;
  wakeInProgress = true;
  revealDockOnWake = true;

  // Send wake notification to backend (triggers on_touch_detected → broadcasts screen_sleep_changed: false)
  apiCall.post('/api/settings/screen-activity', null, {
    category: 'screen',
    message: 'Screen-activity wake failed',
    logLevel: 'debug',
  });

  // Safety fallback: if WebSocket event doesn't arrive within 500ms, force-hide the shield
  timer.clear(sleepShieldTimeout);
  sleepShieldTimeout = timer.setTimeout(() => {
    if (settingsStore.isScreenSleeping) {
      settingsStore.updateScreenSleeping(false);
    }
    wakeInProgress = false;
  }, 500);
}

watch(() => settingsStore.isScreenSleeping, (sleeping) => {
  if (sleeping || !revealDockOnWake) return;
  revealDockOnWake = false;
  revealDockFn?.();
});

watch(isReady, (ready) => {
  if (ready) timer.setTimeout(() => { isInsetWaitOver.value = true; }, BOOT_INSET_WAIT_MS);
});

// Once the initial state says whether this unit is on its recovery access point:
// a write from a client of it is refused (api/middleware.py), so a phone running
// the wizard there would only log a refusal. The next browser on the home network
// adopts its zone, while the zone is still the default. The kiosk is a loopback
// client, never one of the AP's, and adopts its WiFi country's zone once the unit
// is set up — which can be at the first link, after the wizard's reboot and with
// no reload: the backend offers no country zone before it.
function adoptTimezoneOnceReady() {
  if (isKiosk()) {
    let adopted = false;
    watch(() => settingsStore.setupCompleted, (completed) => {
      if (completed !== true || adopted) return;
      adopted = true;
      adoptTimezone();
    }, { immediate: true });
    return;
  }
  const adopt = () => { if (!settingsStore.hotspotActive) adoptTimezone(); };
  if (isReady.value) adopt();
  else watch(isReady, adopt, { once: true });
}

// Watch isReady → trigger boot screen fade and dock auto-show. It also waits for
// where a Milō update stands, so that while one runs the first frame after the
// boot screen is the update screen, never the app it covers.
watch(() => isReady.value
  && ((isInsetKnown.value && updatesStore.miloUpdateKnown) || isInsetWaitOver.value), (ready) => {
  if (ready && bootScreenEl) {
    clearBootTimeout();
    hideBootMessage();

    if (hasBootLogo) {
      timer.setTimeout(() => {
        bootScreenEl.classList.add('logo-exit');
      }, LOGO_FADE_DELAY);
    }

    timer.setTimeout(() => {
      bootScreenEl.classList.add('fade-out');
      isBootComplete.value = true;
      sessionStorage.setItem('milo_booted', '1');

      timer.setTimeout(() => {
        if (bootScreenEl) bootScreenEl.style.display = 'none';
      }, DOM_REMOVE_DELAY);

      timer.setTimeout(() => revealDockFn?.(), DOCK_AUTO_SHOW_DELAY);
    }, SCREEN_FADE_DELAY);
  }
});

// === Screen color: the panel's measured correction × the warm filter ===
// Only applied on the Pi kiosk (localhost): both belong to its panel, and remote
// browsers (e.g. milo.local from another device) keep their native colors.
// App furniture the current route may opt out of: the Dock, the modals and the
// warm colour filter. Declared by the route (`meta.chrome: false`) rather than matched on a
// path here, so the shell carries no knowledge of which page wants it — today
// /components, where both would sit over the component being judged, and
// /logs, a full page read as much from a phone as from the panel.
const showChrome = computed(() => route.meta.chrome !== false);

const colorLayerGains = computed(() => {
  if (!isKiosk()) return null;
  // A calibration, not a preference: always on where the registry measured one,
  // the gallery included — only the warm filter is furniture.
  const correction = hardwareInfo.value?.screen_color_correction ?? null;
  return screenColorGains(correction, showChrome.value ? settingsStore.screenColorFilter : null);
});

// The kiosk's zoom and bezel inset, on <html>. The gallery shows a component as
// it is written, so it takes no inset, as it takes no warm filter.
const { isKnown: isInsetKnown } = mountScreenInset({ enabled: showChrome });

// The gains on the diagonal, applied to gamma-encoded values (sRGB
// interpolation), as the multiply layer this replaced did: the same pixels,
// measured, at next to no GPU cost on the panel (V3D 20 % while scrolling,
// against 27 % for the layer and 19 % with no correction at all).
const colorMatrix = computed(() => {
  const [r, g, b] = colorLayerGains.value.map(gain => gain.toFixed(4));
  return `${r} 0 0 0 0  0 ${g} 0 0 0  0 0 ${b} 0 0  0 0 0 1 0`;
});
watch(colorLayerGains, (gains) => {
  document.documentElement.classList.toggle('screen-color', !!gains);
}, { immediate: true });

const isEqualizerOpen = ref(false);
const isMultiroomOpen = ref(false);
const isSettingsOpen = ref(false);

// Settings navigation - supports direct navigation to sub-views
const settingsInitialView = ref('home');

function openSettings(initialView = 'home') {
  settingsInitialView.value = initialView;
  isSettingsOpen.value = true;
}

// A scale change restarts the kiosk, whose incognito profile keeps nothing, so
// the backend remembers — once — that it came from the Screen settings.
async function resumeAfterKioskRestart() {
  const { ok, data } = await apiCall.post('/api/settings/kiosk-resume', null, {
    category: 'screen',
    message: 'Kiosk resume check failed',
    logLevel: 'debug',
  });
  if (ok && data.reopen_screen_settings) openSettings('screen');
}

function closeSettings() {
  isSettingsOpen.value = false;
  settingsInitialView.value = 'home'; // Reset for next open
}

function closeModals() {
  isEqualizerOpen.value = false;
  isMultiroomOpen.value = false;
  lyricsStore.close();
  closeSettings();
}

// A page that drops the chrome (the logs, opened from Settings) closes what
// was open when it was opened, so the way back finds the appliance as the
// page left it rather than the modal it was opened from. One opened while it
// shows waits, unshown, for the way back.
watch(showChrome, (shown) => {
  if (!shown) closeModals();
});

// Dock control registration (for the auto-reveal at boot, on a backend restart
// and on a touch wake — the Dock alone decides whether it comes up). The Dock
// hands it back on unmount — `null` — so a route that drops the chrome cannot
// leave this holding a callback whose component is gone.
let revealDockFn = null;
function registerDockControl(revealFn) {
  revealDockFn = revealFn;
}

provide('openEqualizer', () => isEqualizerOpen.value = true);
provide('openMultiroom', () => isMultiroomOpen.value = true);
provide('openLyrics', () => lyricsStore.open());
provide('openSettings', openSettings);
provide('closeModals', closeModals);
provide('registerDockControl', registerDockControl);

// === WebSocket dispatch tables ===
// Most subscriptions do one thing: hand a payload to a store. Written out,
// they were 160 lines in which the only varying parts were the event name and
// the mutator — so they live here as data, and a new event is one row.
// The arms registered further down are the ones that genuinely do more: read a
// discriminator, drive the notification banner, or touch app-level UI state.

/**
 * A session ended, for a named reason, before the state that follows it: the
 * podcast store marks an episode played to its end as listened.
 */
function handleSessionEnded(event) {
  podcastStore.handleSessionEnded(event.data);
}

/** Store handlers taking the whole event: [category, type, handler]. */
const RAW_EVENTS = [
  ['volume', 'volume_changed', unifiedStore.handleVolumeEvent],
  // The whole audio state, sent whenever anything but the playhead moves.
  ['source', 'state', unifiedStore.updateState],
  ['source', 'session_ended', handleSessionEnded],
  ['system', 'hostname_conflict_changed', systemStore.handleConflictEvent],
  // The files set aside, as far as no screen has acknowledged them.
  ['system', 'notices_changed', systemStore.handleNoticesEvent],
  // Restart or Shut down, sent from any page: the screen it goes down behind.
  ['system', 'power_requested', systemStore.handlePowerEvent],
  // The timezone's point, which the auto theme reads sunset from.
  ['system', 'timezone_changed', settingsStore.handleTimezoneEvent],
  // Live network status (cable plug/unplug, wifi associate/dissociate), pushed
  // whenever the NM dispatcher signals a physical link change.
  ['network', 'status_changed', handleNetworkStatusChanged],
  ['routing', 'multiroom_enabling', multiroomStore.handleRoutingEvent],
  ['routing', 'multiroom_disabling', multiroomStore.handleRoutingEvent],
  ['routing', 'multiroom_ready', multiroomStore.handleRoutingEvent],
  ['routing', 'multiroom_error', multiroomStore.handleRoutingEvent],
  // The automatic Snapcast analysis: progress while it measures, then either
  // the proposal or the speaker that stopped it.
  ['routing', 'calibration_progress', snapcastStore.handleCalibrationEvent],
  ['routing', 'calibration_result', snapcastStore.handleCalibrationEvent],
  ['routing', 'calibration_failed', snapcastStore.handleCalibrationEvent],
  // The Mac link analysis, the same three steps for the ROC link.
  ['settings', 'mac_calibration_progress', macLinkStore.handleCalibrationEvent],
  ['settings', 'mac_calibration_result', macLinkStore.handleCalibrationEvent],
  ['settings', 'mac_calibration_failed', macLinkStore.handleCalibrationEvent],
  ['multiroom', 'client_state_changed', multiroomStore.handleMultiroomEvent],
  ['multiroom', 'zone_changed', multiroomStore.handleMultiroomEvent],
  ['equalizer', 'enabled_changed', equalizerStore.handleEnabledChanged],
  ['equalizer', 'zone_enabled_changed', equalizerStore.handleZoneEnabledChanged],
  // Storage spaces music is browsed from: a USB key plugged in or pulled, a
  // share written, and the counts growing while Navidrome indexes.
  ['source', 'storages_changed', musicLibraryStore.handleStoragesEvent],
  // A library cover found online after a view drew it missing: ask again.
  ['source', 'cover_found', musicLibraryStore.handleCoverFound],
  // The Spotify accounts Milō keeps: one kept, described or forgotten.
  ['source', 'profiles_changed', spotifyStore.applyProfiles],
  // The last Milō update's banner, closed on another screen.
  ['programs', 'milo_update_notice_dismissed', updatesStore.markLastUpdateDismissed],
  // Whether anything is offered on the update screen: the Settings dot.
  ['programs', 'availability_changed', updatesStore.handleAvailabilityChanged],
];

/**
 * Zod-validated handlers taking the parsed payload: [category, type, handler].
 * The schema is derived from the pair, so a subscription can no longer be
 * validated against another event's schema.
 */
const PARSED_EVENTS = [
  ['source', 'position', unifiedStore.updatePosition],
  ['multiroom', 'equalizer_changed', equalizerStore.handleEqualizerChanged],
  ['settings', 'fan_config_changed', fanStore.applyConfig],
  ['settings', 'fan_status_changed', fanStore.applyTelemetry],
  ['equalizer', 'state_changed', equalizerStore.handleStateChanged],
  ['equalizer', 'levels', equalizerStore.handleLevelsChanged],
  ['programs', 'program_update_progress', updatesStore.handleProgramUpdateProgress],
  ['programs', 'program_update_complete', updatesStore.handleProgramUpdateComplete],
  ['programs', 'satellite_update_progress', updatesStore.handleSatelliteUpdateProgress],
  ['programs', 'satellite_update_complete', updatesStore.handleSatelliteUpdateComplete],
  ['programs', 'satellite_app_update_progress', updatesStore.handleSatelliteAppUpdateProgress],
  ['programs', 'satellite_app_update_complete', updatesStore.handleSatelliteAppUpdateComplete],
  ['programs', 'satellite_camilladsp_update_progress', updatesStore.handleSatelliteCamillaUpdateProgress],
  ['programs', 'satellite_camilladsp_update_complete', updatesStore.handleSatelliteCamillaUpdateComplete],
  ['programs', 'satellite_system_update_progress', updatesStore.handleSatelliteSystemUpdateProgress],
  ['programs', 'satellite_system_update_complete', updatesStore.handleSatelliteSystemUpdateComplete],
];

/**
 * `settings` events whose payload is a plain config blob: [type, mutator].
 * The category's shape is declared once on the backend
 * (core/models/settings_config.py) and shared by GET /api/settings/bulk.
 */
const SETTINGS_CONFIG_EVENTS = [
  ['volume_startup_changed', settingsStore.updateVolumeStartup],
  ['volume_steps_changed', settingsStore.updateVolumeSteps],
  ['rotary_steps_changed', settingsStore.updateVolumeSteps],
  ['bt_remote_steps_changed', settingsStore.updateVolumeSteps],
  ['ir_remote_steps_changed', settingsStore.updateVolumeSteps],
  ['audio_stop_changed', settingsStore.updateAudioPlayback],
  ['audio_resume_changed', settingsStore.updateAudioPlayback],
  ['audio_normalization_changed', settingsStore.updateAudioNormalization],
  ['dock_volume_changed', settingsStore.updateDockVolume],
  ['screen_timeout_changed', settingsStore.updateScreenTimeout],
  ['screen_brightness_changed', settingsStore.updateScreenBrightness],
  ['screen_auto_player_changed', settingsStore.updateScreenAutoPlayer],
  ['screen_color_filter_changed', settingsStore.updateScreenColorFilter],
  ['screen_edge_inset_changed', settingsStore.updateScreenEdgeInset],
  ['screen_theme_changed', settingsStore.updateScreenTheme],
  ['radio_settings_changed', settingsStore.updateRadioSettings],
  ['music_library_settings_changed', settingsStore.updateMusicLibrarySettings],
  ['qobuz_settings_changed', settingsStore.updateQobuzSettings],
  ['spotify_settings_changed', settingsStore.updateSpotifySettings],
  ['mac_roc_changed', settingsStore.updateMacRocSettings],
  ['log_retention_changed', settingsStore.updateLogRetention],
  ['bt_remote_config_changed', settingsStore.updateBtRemoteConfig],
];

const cleanupFunctions = [];

onMounted(async () => {
  // Initialize boot screen reference and start timeout
  bootScreenEl = document.getElementById('boot-screen');
  startBootTimeout();

  // Register WebSocket event listeners FIRST (before any async operations)
  // This prevents race condition where initial_state arrives before listeners are ready
  cleanupFunctions.push(
    ...RAW_EVENTS.map(([category, type, handler]) => on(category, type, handler)),
    ...PARSED_EVENTS.map(([category, type, handler]) =>
      parsedOn(category, type, wsEventRegistry[`${category}.${type}`], handler)),
    ...SETTINGS_CONFIG_EVENTS.map(([type, apply]) => on('settings', type, (event) => {
      if (event.data?.config) apply(event.data.config);
    })),

    // No isReady guard: the backend re-sends initial_state on every reconnect
    // (ready handshake) and that snapshot heals state missed while offline
    on('system', 'initial_state', (event) => processInitialState(event)),
    // An operation failed on a source that survives it (a station that won't
    // tune, a command the daemon refused) — banner only. A source whose start
    // failed is `service: failed` in the state and is drawn by the status card
    // instead, so neither is inferred from the other.
    on('source', 'error', (event) => {
      const source = event.data?.source || 'source';
      currentError.value = {
        title: t('notification.sourceErrorTitle', { source: sourceLabel(source) }),
        detail: t(SOURCE_ERROR_KEYS[event.data?.reason] || SOURCE_ERROR_FALLBACK_KEY, { source: sourceLabel(source) }),
        source,
      };
    }),
    on('source', 'error_cleared', (event) => {
      // Auto-dismiss the error notification, but only if the displayed error
      // came from the source that cleared (don't eat unrelated banners)
      if (currentError.value?.source === event.data?.source) {
        currentError.value = null;
      }
    }),
    on('system', 'backend_error', (event) => {
      const message = event.data?.message || 'Backend error';
      currentError.value = { title: t('notification.backendErrorTitle'), detail: message, source: 'backend' };
    }),
    on('settings', 'language_changed', (event) => {
      if (event.data?.language) {
        settingsStore.updateLanguage(event.data.language);
      }
    }),
    on('settings', 'dock_apps_changed', (event) => {
      if (event.data?.config?.enabled_apps) {
        settingsStore.updateDockApps(event.data.config.enabled_apps);
      }
    }),
    on('settings', 'screen_sleep_changed', (event) => {
      if (event.data?.sleeping !== undefined) {
        settingsStore.updateScreenSleeping(event.data.sleeping, event.data.fade_ms);
        if (!event.data.sleeping) wakeInProgress = false;
      }
    }),
    on('settings', 'volume_limits_changed', (event) => {
      if (event.data?.limits) {
        settingsStore.updateVolumeLimits(event.data.limits);
      }
    }),
    on('settings', 'screen_ui_scale_changed', (event) => {
      if (event.data?.config?.ui_scale !== undefined) {
        settingsStore.updateScreenUiScale(event.data.config);
      }
    }),
    // Both remote-status payloads are the event data itself, not a config blob.
    on('settings', 'bt_remote_status_changed', (event) => {
      if (event.data) {
        settingsStore.updateBtRemoteStatus(event.data);
      }
    }),
    on('settings', 'ir_remote_status_changed', (event) => {
      if (event.data) {
        settingsStore.applyIrRemoteStatus(event.data);
      }
    }),
    on('multiroom', 'pending_client_changed', (event) => {
      // pendingClientsLoaded gates the classification, not the store update: the
      // subscription is installed before the first fetch (deliberately — it is
      // what stops events being missed during boot), so until it lands the map
      // is empty and every heartbeat of a long-known satellite reads as a brand
      // new one. A satellite re-registers every 15 s, so that window reliably
      // wakes the screen and opens Settings as the boot animation ends — and a
      // failed fetch holds it open, which is why the flag is set on success only.
      const isNew = multiroomStore.pendingClientsLoaded &&
        event.data?.action === 'registered' &&
        !multiroomStore.pendingClients.has(event.data?.client?.mac_id);
      multiroomStore.handleMultiroomEvent(event);
      if (isNew && !isSettingsOpen.value) {
        // Wake screen if sleeping
        if (settingsStore.isScreenSleeping) {
          apiCall.post('/api/settings/screen-activity', null, {
            category: 'screen',
            message: 'Screen-activity wake failed',
            logLevel: 'debug',
          });
          settingsStore.updateScreenSleeping(false);
        }
        openSettings('multiroom');
      }
    }),
    // Favorite events (data.source discriminator: radio stations, podcast subscriptions)
    on('source', 'favorite_added', (event) => {
      if (event.data?.source === 'radio' && event.data?.station_id) {
        radioStore.handleFavoriteEvent(event.data.station_id, true);
      } else if (event.data?.source === 'podcast' && event.data?.podcast) {
        podcastStore.addSubscription(event.data.podcast);
      }
    }),
    on('source', 'favorite_removed', (event) => {
      if (event.data?.source === 'radio' && event.data?.station_id) {
        radioStore.handleFavoriteEvent(event.data.station_id, false);
      } else if (event.data?.source === 'podcast' && event.data?.uuid) {
        podcastStore.removeSubscription(event.data.uuid);
      }
    }),
    on('source', 'favorite_modified', (event) => {
      if (event.data?.source === 'radio' && event.data?.station) {
        radioStore.handleMetadataModified(event.data.station);
      }
    }),

    onReconnect(() => {
      logger.info('websocket', 'WebSocket reconnected');
      resyncStores('reconnect');
    }),
    onVisibilityChange(() => {
      // Tab back to foreground with a live socket: refetch delta-based stores
      resyncStores('visible');
    })
  );

  window.addEventListener('online', handleOnline);

  // Show the last known client registry before any request lands — and before
  // any await, so a resync the socket triggers meanwhile cannot land first and
  // be overwritten by the cache.
  multiroomStore.primeFromCache();

  // Boot goes through the same recipe as a reconnect and a tab return: one
  // description of what the stores hold, in resyncStores(). A second,
  // hand-written boot list is how `pendingClients` ended up loaded on every
  // path except the first one — a store added here and forgotten there (or
  // the reverse) fails silently, since both look like they populate the app.
  await resyncStores('boot');

  adoptTimezoneOnceReady();

  if (isKiosk()) resumeAfterKioskRestart();

  // Preload modals in background for instant display when user opens them
  Promise.all([
    import('@/components/equalizer/EqualizerModal.vue'),
    import('@/components/multiroom/MultiroomModal.vue'),
    import('@/components/lyrics/LyricsView.vue'),
    import('@/components/settings/SettingsModal.vue'),
    import('@/components/ui/VirtualKeyboard.vue')
  ]);
});

onUnmounted(() => {
  // All component timers (boot, sleep-shield, connection-lost, command-error)
  // are auto-cleared by useTimer.
  cleanupFunctions.forEach(cleanup => cleanup());
  window.removeEventListener('online', handleOnline);
  serverSync.dispose();
});
</script>

<style>
.app-container {
  height: 100%;
}

/* On the root element a filter creates no containing block for fixed
   descendants, so nothing moves; on #app it would, and it measured as costly
   as the multiply layer it replaced. */
html.screen-color {
  filter: url("#screen-color");
}

.screen-color-defs {
  position: absolute;
  width: 0;
  height: 0;
}

/* The app fading into the splash the unit goes down behind: slow enough to
   read as the unit going down, not as a page changing. Gone at once when the
   unit is back, as the boot screen leaves. */
.power-fade-enter-active {
  transition: opacity var(--transition-crossfade);
}

.power-fade-leave-active {
  transition: opacity var(--transition-fast-leave);
}

.power-fade-enter-from,
.power-fade-leave-to {
  opacity: 0;
}

.sleep-shield {
  position: fixed;
  inset: 0;
  z-index: 99999;
  touch-action: none;
  -webkit-tap-highlight-color: transparent;
  cursor: default;
  background: var(--color-panel-off);
}

/* The curves the backlight moves along (hardware/screen.py): going to sleep,
   an ease-in cubic — the veil holds, then closes the pixels as the panel
   reaches dark; waking, an ease-out cubic — it opens at once, then settles. */
.sleep-fade-enter-active {
  transition: opacity var(--sleep-fade-duration) cubic-bezier(0.32, 0, 0.67, 0);
}

.sleep-fade-leave-active {
  transition: opacity var(--sleep-fade-duration) cubic-bezier(0.33, 1, 0.68, 1);
}

.sleep-fade-enter-from,
.sleep-fade-leave-to {
  opacity: 0;
}

</style>