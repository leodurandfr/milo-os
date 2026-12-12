<!-- PlayerBody.vue - What both players draw under or beside the cover: the
     title and its lines, the progress bar, the transport. One implementation,
     read from the state (the player's one reading, usePlayerState, which the
     shell makes; useSourceProgress), drawn by the two shells: AudioPlayerFull, the full
     player, centred (`surface="full"`); AudioPlayer, the playing bar of the
     navigation, ranged left on its dark card (`surface="card"`), which on the
     phone's mini-bar folds into one row. The shells keep everything else — the
     cover, the full player's top row and backdrop, the bar's gestures.

     Above the title, in both: the SourceBar, where the music comes from (the
     source, or the station, the show, the sender, the account).

     The title opens the album and the artist line the artist, where the
     navigation around the player says there is one to open (PLAYER_NAVIGATION)
     — emitted, never followed. A line naming several artists is one link per
     name (ArtistNames); `secondary-click` carries the navigation's own entry
     for the name, so what opens is what was drawn even if the track moved on
     meanwhile. -->
<template>
  <div class="player-body" :class="[`player-body--${surface}`, { 'player-body--no-transport': !hasTransport }]">
    <div class="player-body-info">
      <!-- A shell can draw this block itself: the phone's swipe carousel. -->
      <slot name="info">
        <!-- Where the music comes from, at the top of the block: always on the
             full player, centred; on the card, ranged left, only where nothing
             else on it says so (usePlayerMetadata's linesOf). Never on the
             phone's mini-bar, which has room for one line each of title and
             secondary. -->
        <!-- On the card it comes and goes with what plays (a detected song,
             another device), so it opens and closes rather than popping: the
             lines below move with it. The leaving one keeps its last label. -->
        <Transition name="source-reveal">
          <div v-if="surface === 'full' || sourceOnCard" class="body-source-slot">
            <div class="body-source-row">
              <SourceBar class="body-source" :source="source" :size="surface === 'card' ? 'small' : 'medium'"
                :label="sourceLabel" :image="sourceImage" :device="sourceDevice" />
            </div>
          </div>
        </Transition>
        <!-- The title and its line, centred in what the source bar leaves. A
             new track crossfades them, as one change (keyed on the track, not
             on each string), from the same instant as the cover: out-in made
             the text land a beat after it. -->
        <div class="body-lines-stack">
          <Transition name="lines-fade">
            <div :key="trackKey" class="body-lines">
              <template v-if="surface === 'full'">
                <h1 v-press="albumLink" class="body-title heading-1" :class="{ 'is-link': albumLink }"
                  @click="onTitleClick">{{ title }}</h1>
                <p v-if="secondaryLine" v-press="lineLink" class="body-secondary heading-2" :class="{ 'is-link': lineLink }"
                  @click="onSecondaryClick">
                  <ArtistNames v-if="nameLinks" :artists="artists" @open="openArtist" />
                  <template v-else>{{ secondaryLine }}</template>
                </p>
              </template>
              <PlayerInfoText v-else class="card-lines"
                :class="{ 'has-album-link': albumLink, 'has-artist-link': lineLink }" :title="title"
                :secondary="secondaryLine || null" @click="onCardLinesClick">
                <template v-if="nameLinks" #secondary>
                  <ArtistNames :artists="artists" @open="openArtist" />
                </template>
              </PlayerInfoText>
            </div>
          </Transition>
        </div>
        <!-- The phone's mini-bar: one line each, as the swipe carousel's cells. -->
        <PlayerInfoText v-if="surface === 'card'" variant="line" class="body-mini-lines" :title="title"
          :secondary="secondaryLine || null" />
      </slot>
    </div>

    <div class="player-body-bottom">
      <!-- With a transport the full player holds the bar's row, so the centred
           lines do not shift when the bar mounts (the bar hides itself until
           the source has a duration and a position: an AirPlay track change, a
           podcast's first load); a receiver without one only takes it while it
           has a bar. The times' font, on the full player, sizes that row. -->
      <div v-if="surface === 'card' || hasTransport || hasProgress" class="body-progress"
        :class="{ 'text-mono-medium': surface === 'full' }" @click="onProgressRowClick">
        <ProgressBar :currentPosition="currentPosition" :duration="duration" :progressPercentage="progressPercentage"
          :isReady="isPositionInitialized" :interactive="seekable" :loading="phase === 'loading'"
          :variant="surface === 'card' ? 'on-contrast' : 'default'" :live="isLive" :onAir="phase === 'playing'"
          :animateIn="surface === 'full'" @seek="seekTo" @skip="skip" @track-width="setTrackWidth" />
      </div>
      <div v-if="hasTransport" class="body-transport" :class="{ 'transport-scale--compact': surface === 'card' }">
        <PlayerTransport :source="source" :surface="surface === 'card' ? 'card' : 'plate'" @skip="skip">
          <template v-if="$slots['transport-end']" #end="slotProps">
            <slot name="transport-end" v-bind="slotProps" />
          </template>
        </PlayerTransport>
      </div>
    </div>
  </div>
</template>

<script setup>
import { computed, inject } from 'vue';
import { useIsMobile } from '@/composables/useIsMobile';
import { usePlayerState } from '@/composables/usePlayerState';
import { useSourceProgress } from '@/composables/useSourceProgress';
import { PLAYER_NAVIGATION } from '@/composables/usePlayerExpansion';
import { swipeMove } from '@/utils/playerControls';
import ProgressBar from './ProgressBar.vue';
import PlayerInfoText from './PlayerInfoText.vue';
import PlayerTransport from './PlayerTransport.vue';
import SourceBar from './SourceBar.vue';
import ArtistNames from './ArtistNames.vue';

const props = defineProps({
  source: {
    type: String,
    required: true
  },
  // Which shell draws it: the full player (centred, light ground) or the
  // playing bar's card (ranged left, dark ground).
  surface: {
    type: String,
    default: 'full',
    validator: (value) => ['full', 'card'].includes(value)
  }
});

const emit = defineEmits(['title-click', 'secondary-click']);

const { isMobile } = useIsMobile();
// The player's one reading of its state, made by the shell drawing this body.
const { metadata, controls: sourceControls } = usePlayerState(props.source);
const { title, secondaryLine, sourceLabel, sourceImage, sourceDevice, sourceOnCard, trackKey } = metadata;
const { controls, phase, liveControls, shownControls, sendSourceCommand } = sourceControls;
const {
  currentPosition, duration, progressPercentage, seekTo, skip, isPositionInitialized, setTrackWidth
} = useSourceProgress(props.source);

// A receiver that lists no main command (Qobuz, an AirPlay sender listing none)
// draws no transport.
const hasTransport = computed(() => shownControls.value.some(control => control.row === 'transport'));
const canSeek = computed(() => liveControls.value.some(control => control.id === 'seek'));
const hasProgress = computed(() => duration.value > 0 && isPositionInitialized.value);
// The phone's mini-bar is one target, the full player: its bar is a readout
// there, and a tap on it goes through to the bar's expand.
const miniBar = computed(() => props.surface === 'card' && isMobile.value);
const seekable = computed(() => canSeek.value && !miniBar.value);
// A live stream's main button (stop, or the play that re-tunes): its bar is
// the live one.
const isLive = computed(() => shownControls.value.some(control => control.id === 'main' && control.live));

// The album behind the title and the artist behind the line, where the
// navigation says there is one. Not on the phone's mini-bar, which is one
// target as a whole: the full player.
const navigation = inject(PLAYER_NAVIGATION, null);
const linksShown = computed(() => !miniBar.value);
const albumLink = computed(() => !!navigation?.canOpenAlbum.value && linksShown.value);
// The artist line's names, those with a page to open marked `link`. One name:
// the line itself is the link, whatever it reads. Several: each name is its own.
const artists = computed(() => (linksShown.value && navigation?.artists.value) || []);
const lineLink = computed(() => artists.value.length === 1 && !!artists.value[0].link);
const nameLinks = computed(() => artists.value.length > 1 && artists.value.some((artist) => artist.link));

function onProgressRowClick(event) {
  if (!miniBar.value) event.stopPropagation();
}

function onTitleClick() {
  if (albumLink.value) emit('title-click');
}

function onSecondaryClick() {
  if (lineLink.value) emit('secondary-click', artists.value[0]);
}

function openArtist(index) {
  emit('secondary-click', artists.value[index]);
}

// PlayerInfoText draws the card's two lines; caught by their class. A name of
// several is caught by ArtistNames, which stops its click.
function onCardLinesClick(event) {
  if (event.target.closest('.player-info-title')) onTitleClick();
  else if (event.target.closest('.player-info-secondary')) onSecondaryClick();
}

// The phone's swipe on the mini-bar, which the shell detects and this body
// sends (utils/playerControls' swipeMove: a step, else the relative skip). A
// skip goes through this body's playhead, so a burst shows its sum.
function swipe(direction, shownIndex) {
  const move = swipeMove(controls.value, direction, shownIndex);
  if (!move) return;
  if (move.skip) skip(move.skip);
  else sendSourceCommand(move.command, move.params);
}

defineExpose({ swipe });
</script>

<style scoped>
.player-body {
  display: flex;
  flex-direction: column;
  min-width: 0;
  min-height: 0;
}

.player-body-info {
  display: flex;
  flex-direction: column;
  justify-content: center;
  min-width: 0;
  padding: 0 var(--space-04);
}

.player-body-bottom {
  display: flex;
  flex-direction: column;
}

/* === FULL (AudioPlayerFull): centred lines, the bar, the plate === */
.player-body--full {
  flex: 1;
  justify-content: space-between;
}

/* The source bar on top, at the block's padding; the title and its line
   centred between it and the progress bar, with one step more room below
   them than above. */
.player-body--full .player-body-info {
  flex: 1;
  text-align: center;
  padding-top: var(--space-06);
}

/* The box the lines are centered in. Sized by the incoming lines alone: the
   outgoing ones are taken out of the flow and laid under them in the same box
   (lines-fade below), so a title of another height moves nothing while they
   cross. Isolated, so the outgoing lines' negative z-index stays inside it. */
.body-lines-stack {
  position: relative;
  isolation: isolate;
  flex: 1;
  display: flex;
  flex-direction: column;
  min-width: 0;
}

.body-lines {
  flex: 1;
  display: flex;
  flex-direction: column;
  justify-content: center;
  min-width: 0;
}

/* Room above and below the lines even when a short window leaves the column
   none to spare, so they never touch the source bar or the progress bar. */
.player-body--full .body-lines {
  gap: var(--space-02);
  padding-block: var(--space-04);
}

/* On the phone, 4px more below, which lifts the lines by 2px. The eye measures
   from the source bar's label, whose ink ends 5px above the bottom of its 24px
   row, down to the top of the bar's trimmed times: centred box to box, the
   lines sat 5px nearer the bar than the label; now 1px (measured). The kiosk
   reads centred as it is. Spelled from --space-01 because the phone's scale
   folds --space-05 onto --space-04. */
@media (max-aspect-ratio: 4/3) and (max-width: 1023px) {
  .player-body--full .body-lines {
    padding-bottom: calc(var(--space-04) + var(--space-01));
  }
}

/* In as the cover comes in; out fast and under the new lines, so the two texts
   barely overlap and the incoming one is never covered. Eased rather than the
   linear --transition-crossfade: that one is a text becoming another at
   reading pace (lyrics), this one a replacement keeping pace with the cover. */
.lines-fade-leave-active {
  position: absolute;
  inset: 0;
  z-index: -1;
  pointer-events: none;
  transition: opacity var(--transition-lines-out);
}

.lines-fade-enter-active {
  transition: opacity var(--transition-cover);
}

.lines-fade-enter-from,
.lines-fade-leave-to {
  opacity: 0;
}

@media (prefers-reduced-motion: reduce) {
  .lines-fade-enter-active,
  .lines-fade-leave-active {
    transition: none;
  }
}

/* Its gap is the panel's to set (AudioPlayerFull): the transport sits as far
   below the bar as it is above the screen's bottom edge. */
.player-body--full .player-body-bottom {
  align-self: center;
  width: 100%;
  padding-bottom: var(--space-04);
}

@media not ((max-aspect-ratio: 4/3) and (max-width: 1023px)) {
  .player-body--full .player-body-bottom {
    padding-bottom: var(--space-02);
  }
}

/* A receiver ends on its progress bar: as far from the bottom as the source
   bar is from the top. */
.player-body--full.player-body--no-transport .player-body-bottom {
  padding-bottom: var(--space-06);
}

/* Stagger on mount (first load, and back from CD's tracklist). */
.player-body--full>.player-body-info,
.player-body--full>.player-body-bottom {
  opacity: 0;
  transform: translateY(var(--space-05));
  animation:
    body-stagger-transform var(--transition-spring) forwards,
    body-stagger-opacity 0.4s ease forwards;
}

.player-body--full>.player-body-bottom {
  animation-delay: 100ms;
}

@keyframes body-stagger-transform {
  to {
    transform: none;
  }
}

@keyframes body-stagger-opacity {
  to {
    opacity: 1;
  }
}

/* The bar's row is as tall as its times, trimmed to their cap height
   (ProgressBar), over the 8px track: one cap of the times' font, which this
   slot carries for the unit's sake. */
.player-body--full .body-progress {
  min-height: 1cap;
}

.body-title {
  color: var(--color-text);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.body-secondary {
  color: var(--color-text-secondary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.body-title.is-link,
.body-secondary.is-link {
  cursor: pointer;
}

/* A link is as wide as its text, so a tap beside a short title does not open
   the album; max-width keeps the ellipsis on a long one. */
.player-body--full .body-title,
.player-body--full .body-secondary {
  align-self: center;
  max-width: 100%;
}

/* The full player's title keeps to two lines, balanced so the second is not a
   lone word and neither line runs wider than it needs; the ellipsis ends the
   second. */
.player-body--full .body-title {
  display: -webkit-box;
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 2;
  line-clamp: 2;
  white-space: normal;
  text-wrap: balance;
  overflow-wrap: anywhere;
}

/* === CARD (AudioPlayer): lines ranged left on the dark card === */
/* Never shorter than what it holds: in a window too short for the card, the
   card scrolls (AudioPlayer's .player-content) and its bottom padding follows
   the transport. Shrunk below it, the body would overflow its own box and
   that padding would sit behind the transport instead. */
.player-body--card {
  flex: 1 0 auto;
}

.player-body--card .player-body-info {
  flex: 1;
  padding: var(--space-04);
}

/* The source bar's slot opens from nothing: its row from 0 to its height,
   so the lines glide instead of jumping. The
   bar itself keeps its own height and overflows the row while it opens —
   nothing of it is squeezed or cut — and comes in whole, icon and label
   together, by a short drop and a fade. */
.body-source-slot {
  display: grid;
  grid-template-rows: 1fr;
}

/* The row's box follows the track down to 0; the bar inside keeps its height
   and overflows it, visible. */
.body-source-row {
  min-height: 0;
}

/* In and out on one short ease-out, the bar's drop and the room it makes
   together, so the lines move with the bar. No spring: a bounce on a row this
   small read as a jitter. An ease-in on the way out read as the entrance
   played backwards. */
.source-reveal-enter-active,
.source-reveal-leave-active {
  transition: grid-template-rows var(--transition-medium);
}

.source-reveal-enter-active .body-source,
.source-reveal-leave-active .body-source {
  transition: transform var(--transition-medium), opacity var(--transition-in-out);
}

.source-reveal-enter-from,
.source-reveal-leave-to {
  grid-template-rows: 0fr;
}

.source-reveal-enter-from .body-source,
.source-reveal-leave-to .body-source {
  opacity: 0;
  transform: translateY(calc(-1 * var(--space-03)));
}

.player-body--card .player-body-bottom {
  gap: var(--space-04);
}

/* The progress bar keeps the block's side padding; the transport under it
   takes the card's full width. */
.player-body--card .body-progress {
  padding-inline: var(--space-04);
}

.card-lines.has-album-link :deep(.player-info-title),
.card-lines.has-artist-link :deep(.player-info-secondary) {
  cursor: pointer;
}

/* On the card the bar is ranged left, and the title keeps to two lines: the
   card's height is shared with the cover above it. Under the bar, room before
   the lines — a margin inside the slot's row rather than a gap on the block,
   so it opens and closes with the slot. */
.player-body--card .body-source {
  justify-content: flex-start;
  margin-bottom: var(--space-03);
}

.player-body--card .card-lines :deep(.player-info-title) {
  -webkit-line-clamp: 2;
}

/* Its label and a device's glyph on the dark card, in the card's ink. */
.player-body--card .body-source {
  --source-bar-subtle: var(--color-text-on-contrast-secondary);
  color: var(--color-text-on-contrast);
}

/* The mini-bar's one-line pair, hidden on the kiosk's card. */
.body-mini-lines {
  display: none;
}

/* The card centres its row; the full player's plate spans the column, edge to
   edge with the bar above it. */
.body-transport {
  display: flex;
  justify-content: center;
  align-items: center;
}

.player-body--full .body-transport {
  display: block;
}

@media (max-aspect-ratio: 4/3) and (max-width: 1023px) {
  .player-body--full .player-body-bottom {
    margin-bottom: calc(env(safe-area-inset-bottom, 0px));
  }

  /* The mini-bar: one row — the two lines, then the main button. The body
     stays unpositioned so the progress strip below sits on the bar itself
     (its nearest positioned ancestor) and spans it edge to edge. */
  .player-body--card {
    flex: 1;
    flex-direction: row;
    align-items: center;
    gap: var(--space-03);
    min-width: 0;
  }

  .player-body--card .player-body-info {
    padding: 0;
    gap: 0;
  }

  .player-body--card .body-lines-stack,
  .player-body--card .body-source-slot {
    display: none;
  }

  /* Cut by a right-edge fade rather than an ellipsis. */
  .player-body--card .body-mini-lines {
    display: flex;
    min-width: 0;
    -webkit-mask-image: linear-gradient(to right, black calc(100% - var(--space-05)), transparent 100%);
    mask-image: linear-gradient(to right, black calc(100% - var(--space-05)), transparent 100%);
  }

  .player-body--card .player-body-bottom {
    flex-shrink: 0;
    gap: 0;
  }

  .player-body--card .body-progress {
    padding-inline: 0;
  }

  /* The progress: a thin strip pinned to the very bottom of the bar, clipped
     by the bar's own corners; no times. */
  .player-body--card .body-progress :deep(.progress-bar) {
    position: absolute;
    left: 0;
    right: 0;
    bottom: 0;
    height: 2px;
    padding: 0;
    gap: 0;
  }

  .player-body--card .body-progress :deep(.progress-bar .time) {
    display: none;
  }

  /* Without its label a live bar is a full strip that tells nothing. */
  .player-body--card .body-progress :deep(.progress-bar--live) {
    display: none;
  }

  .player-body--card .body-progress :deep(.progress-container) {
    height: 100%;
    margin-block: 0;
  }

  .player-body--card .body-progress :deep(.progress-track),
  .player-body--card .body-progress :deep(.progress) {
    height: 100%;
    border-radius: 0;
  }

  /* The mini-bar's main button is sized against the 48px thumbnail beside it,
     not against the transport scale: the one place a tier token is bent rather
     than picked. */
  .player-body--card .body-transport {
    --transport-primary: 28px;
  }
}
</style>
