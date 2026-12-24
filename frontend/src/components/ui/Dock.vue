<!-- frontend/src/components/ui/Dock.vue -->
<template>
  <!-- Swipe region marker (inert): the reveal band's geometry lives in the
       shared .swipe-reveal-band utility (design-system.css), so the Dock and the
       Lyrics playback bar open on the exact same gesture. Detected at the
       document level, so this never intercepts taps. -->
  <div ref="dragZone" class="swipe-reveal-band"></div>

  <!-- Drag indicator -->
  <div class="dock-indicator" :class="{ hidden: isVisible || lyricsStore.isOpen }"
    @click.stop="onIndicatorClick">
  </div>

  <!-- Navigation dock -->
  <nav ref="dockContainer" class="dock-container" :class="{ visible: isVisible, 'fully-visible': isFullyVisible }"
    :style="{ '--dock-fit-scale': fitScale, '--dock-height': dockHeight + 'px' }">
    <!-- Additional Apps - Mobile only -->
    <div v-if="additionalAppsInDOM && additionalDockApps.length > 0"
      class="additional-apps-panel glass-shell mobile-only" :class="{ visible: showAdditionalApps }">
      <div ref="additionalAppsContainer" class="additional-apps-container">
        <button v-for="(app, index) in additionalDockApps.slice().reverse()" :key="app.id"
          @click="() => handleAdditionalAppClick(app.id)"
          @pointerdown="(e) => appHold.onAppHoldStart(app.id, e)" v-press
          :style="{ '--stagger': `${0.05 + (additionalDockApps.length - 1 - index) * 0.02}s` }"
          class="additional-app-content button-interactive-subtle">
          <AppIcon :name="app.icon" :size="32" />
          <div class="app-title heading-2">{{ getAppTitle(app.id) }}</div>
        </button>
      </div>
    </div>

    <div ref="dock" class="dock glass-shell">
      <!-- Volume Controls - the Volume feature in the mobile layout -->
      <div v-if="volumeShown" class="volume-controls mobile-only" :style="{ transitionDelay: getDockItemDelay(0) }">
        <button v-for="{ icon, delta, label } in volumeControlsWithSteps" :key="icon" :aria-label="label"
          @click="onVolumeKeyboardClick($event, delta)"
          @pointerdown="(e) => onVolumeHoldStart(delta, e)" @pointerup="onVolumeHoldEnd"
          @pointercancel="onVolumeHoldCancel" @pointerleave="onVolumeHoldCancel" v-press
          class="volume-btn button-interactive-subtle">
          <SvgIcon :name="icon" :size="32" />
        </button>
      </div>

      <!-- App Container -->
      <div class="app-container">
        <!-- Mobile: first 3 dock apps (audio mix + features) -->
        <button v-for="({ id, icon }, index) in dockApps" :key="`mobile-${id}`" :aria-label="getAppTitle(id)"
          :ref="el => { if (el) mobileDockItems[index] = el }" @click="() => handleAppClick(id, index)"
          @pointerdown="(e) => appHold.onAppHoldStart(id, e)"
          :disabled="unifiedStore.systemState.switching" :style="{ transitionDelay: getDockItemDelay(index) }"
          v-press class="dock-item button-interactive-subtle mobile-only">
          <AppIcon :name="icon" size="tile-lg" class="dock-item-icon" />
        </button>

        <!-- Desktop: Audio Sources -->
        <button v-for="({ id, icon }, index) in enabledAudioSources" :key="`desktop-audio-${id}`" :aria-label="getAppTitle(id)"
          :ref="el => { if (el) desktopDockItems[index] = el }" @click="() => handleAppClick(id, index)"
          @pointerdown="(e) => appHold.onAppHoldStart(id, e)"
          :disabled="unifiedStore.systemState.switching" :style="{ transitionDelay: getDockItemDelay(index) }"
          v-press class="dock-item button-interactive-subtle desktop-only">
          <AppIcon :name="icon" size="tile-lg" class="dock-item-icon" />
        </button>

        <!-- Separator: only before something — the features on desktop, the
             toggle button on mobile (where the features are already in dockApps) -->
        <div v-if="isMobile ? additionalDockApps.length > 0 : enabledFeatures.length > 0"
          :style="{ transitionDelay: getDockItemDelay(enabledAudioSources.length) }"
          class="dock-separator">
        </div>

        <!-- Mobile: Toggle Additional Apps (if more than 3 apps) -->
        <button v-if="additionalDockApps.length > 0" @click="handleToggleClick"
          :aria-label="t('dock.moreApps')" :aria-expanded="showAdditionalApps"
          :style="{ transitionDelay: getDockItemDelay(dockApps.length) }" v-press
          class="dock-item toggle-btn mobile-only button-interactive">
          <SvgIcon :name="showAdditionalApps ? 'closeDots' : 'threeDots'" :size="32" class="toggle-icon" />
        </button>

        <!-- Desktop: Features -->
        <button v-for="({ id, icon, handler }, index) in enabledFeatures" :key="`desktop-feature-${id}`" :aria-label="getAppTitle(id)"
          @click="handler" :style="{ transitionDelay: getDockItemDelay(enabledAudioSources.length + 1 + index) }"
          v-press class="dock-item desktop-only button-interactive-subtle">
          <AppIcon :name="icon" size="tile-lg" class="dock-item-icon" />
        </button>
      </div>

      <!-- Active item indicator -->
      <div ref="activeIndicator" class="active-indicator" :style="indicatorStyle"></div>
    </div>
  </nav>
