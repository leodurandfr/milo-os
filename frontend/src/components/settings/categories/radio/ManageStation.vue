<template>
  <div class="manage-station-view">
    <!-- Restore/Delete confirm drawer (mirrors the home power-menu pattern,
         lives inside view-content like power-menu does). The outer region is
         always rendered so the close animation plays when the user navigates
         away with the drawer open. -->
    <div class="station-action-menu-region"
      :class="{ 'station-action-menu-region--open': showActionMenu && actionIcon }">
      <div class="station-action-menu-items">
        <ListItemButton v-if="actionIcon" :title="actionTitle" variant="glass" @click="confirmAction">
          <template #icon>
            <SvgIcon :name="actionIcon" :size="40" />
          </template>
        </ListItemButton>
      </div>
    </div>

  <SectionCard>
    <form @submit.prevent="handleFormSubmit" class="station-form">
      <!-- Station Name and Image Section (horizontal on desktop, stacked on mobile) -->
      <div class="station-header-row">
        <SettingItem :label="`${t('radio.manageStation.name')} *`">
          <InputText v-model="formData.name" type="text" :placeholder="t('radio.manageStation.namePlaceholder')" />
        </SettingItem>

        <div class="image-upload-group">
          <SettingItem :label="t('radio.manageStation.image')" class="image-upload-field">
            <Button variant="tinted" size="medium" class="full-width-btn" @click="$refs.fileInput.click()">
              {{ t('radio.manageStation.chooseImage') }}
            </Button>
          </SettingItem>
          <input ref="fileInput" type="file" accept="image/jpeg,image/png,image/webp,image/gif"
            @change="handleFileSelect" class="file-input" />

          <LazyImage
            :src="imagePreview || getFaviconUrl(currentImageUrl)"
            :fallback-name="formData.name || 'Radio'"
            :alt="t('radio.manageStation.image')"
            class="favicon-img"
          />
        </div>
      </div>

      <SettingItem :label="`${t('radio.manageStation.url')} *`">
        <InputText v-model="formData.url" type="url"
          :placeholder="t('radio.manageStation.urlPlaceholder')" />
      </SettingItem>

      <!-- Country + Genre (horizontal on desktop, stacked on mobile) -->
      <div class="form-row">
        <SettingItem :label="t('radio.manageStation.country')">
          <Dropdown v-model="countryCode" :options="countryOptions" :placeholder="t('radio.manageStation.selectCountry')" />
        </SettingItem>

        <SettingItem :label="t('radio.manageStation.genre')">
          <InputText v-model="formData.genre" type="text"
            :placeholder="t('radio.manageStation.genrePlaceholder')" />
        </SettingItem>
      </div>

      <!-- Codec + Bitrate (horizontal on desktop, stacked on mobile) -->
      <div class="form-row">
        <SettingItem :label="t('radio.manageStation.codec')">
          <InputText v-model="formData.codec" type="text"
            :placeholder="t('radio.manageStation.codecPlaceholder')" />
        </SettingItem>

        <SettingItem :label="t('radio.manageStation.bitrate')">
          <InputText v-model="formData.bitrate" type="number"
            :placeholder="t('radio.manageStation.bitratePlaceholder')" />
        </SettingItem>
      </div>

      <!-- Shazam per-station toggle -->
      <ListItemButton
        class="shazam-toggle"
        :title="t('radio.manageStation.shazamEnabled')"
        action="toggle"
        :model-value="formData.shazam_enabled"
        :disabled="!globalShazamEnabled"
        @update:model-value="handleShazamToggle"
      />

      <!-- An image the form refuses before anything is sent -->
      <NoticeBox v-if="errorMessage">{{ errorMessage }}</NoticeBox>
      <!-- What the server refused: the save or the creation, or the Restore
           or Delete confirmed in the drawer above (run by the settings modal) -->
      <NoticeBox v-if="saveRefusal !== null" :detail="saveRefusal">
        {{ isEditMode ? t('settings.writeRefused') : t('radio.manageStation.addFailed') }}
      </NoticeBox>
      <NoticeBox v-if="imageRefusal !== null" :detail="imageRefusal">{{ t('settings.writeRefused') }}</NoticeBox>
      <NoticeBox v-if="actionRefusal !== null" :detail="actionRefusal">{{ t('settings.actionFailed') }}</NoticeBox>

      <!-- Add mode: explicit "Create station" button. Edit mode auto-saves via watchers. -->
      <Button v-if="!isEditMode" variant="brand" size="medium" class="create-btn" type="submit"
        :disabled="isSubmitting || !formData.name || !formData.url">
        {{ submitButtonText }}
      </Button>
    </form>
  </SectionCard>
  </div>
