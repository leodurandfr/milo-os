<!-- frontend/src/components/ui/VolumeBar.vue -->
<template>
  <!-- Phone only (hidden by CSS elsewhere): the content under the HUD blurs,
       strongest at the screen's edge and fading out below the bar, so the bar
       never reads as laid over a sharp header. -->
  <div class="volume-bar-scrim" :class="{ visible: unifiedStore.showVolumeBar }" aria-hidden="true">
    <div class="volume-bar-scrim__layer volume-bar-scrim__layer--soft"></div>
    <div class="volume-bar-scrim__layer volume-bar-scrim__layer--mid"></div>
    <div class="volume-bar-scrim__layer volume-bar-scrim__layer--strong"></div>
  </div>
  <div
    class="volume-bar glass-shell"
    :class="[`volume-bar--${variant}`, { visible: unifiedStore.showVolumeBar }]"
    @click="unifiedStore.hideVolumeBar()"
  >
    <div class="volume-slider">
      <div class="volume-fill" :style="volumeFillStyle"></div>
      <div class="text-mono-medium">{{ volumeDisplay }}</div>
    </div>
  </div>
</template>

<script setup>
import { computed } from 'vue';
import { useUnifiedAudioStore } from '@/stores/unifiedAudioStore';
import { useI18n } from '@/services/i18n';

defineProps({
  // The tone of the ground the bar is drawn over, not the tone of the bar
  // itself — same sense as ProgressBar's. "on-contrast" is any dark ground: the
  // dark theme, and the Lyrics view in either theme, where the strong fill
  // would sink into the backdrop. App.vue picks it from useDarkSurface(), so
  // nothing here has to know which surfaces those are.
  variant: {
    type: String,
    default: 'default',
    validator: (v) => ['default', 'on-contrast'].includes(v)
  }
});

const unifiedStore = useUnifiedAudioStore();
const { formatUnit } = useI18n();

const volumeDisplay = computed(() => formatUnit(Math.round(unifiedStore.volumeState.global_volume_db), 'dB'));

// The server's own 0..1 over the limits it applied — the span the level was
// measured on travels with it, so the fill never mixes a new level with old
// limits. Between two echoes the fill's transition does the smoothing.
const volumeFillStyle = computed(() => ({
  width: '100%',
  transform: `translateX(${unifiedStore.volumeState.global_volume * 100 - 100}%)`
}));
</script>

<style scoped>
.volume-bar {
  top: calc(env(safe-area-inset-top,0px) + var(--space-05) + var(--screen-inset));
  position: fixed;
  left: 50%;
  transform: translate(-50%, -80px);
  opacity: 0;
  width: 472px;
  padding: var(--space-04);
  border-radius: var(--radius-full);
  transition: transform var(--transition-spring-snappy), opacity var(--transition-normal);
  z-index: 8000;
  /* Only intercept taps while fully shown: during the fade-out the bar lets
     clicks pass through, so re-tapping never interrupts the disappear animation. */
  pointer-events: none;
}

.volume-bar.visible {
  opacity: 1;
  transform: translate(-50%, 0);
  left: 50%;
  pointer-events: auto;
  cursor: pointer;
}

.volume-slider {
  position: relative;
  width: 100%;
  height: 32px;
  border-radius: var(--radius-full);
  overflow: hidden;
}

.volume-slider::before {
  content: '';
  position: absolute;
  top: 0;
  left: 0.5px;
  right: 0.5px;
  height: 100%;
  background: var(--volume-track);
  border-radius: var(--radius-full);
  z-index: 0;
}

.volume-slider .text-mono-medium {
  height: 100%;
  align-content: center;
  color: var(--volume-text);
  margin-left: var(--space-04);
  position: absolute;
  z-index: 2;
}

.volume-fill {
  position: absolute;
  height: 100%;
  background: var(--volume-fill);
  border-radius: var(--radius-full);
  transition: transform var(--transition-fast);
  z-index: 1;
}