</template>

<script setup>
import { ref, computed, onMounted, onUnmounted, watch, nextTick, inject } from 'vue';
import { useUnifiedAudioStore } from '@/stores/unifiedAudioStore';
import { useLyricsStore } from '@/stores/lyricsStore';
import { useTimer } from '@/composables/useTimer';
import { useSettingsStore } from '@/stores/settingsStore';
import { useI18n } from '@/services/i18n';
import { useIsMobile } from '@/composables/useIsMobile';
import { useDockDrag } from '@/composables/useDockDrag';
import { useVolumeHold } from '@/composables/useVolumeHold';
import { useDockAppHold } from '@/composables/useDockAppHold';
import { usePlayerExpansion } from '@/composables/usePlayerExpansion';
import { useRichDisplay } from '@/composables/useRichDisplay';
import AppIcon from '@/components/ui/AppIcon.vue';
import SvgIcon from '@/components/ui/SvgIcon.vue';
import { ALL_AUDIO_SOURCES, AUDIO_SOURCE_LABEL_KEYS } from '@/constants/audioSources';
import { DOCK_FEATURE_LABEL_KEYS } from '@/constants/dockFeatures';
import { useOverlayOpen } from '@/composables/useOverlayOpen';
import { isMiloIosApp } from '@/utils/iosApp';
import { isKiosk } from '@/utils/kiosk';
import { isPhone } from '@/utils/phone';

const { t } = useI18n();
const settingsStore = useSettingsStore();
const lyricsStore = useLyricsStore();
const registerDockControl = inject('registerDockControl', null);

// === ANIMATION TIMING ===
const DOCK_ANIM_INITIAL_DELAY = 0.08;  // Initial delay in seconds
const DOCK_ANIM_STAGGER = 0.015;        // Stagger between items in seconds


// Actions with reactive titles
const FEATURE_HANDLERS = {
  equalizer: () => emit('open-equalizer'),
  multiroom: () => emit('open-multiroom'),
  lyrics: () => emit('open-lyrics'),
  volume: () => emit('open-volume'),
  settings: () => emit('open-settings')
};
const ALL_ADDITIONAL_ACTIONS = computed(() => Object.entries(FEATURE_HANDLERS).map(([id, handler]) => (
  { id, icon: id, title: t(DOCK_FEATURE_LABEL_KEYS[id]), handler }
)));

// === DYNAMIC CONFIGURATION ===
const enabledApps = computed(() => settingsStore.buildEnabledAppsArray());

const enabledAudioSources = computed(() => {
  return enabledApps.value
    .filter(source => ALL_AUDIO_SOURCES.includes(source))
    .map(source => ({ id: source, icon: source }));
});

const enabledFeatures = computed(() => {
  // In the user's order, which enabled_apps carries
  return enabledApps.value
    .map(id => ALL_ADDITIONAL_ACTIONS.value.find(action => action.id === id))
    .filter(Boolean)
    // The Volume tile is the wide layout's; the mobile one has − / + above the apps.
    .filter(action => action.id !== 'volume' || (volumeShown.value && !isMobile.value));
});

// All enabled apps in order (for mobile)
const allEnabledApps = computed(() => {
  return [...enabledAudioSources.value, ...enabledFeatures.value];
});

