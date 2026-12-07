<!-- frontend/src/components/ui/SvgIcon.vue -->
<template>
  <div
    class="icon"
    :class="sizeClass"
    :style="colorStyle"
    v-html="svgContent"
  />
</template>

<script>
import playIcon from '@/assets/icons/play.svg?raw'
import pauseIcon from '@/assets/icons/pause.svg?raw'
import nextIcon from '@/assets/icons/next.svg?raw'
import previousIcon from '@/assets/icons/previous.svg?raw'
import volumeIcon from '@/assets/icons/volume.svg?raw'
import volumeOffIcon from '@/assets/icons/volume-off.svg?raw'
import plusIcon from '@/assets/icons/plus.svg?raw'
import minusIcon from '@/assets/icons/minus.svg?raw'
import threeDotsIcon from '@/assets/icons/three-dots.svg?raw'
import closeDotsIcon from '@/assets/icons/close-dots.svg?raw'
import arrowClockwiseIcon from '@/assets/icons/arrow-clockwise.svg?raw'
import arrowCounterClockwiseIcon from '@/assets/icons/arrow-counter-clockwise.svg?raw'
import settingsIcon from '@/assets/icons/settings.svg?raw'
import closeIcon from '@/assets/icons/close.svg?raw'
import caretLeftIcon from '@/assets/icons/caret-left.svg?raw'
import caretRightIcon from '@/assets/icons/caret-right.svg?raw'
import multiroomIcon from '@/assets/icons/multiroom.svg?raw'
import equalizerIcon from '@/assets/icons/equalizer.svg?raw'
import radioIcon from '@/assets/icons/radio.svg?raw'
import searchIcon from '@/assets/icons/search.svg?raw'
import stopIcon from '@/assets/icons/stop.svg?raw'
import heartIcon from '@/assets/icons/heart.svg?raw'
import plusCircleIcon from '@/assets/icons/plus-circle.svg?raw'
import checkCircleIcon from '@/assets/icons/check-circle.svg?raw'
import caretDownIcon from '@/assets/icons/caret-down.svg?raw'
import caretUpIcon from '@/assets/icons/caret-up.svg?raw'
import powerIcon from '@/assets/icons/power.svg?raw'
import podcastIcon from '@/assets/icons/podcast.svg?raw'
import queueIcon from '@/assets/icons/queue.svg?raw'
import checkIcon from '@/assets/icons/check.svg?raw'
import eyeIcon from '@/assets/icons/eye.svg?raw'
import eyeSlashIcon from '@/assets/icons/eye-slash.svg?raw'
import clockCounterClockwiseIcon from '@/assets/icons/clock-counter-clockwise.svg?raw'
import downloadSimpleIcon from '@/assets/icons/download-simple.svg?raw'
import bookmarkSimpleIcon from '@/assets/icons/bookmark-simple.svg?raw'
import sealCheckIcon from '@/assets/icons/seal-check.svg?raw'
import rewind15Icon from '@/assets/icons/rewind-15.svg?raw'
import forward30Icon from '@/assets/icons/forward-30.svg?raw'
import speakerSubIcon from '@/assets/icons/speaker-sub.svg?raw'
import speakerShelfIcon from '@/assets/icons/speaker-shelf.svg?raw'
import speakerColumnIcon from '@/assets/icons/speaker-column.svg?raw'
import speakerSatelliteIcon from '@/assets/icons/speaker-satellite.svg?raw'
import dragHandleIcon from '@/assets/icons/drag-handle.svg?raw'
import keyboardCapsLockIcon from '@/assets/icons/keyboard/caps-lock.svg?raw'
import keyboardCapsLockFilledIcon from '@/assets/icons/keyboard/caps-lock-filled.svg?raw'
import keyboardEnterIcon from '@/assets/icons/keyboard/enter.svg?raw'
import keyboardHideIcon from '@/assets/icons/keyboard/hide-keyboard.svg?raw'
import keyboardShiftIcon from '@/assets/icons/keyboard/shift.svg?raw'
import keyboardDeleteIcon from '@/assets/icons/keyboard/delete.svg?raw'
import networkIcon from '@/assets/icons/network.svg?raw'
import ejectIcon from '@/assets/icons/eject.svg?raw'
import signOutIcon from '@/assets/icons/sign-out.svg?raw'
import trashIcon from '@/assets/icons/trash.svg?raw'
import bluetoothIcon from '@/assets/icons/bluetooth.svg?raw'
import infraredIcon from '@/assets/icons/infrared.svg?raw'
import remoteControlIcon from '@/assets/icons/remote-control.svg?raw'
import shuffleIcon from '@/assets/icons/shuffle.svg?raw'
import repeatIcon from '@/assets/icons/repeat.svg?raw'
import repeatOnceIcon from '@/assets/icons/repeat-once.svg?raw'
import lyricsIcon from '@/assets/icons/lyrics.svg?raw'
import arrowExtendedIcon from '@/assets/icons/arrow-extended.svg?raw'
import hardwareIcon from '@/assets/icons/hardware.svg?raw'
import broadcastIcon from '@/assets/icons/broadcast.svg?raw'
import userSoundIcon from '@/assets/icons/user-sound.svg?raw'
import vinylRecordIcon from '@/assets/icons/vinyl-record.svg?raw'
import musicNoteIcon from '@/assets/icons/music-note.svg?raw'
import spotifyIcon from '@/assets/icons/spotify.svg?raw'
import deviceComputerIcon from '@/assets/icons/devices/computer.svg?raw'
import deviceSmartphoneIcon from '@/assets/icons/devices/smartphone.svg?raw'
import deviceTabletIcon from '@/assets/icons/devices/tablet.svg?raw'
import deviceSpeakerIcon from '@/assets/icons/devices/speaker.svg?raw'
import deviceTvIcon from '@/assets/icons/devices/tv.svg?raw'
import deviceGameConsoleIcon from '@/assets/icons/devices/game-console.svg?raw'
import deviceCarIcon from '@/assets/icons/devices/car.svg?raw'
import deviceWatchIcon from '@/assets/icons/devices/watch.svg?raw'

