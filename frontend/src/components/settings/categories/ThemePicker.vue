<!-- frontend/src/components/settings/categories/ThemePicker.vue -->
<template>
  <div class="theme-picker" role="radiogroup">
    <button
      v-for="option in options"
      :key="option.value"
      v-press
      type="button"
      role="radio"
      class="theme-option"
      :class="{ active: option.value === modelValue }"
      :aria-checked="option.value === modelValue"
      @click="select(option.value)"
    >
      <div class="thumb-frame">
        <div class="thumb">
          <!-- Auto is both pictures side by side, each its own half, as macOS draws
               its automatic appearance -->
          <div
            v-for="look in looks(option.value)"
            :key="look"
            class="mock"
            :class="[`mock--${look}`, { 'mock--duo': option.value === 'auto' }]"
            aria-hidden="true"
          >
            <!-- Milō's own screen in miniature: a player card floating on the
                 ground, and the dock's glass under it, all repainted by the theme -->
            <div class="mock-player">
              <img :src="cover" alt="" class="mock-cover" draggable="false" />
              <div class="mock-lines">
                <div class="mock-bar mock-bar--title"></div>
                <div class="mock-bar mock-bar--secondary"></div>
              </div>
              <div class="mock-progress"><div class="mock-progress-fill"></div></div>
            </div>
            <div class="mock-dock">
              <img v-for="icon in dockIcons" :key="icon" :src="icon" alt="" class="mock-app" draggable="false" />
            </div>
          </div>
        </div>
      </div>
      <span class="theme-label" :class="option.value === modelValue ? 'heading-4' : 'text-body-medium'">
        {{ option.label }}
      </span>
    </button>
  </div>
</template>

<script setup>
import radioIcon from '@/assets/app-icons/radio.svg';
import spotifyIcon from '@/assets/app-icons/spotify.svg';
import musicLibraryIcon from '@/assets/app-icons/music-library.svg';
import podcastIcon from '@/assets/app-icons/podcast.svg';
import cover from '@/assets/images/theme-cover.jpg';

defineProps({
  modelValue: { type: String, default: null },
  // [{ value: 'light' | 'dark' | 'auto', label }]
  options: { type: Array, required: true }
});

const emit = defineEmits(['change']);

const dockIcons = [spotifyIcon, radioIcon, musicLibraryIcon, podcastIcon];

function looks(value) {
  return value === 'auto' ? ['light', 'dark'] : [value];
}

function select(value) {
  emit('change', value);
}
</script>

<style scoped>
.theme-picker {
  display: flex;
  justify-content: center;
  gap: var(--space-05);
}

.theme-option {
  width: 136px;
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: var(--space-02);
  padding: 0;
  border: none;
  background: transparent;
  cursor: pointer;
}

/* The ring sits apart from the picture, as Apple draws a selected appearance. */
.thumb-frame {
  width: 100%;
  padding: 3px;
  border-radius: calc(var(--radius-03) + 3px);
  box-shadow: 0 0 0 2px transparent;
  transition: box-shadow var(--transition-fast);
}

.theme-option.active .thumb-frame {
  box-shadow: 0 0 0 2px var(--color-brand);
}

/* Everything inside is sized in cqw, so the picture is the same at every
   tile width. */
.thumb {
  position: relative;
  aspect-ratio: 16 / 10;
  border-radius: var(--radius-03);
  overflow: hidden;
  container-type: inline-size;
}

/* Over the pictures, so the light one keeps an edge on a white section. */
.thumb::after {
  content: '';
  position: absolute;
  inset: 0;
  border-radius: inherit;
  box-shadow: inset 0 0 0 1px var(--color-border);
  pointer-events: none;
}

.mock {
  position: absolute;
  inset: 0;
  overflow: hidden;
  background: var(--color-ground);
}

.mock--light {
  color-scheme: light;
}

.mock--dark {
  color-scheme: dark;
}

/* Auto: each picture in its own half, the card and the dock starting near
   its left edge and running off its right one. */
.mock--duo {
  right: auto;
  width: 50%;
}

.mock--duo.mock--dark {
  left: 50%;
}

.mock--duo .mock-player {
  left: 6cqw;
  right: auto;
  width: 64cqw;
}

.mock--duo .mock-dock {
  left: 6cqw;
  transform: none;
}

/* The player card: a cover, two lines and a progress bar. */
.mock-player {
  position: absolute;
  top: 7cqw;
  left: 15cqw;
  right: 15cqw;
  display: grid;
  grid-template-columns: auto 1fr;
  align-items: center;
  column-gap: 4cqw;
  row-gap: 4cqw;
  padding: 4.5cqw;
  border-radius: 5.5cqw;
  background: var(--color-surface);
  box-shadow: 0 0 0 0.5px var(--color-border), var(--shadow-thumb);
}

.mock-cover {
  width: 14cqw;
  height: 14cqw;
  border-radius: 2.6cqw;
  object-fit: cover;
}

.mock-lines {
  display: flex;
  flex-direction: column;
  gap: 2.2cqw;
}

.mock-bar {
  height: 2cqw;
  border-radius: var(--radius-full);
  background: var(--color-text);
}

.mock-bar--title {
  width: 80%;
}

.mock-bar--secondary {
  width: 55%;
  height: 1.6cqw;
  background: var(--color-text-tertiary);
}

.mock-progress {
  grid-column: 1 / -1;
  height: 1.2cqw;
  border-radius: var(--radius-full);
  background: var(--color-fill-soft);
  overflow: hidden;
}

.mock-progress-fill {
  width: 40%;
  height: 100%;
  border-radius: inherit;
  background: var(--color-text);
}

/* The dock's glass, centered at the foot of the screen. */
.mock-dock {
  position: absolute;
  left: 50%;
  bottom: 6cqw;
  transform: translateX(-50%);
  display: flex;
  gap: 2cqw;
  padding: 2cqw;
  border-radius: 4.5cqw;
  background: var(--color-shell);
  box-shadow: var(--shadow-glass-shell);
  backdrop-filter: blur(3cqw);
  -webkit-backdrop-filter: blur(3cqw);
}

.mock-app {
  width: 9.5cqw;
  height: 9.5cqw;
  border-radius: 2.4cqw;
}

/* heading-4 sets a shorter line than text-body-medium: the taller line holds both,
   so the label does not jump when it is selected. */
.theme-label {
  display: flex;
  align-items: center;
  min-height: var(--line-height-body-medium);
  color: var(--color-text-secondary);
  transition: color var(--transition-fast);
}

.theme-option.active .theme-label {
  color: var(--color-text);
}

@media (max-aspect-ratio: 4/3) and (max-width: 1023px) {
  .theme-picker {
    gap: var(--space-04);
  }

  .theme-option {
    width: 96px;
  }

  .thumb {
    border-radius: var(--radius-02);
  }

  .thumb-frame {
    border-radius: calc(var(--radius-02) + 3px);
  }
}
</style>