// Split into two groups: if <=4 apps, all in dock; otherwise first 3 in dock and the rest in "additional" (for mobile)
const dockApps = computed(() => {
  const total = allEnabledApps.value.length;
  return total <= 4 ? allEnabledApps.value : allEnabledApps.value.slice(0, 3);
});
const additionalDockApps = computed(() => {
  const total = allEnabledApps.value.length;
  return total <= 4 ? [] : allEnabledApps.value.slice(3);
});

// === STORE AND CONTROLS ===
const unifiedStore = useUnifiedAudioStore();

// One Volume feature, two forms: the tile in the wide layout, − / + above the
// apps in the mobile one. Whether it shows is the Dock › Volume switch of the
// screen this is (a rotary encoder makes it redundant on Milō's own, Milo-Mac
// on a computer, the Lock Screen inside Milo-iOS), and never with no device to
// set a level on. A browser is a phone's or a computer's by its device, never
// its layout: the switch decides whether, the layout only which form.
const SURFACE = isMiloIosApp() ? 'ios_app'
  : isKiosk() ? 'milo_screen'
  : isPhone() ? 'phone_browser'
  : 'desktop_browser';
const volumeShown = computed(() =>
  unifiedStore.volumeState.any_volume_control && settingsStore.dockVolume[SURFACE]);

const volumeControlsWithSteps = computed(() => {
  const step = settingsStore.volumeSteps.step_interface_db;
  return [
    { icon: 'minus', delta: -step, label: t('volumePanel.decrease') },
    { icon: 'plus', delta: step, label: t('volumePanel.increase') }
  ];
});

// === EMISSIONS ===
const emit = defineEmits(['open-volume', 'open-equalizer', 'open-multiroom', 'open-lyrics', 'open-settings']);

// === TEMPLATE REFS ===
const dragZone = ref(null);
const dockContainer = ref(null);
const dock = ref(null);
const activeIndicator = ref(null);
const additionalAppsContainer = ref(null);
const mobileDockItems = ref([]);
const desktopDockItems = ref([]);

// === VISIBILITY STATE ===
const isVisible = ref(false);
const isFullyVisible = ref(false);
const showAdditionalApps = ref(false);
const additionalAppsInDOM = ref(false);

// === TIMERS ===
const timer = useTimer();
let hideTimeout = null;
let fullyVisibleTimeout = null;
let additionalHideTimeout = null;

const { isMobile } = useIsMobile();
const isDesktop = () => !isMobile.value;

const getDockItemDelay = (index) => `${DOCK_ANIM_INITIAL_DELAY + index * DOCK_ANIM_STAGGER}s`;

const DOCK_MAX_WIDTH_RATIO = 0.8;
const fitScale = ref(1);
const dockHeight = ref(0);

const getAvailableWidth = () => {
  const app = document.getElementById('app');
  return app?.style.transform ? app.clientWidth : window.innerWidth;
};

// Publishes the dock's own box to the CSS above it: the scale that keeps it
// inside a narrow screen, and the height the overflow panel subtracts from the
// viewport to know how much room is left over it.
const updateDockMetrics = () => {
  const natural = dock.value?.offsetWidth;
  if (!natural) return;
  fitScale.value = Math.min(1, (getAvailableWidth() * DOCK_MAX_WIDTH_RATIO) / natural);
  dockHeight.value = dock.value.offsetHeight;
};

// === DOCK SHOW/HIDE ===
const startHideTimer = () => {
  timer.clear(hideTimeout);
  if (unifiedStore.systemState.source === 'none') return;
  hideTimeout = timer.setTimeout(hideDock, 10000);
};

const resetHideTimer = () => isVisible.value && startHideTimer();

// What the dock must never coexist with: a Modal or the volume panel (both sit
// above it at a higher z-index, and both report into anyModalOpen), or Lyrics
// (a full-screen slot, not a modal, that owns the same swipe gesture for its
// own playback bar — see useDockDrag's .lyrics-view exclusion). Read as state,
// not from the DOM: a closing overlay keeps its .modal-overlay through its
// leave animation, and the dock coming back when it closes must not be refused.
const overlayOpen = useOverlayOpen();

