<!-- PlayerTransport.vue - The transport of a source, in both players: shuffle,
     the steps around the main button, repeat — each drawn iff the state lists
     its command (utils/playerControls, read through the player's usePlayerState),
     in the same order, glyphs, rungs and inks wherever it is drawn. PlayerBody
     draws it in both players: on the full player's plate, and on the playing
     bar's card. The Lyrics bar draws it too, on the card's ink. None draws a
     ground of its own; only the ink and the tap targets change: the plate's
     theme ink and finger-sized targets, or the card's ink on its dark glass
     and the bar's ghost buttons.
     One exception to "drawn iff listed", and it is about room, not about the
     source: `toggles=false` leaves shuffle and repeat out of a row too narrow
     for them (the Lyrics bar's column, ~240 CSS px on the 1024 px kiosk
     against ~260 for the row with them). Every other control, a new one
     included, is still the state's to list.
     A relative skip (−15 / +30) is emitted, not sent: the progress bar beside
     the transport owns the playhead that shows a burst's sum at once.
     The steps and the main button sit together as one control, spaced the
     same with or without toggles; the toggles flank it — on the card
     spread evenly between the steps and its edges, on the plate as one
     group with the steps, centred.
     The `end` slot is what the source adds after the row that is not a command
     (radio's favorite): it takes an end the way a toggle does, held by a spacer
     at the other one, so the main button stays centred. -->
<template>
  <!-- The plate carries its own scale; on the card the bar's compact one
       applies. In the template, where the icon-scale guardrail reads it. -->
  <div class="player-transport" :class="[`player-transport--${surface}`,
    surface === 'card' ? null : isMobile ? 'transport-scale--phone' : 'transport-scale']" @click.stop>
    <!-- The transport and a labelled button that stands for it (a
         take-over) cross-fade in the same box: the row keeps its height. -->
    <Transition name="transport-swap" mode="out-in">
      <!-- The row carries its own layout, so the one leaving keeps it while
           it fades out rather than re-flowing to the one arriving. -->
      <div :key="labelled ? 'labelled' : 'controls'" class="player-transport-row"
        :class="{ 'player-transport--toggles': hasToggles || !!$slots.end }">
        <span v-if="$slots.end && !hasToggles" class="player-button player-button--toggle player-extra"
          aria-hidden="true" />
        <template v-for="item in plate" :key="item.id">
          <span v-if="item.spacer" class="player-button player-button--toggle player-extra" aria-hidden="true" />
          <!-- The steps and the main button, one control in one box. -->
          <span v-else-if="item.steps" class="player-transport-steps">
            <template v-for="control in item.steps" :key="control.id">
              <!-- In a box the height of the main button it stands for, so the
                   row does not jump when the transport comes back. -->
              <span v-if="isLabelled(control)" class="player-transport-labelled">
                <Button :variant="filled" size="medium" :left-icon="control.icon"
                  class="player-button--labelled" :loading="pending === control.command || (control.id === 'main' && isBuffering)" :disabled="!control.enabled"
                  @click="press(control)">
                  {{ nameOf(control) }}
                </Button>
              </span>
              <IconButton v-else :icon="control.icon" variant="ghost"
                :size="control.id === 'main' ? 'medium' : 'small'"
                :color="ink(control)"
                class="player-button"
                :class="control.id === 'main' ? 'player-button--primary transport-primary' : 'transport-secondary player-extra'"
                :aria-label="nameOf(control)"
                :loading="control.id === 'main' && (waiting(control) || mainInFlight)" :disabled="!control.enabled"
                @click="press(control)" />
            </template>
          </span>
          <IconButton v-else :icon="item.icon" variant="ghost" size="small" :color="ink(item)"
            class="player-button player-button--toggle transport-toggle player-extra"
            :aria-label="nameOf(item)" :aria-pressed="item.active" :disabled="!item.enabled"
            @click="press(item)" />
        </template>
        <span v-if="$slots.end" class="player-button player-button--toggle player-extra player-transport-end">
          <slot name="end" />
        </span>
      </div>
    </Transition>
  </div>
</template>

<script setup>
import { computed, ref, watch } from 'vue';
import { useI18n } from '@/services/i18n';
import { useIsMobile } from '@/composables/useIsMobile';
import { useTimer } from '@/composables/useTimer';
import { useDelayedFlag } from '@/composables/useDelayedFlag';
import { usePlayerState } from '@/composables/usePlayerState';
import Button from '@/components/ui/Button.vue';
import IconButton from '@/components/ui/IconButton.vue';

const props = defineProps({
  source: {
    type: String,
    required: true
  },
  // What it is drawn on: the full player's plate (light ground, its own
  // transport scale), or the playing bar's card (dark ground, the bar's scale).
  surface: {
    type: String,
    default: 'plate',
    validator: (value) => ['plate', 'card'].includes(value)
  },
  // Whether the row has room for shuffle and repeat. What it draws of the rest
  // is still the state's alone; this is the room a surface has (the Lyrics
  // bar's column holds the steps and the main button, the full player and the
  // playing bar hold the toggles too).
  toggles: {
    type: Boolean,
    default: true
  }
});

const emit = defineEmits(['skip']);

const { t, formatDuration } = useI18n();
const { isMobile } = useIsMobile();
// The player's one reading of its state, made by the shell drawing this row.
const { controls, shownControls, phase, isBuffering, sendSourceCommand } = usePlayerState(props.source).controls;

// The main button spins while the session loads: past a second for a track
// change, which passes through loading too briefly to be worth a spinner, at
// once for a session opening (useLoadingIndicator) and for a live stream,
// whose tune is always a real wait for the network — as its progress bar dims
// at once.
const waiting = (control) => (control.live ? phase.value === 'loading' : isBuffering.value);

const isToggle = (control) => control.id === 'shuffle' || control.id === 'repeat';
const transportControls = computed(() => shownControls.value.filter(control =>
  control.row === 'transport' && (props.toggles || !isToggle(control))
));
const hasToggles = computed(() => transportControls.value.some(isToggle));
// A control that says what it does in words: a take-over, whose bare play
// glyph would read as playing it on the other device.
const isLabelled = (control) => control.labelled;
const labelled = computed(() => transportControls.value.some(isLabelled));

// The row in drawing order: the steps as one item, flanked by the toggles, a
// spacer holding the end of one that is not listed so the main button stays
// centred.
const plate = computed(() => {
  const steps = { id: 'steps', steps: transportControls.value.filter(control => !isToggle(control)) };
  if (!hasToggles.value) return [steps];
  const find = (id) => transportControls.value.find(control => control.id === id);
  return [
    find('shuffle') ?? { id: 'spacer-start', spacer: true },
    steps,
    find('repeat') ?? { id: 'spacer-end', spacer: true }
  ];
});

// What a labelled main button's ground takes on each surface.
const filled = computed(() => (props.surface === 'card' ? 'on-contrast' : 'control'));

// The main button and the steps beside it are one control in one ink, the
// strong one of the surface; a toggle takes it when on, the lighter one when
// off — so an idle toggle never reads as a step.
const INKS = {
  plate: { strong: 'var(--color-text)', light: 'var(--color-text-tertiary)' },
  card: { strong: 'var(--color-text-on-contrast)', light: 'var(--color-text-on-contrast-secondary)' }
};

function ink(control) {
  const tone = INKS[props.surface];
  return !isToggle(control) || control.active ? tone.strong : tone.light;
}

// Classes, in the template so the icon-scale guardrail sees them: a step
// takes the secondary rung and a toggle the smaller one (design-system.css §
// transport roles), and everything but the main button is `player-extra`,
// which the phone's mini-bar hides.

// A control's name, from the key utils/playerControls gives it: what a glyph
// says to a screen reader, and what a labeled button says on screen. A skip
// names the length of its move.
function nameOf(control) {
  if (control.command === 'skip') return t(control.label, { time: formatDuration(Math.abs(control.seconds)) });
  return t(control.label);
}

// A labelled command and the main button's spin until the source stops
// listing what was pressed (a take-over: until the session it brings arrives;
// a pause: until `resume` replaces it), until it is refused, or until it is
// given up on. The glyph itself only ever shows what the source confirmed.
const PENDING_TIMEOUT_MS = 10000;
// A pause or a play is given up on sooner: a remote sender may take it and do
// nothing (AirPlay's commands are fire-and-forget), and the button must not
// refuse presses for long over it. An AirPlay Mac answers in 1.05-1.1 s
// (measured 2026-11-16).
const TOGGLE_TIMEOUT_MS = 3000;
// The main button spins only past this, so a local player that confirms at
// once shows nothing; WAIT_INDICATOR_DELAY_MS would leave the Mac's wait
// unmarked until a flash at its very end.
const PRESS_FEEDBACK_DELAY_MS = 100;
const timer = useTimer();
const pending = ref(null);
let pendingTimer = null;

function clearPending() {
  pending.value = null;
  if (pendingTimer) timer.clear(pendingTimer);
  pendingTimer = null;
}

watch(controls, (listed) => {
  if (pending.value && !listed.includes(pending.value)) clearPending();
});

const mainCommand = computed(() => transportControls.value.find(control => control.id === 'main')?.command);
// The glyph moved: whatever was awaited, the button now offers something else.
watch(mainCommand, (_, before) => {
  if (pending.value && pending.value === before) clearPending();
});
const mainInFlight = useDelayedFlag(
  () => pending.value !== null && pending.value === mainCommand.value, PRESS_FEEDBACK_DELAY_MS
);

async function press(control) {
  if (control.command === 'skip') {
    if (controls.value.includes('skip')) emit('skip', control.seconds);
    return;
  }
  // A labelled command and the main button wait for the source before taking
  // another press on this button: a second tap would tune a stream twice, or
  // send a sender that has not answered yet the same pause again.
  if (!isLabelled(control) && control.id !== 'main') {
    sendSourceCommand(control.command, control.params);
    return;
  }
  if (pending.value) return;
  pending.value = control.command;
  const toggle = control.id === 'main' && !control.live && !isLabelled(control);
  pendingTimer = timer.setTimeout(clearPending, toggle ? TOGGLE_TIMEOUT_MS : PENDING_TIMEOUT_MS);
  if (!await sendSourceCommand(control.command, control.params)) clearPending();
}
</script>

<style scoped>
.player-transport {
  display: flex;
  align-items: center;
}

/* The trio's glyphs sit the same distance apart on every surface, whether
   toggles flank it or not: 0.45 of a step's glyph. The buttons' own gap is
   that less what their targets hold around their glyphs (`--step-pad`,
   `--primary-pad`, set per surface). */
.player-transport-steps {
  --trio-gap: calc(0.45 * var(--transport-secondary));
  gap: max(0px, calc(var(--trio-gap) - var(--step-pad) - var(--primary-pad)));
}

/* With toggles, the row spreads its three items evenly, inset by what a
   step's target holds around its glyph: the toggles then sit as far from the
   column's edges as from the trio, glyph to glyph. The plate groups them
   with the trio instead (below). */
.player-transport-row.player-transport--toggles {
  justify-content: space-evenly;
  margin-inline: var(--toggle-inset);
}

/* === PLATE (AudioPlayerFull) ===
   No ground: the row spans the column, edge to edge with the progress bar
   above it. The steps and the main button touch, their tap targets alone
   spacing the glyphs, so prev/play/next read as one control — the same with
   or without toggles. The tap target is NOT the icon and does not follow it:
   circles sized for a finger, small enough that five fit the kiosk's column
   at a 115% interface scale (385px) and a 390px phone. IconButton sizes itself
   from its padding, so without these the buttons would collapse to the icon
   plus 8px.
   With toggles, the row is one group, centred: shuffle, the trio, repeat.
   Two rules hold it, both measured on the glyphs' ink (the pause glyph is
   inset 5/24 in its box, an arrow 1/24, a toggle 2.25/24 — measured on the
   boxes, the trio reads looser than its gap):
   - a toggle stands further from the trio than the trio's own gap, 1.4
     times it (`--toggle-gap`), so it never reads as one more step;
   - a toggle stands no further from the trio than from what is beyond the
     column on its side — the cover, --edge away in AudioPlayerFull, or the
     screen's edge past the panel's padding — so it reads as the trio's.
   A spread could not hold both: space-evenly put the toggles as far from
   the column's edges as from the trio, and the column's edge is nearer the
   toggle than the cover is. So the gap is fixed, held by room on the
   trio's sides (`--steps-room`), and a wider column only widens the
   margins outside the group.
   The second rule sets the narrowest column the group fits at full size:
   ~378px at the kiosk's tier (32px to the cover), ~341px at the phone's
   (16px to the screen's edge). Below it the whole row shrinks as one,
   targets, glyphs and gaps alike, each the smaller of its own value and its
   share of that width (value / width, in cqi), so both rules keep holding:
   the margins shrink with the group while the cover's distance does not.
   Beside a cover as tall as the panel, a window a little wider than 4:3
   leaves the column ~260px (measured: before any of this, the trio slid
   under the toggles). */
.player-transport--plate {
  --toggle-target: min(56px, 14.8cqi);
  --step-target: min(64px, 16.9cqi);
  --primary-target: min(80px, 21.2cqi);
  --fit-primary: min(var(--transport-primary), 14.8cqi);
  --fit-secondary: min(var(--transport-secondary), 12.7cqi);
  --fit-toggle: min(var(--transport-toggle), 8.5cqi);
  --step-pad: calc((var(--step-target) - var(--fit-secondary)) / 2);
  --primary-pad: calc((var(--primary-target) - var(--fit-primary)) / 2);
  /* Past the kiosk's 448px column (a wide desktop window), the trio opens by
     10px per 100px of column: at the kiosk's spacing it reads cramped in a
     row that wide. The kiosk, the phone and the card never reach it. */
  --plate-trio-gap: calc(0.45 * var(--fit-secondary) + max(0px, (100cqi - 448px) * 0.1));
  /* The trio's gap as it reads, ink to ink (above). */
  --trio-ink: calc(var(--plate-trio-gap) + var(--fit-secondary) / 24 + 5 * var(--fit-primary) / 24);
  /* A toggle's ink to a step's (above). */
  --toggle-gap: calc(1.4 * var(--trio-ink));
  /* What holds it: that gap less the glyphs' own insets and what the two
     targets hold around their glyphs. */
  --steps-room: max(0px, calc(var(--toggle-gap) - 2.25 * var(--fit-toggle) / 24 - var(--fit-secondary) / 24
    - (var(--toggle-target) - var(--fit-toggle)) / 2 - var(--step-pad)));
  /* The column, which every share above is measured against. */
  container-type: inline-size;
  color: var(--color-text);
}

.player-transport--plate .player-transport-steps {
  --trio-gap: var(--plate-trio-gap);
}

/* The group, centred in the column with no inset (above). */
.player-transport--plate .player-transport-row.player-transport--toggles {
  justify-content: center;
  margin-inline: 0;
}

.player-transport--plate .player-transport--toggles .player-transport-steps {
  padding-inline: var(--steps-room);
}

/* The glyphs at their fitted size (above): the scale's roles, capped. */
.player-transport--plate .transport-primary {
  --svg-size: var(--fit-primary);
  --spinner-size: var(--fit-primary);
}

.player-transport--plate .transport-secondary {
  --svg-size: var(--fit-secondary);
  --spinner-size: var(--fit-secondary);
}

.player-transport--plate .transport-toggle,
.player-transport--plate .player-transport-end.player-button--toggle :deep(.icon-button) {
  --svg-size: var(--fit-toggle);
  --spinner-size: var(--fit-toggle);
}

.player-transport--plate .player-button {
  width: var(--step-target);
  height: var(--step-target);
  padding: 0;
  border-radius: 50%;
}

.player-transport--plate .player-button--primary {
  width: var(--primary-target);
  height: var(--primary-target);
}

.player-transport--plate .player-button.player-button--toggle {
  flex-shrink: 0;
  width: var(--toggle-target);
  height: var(--toggle-target);
}

/* The row inside the swap, which holds the transport's layout: the steps
   centred, what flanks them on either side. */
.player-transport-row {
  display: flex;
  align-items: center;
  justify-content: center;
  flex: 1;
  min-width: 0;
}

.player-transport-steps {
  display: flex;
  align-items: center;
  justify-content: center;
  min-width: 0;
}

/* Alone, or beside the end slot, the steps take the row and centre what they
   hold. */
.player-transport-row:not(.player-transport--toggles) .player-transport-steps {
  flex: 1;
}

.transport-swap-enter-active {
  transition: opacity var(--transition-in-out), transform var(--transition-spring);
}

.transport-swap-leave-active {
  transition: opacity var(--transition-fast-leave), transform var(--transition-fast-leave);
}

.transport-swap-enter-from,
.transport-swap-leave-to {
  opacity: 0;
  transform: scale(0.96);
}

/* A labelled button spans the row, in the box of the main button it stands
   for — on the plate its target, on the card its glyph and ghost padding — so
   the row keeps its height when the transport comes back. On the desktop card
   it sits on that box's floor, inset to the progress bar's edges: as far from
   the card's sides as from its bottom. */
.player-transport-labelled {
  display: flex;
  align-items: center;
  flex: 1;
}

.player-button--labelled {
  width: 100%;
}

.player-transport--plate .player-transport-labelled {
  height: var(--primary-target);
  justify-content: center;
}

/* Up to the kiosk's column: past it (a wide desktop window) the button stops
   growing and stays centred. */
.player-transport--plate .player-button--labelled {
  max-width: 448px;
}

.player-transport--card .player-transport-labelled {
  height: calc(var(--transport-primary) + 2 * var(--space-02));
  align-items: flex-end;
  padding-inline: var(--space-04);
}

/* The source's own button at the row's end, in the box a toggle takes. */
.player-transport-end {
  display: flex;
  align-items: center;
  justify-content: center;
}

/* Ghost there, it is drawn as a toggle: the toggle's glyph, filling the box. */
.player-transport-end.player-button--toggle :deep(.icon-button) {
  --svg-size: var(--transport-toggle);
  width: 100%;
  height: 100%;
  padding: 0;
  border-radius: 50%;
}

/* A loading ghost dims the ink it inherits; on the plate the spinner keeps
   the icon's full tone instead. */
.player-transport--plate .player-button--primary.icon-button--loading {
  color: var(--color-text);
}

/* === CARD (AudioPlayer, through PlayerBody) ===
   The bar's own ghost buttons, at its compact scale, whose ghost padding is
   what their targets hold around their glyphs. The row takes the card's full
   width (only the progress bar above it is inset), so the toggles measure
   from the card's edges. */
.player-transport--card {
  --step-pad: var(--space-02);
  --primary-pad: var(--space-02);
  --toggle-inset: var(--space-02);
  color: var(--color-text-on-contrast);
  width: 100%;
}

/* The spacer holds the end a missing toggle would take: a ghost button is its
   glyph plus the ghost padding on each side. */
.player-transport--card .player-button--toggle:not(.icon-button) {
  width: calc(var(--transport-toggle) + 2 * var(--space-02));
  height: calc(var(--transport-toggle) + 2 * var(--space-02));
  flex-shrink: 0;
}

@media (max-aspect-ratio: 4/3) and (max-width: 1023px) {
  /* The phone's glyphs are a rung smaller: the targets shrink with them,
     still above a finger, so the trio keeps the kiosk's proportions. */
  .player-transport--plate {
    --toggle-target: min(48px, 14.1cqi);
    --step-target: min(56px, 16.4cqi);
    --primary-target: min(64px, 18.8cqi);
    --fit-primary: min(var(--transport-primary), 14.1cqi);
    --fit-secondary: min(var(--transport-secondary), 11.7cqi);
    --fit-toggle: min(var(--transport-toggle), 8.2cqi);
  }

  /* Across the phone's whole column it read as a banner rather than a
     button: it keeps a button's width, centred like the trio it stands for. */
  .player-transport--plate .player-button--labelled {
    max-width: 280px;
  }

  /* On the phone's mini-bar a labelled button hugs its label, centred in its
     box: the row is shared with the lines beside it. */
  .player-transport--card .player-transport-labelled {
    align-items: center;
    flex: 0 0 auto;
    padding-inline: 0;
  }

  .player-transport--card .player-button--labelled {
    width: auto;
  }

  /* The toggles are hidden there (`player-extra`): nothing to inset. */
  .player-transport--card .player-transport-row.player-transport--toggles {
    margin-inline: 0;
  }
}
</style>
