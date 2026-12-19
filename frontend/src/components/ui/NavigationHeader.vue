<!-- frontend/src/components/ui/NavigationHeader.vue -->
<template>
  <div class="navigation-header" :class="{ 'has-back': showBack, 'navigation-header--pane glass-pane': glass || pane }">
    <!-- Content container with fixed height -->
    <div ref="headerContentRef" class="header-content">
      <Transition name="header-fade" @before-leave="pinWidth" @before-enter="unpinWidth">
        <div v-if="showBack" :key="'back-' + title + '-' + subtitle" class="back-navigation-header">
          <IconButton icon="caretLeft" @click="handleBack" />
          <h2 v-if="!subtitle" class="heading-1" :class="{ 'title-muted': titleMuted }">{{ title }}</h2>
          <h2 v-else class="heading-1">
            <span class="title-subtitle">{{ subtitle }}</span>
            <span class="title-main">{{ title }}</span>
          </h2>
        </div>
        <div v-else-if="icon" :key="'icon-' + title + '-' + subtitle" class="title-with-icon">
          <AppIcon :name="icon" :size="48" class="header-icon" />
          <h2 v-if="!subtitle" class="heading-1" :class="{ 'title-muted': titleMuted }">{{ title }}</h2>
          <h2 v-else class="heading-1">
            <span class="title-subtitle">{{ subtitle }}</span>
            <span class="title-main">{{ title }}</span>
          </h2>
        </div>
        <div v-else :key="'title-' + title + '-' + subtitle" class="title-only">
          <h2 v-if="!subtitle" class="heading-1" :class="{ 'title-muted': titleMuted }">{{ title }}</h2>
          <h2 v-else class="heading-1">
            <span class="title-subtitle">{{ subtitle }}</span>
            <span class="title-main">{{ title }}</span>
          </h2>
        </div>
      </Transition>
    </div>

    <!-- Actions container -->
    <div class="actions-container">
      <Transition name="actions-fade">
        <div v-if="$slots.actions" :key="actionsKey" class="actions-wrapper">
          <slot name="actions"></slot>
        </div>
        <div v-else key="no-actions" class="actions-placeholder"></div>
      </Transition>
    </div>
  </div>
</template>

<script setup>
import { ref, onBeforeUpdate } from 'vue';
import { useModalGlass } from '@/composables/useModalGlass';
import IconButton from './IconButton.vue';
import AppIcon from './AppIcon.vue';

const props = defineProps({
  title: {
    type: String,
    required: true
  },
  subtitle: {
    type: String,
    default: null
  },
  showBack: {
    type: Boolean,
    default: false
  },
  icon: {
    type: String,
    default: null
  },
  actionsKey: {
    type: String,
    default: 'default'
  },
  titleMuted: {
    type: Boolean,
    default: false
  },
  // A pane of glass outside a modal too (a source's page), with no blur:
  // what is behind it shows through its tone, as on a modal's veil.
  pane: {
    type: Boolean,
    default: false
  }
});

const emit = defineEmits(['back']);

function handleBack() {
  emit('back');
}

const glass = useModalGlass();

// The actions gutter is reserved by the ENTERING view alone (the leaving set is
// taken out of flow, see .actions-fade-leave-active), so .header-content reaches
// its destination width on the navigation's first frame. That is what the
// entering title wants; the leaving one would re-ellipsize against a width it
// was never drawn at, which is an ellipsis appearing (or vanishing) on a title
// already on its way out. Pin it at the width it was painted with instead.
//
// Measured here and not in @before-leave: by the time that hook runs Vue has
// inserted the entering title, so .header-content already carries its
// destination width and the leaving element would measure the box it is about
// to be squeezed into. onBeforeUpdate is the last moment the old layout stands.
// The children already leaving are skipped — they are pinned and carry a width
// of their own.
const headerContentRef = ref(null);
const paintedWidths = new WeakMap();

onBeforeUpdate(() => {
  for (const child of headerContentRef.value?.children ?? []) {
    if (!child.classList.contains('header-fade-leave-active')) {
      paintedWidths.set(child, child.offsetWidth);
    }
  }
});

function pinWidth(el) {
  const width = paintedWidths.get(el);
  if (width) el.style.width = `${width}px`;
}

// Cleared on enter, for the element Vue reuses when a leave is interrupted by
// the same key coming back.
function unpinWidth(el) {
  el.style.width = '';
}
</script>

<style scoped>
.navigation-header {
  position: relative;
  display: flex;
  background: var(--color-header);
  border-radius: var(--radius-06);
  padding: var(--space-03);
  min-height: 72px;
  align-items: center;
  gap: var(--space-03);
  /* Never the scroll anchor: a navigation reshuffles what is inside (title,
     back button), and the browser would shift scrollTop by however far its
     anchor moved — 30 → 21 measured, a jump of the bar a kept scroll exists
     to prevent (useViewTransition). */
  overflow-anchor: none;
}

