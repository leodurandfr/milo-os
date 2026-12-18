<!-- frontend/src/components/ui/ListItemButton.vue -->
<template>
  <component :is="interactive ? 'button' : 'div'" v-bind="interactive ? { type: 'button', disabled } : {}"
    v-press="interactive && action !== 'toggle' && action !== 'radio'"
    :class="['list-item-button', `list-item-button--${variant}`, { 'glass-shell': variant === 'glass', 'action-pressed': actionPressed, 'list-item-button--static': !interactive, [`list-item-button--action-${action}`]: action !== 'none' }]"
    @click="handleClick" @pointerdown="handlePointerDown">
    <div v-if="$slots.icon" class="list-item-button__icon" :class="`list-item-button__icon--${iconVariant}`">
      <slot name="icon"></slot>
    </div>

    <!-- Title (+ optional subtitle) -->
    <div class="list-item-button__text" :class="{ 'list-item-button__text--stacked': hasSubtitle }">
      <slot name="title" :heading-class="titleHeadingClass">
        <span :class="['list-item-button__title', titleHeadingClass, { 'list-item-button__title--inactive': isActionInactive }]">{{ title }}</span>
      </slot>
      <slot v-if="hasSubtitle" name="subtitle">
        <span class="list-item-button__subtitle text-body-medium">{{ subtitle }}</span>
      </slot>
    </div>

    <div v-if="action !== 'none'" class="list-item-button__action">
      <SvgIcon v-if="action === 'caret'" name="caretRight" :size="24" class="caret-icon" />
      <Toggle v-else-if="action === 'toggle'" :model-value="modelValue" size="compact" :variant="toggleVariant"
        :disabled="disabled" :pressed="toggleHeld" />
      <Radio v-else-if="action === 'radio'" :model-value="modelValue" :disabled="disabled" />
    </div>
  </component>
</template>

<script setup>
import { ref, computed, useSlots } from 'vue';
import SvgIcon from '@/components/ui/SvgIcon.vue';
import Toggle from '@/components/ui/Toggle.vue';
import Radio from '@/components/ui/Radio.vue';
import { useTimer } from '@/composables/useTimer';
import { usePointerHold } from '@/composables/usePointerHold';

const props = defineProps({
  title: {
    type: String,
    default: ''
  },
  subtitle: {
    type: String,
    default: ''
  },
  variant: {
    type: String,
    default: 'inset',
    validator: (value) => ['inset', 'glass'].includes(value)
  },
  action: {
    type: String,
    default: 'none',
    validator: (value) => ['none', 'caret', 'toggle', 'radio'].includes(value)
  },
  modelValue: {
    type: Boolean,
    default: false
  },
  disabled: {
    type: Boolean,
    default: false
  },
  // false → renders as a plain <div> (no button semantics, no press feedback, no
  // disabled greying) for purely informational rows, e.g. a read-only status row.
  interactive: {
    type: Boolean,
    default: true
  },
  iconVariant: {
    type: String,
    default: 'full',
    validator: (value) => ['full', 'standard'].includes(value)
  },
  toggleVariant: {
    type: String,
    default: 'primary',
    validator: (value) => ['primary', 'secondary'].includes(value)
  }
});

const emit = defineEmits(['click', 'update:modelValue']);

const slots = useSlots();

// Press state of a radio action (a 150ms pulse)
const actionPressed = ref(false);

const hasSubtitle = computed(() => Boolean(props.subtitle) || Boolean(slots.subtitle));

// Title shrinks to heading-4 when a subtitle is shown, otherwise heading-3
const titleHeadingClass = computed(() => (hasSubtitle.value ? 'heading-4' : 'heading-3'));

// Text is inactive (secondary color) when toggle/radio action is OFF
const isActionInactive = computed(() => {
  return (props.action === 'toggle' || props.action === 'radio') && !props.modelValue;
});

const timer = useTimer();

// Handle the press feedback of a toggle/radio action
// The row takes the pointer for its Toggle, so it holds the Toggle while it is
// held: the knob widens as it would under the finger.
const { held: toggleHeld, press: holdToggle } = usePointerHold();

function handlePointerDown(event) {
  if (props.disabled || !props.interactive) return;

  if (props.action === 'toggle') {
    holdToggle(event);
    return;
  }

  if (props.action !== 'radio') return;
  actionPressed.value = true;
  timer.setTimeout(() => {
    actionPressed.value = false;
  }, 150);
}

function handleClick(event) {
  if (!props.interactive || props.disabled) return;

  // For toggle/radio actions, also toggle the modelValue
  if (props.action === 'toggle' || props.action === 'radio') {
    emit('update:modelValue', !props.modelValue);
  }

  emit('click', event);
}
</script>

