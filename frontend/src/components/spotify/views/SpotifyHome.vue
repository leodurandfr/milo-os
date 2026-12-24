<template>
  <div class="spotify-home">
    <div class="swap-stack">
      <Transition name="fade-slide">
        <!-- Reloaded by itself once a sign-in in progress completes (the watch
             below); a 409 with no sign-in under way — the daemon timing out, a
             session rebuilt past its wait — has nothing coming, so it has the
             button, as the search has. -->
        <MessageContent v-if="!home && (store.signingIn || store.homeError === 'not_signed_in')"
          key="signing-in" loading :title="t('spotify.signingIn')"
          :cta-label="store.signingIn ? '' : t('spotify.retry')" cta-variant="control"
          :cta-loading="store.homeLoading" :cta-click="() => store.loadHome({ force: true })" />

        <!-- A kept home stays through a refresh behind it that failed. -->
        <MessageContent v-else-if="!home && store.homeError === 'unavailable'" key="error" icon="spotify"
          :title="t('spotify.libraryUnavailable')"
          :cta-label="t('spotify.retry')" cta-variant="control"
          :cta-click="() => store.loadHome({ force: true })" />

        <div v-else-if="!home" key="loading" class="sections swap-skeleton">
          <section class="section">
            <div class="shortcuts-grid">
              <div v-for="i in 8" :key="`shortcut-${i}`" class="shortcut-skeleton shimmer" />
            </div>
          </section>
          <!-- Two shelves: one leaves the lower half of a phone in portrait empty. -->
          <section v-for="i in 2" :key="`shelf-${i}`" class="section">
            <span class="section-skeleton-line heading-2">
              <span class="skeleton-text-line section-skeleton-title shimmer"></span>&#8203;
            </span>
            <SpotifyShelfRow :items="[]" :placeholders="columns" />
          </section>
        </div>

        <div v-else key="loaded" class="sections">
          <section class="section">
            <div class="shortcuts-grid">
              <SpotifyShortcutTile v-for="item in shortcuts" :key="item.uri"
                :liked="item.kind === 'liked'"
                :title="item.kind === 'liked' ? t('spotify.likedSongs') : item.name || t('spotify.untitledPlaylist')"
                :image="item.image || ''" @click="$emit('select', item)" />
            </div>
          </section>

          <!-- Spotify's own shelves, in its order and under its titles, then
               the account's library: its saved albums and followed artists as
               shelves, its playlists as grids. Mounted a few sections at a
               time, the next ones as the page scrolls toward them. -->
          <section v-for="section in visibleSections" :key="section.id" class="section">
            <template v-if="section.kind === 'shelf'">
              <SpotifySectionTitle :title="section.shelf.artist?.name || section.shelf.title || ''"
                :overline="section.shelf.overline || ''" :image="section.shelf.artist?.image || ''"
                :linked="section.shelf.items.length >= columns" @open="$emit('show-section', section.shelf)" />
              <SpotifyShelfRow :items="section.shelf.items" @select="$emit('select', $event)" />
            </template>
            <template v-else-if="section.kind === 'library'">
              <SpotifySectionTitle :title="section.shelf.title" :overline="t('spotify.libraryOverline')" library
                :linked="section.shelf.items.length >= columns" @open="$emit('show-section', section.shelf)" />
              <SpotifyShelfRow :items="section.shelf.items.slice(0, SHELF_ITEMS)" @select="$emit('select', $event)" />
            </template>
            <template v-else>
              <SpotifySectionTitle :title="section.title" :overline="t('spotify.libraryOverline')" library />
              <SpotifyPlaylistGrid :items="section.items" :state-key="`rows:${section.key}`"
                @select="$emit('select', { ...$event, kind: 'playlist' })" />
            </template>
          </section>
          <div v-if="hasMoreSections" ref="sentinelRef" aria-hidden="true" />
        </div>
      </Transition>
    </div>
  </div>
</template>