const icons = {
  play: playIcon,
  pause: pauseIcon,
  next: nextIcon,
  previous: previousIcon,
  volume: volumeIcon,
  volumeOff: volumeOffIcon,
  plus: plusIcon,
  minus: minusIcon,
  threeDots: threeDotsIcon,
  closeDots: closeDotsIcon,
  arrowClockwise: arrowClockwiseIcon,
  arrowCounterClockwise: arrowCounterClockwiseIcon,
  settings: settingsIcon,
  close: closeIcon,
  caretLeft: caretLeftIcon,
  caretRight: caretRightIcon,
  caretDown: caretDownIcon,
  caretUp: caretUpIcon,
  power: powerIcon,
  multiroom: multiroomIcon,
  equalizer: equalizerIcon,
  radio: radioIcon,
  search: searchIcon,
  stop: stopIcon,
  heart: heartIcon,
  plusCircle: plusCircleIcon,
  checkCircle: checkCircleIcon,
  podcast: podcastIcon,
  queue: queueIcon,
  check: checkIcon,
  eye: eyeIcon,
  eyeSlash: eyeSlashIcon,
  clockCounterClockwise: clockCounterClockwiseIcon,
  downloadSimple: downloadSimpleIcon,
  bookmarkSimple: bookmarkSimpleIcon,
  sealCheck: sealCheckIcon,
  rewind15: rewind15Icon,
  forward30: forward30Icon,
  speakerSub: speakerSubIcon,
  speakerShelf: speakerShelfIcon,
  speakerColumn: speakerColumnIcon,
  speakerSatellite: speakerSatelliteIcon,
  dragHandle: dragHandleIcon,
  keyboardCapsLock: keyboardCapsLockIcon,
  keyboardCapsLockFilled: keyboardCapsLockFilledIcon,
  keyboardEnter: keyboardEnterIcon,
  keyboardHide: keyboardHideIcon,
  keyboardShift: keyboardShiftIcon,
  keyboardDelete: keyboardDeleteIcon,
  network: networkIcon,
  eject: ejectIcon,
  signOut: signOutIcon,
  trash: trashIcon,
  bluetooth: bluetoothIcon,
  infrared: infraredIcon,
  remoteControl: remoteControlIcon,
  shuffle: shuffleIcon,
  repeat: repeatIcon,
  repeatOnce: repeatOnceIcon,
  lyrics: lyricsIcon,
  arrowExtended: arrowExtendedIcon,
  hardware: hardwareIcon,
  broadcast: broadcastIcon,
  userSound: userSoundIcon,
  vinylRecord: vinylRecordIcon,
  musicNote: musicNoteIcon,
  spotify: spotifyIcon,
  deviceComputer: deviceComputerIcon,
  deviceSmartphone: deviceSmartphoneIcon,
  deviceTablet: deviceTabletIcon,
  deviceSpeaker: deviceSpeakerIcon,
  deviceTv: deviceTvIcon,
  deviceGameConsole: deviceGameConsoleIcon,
  deviceCar: deviceCarIcon,
  deviceWatch: deviceWatchIcon
}

/**
 * Every name `<SvgIcon>` can resolve, derived from the registry above.
 *
 * The component gallery renders the whole set from this list, so a newly
 * imported icon shows up there without a second list to remember — and an
 * `icon="…"` prop pointing at an unregistered name (which renders nothing and
 * only warns) stays visible instead of silently missing.
 */
