<template>
  <div class="queue-view">
    <div class="swap-stack">
      <Transition name="fade-slide">
        <MessageContent v-if="loading" key="loading" loading />

        <MessageContent
          v-else-if="episodes.length === 0 && failed"
          key="failed"
          icon="podcast"
          :title="t('podcasts.queueFailed')"
          :cta-label="t('podcasts.retry')"
          cta-variant="control"
          :cta-click="loadQueue"
        />

        <MessageContent
          v-else-if="episodes.length === 0"
          key="empty"
          icon="podcast"
          :title="t('podcasts.noEpisodesInQueue')"
          :subtitle="t('podcasts.noEpisodesInQueueHint')"
        />

        <div v-else key="loaded" class="episodes-list">
          <div v-for="episode in episodes" :key="episode.episode_uuid" class="queue-item">
            <EpisodeCard
              :episode="formatQueueEpisode(episode)"
              :show-complete-button="true"
              @select="$emit('select-episode', episode.episode_uuid)"
              @play="$emit('play-episode', formatQueueEpisode(episode))"
              @complete="markComplete(episode.episode_uuid)"
              @select-podcast="(podcast) => $emit('select-podcast', podcast)"
            />
          </div>
        </div>
      </Transition>
    </div>
  </div>
</template>

<script setup>
import { ref, onMounted } from 'vue'
import { usePodcastStore } from '@/stores/podcastStore'
import { useI18n } from '@/services/i18n'
import { apiCall } from '@/services/apiCall'
import { useAsyncData } from '@/composables/useAsyncData'
import { onPageReturn } from '@/composables/useNavigationStack'
import EpisodeCard from './EpisodeCard.vue'
import MessageContent from '@/components/ui/MessageContent.vue'

const { t } = useI18n()
const emit = defineEmits(['select-episode', 'play-episode', 'select-podcast'])
const podcastStore = usePodcastStore()

const episodes = ref([])
// The last read failed: an empty list is then not an empty queue.
const failed = ref(false)

function formatQueueEpisode(queueItem) {
  return {
    uuid: queueItem.episode_uuid,
    name: queueItem.episode_name,
    image_url: queueItem.image_url,
    duration: queueItem.duration,
    podcast: {
      uuid: queueItem.podcast_uuid,
      name: queueItem.podcast_name
    },
    playback_progress: {
      position: queueItem.position,
      duration: queueItem.duration,
      completed: queueItem.completed
    }
  }
}

// The latest read wins: a return reads the queue again, and an older answer
// landing last would bring back an episode marked complete since.
let lastRequest = 0

async function fetchQueue() {
  const request = ++lastRequest
  const result = await apiCall.get('/api/podcast/queue', {
    category: 'podcast',
    message: 'Error loading queue',
  })
  if (request !== lastRequest) return
  failed.value = !result.ok
  if (result.ok) {
    episodes.value = result.data.episodes || []
    podcastStore.enrichEpisodesWithProgress(episodes.value.map(formatQueueEpisode))
  }
}

const { loading, execute: loadQueue } = useAsyncData(fetchQueue)

async function markComplete(episodeUuid) {
  const result = await apiCall.post(`/api/podcast/queue/${episodeUuid}/complete`, null, {
    category: 'podcast',
    message: 'Error marking episode complete',
  })
  if (result.ok) {
    episodes.value = episodes.value.filter(e => e.episode_uuid !== episodeUuid)
  }
}

onMounted(loadQueue)
// Back from an episode: the queue may have moved (one finished, one added), and
// the list on screen stays up while it is read again.
onPageReturn(fetchQueue)
</script>

<style scoped>
.queue-view {
  display: flex;
  flex-direction: column;
  gap: var(--space-04);
}

.episodes-list {
  display: flex;
  flex-direction: column;
  gap: var(--space-02);
}

.queue-item {
  display: flex;
  flex-direction: column;
  gap: var(--space-02);
}
</style>
