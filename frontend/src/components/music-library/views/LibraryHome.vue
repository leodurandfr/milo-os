<template>
  <div class="library-home">
    <!-- Storage spaces — only worth a row when there is a choice to make: with
         one storage space every tab below already shows all of it, and with the
         spaces merged there is nothing to pick. -->
    <ButtonGroup v-if="storageOptions.length > 1" v-model="store.activeLibraryId"
      :options="storageOptions" size="small" mobile-layout="scroll" />

    <!-- Top-level tabs -->
    <ButtonGroup v-model="store.activeTab" :options="tabOptions" mobile-layout="scroll" />

    <!-- The storage space on screen has just been disconnected. It keeps its
         button until the user picks another one — dropping it here would swap
         the view out with no explanation, where holding it lets us say why it
         is empty. -->
    <MessageContent v-if="store.disconnectedStorage" :title="disconnectedTitle"
      :subtitle="t('musicLibrary.storage.disconnectedHint')" />

    <!-- Tab switch: the same swap as AudioSourceLayout's view transition, so
         switching tabs feels as fast as switching views. -->
    <div v-else class="swap-stack"><Transition name="fade-slide">
      <div :key="store.activeTab" class="tab-content">
        <!-- ALBUMS -->
        <template v-if="store.activeTab === 'albums'">
          <div class="swap-stack">
            <Transition name="fade-slide">
              <div v-if="!store.albums.length && !store.albumsError && (store.albumsLoading || !store.albumsLoaded)"
                key="loading" class="albums-grid swap-skeleton">
                <SkeletonAlbumCard v-for="i in 12" :key="`skeleton-${i}`" />
              </div>
              <MessageContent v-else-if="!store.albums.length" key="empty"
                v-bind="emptyState('musicLibrary.emptyLibrary', 'musicLibrary.emptyLibraryHint',
                  store.albumsError, store.albumsLoading)" />
              <div v-else key="loaded">
                <div class="albums-grid">
                  <AlbumCard v-for="album in store.albums" :key="album.id" :album="album"
                    @click="$emit('select-album', album)" />
                </div>
                <MessageContent v-if="store.albumsMoreFailed" :title="t('musicLibrary.moreFailed')"
                  :cta-label="t('musicLibrary.retry')" cta-variant="control" :cta-loading="store.albumsLoading"
                  :cta-click="store.loadMoreAlbums" />
                <div ref="sentinelRef" class="scroll-sentinel"></div>
              </div>
            </Transition>
          </div>
        </template>

        <!-- ARTISTS -->
        <template v-else-if="store.activeTab === 'artists'">
          <div class="swap-stack">
            <Transition name="fade-slide">
              <div v-if="!store.displayedArtistIndex.length && !store.artistsError
                && (store.artistsLoading || !store.artistsLoaded)" key="loading" class="artists-layout swap-skeleton">
                <!-- One letter's bucket, beside the rail's column. -->
                <div class="index-list">
                  <div class="index-bucket">
                    <span class="index-label index-label-skeleton text-mono-medium">
                      <span class="skeleton-text-line shimmer"></span>&#8203;
                    </span>
                    <SkeletonMediaRow v-for="i in 10" :key="`skeleton-${i}`" />
                  </div>
                </div>
                <div class="index-rail-skeleton"></div>
              </div>
              <MessageContent v-else-if="!store.displayedArtistIndex.length" key="empty"
                v-bind="emptyState('musicLibrary.noArtists', '', store.artistsError, store.artistsLoading)" />
              <div v-else key="loaded">
                <div class="artists-layout">
                  <div class="index-list">
                    <div v-for="bucket in store.displayedArtistIndex" :key="bucket.name"
                      :ref="(el) => setBucketRef(bucket.name, el)" class="index-bucket">
                      <p class="index-label text-mono-medium">{{ bucket.name }}</p>
                      <MediaRow v-for="artist in bucket.artist" :key="artist.id" :cover-id="artist.coverArt"
                        :title="artist.name" :subtitle="t('musicLibrary.albumsCount', { count: artist.albumCount || 0 })"
                        @click="$emit('select-artist', artist)" />
                    </div>
                  </div>
                  <ArtistIndexRail v-if="store.artistRailLetters.length" :letters="store.artistRailLetters"
                    @jump="jumpToLetter" />
                </div>
                <div ref="artistsSentinelRef" class="scroll-sentinel"></div>
              </div>
            </Transition>
          </div>
        </template>

        <!-- GENRES -->
        <template v-else-if="store.activeTab === 'genres'">
          <div class="swap-stack">
            <Transition name="fade-slide">
              <div v-if="!store.genres.length && !store.genresError && (store.genresLoading || !store.genresLoaded)"
                key="loading" class="rows-list swap-skeleton">
                <SkeletonGenreRow v-for="i in 10" :key="`skeleton-${i}`" />
              </div>
              <MessageContent v-else-if="!store.genres.length" key="empty"
                v-bind="emptyState('musicLibrary.noGenres', '', store.genresError, store.genresLoading)" />
              <div v-else key="loaded" class="rows-list">
                <div v-for="genre in store.genres" :key="genre.value" v-press class="genre-row"
                  @click="$emit('select-genre', genre)">
                  <span class="genre-name heading-3">{{ genre.value }}</span>
                  <span class="genre-count text-mono-medium">{{ t('musicLibrary.tracksCount', { count: genre.songCount || 0 })
                  }}</span>
                </div>
              </div>
            </Transition>
          </div>
        </template>

        <!-- PLAYLISTS -->
        <template v-else>
          <div class="playlists-actions">
            <span v-if="store.playlistsLoaded" class="playlists-count text-mono-medium">
              {{ t('musicLibrary.playlists.playlistsCount', { count: store.playlists.length }) }}
            </span>
            <Button variant="control" size="small" left-icon="plus" class="playlists-new"
              @click="createOpen = true">
              {{ t('musicLibrary.playlists.newPlaylist') }}
            </Button>
          </div>

          <!-- Counted once read: a read that failed is not "0 tracks". -->
          <MediaRow liked :title="t('musicLibrary.playlists.likedSongs')"
            :subtitle="store.likedSongsLoaded ? t('musicLibrary.tracksCount', { count: store.likedSongsCount }) : ''"
            @click="$emit('select-liked')" />

          <div class="swap-stack">
            <Transition name="fade-slide">
              <div v-if="!store.playlists.length && !store.playlistsError
                && (store.playlistsLoading || !store.playlistsLoaded)" key="loading" class="rows-list swap-skeleton">
                <SkeletonMediaRow v-for="i in 10" :key="`skeleton-${i}`" />
              </div>
              <MessageContent v-else-if="!store.playlists.length" key="empty"
                v-bind="emptyState('musicLibrary.noPlaylists', '', store.playlistsError, store.playlistsLoading)" />
              <div v-else key="loaded" class="rows-list">
                <MediaRow v-for="playlist in store.playlists" :key="playlist.id" :cover-id="playlist.coverArt"
                  :title="playlist.name" :subtitle="t('musicLibrary.tracksCount', { count: playlist.songCount || 0 })"
                  @click="$emit('select-playlist', playlist)" />
              </div>
            </Transition>
          </div>
        </template>
      </div>
    </Transition></div>

    <PlaylistNameModal :is-open="createOpen" :title="t('musicLibrary.playlists.createTitle')"
      :submit-label="t('musicLibrary.playlists.create')" :loading="creating" @close="createOpen = false"
      @submit="handleCreate" />
  </div>