</template>

<script setup>
import { ref, reactive, onMounted, watch, computed, nextTick } from 'vue';
import { useDebouncedAutosave } from '@/composables/useDebouncedAutosave';
import { useI18n } from '@/services/i18n';
import { logger } from '@/services/logger';
import { useRadioStore } from '@/stores/radioStore';
import { useSettingsStore } from '@/stores/settingsStore';
import { countryOptions as createCountryOptions, pendingCountryOptions } from '@/constants/countries';
import Button from '@/components/ui/Button.vue';
import Dropdown from '@/components/ui/Dropdown.vue';
import InputText from '@/components/ui/InputText.vue';
import ListItemButton from '@/components/ui/ListItemButton.vue';
import SvgIcon from '@/components/ui/SvgIcon.vue';
import LazyImage from '@/components/ui/LazyImage.vue';
import { getFaviconUrl } from '@/utils/faviconUrl';
import SectionCard from '@/components/ui/SectionCard.vue';
import SettingItem from '@/components/settings/SettingItem.vue';
import NoticeBox from '@/components/ui/NoticeBox.vue';

const props = defineProps({
  mode: {
    type: String,
    default: 'add',
    validator: v => ['add', 'edit'].includes(v)
  },
  station: {
    type: Object,
    default: null
  },
  showActionMenu: {
    type: Boolean,
    default: false
  },
  // The server's detail when the drawer's Restore or Delete was refused.
  actionRefusal: {
    type: String,
    default: null
  }
});

// `success` is the add mode's alone: an edit saves itself (autosave) and stays.
const emit = defineEmits(['success', 'confirm-action']);

// Icon for the Restore/Delete confirm drawer. Mirrors the IconButton in the
// parent's NavigationHeader actions slot.
const actionIcon = computed(() => {
  if (!props.station) return null;
  if (props.station._canRestore) return 'arrowCounterClockwise';
  if (props.station._canDelete) return 'trash';
  return null;
});

const actionTitle = computed(() =>
  actionIcon.value === 'arrowCounterClockwise'
    ? t('radio.manageStation.confirmRestore')
    : t('radio.manageStation.confirmDelete')
);

// A restore or delete supersedes the pending edit: flushed on unmount, it would
// undo the restore or write to a deleted station.
function confirmAction() {
  autosave.cancel();
  pendingSave.value = false;
  emit('confirm-action');
}

const { t, getCurrentLanguage, formatUnit } = useI18n();
const radioStore = useRadioStore();
const settingsStore = useSettingsStore();

// Per-station toggle is meaningless when global track recognition is OFF.
// We keep it visible (disabled) so users discover the feature and the value
// is persisted in advance.
const globalShazamEnabled = computed(() => settingsStore.radioSettings.shazam_enabled);

const fileInput = ref(null);
const selectedFile = ref(null);
const imagePreview = ref(null);
const currentImageUrl = ref('');
const isSubmitting = ref(false);
const errorMessage = ref('');
const saveRefusal = ref(null);
// Its own ref: it outlives the saves that follow, up to the next image picked.
const imageRefusal = ref(null);

const formData = reactive({
  name: '',
  url: '',
  countrycode: '',
  genre: '',
  codec: '',
  bitrate: '',
  shazam_enabled: true
});

// Resolve the ISO-3166-1 alpha-2 code to the RadioBrowser country name so the
// `country` field stays consistent with stations coming from the API.
function countryNameForIso(iso) {
  if (!iso) return '';
  const match = radioStore.countries.find(c => (c.iso_3166_1 || '').toUpperCase() === iso.toUpperCase());
  return match?.name || '';
}

const isEditMode = computed(() => props.mode === 'edit');

const submitButtonText = computed(() => {
  if (isSubmitting.value) return t('radio.manageStation.adding');
  return t('radio.manageStation.createStation');
});

// === Country options ===