const showDock = () => {
  // Refused while an overlay is open — this covers every reveal path: swipe,
  // pill, a tap with no source, the source dropping to none, an overlay
  // closing, and App.vue's auto-reveal (at boot, when the backend restarts, on
  // a touch wake).
  if (isVisible.value || overlayOpen.value) return;
  isVisible.value = true;
  isFullyVisible.value = false;

  // Reset items: disable transition, force reflow, re-enable
  dockContainer.value.classList.add('resetting');
  void dockContainer.value.offsetHeight;
  dockContainer.value.classList.remove('resetting');

  // Wait one frame so the reset state is painted before triggering visible transition
  requestAnimationFrame(() => {
    // A hide can land before this frame (a click outside, a modal opening).
    if (!isVisible.value) return;
    startHideTimer();
    // Cleared by hideDock, so a quick hide + show never lets the first reveal
    // end the second one's staggered entrance early.
    fullyVisibleTimeout = timer.setTimeout(() => isFullyVisible.value = true, 400);
    updateActiveIndicator({ withItemEntrance: true });
  });
};

// With no source selected the dock is the only way in, so it comes up by
// itself; with one on, it waits for the swipe or the pill. The auto-reveal
// App.vue triggers (boot, backend restart, touch wake) goes through here.
const isIdle = () => unifiedStore.systemState.source === 'none';
const revealIfIdle = () => {
  if (isIdle()) showDock();
};

// A tap outside the open dock hides it — except with no source, where the dock
// is the screen's only way in: there a tap never hides it, and brings it back
// if a swipe put it away. The swipe down stays the one explicit way to hide it.
const onTapOutside = () => {
  if (isIdle()) showDock();
  else hideDock();
};

const hideDock = () => {
  if (!isVisible.value) return;
  isFullyVisible.value = false;
  showAdditionalApps.value = false;
  isVisible.value = false;
  timer.clear(hideTimeout);
  timer.clear(fullyVisibleTimeout);
  timer.clear(additionalHideTimeout);
  hideIndicator();
  timer.setTimeout(() => additionalAppsInDOM.value = false, 400);

  volumeHold.cancel();
  appHold.onAppHoldEnd();
  drag.resetGestureState();
};

// === DRAG COMPOSABLE ===
const drag = useDockDrag({
  dragZone,
  dock,
  dockContainer,
  additionalAppsContainer,
  isVisible,
  showAdditionalApps,
  onShow: showDock,
  onHide: hideDock,
  onTapOutside,
  // The page scrolled under the open dock puts it away, as a tap outside does
  // — and, like a tap, never with no source, where the dock is the way in.
  onScrollAway: () => { if (!isIdle()) hideDock(); },
  onCloseAdditionalApps: () => closeAdditionalApps(),
  // Ends both the volume hold and the app hold — routed through drag's
  // movement-cancel and document pointerup so a swipe/scroll can't leave the
  // app-hold timer armed (would misfire a close). A pointercancel abandons
  // them instead: the browser took the pointer, so no volume tap fires.
  onVolumeHoldEnd: (e) => { volumeHold.onVolumeHoldEnd(e); appHold.onAppHoldEnd(e); },
  onHoldCancel: (e) => { volumeHold.onVolumeHoldCancel(e); appHold.onAppHoldEnd(e); },
  onResetHideTimer: resetHideTimer,
});

const { isDragging } = drag;

// === VOLUME HOLD COMPOSABLE ===
const volumeHold = useVolumeHold({
  adjustVolume: (delta) => unifiedStore.adjustVolume(delta),
  gestureHasMoved: drag.gestureHasMoved,
  gestureStartPosition: drag.gestureStartPosition,
  getEventX: drag.getEventX,
  getEventY: drag.getEventY,
});

const { onVolumeHoldStart, onVolumeHoldEnd, onVolumeHoldCancel } = volumeHold;

// A keyboard or a screen reader sends a click with no pointer (detail 0); a
// tap's own click is ignored, its step taken on release.
function onVolumeKeyboardClick(event, delta) {
  if (event.detail === 0) unifiedStore.adjustVolume(delta);
}

// === APP HOLD COMPOSABLE (hold active source's icon → close it) ===
const appHold = useDockAppHold({
  isActiveSource: (id) => id === unifiedStore.systemState.source,
  onCloseActive: () => {
    hideIndicator();
    unifiedStore.changeSource('none');
  },
  gestureHasMoved: drag.gestureHasMoved,
  gestureStartPosition: drag.gestureStartPosition,
  getEventX: drag.getEventX,
  getEventY: drag.getEventY,
});

// === ACTIVE INDICATOR ===
const indicatorStyle = ref({
  opacity: '0',
  transform: 'translateX(0px)',
});