</template>

<script setup>
import { ref, computed, watch, onMounted, nextTick } from 'vue';
import { useI18n } from '@/services/i18n';
import { useMusicLibraryStore } from '@/stores/musicLibraryStore';
import { useInfiniteScroll } from '@/composables/useInfiniteScroll';
import { onPageReturn } from '@/composables/useNavigationStack';
import ButtonGroup from '@/components/ui/ButtonGroup.vue';
import Button from '@/components/ui/Button.vue';
import MessageContent from '@/components/ui/MessageContent.vue';
import AlbumCard from '../cards/AlbumCard.vue';
import MediaRow from '../cards/MediaRow.vue';
import SkeletonAlbumCard from '../cards/SkeletonAlbumCard.vue';
import SkeletonMediaRow from '../cards/SkeletonMediaRow.vue';
import SkeletonGenreRow from '../cards/SkeletonGenreRow.vue';
import PlaylistNameModal from '../PlaylistNameModal.vue';
import ArtistIndexRail from '../ArtistIndexRail.vue';
import { offsetWithin } from '../indexRail';
import { scrollParentOf } from '@/utils/scroll';

defineEmits(['select-album', 'select-artist', 'select-genre', 'select-playlist', 'select-liked']);

const { t } = useI18n();
const store = useMusicLibraryStore();