// The radio search's own list, loaded once through the store.
const countryOptions = computed(() => {
  if (radioStore.countriesStatus !== 'loaded') {
    return pendingCountryOptions(radioStore.countriesStatus, {
      loading: t('audioSources.radioSource.loadingCountries'),
      unavailable: t('audioSources.radioSource.countriesUnavailable'),
      retry: t('audioSources.radioSource.retry')
    });
  }
  const translatedOptions = createCountryOptions(getCurrentLanguage(), radioStore.countries, '');
  // Bind to ISO so the country name and the translation stay in sync regardless
  // of UI language (Intl.DisplayNames translates from ISO at render time).
  return translatedOptions.slice(1).map(opt => ({ label: opt.label, value: opt.iso }));
});

// The country the form holds. The line offered after the list failed to load
// asks for it again and is never a country (the store decides).
const countryCode = computed({
  get: () => formData.countrycode,
  set: (value) => { formData.countrycode = radioStore.pickCountry(value, formData.countrycode); }
});

// === Form initialization ===

function initializeForm() {
  selectedFile.value = null;
  imagePreview.value = null;
  imageRefusal.value = null;
  currentImageUrl.value = '';

  if (props.station && isEditMode.value) {
    formData.name = props.station.name || '';
    formData.url = props.station.url || '';
    formData.countrycode = (props.station.countrycode || '').toUpperCase();
    formData.genre = props.station.genre || '';
    formData.codec = props.station.codec || '';
    formData.bitrate = String(props.station.bitrate || '');
    formData.shazam_enabled = props.station.shazam_enabled !== false;

    if (props.station.favicon) {
      currentImageUrl.value = props.station.favicon;
    }
  } else {
    formData.name = '';
    formData.url = '';
    formData.countrycode = '';
    formData.genre = '';
    formData.codec = '';
    formData.bitrate = '';
    formData.shazam_enabled = true;
  }
}

// === Auto-save (edit mode) ===

// Flag that gates auto-save: true once the form is populated from props.station.
// Prevents the initial population from firing a no-op save.
const isInitialized = ref(false);
const isSaving = ref(false);
const pendingSave = ref(false);
const SAVE_DEBOUNCE_MS = 500;
const autosave = useDebouncedAutosave(saveEdit, SAVE_DEBOUNCE_MS);

function triggerSave({ instant = false } = {}) {
  if (!isEditMode.value || !isInitialized.value) return;
  if (instant) {
    autosave.flush();
  } else {
    autosave.trigger();
  }
}

async function saveEdit() {
  if (!props.station) return;
  // Validation guard: skip save when required fields are empty.
  // The user sees no save happens; typing valid content resumes auto-save.
  if (!formData.name.trim() || !formData.url.trim()) return;

  if (isSaving.value) {
    pendingSave.value = true;
    return;
  }
  isSaving.value = true;
  saveRefusal.value = null;

  try {
    const image = selectedFile.value;
    // A failure sets saveRefusal.
    const { imageRefusal: refused, favicon } = await radioStore.saveStation({
      station_id: props.station.id,
      name: formData.name.trim(),
      url: formData.url.trim(),
      country: countryNameForIso(formData.countrycode),
      countrycode: formData.countrycode,
      genre: formData.genre,
      codec: formData.codec,
      bitrate: parseInt(formData.bitrate, 10) || 0,
      remove_image: 'false',
      shazam_enabled: formData.shazam_enabled.toString(),
    }, image, { errorRef: saveRefusal });

    // The image is settled, uploaded or refused: the preview gives way to the
    // server's, and the next saves do not send it again. Not one picked since.
    if ((favicon || refused !== null) && selectedFile.value === image) {
      if (favicon) currentImageUrl.value = favicon;
      imageRefusal.value = refused;
      selectedFile.value = null;
      imagePreview.value = null;
    }
  } finally {
    isSaving.value = false;
    if (pendingSave.value) {
      pendingSave.value = false;
      // Re-fire with latest state — covers changes that arrived during the in-flight save.
      saveEdit();
    }
  }
}

// Text inputs: debounced 500ms after last keystroke
watch([
  () => formData.name,
  () => formData.url,
  () => formData.genre,
  () => formData.codec,
  () => formData.bitrate,
], () => triggerSave());

// Toggle / dropdown / file: instant
watch([
  () => formData.countrycode,
  () => formData.shazam_enabled,
], () => triggerSave({ instant: true }));

function handleShazamToggle(value) {
  formData.shazam_enabled = value;
}

// === Watchers ===

watch(() => props.station, async () => {
  isInitialized.value = false;
  initializeForm();
  // Wait until form watchers have observed the initial values without firing.
  await nextTick();
  isInitialized.value = true;
}, { immediate: true });