const activeSourceIndex = computed(() => {
  if (isDesktop()) {
    return enabledAudioSources.value.findIndex(app => app.id === unifiedStore.systemState.source);
  } else {
    const currentSource = unifiedStore.systemState.source;
    if (!ALL_AUDIO_SOURCES.includes(currentSource)) return -1;
    return dockApps.value.findIndex(app => app.id === currentSource);
  }
});

const getDockItems = () => isDesktop() ? desktopDockItems.value : mobileDockItems.value;

// Compute translateX offset corrected for CSS transform scale on #app
const getIndicatorOffset = (targetItem) => {
  if (!targetItem || !dock.value) return null;
  const dockRect = dock.value.getBoundingClientRect();
  const itemRect = targetItem.getBoundingClientRect();
  const w = dock.value.offsetWidth;
  const scale = w ? dockRect.width / w : 1;
  return (itemRect.left - dockRect.left + (itemRect.width / 2) - 2) / scale;
};

// Every write to the pill takes a number, so a placement still waiting on the
// DOM gives way to whatever wrote after it — a hide during the reveal, a tap
// that moved the pill — instead of landing on top of it.
let indicatorWrite = 0;

// Rebuilt rather than patched: a reveal leaves its stagger delay in the style,
// and a fade-out must not wait for it.
const hideIndicator = () => {
  indicatorWrite += 1;
  indicatorStyle.value = { transform: indicatorStyle.value.transform, opacity: '0' };
};

// The offset reads the item's center, which its entrance (a scale about that
// center) leaves in place, so it is exact mid-animation. On a reveal the pill
// fades in on its own item's stagger, in the same frame as the items.
const updateActiveIndicator = ({ withItemEntrance = false } = {}) => {
  if (!isVisible.value || activeSourceIndex.value === -1) {
    hideIndicator();
    return;
  }

  const write = ++indicatorWrite;
  nextTick(async () => {
    if (write !== indicatorWrite) return;
    const index = activeSourceIndex.value;
    const offsetX = getIndicatorOffset(getDockItems()[index]);
    if (offsetX === null) return;
    const transform = `translateX(${offsetX}px)`;

    indicatorStyle.value = { opacity: '0', transform, transition: 'none' };
    await nextTick();
    if (write !== indicatorWrite) return;
    // Commit the placement with no transition, or the fade would also slide
    // the pill in from wherever it last was.
    void activeIndicator.value?.offsetWidth;
    indicatorStyle.value = {
      opacity: '1',
      transform,
      ...(withItemEntrance && { transitionDelay: getDockItemDelay(index) }),
    };
  });
};

const moveIndicatorTo = (index) => {
  if (!isVisible.value) return;
  const write = ++indicatorWrite;
  nextTick(() => {
    if (write !== indicatorWrite) return;
    const offsetX = getIndicatorOffset(getDockItems()[index]);
    if (offsetX === null) return;
    indicatorStyle.value = {
      opacity: '1',
      transform: `translateX(${offsetX}px)`,
    };
  });
};

// === CLICK HANDLERS ===
const playerExpansion = usePlayerExpansion();
const { richSource } = useRichDisplay();

// The active source's icon, pressed while its full player is on screen, goes
// back to its navigation instead of selecting it again.
const collapseActivePlayer = (appId) => {
  if (appId !== richSource.value || !playerExpansion.expanded.value) return false;
  playerExpansion.collapse();
  return true;
};

const onIndicatorClick = () => {
  if (!isDragging.value && !isVisible.value) {
    showDock();
  }
};

const handleAppClick = (appId, index) => {
  // A hold on the active source just closed it — swallow the trailing click
  // so we don't immediately reselect it.
  if (appHold.consumeHoldFired()) return;

  resetHideTimer();

  const isAudioSource = ALL_AUDIO_SOURCES.includes(appId);
  if (isAudioSource) {
    if (collapseActivePlayer(appId)) return;
    moveIndicatorTo(index);
    unifiedStore.changeSource(appId);
  } else {
    const action = ALL_ADDITIONAL_ACTIONS.value.find(a => a.id === appId);
    if (action && action.handler) {
      // Opens an overlay; the overlayOpen watcher hides the dock and brings it
      // back once the overlay closes.
      action.handler();
    }
  }
};