/* In a modal it is a pane of glass, as its sections are (useModalGlass),
   and so it is where its caller asks for one (pane). */
.navigation-header--pane {
  background: var(--color-pane);
}

.navigation-header h2 {
  color: var(--color-text);
  margin: 0;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.navigation-header h2.title-muted {
  color: var(--color-text-secondary);
}

/* Header content - grid stacking ensures both entering/leaving elements overlap cleanly */
/* The column is minmax(0, 1fr), not the implicit auto: an auto track sizes to the
   title's max-content, and the h2 is nowrap — so a long title (an artist name in
   "Albums de X") stopped ellipsizing and pushed its width out through the header,
   the content column and .audio-source-layout, past the window. min:0 caps the
   track at the header's own width and the ellipsis takes over again. */
.header-content {
  flex: 1;
  min-width: 0;
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  align-items: center;
}

.header-content > * {
  grid-row: 1;
  grid-column: 1;
}

.back-navigation-header {
  display: flex;
  align-items: center;
  gap: var(--space-03);
  width: 100%;
}

.title-with-icon {
  display: flex;
  align-items: center;
  gap: var(--space-03);
  width: 100%;
}

.title-only {
  width: 100%;
  padding-left: calc(var(--space-05) - var(--space-03));
}

.header-icon {
  flex-shrink: 0;
}

/* Actions container - absolute right so it never shifts during cross-fade */
/* In the flex row rather than over it, so the actions reserve exactly their own
   width and the title ellipsizes against them instead of sliding underneath.
   The gutter used to be a flat 56px — one button — while Music Library ships
   two and Podcasts three, so a long enough title ran under the extra ones; a
   Toggle in here (settings) has no fixed width at all, which is why the
   reservation has to be measured by layout rather than declared.

   Being absolute was what kept the actions from shifting mid-cross-fade; what
   does that now is that both sets are right-aligned against the same header
   edge, so the leaving one holds its position whether it is in flow or not.
   Which is why it is taken out of flow (see .actions-fade-leave-active) and the
   container reserves the entering set's width alone — the wider of the two
   would squeeze the destination title for the length of the fade. */
.actions-container {
  position: relative;
  display: grid;
  align-items: center;
  justify-items: end;
  flex-shrink: 0;
}

.actions-container > * {
  grid-row: 1;
  grid-column: 1;
}

.actions-wrapper {
  display: flex;
  align-items: center;
  gap: var(--space-02);
}

/* Toggle needs extra right margin to sit at --space-04 from the header edge */
.actions-wrapper :slotted(.toggle-container) {
  margin-right: calc(var(--space-04) - var(--space-03));
}

.title-subtitle {
  color: var(--color-text-secondary);
  margin-right: var(--space-02);
}

.title-main {
  color: var(--color-text);
}

/* Header content cross-fade transition - aligned with fade-slide body transition */
/* iOS WebKit requires transform to properly animate opacity */
.header-fade-leave-active {
  transition: opacity var(--transition-swap-leave);
  transform: translate3d(0, 0, 0);
  -webkit-backface-visibility: hidden;
}

.header-fade-enter-active {
  transition: opacity var(--transition-in-out);
  transition-delay: var(--swap-enter-delay);
  transform: translate3d(0, 0, 0);
  -webkit-backface-visibility: hidden;
}

.header-fade-enter-from,
.header-fade-leave-to {
  opacity: 0;
}

/* Actions cross-fade transition - aligned with fade-slide body transition */
/* iOS WebKit requires transform to properly animate opacity */
/* Out of flow, so the container reserves the ENTERING set's width from the first
   frame and the title lands at its final width instead of being squeezed by a
   gutter that is on its way out — which showed as an ellipsis flashing on the
   destination title. Both sets are right-aligned against the same header edge,
   so dropping out of flow moves the leaving buttons by nothing. */
.actions-fade-leave-active {
  position: absolute;
  top: 50%;
  right: 0;
  transition: opacity var(--transition-swap-leave);
  transform: translateY(-50%) translateZ(0);
  -webkit-backface-visibility: hidden;
}

.actions-fade-enter-active {
  transition: opacity var(--transition-in-out);
  transition-delay: var(--swap-enter-delay);
  transform: translate3d(0, 0, 0);
  -webkit-backface-visibility: hidden;
}

.actions-fade-enter-from,
.actions-fade-leave-to {
  opacity: 0;
}

@media (max-aspect-ratio: 4/3) and (max-width: 1023px) {
  .navigation-header {
    min-height: 64px;
    padding: var(--space-03);
    border-radius: var(--radius-05);
  }

  .title-only {
    padding-left: calc(var(--space-06) - var(--space-03));
    padding-top: calc(var(--space-04) - var(--space-03));
    padding-bottom: calc(var(--space-04) - var(--space-03));
  }

  .header-icon {
    width: 40px !important;
    height: 40px !important;
    --icon-size: 40px;
  }
}
</style>
