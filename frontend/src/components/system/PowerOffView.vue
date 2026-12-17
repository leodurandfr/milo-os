<!-- frontend/src/components/system/PowerOffView.vue -->
<!--
  The screen the unit goes down behind once Restart or Shut down was sent, on
  every page open on it (systemStore.powerAction). It is the splash the Pi's
  panel shows as the unit goes down (the Plymouth theme `milo`): pure black,
  the logo in the middle, and under it, where the boot draws its progress bar,
  what is going on. On the kiosk the panel hands over to that splash, so only
  the line of text leaves.
-->
<template>
  <div class="power-off-view" role="status">
    <Logo class="power-off-logo" position="center" :visible="true" />
    <p class="text-mono-medium power-off-text">{{ t(LABEL_KEYS[action]) }}</p>
  </div>
</template>

<script setup>
import { useI18n } from '@/services/i18n';
import Logo from '@/components/ui/Logo.vue';

defineProps({
  action: {
    type: String,
    required: true,
    validator: (value) => ['restart', 'shutdown'].includes(value)
  }
});

const { t } = useI18n();

const LABEL_KEYS = {
  restart: 'settings.restartInProgress',
  shutdown: 'settings.shutdownInProgress'
};
</script>

<style scoped>
/* Above everything the app draws, the update screen included: nothing behind
   it can be used once the unit is going down. */
.power-off-view {
  position: fixed;
  inset: 0;
  z-index: 10001;
  background: var(--color-panel-off);
}

/* White, as the splash draws it. Centered as the splash draws it going down;
   the boot lifts its logo for the bar, a screen never seen next to this one. */
.power-off-logo :deep(.logo-svg) {
  color: var(--color-text-on-contrast);
}

/* As far under the logo as the boot draws its bar: one logo height. */
.power-off-text {
  position: absolute;
  top: calc(50% + var(--space-05) + var(--space-07));
  left: 0;
  right: 0;
  margin: 0;
  text-align: center;
  color: var(--color-text-on-contrast-secondary);
}
</style>
