// frontend/src/composables/useOverlayOpen.js
// Whether something is laid over the source: a Modal (anyModalOpen, the
// volume panel included) or Lyrics, a full-screen slot rather than a modal.
// The Dock steps aside for it, and the source's views step back under it
// (AudioSourceLayout, AudioPlayerFull): one answer, so they cannot disagree
// about what counts as an overlay.
import { computed } from 'vue';
import { anyModalOpen } from '@/composables/useModalPresence';
import { useLyricsStore } from '@/stores/lyricsStore';

/** @returns {import('vue').ComputedRef<boolean>} true while a Modal or Lyrics is open */
export function useOverlayOpen() {
  const lyricsStore = useLyricsStore();
  return computed(() => anyModalOpen.value || lyricsStore.isOpen);
}