export const ICON_NAMES = Object.keys(icons)

// Global counter to generate unique IDs for each instance
let instanceCounter = 0;
</script>

<script setup>
import { computed } from 'vue'
import { logger } from '@/services/logger'

const instanceId = ++instanceCounter;

const props = defineProps({
  name: { type: String, required: true },
  size: { type: [String, Number], default: 24 },
  color: { type: String, default: null }
})

const colorStyle = computed(() => {
  return props.color ? { color: props.color } : {}
})

const sizeClass = computed(() => {
  // If size is a string (small/medium/large), use CSS class for responsive sizing
  if (typeof props.size === 'string') {
    return `icon--size-${props.size}`
  }
  return null
})

const isResponsiveSize = computed(() => {
  return typeof props.size === 'string'
})

// Make SVG IDs unique to avoid url(#id) conflicts between multiple instances
const prepareSvg = (svgString, prefix) => {
  let result = svgString;

  // Find all IDs in the SVG
  const idPattern = /id="([^"]+)"/g;
  const ids = new Set();
  let match;

  while ((match = idPattern.exec(result)) !== null) {
    ids.add(match[1]);
  }

  // Replace each ID and its url() references with unique versions
  ids.forEach(id => {
    const newId = `${prefix}-${id}`;
    result = result.replace(new RegExp(`id="${id}"`, 'g'), `id="${newId}"`);
    result = result.replace(new RegExp(`url\\(#${id}\\)`, 'g'), `url(#${newId})`);
    result = result.replace(new RegExp(`clip-path="url\\(#${id}\\)"`, 'g'), `clip-path="url(#${newId})"`);
    result = result.replace(new RegExp(`filter="url\\(#${id}\\)"`, 'g'), `filter="url(#${newId})"`);
  });

  return result;
};

const svgContent = computed(() => {
  const icon = icons[props.name]
  if (!icon) {
    logger.warn('component', `Icon "${props.name}" not found`)
    return ''
  }

  let cleanedIcon = icon
    .replace(/fill="#[^"]*"/g, 'fill="currentColor"')
    .replace(/fill='#[^']*'/g, 'fill="currentColor"')

  // Make IDs unique to avoid url(#id) conflicts during opacity transitions
  cleanedIcon = prepareSvg(cleanedIcon, `${props.name}-${instanceId}`);

  if (isResponsiveSize.value) {
    // For responsive sizing, let CSS handle dimensions
    cleanedIcon = cleanedIcon.replace('<svg', '<svg class="svg-responsive"')
  } else {
    // For fixed pixel sizing, set dimensions directly. Lookbehind excludes
    // compound attributes like stroke-width="…" — a plain /width="[^"]*"/g
    // also matches inside "stroke-width=", corrupting the stroke thickness.
    cleanedIcon = cleanedIcon
      .replace(/(?<!-)\bwidth="[^"]*"/g, `width="${props.size}"`)
      .replace(/(?<!-)\bheight="[^"]*"/g, `height="${props.size}"`)
      .replace('<svg', `<svg width="${props.size}" height="${props.size}"`)
  }

  return cleanedIcon
})
</script>

<style scoped>
.icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
}

.icon :deep(svg) {
  fill: currentColor;
  display: block;
}

/* Every rung below reads `--svg-size` and falls back to its own native value.
   The variable is never *set* here on purpose: a custom property declared on
   the element itself beats one inherited from an ancestor, so posing it would
   lock the rung and leave a caller no way to override it without `!important`.
   Left as a fallback at the point of use, any ancestor sizes the icon by plain
   inheritance — which is how the transport scale in design-system.css drives
   these without a single `:deep()` of its own. */

/* Size variants with responsive sizing */
.icon--size-small :deep(.svg-responsive) {
  width: var(--svg-size, 24px);
  height: var(--svg-size, 24px);
}

.icon--size-medium :deep(.svg-responsive) {
  width: var(--svg-size, 28px);
  height: var(--svg-size, 28px);
}

.icon--size-large :deep(.svg-responsive) {
  width: var(--svg-size, 32px);
  height: var(--svg-size, 32px);
}

@media (max-aspect-ratio: 4/3) and (max-width: 1023px) {
  .icon--size-small :deep(.svg-responsive) {
    width: var(--svg-size, 20px);
    height: var(--svg-size, 20px);
  }

  .icon--size-medium :deep(.svg-responsive) {
    width: var(--svg-size, 24px);
    height: var(--svg-size, 24px);
  }

  .icon--size-large :deep(.svg-responsive) {
    width: var(--svg-size, 28px);
    height: var(--svg-size, 28px);
  }
}
</style>