<script setup>
import { computed, watch } from 'vue';
import { useI18n } from '@/services/i18n';
import { useSpotifyStore } from '@/stores/spotifyStore';
import { useCardGridColumns } from '@/composables/useCardGridColumns';
import { useRenderWindow } from '@/composables/useRenderWindow';
import MessageContent from '@/components/ui/MessageContent.vue';
import SpotifyShelfRow from '../SpotifyShelfRow.vue';
import SpotifySectionTitle from '../SpotifySectionTitle.vue';
import SpotifyPlaylistGrid from '../SpotifyPlaylistGrid.vue';
import SpotifyShortcutTile from '../cards/SpotifyShortcutTile.vue';

// A card or a tile, with the kind of page it opens: playlist, album, artist or
// liked; `show-section`: a shelf whose row shows less than it holds, to open whole.
defineEmits(['select', 'show-section']);

const { t } = useI18n();
const store = useSpotifyStore();
const { columns } = useCardGridColumns();

const home = computed(() => store.home);

// The tiles above the shelves: Spotify's shortcuts, as many as its app shows.
// Without its home, Liked Songs alone.
const SHORTCUTS = 8;
const shortcuts = computed(() => {
  const h = home.value;
  if (h.shortcuts.length) return h.shortcuts.slice(0, SHORTCUTS);
  return [{ uri: h.liked_songs_uri, kind: 'liked' }];
});

// The account's saved albums and followed artists, after Spotify's shelves: as
// many cards as one of Spotify's shelves holds, the whole list behind the title.
// An empty one is left out.
const SHELF_ITEMS = 10;
const libraryShelves = computed(() => [
  { id: 'library:albums', title: t('spotify.savedAlbums'), items: home.value.albums },
  { id: 'library:artists', title: t('spotify.followedArtists'), items: home.value.artists },
].filter((shelf) => shelf.items.length > 0));

// The account's own playlists, after them: the home lists only a few of them.
// An empty section is left out.
const librarySections = computed(() => {
  const p = home.value.playlists;
  return [
    { key: 'mine', title: t('spotify.yourPlaylists'), items: p.mine },
    { key: 'followed', title: t('spotify.followedPlaylists'), items: p.followed },
  ].filter((section) => section.items.length > 0);
});

// Every section under the shortcuts, in the page's order. The whole home is a
// few hundred cards and as many covers: mounted at once, it held the kiosk's
// main thread ~650 ms (up to 1 s) the moment it arrived, measured on the Pi. A
// few sections fill the screen; the next ones mount as the page scrolls toward
// them, and going back to the home finds again those it had (useRenderWindow).
const SECTIONS_CHUNK = 2;
const sections = computed(() => {
  if (!home.value) return [];
  return [
    ...home.value.shelves.map((shelf) => ({ id: `shelf:${shelf.id}`, kind: 'shelf', shelf })),
    ...libraryShelves.value.map((shelf) => ({ id: shelf.id, kind: 'library', shelf })),
    ...librarySections.value.map((section) => ({ ...section, id: `grid:${section.key}`, kind: 'grid' })),
  ];
});
const { visible: visibleSections, hasMore: hasMoreSections, sentinelRef } =
  useRenderWindow(sections, { key: 'homeSections', chunk: SECTIONS_CHUNK });

// The library answers once the daemon is signed in — the audio state names the
// account a moment before that (a start, a profile switch): it loads then, and
// again if a first try met the sign-in still in progress. Keyed on the account,
// not on "signed in": a Connect cast replaces one signed-in account with
// another and never says it is signing in.
watch(() => (store.signingIn ? null : store.account), (signedIn) => {
  if (signedIn) store.loadHome({ force: store.homeError !== null });
}, { immediate: true });
</script>

<style scoped>
.spotify-home {
  display: flex;
  flex-direction: column;
}

.sections {
  display: flex;
  flex-direction: column;
  gap: var(--space-07);
}

.section {
  display: flex;
  flex-direction: column;
  gap: var(--space-04);
}

.shortcuts-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: var(--space-02);
}

.shortcut-skeleton {
  height: 64px;
  border-radius: var(--radius-02);
}

@media (max-aspect-ratio: 4/3) and (max-width: 1023px) {
  .shortcut-skeleton {
    height: 48px;
  }
}

.section-skeleton-line {
  display: flex;
  align-items: center;
}

.section-skeleton-title {
  width: 40%;
}
</style>