// New-playlist creation (empty playlist; tracks are added later via the ⋯ menu).
const createOpen = ref(false);
const creating = ref(false);

async function handleCreate(name) {
  if (creating.value) return;
  creating.value = true;
  const created = await store.createPlaylist(name);
  creating.value = false;
  if (created) createOpen.value = false;
}

// Building-state subtitle: the reassuring hint until this storage space has
// tracks, then live progress ("1,234 tracks indexed…"). Shared by every tab's
// empty state during a scan. The count is the space's own — Navidrome's global
// one does not move until the scan ends.
const buildingSubtitle = computed(() =>
  store.activeStorageTrackCount > 0
    ? t('musicLibrary.buildingProgress', { count: store.activeStorageTrackCount })
    : t('musicLibrary.buildingHint')
);

// A tab with nothing in it has six possible reasons, and they are NOT
// interchangeable — the third one used to be rendered as the last one, which
// told a user whose NAS was mounted and full to go connect a NAS:
//   1. no storage carries a library → connect some storage
//   2. the catalog isn't answering  → it is starting, wait
//   3. its read failed otherwise    → say so, offer to try again
//   4. a scan is filling it         → wait, here is the progress
//   5. the index lost its files     → the music is there, re-index it
//   6. there is genuinely nothing   → this tab's own empty message
// (1) and (2) are the source's availability, which this view draws itself
// rather than the status card, so the library stays at hand — and (2) is
// also the tab's own read answered 503, which can land before the state says
// so (the first opening of the library starts Navidrome as the view mounts).
// The list reloads by itself once the catalog answers. (2) has to come before
// the rest: while Navidrome is down every count reads zero and every list is
// empty, so they all look alike and the last one wins by default. A read that
// failed has nothing to show, so it was a skeleton for good before (3).
const rescanning = ref(false);

async function handleRescan() {
  if (rescanning.value) return;
  rescanning.value = true;
  await store.rescan();
  rescanning.value = false;
}

// `error` and `loading` are the tab's own list's (the store's `<list>Error`
// and `<list>Loading`).
function emptyState(titleKey, subtitleKey, error = null, loading = false) {
  if (store.availability === 'no_storage') {
    return {
      icon: 'musicNote',
      title: t('musicLibrary.emptyLibrary'),
      subtitle: t('musicLibrary.emptyLibraryHint'),
    };
  }
  if (store.availability === 'catalog_unavailable' || error === 'starting') {
    return {
      loading: true,
      title: t('musicLibrary.catalogStarting'),
      subtitle: t('musicLibrary.catalogStartingHint'),
    };
  }
  if (error === 'failed') {
    return {
      icon: 'musicNote',
      title: t('musicLibrary.loadFailed'),
      ctaLabel: t('musicLibrary.retry'),
      ctaVariant: 'control',
      ctaLoading: loading,
      // Forced: a list that loaded empty before is `loaded`, and its loader
      // would answer from that cache without asking again.
      ctaClick: () => loadTab(store.activeTab, { force: true }),
    };
  }
  if (store.isScanning) {
    return {
      loading: true,
      title: t('musicLibrary.building'),
      subtitle: buildingSubtitle.value,
    };
  }
  if (store.unindexedStorage) {
    return {
      title: t('musicLibrary.storage.notIndexed', { name: store.unindexedStorage.name }),
      subtitle: t('musicLibrary.storage.notIndexedHint'),
      ctaLabel: t('musicLibrary.storage.reindex'),
      ctaLoading: rescanning.value,
      ctaClick: handleRescan,
    };
  }
  return { icon: 'musicNote', title: t(titleKey), subtitle: subtitleKey ? t(subtitleKey) : '' };
}