const handleAdditionalAppClick = (appId) => {
  if (drag.additionalDragMoved) {
    drag.resetAdditionalDragMoved();
    return;
  }

  // A hold on the active source (in the overflow panel) just closed it —
  // swallow the trailing click and dismiss the panel.
  if (appHold.consumeHoldFired()) {
    closeAdditionalApps();
    return;
  }

  resetHideTimer();

  const isAudioSource = ALL_AUDIO_SOURCES.includes(appId);
  if (isAudioSource) {
    if (!collapseActivePlayer(appId)) unifiedStore.changeSource(appId);
  } else {
    const action = ALL_ADDITIONAL_ACTIONS.value.find(a => a.id === appId);
    if (action && action.handler) {
      // Opens an overlay; the overlayOpen watcher hides the dock and brings it
      // back once the overlay closes.
      action.handler();
    }
  }

  closeAdditionalApps();
};

const getAppTitle = (appId) => {
  if (ALL_AUDIO_SOURCES.includes(appId)) {
    return t(AUDIO_SOURCE_LABEL_KEYS[appId]);
  }

  const action = ALL_ADDITIONAL_ACTIONS.value.find(a => a.id === appId);
  return action?.title || appId;
};

// === ADDITIONAL APPS MANAGEMENT ===
const toggleAdditionalApps = () => {
  if (!showAdditionalApps.value) {
    additionalAppsInDOM.value = true;
    timer.clear(additionalHideTimeout);
    nextTick(() => {
      // The panel lingers in the DOM for 1.2 s after a close, so a quick reopen
      // would come back where it was left scrolled.
      if (additionalAppsContainer.value) additionalAppsContainer.value.scrollTop = 0;
      updateDockMetrics();
      requestAnimationFrame(() => {
        showAdditionalApps.value = true;
        drag.setupAdditionalDragEvents();
      });
    });
  } else {
    closeAdditionalApps();
  }
};

const closeAdditionalApps = () => {
  if (!showAdditionalApps.value) return;
  showAdditionalApps.value = false;
  timer.clear(additionalHideTimeout);
  additionalHideTimeout = timer.setTimeout(() => additionalAppsInDOM.value = false, 1200);
};

const handleToggleClick = (event) => {
  if (event.target.closest('.toggle-icon')) event.stopPropagation();
  resetHideTimer();
  toggleAdditionalApps();
};

// === LIFECYCLE ===
watch(() => unifiedStore.systemState.source, (newSource) => {
  if (newSource === 'none') {
    hideIndicator();
    timer.clear(hideTimeout);
    revealIfIdle();
  } else if (isVisible.value && indicatorStyle.value.opacity === '1') {
    // Indicator already visible — slide to new position
    const newIndex = activeSourceIndex.value;
    if (newIndex !== -1) {
      moveIndicatorTo(newIndex);
    } else {
      hideIndicator();
    }
    startHideTimer();
  } else {
    // Dock just appeared or indicator hidden — fade in at position
    updateActiveIndicator();
    if (isVisible.value) {
      startHideTimer();
    }
  }
});

watch([allEnabledApps, isMobile, volumeShown],
  () => nextTick(updateDockMetrics));

// An overlay opening never leaves the dock lingering under it, whoever opened
// it (a dock action, a status card's CTA, a playlist modal, the volume panel
// from a remote); hideDock() runs its normal slide-away rather than an abrupt
// cut. Once the last overlay has closed the dock comes back if it was showing
// when the first one opened — so a dock action is followed by the next one
// without a swipe —, and with no source in any case.
let restoreAfterOverlay = false;
watch(overlayOpen, (open) => {
  if (open) {
    restoreAfterOverlay = isVisible.value;
    hideDock();
  } else if (restoreAfterOverlay) {
    restoreAfterOverlay = false;
    showDock();
  } else {
    revealIfIdle();
  }
});

onMounted(() => {
  drag.setupDragEvents();

  if (registerDockControl) {
    registerDockControl(revealIfIdle);
  }

  nextTick(updateDockMetrics);
  window.addEventListener('resize', updateDockMetrics);
});

onUnmounted(() => {
  window.removeEventListener('resize', updateDockMetrics);
  // Hand the registration back, or App.vue keeps calling into a dead instance.
  // A full load of a `meta.chrome: false` route (the /components gallery) mounts
  // the dock for the tick before the route resolves, then drops it — and the
  // post-boot auto-reveal timer would then reach a showDock whose refs are all
  // null, throwing on `dockContainer.value.classList`.
  registerDockControl?.(null);
});
// hideTimeout / additionalHideTimeout are auto-cleared on unmount by useTimer;
// the drag and volumeHold composables register their own onUnmounted hooks internally.
</script>