<style scoped>
.list-item-button {
  display: flex;
  align-items: center;
  gap: var(--space-03);
  --row-pad-y: var(--space-02);
  /* The content's height: the icon's, and the text's min-height */
  --row-content: 40px;
  padding: var(--row-pad-y) var(--space-02);
  border-radius: var(--radius-05);
  transition: background-color var(--transition-fast), box-shadow var(--transition-fast), var(--transition-press);
  width: 100%;
  text-align: left;
  cursor: pointer;
}

/* More left padding when no icon */
.list-item-button:not(:has(.list-item-button__icon)) {
  --row-pad-y: var(--space-03);
  padding: var(--row-pad-y) var(--space-03) var(--row-pad-y) var(--space-05);
}

/* The right element sits as far from the right edge as from the top and
   bottom ones. Its size is the Toggle's compact one, the Radio's, the caret's. */
.list-item-button--action-caret {
  --action-size: 24px;
}

.list-item-button--action-toggle {
  --action-size: 28px;
}

.list-item-button--action-radio {
  --action-size: 32px;
}

/* Qualified to outrank the no-icon padding above */
.list-item-button.list-item-button--action-caret,
.list-item-button.list-item-button--action-toggle,
.list-item-button.list-item-button--action-radio {
  padding-right: calc(var(--row-pad-y) + (var(--row-content) - var(--action-size)) / 2);
}

.list-item-button:disabled {
  cursor: not-allowed;
}

.list-item-button--static {
  cursor: default;
}

.list-item-button:disabled .list-item-button__text {
  color: var(--color-text-tertiary);
}

/* Inset variant: a row held by a panel, ringed by a hairline. */
.list-item-button--inset {
  background: var(--color-inset);
  box-shadow: inset 0 0 0 1px var(--color-border);
}

/* Glass variant: a row laid straight on a modal's veil (the power menu, a
   station's actions), not in a section — a pane of glass, like the sections
   beside it, its tile opaque on it. */
.list-item-button--glass {
  background: var(--color-shell);
}

/* Left icon - base */
.list-item-button__icon {
  flex-shrink: 0;
  width: 40px;
  height: 40px;
  display: flex;
  align-items: center;
  justify-content: center;
  color: var(--color-text);
  border-radius: var(--radius-03);
  overflow: hidden;
}

/* Icon variant: full (40x40, no container styling) */
.list-item-button__icon--full :deep(img),
.list-item-button__icon--full :deep(svg) {
  width: 40px;
  height: 40px;
}

/* Icon variant: standard (28x28 with container) */
.list-item-button__icon--standard {
  background: var(--color-tile);
  color: var(--color-text-secondary);
}

.list-item-button__icon--standard :deep(img),
.list-item-button__icon--standard :deep(svg) {
  width: 28px;
  height: 28px;
}

/* Text block (title + optional subtitle) */
.list-item-button__text {
  flex: 1;
  min-width: 0;
  min-height: 40px;
  display: flex;
  align-items: center;
  gap: var(--space-01);
  color: var(--color-text);
}

/* Stacked layout when a subtitle is present */
.list-item-button__text--stacked {
  flex-direction: column;
  align-items: flex-start;
  justify-content: center;
  gap: 2px;
}

.list-item-button__title {
  transition: color var(--transition-fast);
}

/* Inactive text (toggle/radio OFF) */
.list-item-button__title--inactive {
  color: var(--color-text-secondary);
}

.list-item-button__subtitle {
  color: var(--color-text-secondary);
  text-align: left;
}

/* Right action */
.list-item-button__action {
  flex-shrink: 0;
  display: flex;
  align-items: center;
  justify-content: center;
}

.caret-icon {
  color: var(--color-text-tertiary);
}

/* Prevent double-toggle when clicking directly on Toggle/Radio */
.list-item-button__action :deep(.toggle),
.list-item-button__action :deep(.radio) {
  pointer-events: none;
}

.list-item-button__action :deep(.radio) {
  transition: var(--transition-press);
}

/* Press effect on the Radio when action-pressed; a Toggle widens its knob
   instead (toggleHeld). */
.list-item-button.action-pressed .list-item-button__action :deep(.radio) {
  transform: scale(0.88);
}

/* Responsive - Mobile */
@media (max-aspect-ratio: 4/3) and (max-width: 1023px) {
  .list-item-button {
    --row-content: 36px;
    border-radius: var(--radius-04);
  }

  .list-item-button:not(:has(.list-item-button__icon)) {
    --row-content: 32px;
  }

  .list-item-button__text {
    min-height: 32px;
  }

  .list-item-button__icon {
    width: 36px;
    height: 36px;
    border-radius: var(--radius-02);
  }

  .list-item-button__icon--full :deep(img),
  .list-item-button__icon--full :deep(svg) {
    width: 36px;
    height: 36px;
  }

  .list-item-button__icon--standard {
    border-radius: var(--radius-02);
  }

  .list-item-button__icon--standard :deep(img),
  .list-item-button__icon--standard :deep(svg) {
    width: 24px;
    height: 24px;
  }
}
</style>