const disconnectedTitle = computed(() =>
  store.disconnectedStorage?.kind === 'usb'
    ? t('musicLibrary.storage.usbDisconnected')
    : t('musicLibrary.storage.shareDisconnected', {
      name: store.disconnectedStorage?.name || '',
    })
);

// One button per browsable storage space, labelled with the name the user gave
// it (a USB key) or the share's name. Nothing to pick when the spaces are
// merged. The space that has just been disconnected keeps its button while it
// is the selected one, so the message above has something to belong to.
const storageOptions = computed(() => {
  if (!store.separateStorages) return [];
  const options = store.browsableStorages.map((storage) => ({
    label: storage.name,
    value: storage.library_id,
  }));
  const gone = store.disconnectedStorage;
  if (gone) options.push({ label: gone.name, value: gone.library_id });
  return options;
});

const tabOptions = computed(() => [
  { label: t('musicLibrary.tabs.albums'), value: 'albums' },
  { label: t('musicLibrary.tabs.artists'), value: 'artists' },
  { label: t('musicLibrary.tabs.genres'), value: 'genres' },
  { label: t('musicLibrary.tabs.playlists'), value: 'playlists' },
]);

// Load the active tab's data lazily; each loader is idempotent (guarded by its
// own loaded flag) unless `force` is passed.
function loadTab(tab, options = {}) {
  if (tab === 'albums') store.loadAlbums(options);
  else if (tab === 'artists') store.loadArtists(options);
  else if (tab === 'genres') store.loadGenres(options);
  else {
    store.loadPlaylists(options);
    store.loadLikedSongs(options);
  }
}

watch(() => store.activeTab, (tab) => loadTab(tab));

// A-Z rail. The bucket elements are held by name so a jump can scroll to one
// without querying the DOM, and the window is widened THROUGH the target first
// — the letter's rows do not exist until it is. A drag has several jumps in
// flight at once, so the last one asked for is the one that gets to scroll.
const bucketEls = new Map();
let jumpSeq = 0;

function setBucketRef(name, el) {
  if (el) bucketEls.set(name, el);
  else bucketEls.delete(name);
}

async function jumpToLetter(letter) {
  const seq = (jumpSeq += 1);
  store.renderArtistsThrough(letter);
  await nextTick();
  if (seq !== jumpSeq) return;
  const bucket = bucketEls.get(letter);
  const scroller = scrollParentOf(bucket);
  if (!scroller) return;
  // scroll-margin-top is the CSS property for exactly this, so the gap the
  // letter lands with is a design token in the stylesheet rather than a number
  // here — it is only applied by hand because the scroll is.
  const margin = parseFloat(getComputedStyle(bucket).scrollMarginTop) || 0;
  scroller.scrollTop = Math.max(0, offsetWithin(bucket, scroller) - margin);
}

// Infinite scroll for the albums grid.
const { sentinelRef, recheck: recheckAlbums } = useInfiniteScroll({
  onLoadMore: () => store.loadMoreAlbums(),
  canLoadMore: computed(() => store.activeTab === 'albums' && store.albumsHasMore && !store.albumsMoreFailed),
  isLoading: computed(() => store.albumsLoading),
});
// The end reached while the grid was being read again: the observer reports
// nothing more, and the grid would stop there as if it were whole.
watch(() => store.albumsLoading, (loading) => { if (!loading) recheckAlbums(); }, { flush: 'post' });

// Same sentinel for the artists index — but nothing is fetched here (the whole
// index arrived in one call), it only widens the store's render window, so
// there is no loading flag to gate on.
const { sentinelRef: artistsSentinelRef } = useInfiniteScroll({
  onLoadMore: () => store.renderMoreArtists(),
  canLoadMore: computed(() => store.activeTab === 'artists' && store.artistsHasMore),
});