<style scoped>
.additional-apps-panel {
  position: absolute;
  bottom: 100%;
  left: 0;
  right: 0;
  transform: translateY(calc(-1 * var(--space-03) + var(--space-06)));
  z-index: 3998;
  border-radius: var(--radius-07);
  display: flex;
  flex-direction: column;
  /* The panel grows upward from the dock, so enough entries pushed its top off
     the screen and the first ones became unreachable. Bound it to the room
     actually above the dock; .additional-apps-container scrolls inside it.
     --dock-height is published by updateDockMetrics; --dock-raise is the dock
     container's own offset, read from there so the two can't drift.
     --space-03 is this panel's own lift. */
  max-height: calc(
    100dvh
    - var(--dock-raise) - var(--dock-height, 0px) - var(--space-03) - var(--space-06)
  );
  overflow: hidden;
  opacity: 0;
  pointer-events: none;
  transition: opacity var(--transition-normal), transform var(--transition-spring-snappy);
  cursor: grab;
}

.additional-apps-panel.visible {
  opacity: 1;
  transform: translateY(calc(-1 * var(--space-03)));
  pointer-events: auto;
}

/* The scroller is a box of its own because .glass-shell draws its rim as an
   absolutely positioned ::after, and such a child scrolls with the content of
   the box it sits in — measured leaving the panel by the full scroll distance.
   The glass stays on the parent, which never scrolls. */
.additional-apps-container {
  display: flex;
  flex-direction: column;
  gap: var(--space-01);
  padding: var(--space-04);
  min-height: 0;
  overflow-y: auto;
  overscroll-behavior: contain;
  scrollbar-width: none;
}

.additional-apps-container::-webkit-scrollbar {
  display: none;
}

.additional-app-content {
  display: flex;
  align-items: center;
  gap: var(--space-03);
  padding: var(--space-02);
  width: 100%;
  flex-shrink: 0;
  background: var(--color-shell-control);
  border: none;
  cursor: pointer;
  border-radius: var(--radius-04);
  transition: opacity var(--transition-normal), transform var(--transition-spring-snappy);
  opacity: 0;
  transform: translateY(20px) scale(0.95);
}

.additional-apps-panel.visible .additional-app-content {
  opacity: 1;
  transform: translateY(0) scale(1);
  transition-delay: var(--stagger, 0s);
}


.app-title {
  color: var(--color-text);
}

.dock-container {
  /* How far the open dock rides above the bottom edge — shared with the
     overflow panel, whose max-height measures the room left over the dock. */
  --dock-raise: calc(8px + env(safe-area-inset-bottom, 0px) + var(--screen-inset));
  position: fixed;
  bottom: 0;
  left: 50%;
  transform: translateX(-50%) translateY(164px) scale(0.9);
  /* .swipe-reveal-band sits just above (4001, design-system.css): raise this
     past it and the band's touch region is hidden from Chromium's compositor. */
  z-index: 4000;
  transition: transform var(--transition-spring-light);
  width: fit-content;
  will-change: transform;
  -webkit-backface-visibility: hidden;
  backface-visibility: hidden;
}

.dock-container.visible {
  transform: translateX(-50%) translateY(calc(-1 * var(--dock-raise))) scale(1);
}

.dock {
  position: relative;
  border-radius: var(--radius-07);
  padding: var(--space-04);
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: var(--space-03);
  z-index: 0;
  overflow: hidden;
  transform: scale(var(--dock-fit-scale, 1));
}

.volume-controls {
  display: flex;
  gap: var(--space-02);
  width: 100%;
  opacity: 0;
  transform: translateY(20px) scale(0.8) translateZ(0);
  transition: opacity var(--transition-normal), transform var(--transition-spring);
  will-change: transform, opacity;
}

.volume-btn {
  display: flex;
  align-content: center;
  justify-content: center;
  flex: 1;
  background: var(--color-shell-control);
  border-radius: var(--radius-04);
  cursor: pointer;
  color: var(--color-text-secondary);
  padding: var(--space-02);
  transition: opacity var(--transition-normal), transform var(--transition-spring);
  user-select: none;
  -webkit-user-select: none;
  -webkit-touch-callout: none;
  touch-action: manipulation;
}

.app-container {
  display: flex;
  align-items: center;
  gap: var(--space-03);
}

.dock-separator {
  width: 2px;
  height: var(--space-07);
  background: var(--color-shell-control);
  border-radius: var(--radius-full);
  opacity: 0;
  transform: translateY(20px) scale(0.8) translateZ(0);
  transition: opacity var(--transition-normal), transform var(--transition-spring);
  will-change: transform, opacity;
}