/* === Variants ===
   Three layers flip, and on a contrast surface the plate takes the glass's
   dark tone. The fill takes the far end of
   the ramp — near-black on light, light on dark — and carries the contrast on
   its own, so the track only has to hint at how far the value has travelled: on
   dark that is a second coat of the plate's own wash, about half the step the
   default variant needs to register against its pale backdrop. An ink track
   was tried here instead (the contrast surface at 32%), which sinks the plate
   into a well the way the default variant's does and holds its contrast
   against a brighter backdrop; it was turned down on looks. The readout is the muted tone
   of whichever end the fill sits at, so it reads on the fill — where the value
   spends most of its travel — exactly as it does in the other: the tertiary on
   the near-black fill, and on the white fill the light secondary in both
   themes (color-scheme: light below), the dark one being too light for it.
   Near zero the readout leaves the fill for the track, and holds no ratio there. */

.volume-bar--default {
  --volume-track: var(--color-glass-strong);
  --volume-fill: var(--color-fill);
  --volume-text: var(--color-text-tertiary);
}

.volume-bar--on-contrast {
  --volume-track: var(--color-glass);
  --volume-fill: var(--color-text-on-contrast);
  --volume-text: var(--color-text-secondary);
  color-scheme: dark;
}

.volume-bar--on-contrast .text-mono-medium {
  color-scheme: light;
}

/* The progressive blur: three layers, each blurring a little more over a
   shorter reach, so the blur thins out downwards instead of stopping at an
   edge (one masked layer fades its opacity, not its radius, and shows the
   sharp page through a half-transparent blur). Opacity-only, like every
   blurred layer here: the iOS compositor shimmers on a transformed one. */
.volume-bar-scrim {
  display: none;
}

@media (max-aspect-ratio: 4/3) and (max-width: 1023px) {
  .volume-bar-scrim {
    /* Where the bar ends: the top edge plus its 64px (16px of plate twice
       around the 32px slider). The blur reaches one --space-08 past it. */
    --scrim-bar-bottom: calc(var(--top-edge) + 64px);
    display: block;
    position: fixed;
    top: 0;
    left: 0;
    right: 0;
    height: calc(var(--scrim-bar-bottom) + var(--space-08));
    z-index: 7999;
    pointer-events: none;
  }

  .volume-bar-scrim__layer {
    position: absolute;
    inset: 0;
    backdrop-filter: blur(var(--scrim-blur));
    -webkit-backdrop-filter: blur(var(--scrim-blur));
    -webkit-mask-image: linear-gradient(to bottom, black var(--scrim-solid), transparent var(--scrim-clear));
    mask-image: linear-gradient(to bottom, black var(--scrim-solid), transparent var(--scrim-clear));
    /* The fade is each layer's own, never the scrim's: WebKit blurs nothing
       behind an ancestor whose opacity is below 1 (it becomes the backdrop's
       root), so a fading parent showed no blur at all, then all of it at once
       when it reached 1. Eased in and out, so the first frames stay light.
       Hidden at rest, not just transparent: a backdrop filter at opacity 0
       can still be sampled on every scroll frame. Visibility transitions over
       the same span, and a visibility transition keeps the element visible
       for as long as either end is, so the fade plays both ways. */
    opacity: 0;
    visibility: hidden;
    transition: opacity var(--transition-in-out), visibility var(--transition-in-out);
  }

  .volume-bar-scrim.visible .volume-bar-scrim__layer {
    opacity: 1;
    visibility: visible;
  }

  .volume-bar-scrim__layer--soft {
    --scrim-blur: var(--blur-01);
    --scrim-solid: var(--scrim-bar-bottom);
    --scrim-clear: 100%;
  }

  .volume-bar-scrim__layer--mid {
    --scrim-blur: var(--blur-02);
    --scrim-solid: var(--top-edge);
    --scrim-clear: calc(var(--scrim-bar-bottom) + var(--space-05));
  }

  .volume-bar-scrim__layer--strong {
    --scrim-blur: var(--blur-03);
    --scrim-solid: 0px;
    --scrim-clear: var(--scrim-bar-bottom);
  }

  /* Over AudioSourceLayout's navigation header: same side inset and the same
     64px height, hung from the top edge — the header's extra air above it is
     the page's, not the HUD's. It drops in from 32px higher while it fades in,
     both eased in and out so its first frame is neither visible nor fast. */
  .volume-bar {
    width: calc(100% - 2 * var(--space-05));
    top: var(--top-edge);
    transform: translate(-50%, calc(-1 * var(--space-07)));
    transition: transform var(--transition-spring-snappy), opacity var(--transition-in-out);
  }

  .volume-bar.visible {
    transform: translate(-50%, 0);
  }
}
</style>