onMounted(async () => {
  // Storage spaces before the first catalog call: every one of them is scoped
  // to a library, so loading a tab first would fetch the wrong (unscoped) list
  // and immediately throw it away when the selection lands. The same response
  // carries the scan flag that backs the "building library…" empty state; every
  // later change arrives on the storages_changed push.
  await store.loadStorages();
  loadTab(store.activeTab);
  // Opening the browser is the moment freshness matters, and the only one the
  // frontend can see: the backend already scans when the source *starts*, which
  // misses coming back to this view while it was already running — the case of
  // music dropped on the NAS from another machine. Nothing is awaited: the scan
  // is asynchronous on Navidrome's side and the lists refresh themselves when
  // the scan flag drops, so it must not delay the first paint.
  //
  // Not while the catalog is still starting: there is nothing to refresh yet,
  // and asking is a request answered 503 for no one's benefit (the audio state
  // says so before this view mounts). The opportunity is not lost — the backend
  // asks for the scan it owed the moment Navidrome answers again.
  if (store.catalogReady) store.rescan();
});

// Back from a page above, which is not opening the browser: no rescan, only the
// tab's list again if something invalidated it meanwhile (a no-op from the cache).
onPageReturn(() => loadTab(store.activeTab));
</script>

<style scoped>
.library-home {
  display: flex;
  flex-direction: column;
  gap: var(--space-05);
}

/* Holds each tab's stacked content (grid / lists / actions) and is the element
   the fade-slide transition swaps on tab change. */
.tab-content {
  display: flex;
  flex-direction: column;
  gap: var(--space-05);
  width: 100%;
}

/* Same column count and column gap as the radio favorites grid, so an album
   cover and a station logo are the same size on the same screen. Rows keep the
   wider gap: the card carries two lines of text under the cover. */
.albums-grid {
  display: grid;
  grid-template-columns: repeat(var(--card-grid-columns), minmax(0, 1fr));
  row-gap: var(--space-05);
  column-gap: var(--space-03);
}

.scroll-sentinel {
  height: 1px;
}

/* The rail sits beside the list rather than over it: a 32px gutter costs less
   than rows whose titles run under a floating strip. */
.artists-layout {
  display: flex;
  align-items: flex-start;
  gap: var(--space-03);
}

.index-list {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: var(--space-05);
}

.index-bucket {
  display: flex;
  flex-direction: column;
  gap: var(--space-02);
  /* The gap a letter jumped to from the rail lands with, instead of flush
     against the top edge (read back by jumpToLetter). The scrollport runs to
     the very top of the screen under viewport-fit=cover, so the inset is added
     rather than max()'d: the letter clears the status bar and THEN gets its
     gap, where a max() would park it against the iPhone's clock. Zero on every
     screen that has no inset. The kiosk's bezel hides a strip of its own,
     added the same way. */
  scroll-margin-top: calc(var(--space-06) + env(safe-area-inset-top, 0px) + var(--screen-inset));
}

.index-label {
  margin: 0;
  color: var(--color-text-secondary);
  padding-left: var(--space-02);
}

.index-label-skeleton {
  display: flex;
  align-items: center;
}

.index-label-skeleton .skeleton-text-line {
  width: var(--space-04);
}

/* ArtistIndexRail's column, so the rows are as wide as the bucket's. */
.index-rail-skeleton {
  flex-shrink: 0;
  width: var(--space-06);
}

.rows-list {
  display: flex;
  flex-direction: column;
  gap: var(--space-02);
}

.playlists-actions {
  display: flex;
  flex-direction: row;
  align-items: center;
  gap: var(--space-03);
}

.playlists-count {
  color: var(--color-text-secondary);
}

.playlists-new {
  margin-left: auto;
}

.genre-row {
  display: flex;
  flex-direction: row;
  align-items: baseline;
  justify-content: space-between;
  gap: var(--space-03);
  padding: var(--space-03) var(--space-04);
  border-radius: var(--radius-04);
  background: var(--color-surface-glass);
  cursor: pointer;
  min-width: 0;
}

.genre-name {
  color: var(--color-text);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  min-width: 0;
}

.genre-count {
  flex-shrink: 0;
  color: var(--color-text-secondary);
}

</style>