.dock-item {
  cursor: pointer;
  background: none;
  border: none;
  opacity: 0;
  transform: translateY(20px) scale(0.8) translateZ(0);
  transition: opacity var(--transition-normal), transform var(--transition-spring);
  will-change: transform, opacity;
}

.dock-container.visible .dock-item,
.dock-container.visible .dock-separator,
.dock-container.visible .volume-controls {
  opacity: 1;
  transform: translateY(0) scale(1) translateZ(0);
}

.dock-container.visible.fully-visible .dock-item,
.dock-container.visible.fully-visible .dock-separator,
.dock-container.visible.fully-visible .volume-controls {
  transition-delay: 0s !important;
}

.dock-container.resetting .dock-item,
.dock-container.resetting .dock-separator,
.dock-container.resetting .volume-controls {
  transition: none !important;
}

.toggle-btn {
  width: 54px;
  height: 64px;
  display: flex;
  align-items: center;
  justify-content: center;
  background: var(--color-shell-control);
  border-radius: var(--radius-04);
  padding: 0;
  color: var(--color-text-secondary);
}


.dock-item-icon {
  width: 48px;
  height: 48px;
  display: flex;
  align-items: center;
  justify-content: center;
}

.active-indicator {
  position: absolute;
  bottom: 8px;
  left: 0;
  width: 6px;
  height: 4px;
  background: var(--color-fill);
  border-radius: var(--radius-full);
  opacity: 0;
  pointer-events: none;
  transition: opacity var(--transition-normal), transform var(--transition-spring-light);
}

.dock-item:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}

/* No fill: the pill is what lies under it, blurred, under a veil of the
   opposite tone — a partial invert pulls each channel toward its complement,
   so a light backdrop darkens and a dark one lightens, and saturate gives back
   the hue the invert drained. A backdrop at mid gray is the one tone the veil
   cannot move off: the glass's lit rim outlines the pill there. The look sits
   here, on the base rule, so it holds through the fade-out: .hidden is the one
   state class, with nothing in the stylesheet's order to rely on. */
.dock-indicator {
  position: fixed;
  bottom: calc(var(--space-03) - 2px + env(safe-area-inset-bottom, 0px) + var(--screen-inset));
  left: 50%;
  transform: translateX(-50%);
  width: 96px;
  height: var(--space-01);
  border-radius: var(--radius-full);
  z-index: 998;
  cursor: pointer;
  backdrop-filter: blur(calc(var(--blur-01) * 2)) invert(0.4) saturate(4);
  -webkit-backdrop-filter: blur(calc(var(--blur-01) * 2)) invert(0.4) saturate(4);
  box-shadow: inset 0 0 0 0.5px var(--color-shell-rim);
  transition: opacity var(--transition-normal), transform var(--transition-spring);
}

/* The bar is 4px tall: padding would grow the visible pill, so the touch
   target is widened by an overlay that paints nothing. It reaches down to the
   glass, under the bezel, whatever the inset that lifted the pill. */
.dock-indicator::after {
  content: '';
  position: absolute;
  inset: calc(var(--space-05) * -1) calc(var(--space-04) * -1);
  bottom: calc(var(--space-05) * -1 - var(--screen-inset));
}

.dock-indicator.hidden {
  opacity: 0;
  transform: translateX(-50%) translateY(-20px);
  pointer-events: none;
}

.mobile-only {
  display: flex;
}

.desktop-only {
  display: flex;
}

@media (max-aspect-ratio: 4/3) and (max-width: 1023px) {
  .additional-app-content,
  .volume-btn,
  .dock-separator,
  .toggle-btn {
    background: var(--color-surface);
  }

  .dock-container {
    --dock-raise: calc(20px + env(safe-area-inset-bottom, 0px));
  }

  /* With the mobile player bar showing, the dock opens over it: it rides a
     little lower there, closer to the edge. Only the dock — the indicator keeps
     its own anchor. */
  body:has(.audio-player) .dock-container {
    --dock-raise: calc(8px + env(safe-area-inset-bottom, 0px));
  }

  .desktop-only {
    display: none;
  }

  .app-container {
    gap: var(--space-02);
  }

  .dock-indicator {
    width: 64px;
  }
}

@media not ((max-aspect-ratio: 4/3) and (max-width: 1023px)) {
  .mobile-only {
    display: none;
  }

  .additional-apps-panel {
    display: none !important;
  }

  .dock {
    flex-direction: row;
  }
}
</style>