onMounted(() => {
  radioStore.loadCountries();
});

// === File selection ===

function handleFileSelect(event) {
  const file = event.target.files[0];
  if (!file) return;

  const validTypes = ['image/jpeg', 'image/png', 'image/webp', 'image/gif'];
  if (!validTypes.includes(file.type)) {
    errorMessage.value = t('radio.manageStation.invalidImageFormat');
    return;
  }

  const maxSize = 5 * 1024 * 1024;
  if (file.size > maxSize) {
    errorMessage.value = t('radio.manageStation.imageTooLarge', { size: formatUnit(5, 'MB') });
    return;
  }

  selectedFile.value = file;
  errorMessage.value = '';
  imageRefusal.value = null;

  const reader = new FileReader();
  reader.onload = (e) => {
    imagePreview.value = e.target.result;
  };
  reader.readAsDataURL(file);

  // File pick is an explicit user action — flush the save without debouncing.
  triggerSave({ instant: true });
}

// === Form submit ===
// Edit mode: Enter inside an input force-flushes the pending debounced save.
// Add mode: Enter or click on the "Create station" button creates the station.

async function handleFormSubmit() {
  if (isEditMode.value) {
    if (autosave.isPending()) await autosave.flush();
    return;
  }
  await handleAddSubmit();
}

async function handleAddSubmit() {
  if (isSubmitting.value) return;
  if (!formData.name.trim() || !formData.url.trim()) return;

  saveRefusal.value = null;
  isSubmitting.value = true;

  try {
    const stationData = {
      name: formData.name.trim(),
      url: formData.url.trim(),
      country: countryNameForIso(formData.countrycode),
      countrycode: formData.countrycode,
      genre: formData.genre,
      bitrate: parseInt(formData.bitrate, 10) || 0,
      codec: formData.codec,
      image: selectedFile.value,
      shazam_enabled: formData.shazam_enabled
    };

    // A refusal sets saveRefusal: the store answers with a verdict, never a throw.
    const result = await radioStore.addCustomStation(stationData, { errorRef: saveRefusal });

    if (result.success) {
      logger.info('radio', 'Station added successfully', result.station);
      emit('success', result.station);
    }
  } finally {
    isSubmitting.value = false;
  }
}
</script>

<style scoped>
/* Override the default view-content gap (--space-02) so the closed drawer
 * doesn't add phantom space between header and form. Mirrors the .home-view
 * trick that lets the power-menu collapse without contributing layout space.
 * The chained selector has higher specificity than the parent's .view-content
 * rule so the override wins regardless of stylesheet load order. */
.view-content.manage-station-view {
  gap: 0;
}

/* Restore/Delete confirm drawer — same animation as the home power-menu. */
.station-action-menu-region {
  max-height: 0;
  overflow: visible;
  transition: max-height var(--transition-fast);
}

.station-action-menu-region--open {
  max-height: 70px;
}

.station-action-menu-items {
  opacity: 0;
  transform: translateY(-100%);
  transition: opacity var(--transition-medium), transform var(--transition-medium);
}

.station-action-menu-region--open .station-action-menu-items {
  opacity: 1;
  transform: translateY(0);
  padding-bottom: var(--space-02);
}

.station-form {
  display: flex;
  flex-direction: column;
  gap: var(--space-04);
}

.shazam-toggle {
  margin-top: var(--space-04);
  margin-bottom: var(--space-02);
}

.form-row {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: var(--space-03);
}

/* Name + Image side-by-side on desktop. */
.station-header-row {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: var(--space-03);
  align-items: start;
}

.image-upload-group {
  display: grid;
  grid-template-columns: 1fr auto;
  gap: var(--space-03);
}

.full-width-btn {
  width: 100%;
}

/* Square, as tall as the image field beside it: a grid row is sized by the
 * field first, then the image takes that height and derives its width. */
.favicon-img {
  height: 100%;
  aspect-ratio: 1;
  border-radius: var(--radius-03);
  background: var(--color-inset);
}

.file-input {
  display: none;
}

.create-btn {
  margin-top: var(--space-02);
}

/* Mobile: stack all paired rows vertically for readability */
@media (max-aspect-ratio: 4/3) and (max-width: 1023px) {
  .form-row,
  .station-header-row {
    grid-template-columns: 1fr;
  }
}
</style>
