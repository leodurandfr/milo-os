<!-- frontend/src/components/setup/AudioStep.vue -->
<template>
  <div class="audio-step">
    <!-- What the grayed Continue waits for, until a card is picked -->
    <p v-if="showHint && !modelValue" class="text-body-small audio-step__hint">{{ t('setup.audio.continueHint') }}</p>

    <!-- Grouped audio cards by category -->
    <div v-for="group in groupedCards" :key="group.category" class="audio-step__group">
      <span class="text-mono-medium audio-step__category">
        {{ categoryLabel(group.category) }}
      </span>
      <div class="audio-step__list">
        <ListItemButton
          v-for="card in group.cards"
          :key="card.value"
          :title="card.label"
          action="radio"
          :model-value="modelValue === card.value"
          @click="emit('update:modelValue', card.value)"
        />
        <!-- Volume management toggle (last item in DACs list), live once a DAC is picked -->
        <ListItemButton
          v-if="group.category === 'dac'"
          class="audio-step__volume-control"
          :title="t('setup.audio.volumeManagement')"
          action="toggle"
          :disabled="!isDacSelected"
          :model-value="isDacSelected && volumeControl"
          @click="emit('update:volumeControl', !volumeControl)"
        />
      </div>
    </div>
  </div>
</template>

<script setup>
import { computed } from 'vue';
import { useI18n } from '@/services/i18n';
import ListItemButton from '@/components/ui/ListItemButton.vue';

const { t } = useI18n();

const props = defineProps({
  modelValue: {
    type: String,
    default: null,
  },
  volumeControl: {
    type: Boolean,
    default: true,
  },
  audioCards: {
    type: Array,
    default: () => [],
  },
  // The hint names the wizard's Continue; a screen with another button hides it.
  showHint: {
    type: Boolean,
    default: true,
  },
});

const emit = defineEmits(['update:modelValue', 'update:volumeControl']);

const isDacSelected = computed(() => {
  const card = props.audioCards.find(c => c.value === props.modelValue);
  return card?.category === 'dac';
});

const categoryLabelMap = {
  amplifier: 'setup.audio.amplifiers',
  dac: 'setup.audio.dacs',
};

function categoryLabel(category) {
  return t(categoryLabelMap[category]);
}

const groupedCards = computed(() =>
  Object.keys(categoryLabelMap)
    .map(category => ({ category, cards: props.audioCards.filter(card => card.category === category) }))
    .filter(group => group.cards.length)
);
</script>

<style scoped>
/* Used by the setup wizard and by a new speaker's setup
   (ConfigureSystem.vue): one layout, so the two cannot drift. */
.audio-step {
  display: flex;
  flex-direction: column;
  gap: var(--space-04);
}

/* A label close to its cards; groups are spaced by .audio-step's gap. */
.audio-step__group {
  display: flex;
  flex-direction: column;
  gap: var(--space-02);
}

.audio-step__category {
  color: var(--color-text-secondary);
}

/* One column in the wizard's narrow card and on a phone, two in Settings. */
.audio-step__list {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(min(100%, 280px), 1fr));
  gap: var(--space-01);
}

/* The toggle spans the row below the DAC cards, and reads as a setting of the
   chosen DAC rather than one more card: no fill, only the hairline, set apart. */
.audio-step__list .audio-step__volume-control {
  grid-column: 1 / -1;
  margin-top: var(--space-02);
  background: transparent;
}

.audio-step__hint {
  color: var(--color-text-secondary);
}
</style>
