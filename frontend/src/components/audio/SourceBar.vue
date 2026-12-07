<!-- SourceBar.vue - What the full player is playing from: an icon, and a label
     that says the most specific thing the source knows — the station a detected
     song plays on, the show an episode belongs to, the device sending to a
     receiver, the Spotify account, else the source's own name. Always an icon:
     the source's AppIcon, or, given `image`, that image in its place — the
     station's logo once a song with a cover of its own is detected (the
     generated avatar of the label for a station with no logo), as the playing
     bar draws a station. Given `device`, the label is another Spotify
     device's name, and the two sit in a pill — a state, the music is not
     here, rather than where it comes from: the device's kind as a glyph in the
     label's ink, no tile — or, while it plays there, the PlayingBars — then
     its name. AudioPlayerFull decides all three; this draws them, on every
     source. -->
<template>
  <div class="source-bar" :class="`source-bar--${size}`">
    <!-- The source and a device's pill swap on a crossfade, the leaving one
         short so the two overlap as little as possible: the source views' own
         timing. Both are as tall as the AppIcon, so nothing below moves. -->
    <Transition name="source-bar-swap" mode="out-in">
      <span v-if="device" key="device" class="source-bar-content source-bar-pill">
        <PlayingBars v-if="device.playing" :size="barsSize" class="source-bar-icon" />
        <SvgIcon v-else :name="device.icon" :size="deviceSize" class="source-bar-icon" />
        <span class="source-bar-label" :class="labelClass">{{ label }}</span>
      </span>
      <span v-else key="source" class="source-bar-content">
        <LazyImage v-if="image !== null" :src="image" :fallback-name="label" alt=""
          class="source-bar-icon source-bar-image" />
        <AppIcon v-else :name="source" :size="24" class="source-bar-icon" />
        <span class="source-bar-label" :class="labelClass">{{ label }}</span>
      </span>
    </Transition>
  </div>
</template>

<script setup>
import AppIcon from '@/components/ui/AppIcon.vue';
import LazyImage from '@/components/ui/LazyImage.vue';
import SvgIcon from '@/components/ui/SvgIcon.vue';
import PlayingBars from '@/components/ui/PlayingBars.vue';
import { computed } from 'vue';
import { ALL_AUDIO_SOURCES } from '@/constants/audioSources';

const props = defineProps({
  /** The active source, whose AppIcon is drawn. */
  source: {
    type: String,
    required: true,
    validator: (value) => ALL_AUDIO_SOURCES.includes(value)
  },
  label: {
    type: String,
    required: true
  },
  /**
   * An image drawn in place of the source's icon, null for the icon. An empty
   * string is an image with nothing to load: the label's generated avatar.
   */
  image: {
    type: String,
    default: null
  },
  /**
   * The Spotify device the label names, or null: `{ icon, playing }` — an
   * SvgIcon name (usePlayerMetadata's deviceIconOf), and whether it plays,
   * which draws the PlayingBars instead. Given one, the bar draws a pill with
   * no AppIcon and no image.
   */
  device: {
    type: Object,
    default: null
  },
  /** The label's rung: the full player's heading, or the playing bar's text. */
  size: {
    type: String,
    default: 'medium',
    validator: (value) => ['medium', 'small'].includes(value)
  }
});

// The glyph at the label's optical size: the AppIcon's 24 px is a tile, whose
// glyph sits well inside it.
const deviceSize = computed(() => (props.size === 'small' ? 16 : 20));
// The bars a size below the glyph: four bars fill their box, where a glyph
// leaves air around itself.
const barsSize = computed(() => (props.size === 'small' ? 12 : 16));
const labelClass = computed(() => (props.size === 'small' ? 'text-body-small' : 'heading-4'));
</script>

<style scoped>
.source-bar {
  /* The inks: a surface sets them here (the playing bar's dark card, in
     PlayerBody) and everything in the bar follows — the label, and a device's
     pill, drawn in the subtle one. */
  --source-bar-subtle: var(--color-text-secondary);
  color: var(--color-text);
  display: flex;
  align-items: center;
  justify-content: center;
  min-width: 0;
}

.source-bar-content {
  display: inline-flex;
  align-items: center;
  gap: var(--space-02);
  min-width: 0;
}

.source-bar-swap-enter-active {
  transition: opacity var(--transition-source-enter);
}

.source-bar-swap-leave-active {
  transition: opacity var(--transition-source-leave);
}

.source-bar-swap-enter-from,
.source-bar-swap-leave-to {
  opacity: 0;
}

.source-bar-icon {
  flex-shrink: 0;
}

/* The AppIcon's own size, so the two read as one slot, but a tighter corner: a
   station's logo is a picture, not an app's tile. */
.source-bar-image {
  width: 24px;
  height: 24px;
  border-radius: var(--radius-01);
  overflow: hidden;
}

.source-bar-pill {
  /* The AppIcon's height, the plain bar's: the pill comes and goes without
     moving the lines below it. */
  height: 24px;
  padding: 0 14px 0 10px;
  border-radius: var(--radius-full);
  /* The full ink, faint: white over the playing bar's dark card, gray on the
     full player's plate, with no rule for either. Its content takes the subtle
     ink: the pill says where the music is, and the title stays the loudest. */
  background: color-mix(in srgb, currentColor 12%, transparent);
}

.source-bar-pill > * {
  color: var(--source-bar-subtle);
}

.source-bar--small .source-bar-pill {
  padding: 0 10px 0 8px;
}

.source-bar-label {
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
</style>
