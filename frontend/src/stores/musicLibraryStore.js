// frontend/src/stores/musicLibraryStore.js
//
// Central state for the Music Library source (Family C). Two concerns:
//
//   1. Now-playing — DERIVED from the central audio mirror
//      (unifiedAudioStore.systemState) gated on source === 'music_library',
//      exactly like cdStore. The backend publishes the track in `session` (or
//      `resume` once stopped with a queue to reopen), the queue and its ids in
//      `details`, and the commands it takes now in `controls` — replaced whole
//      on every state and on reconnect, so there is no delta-fed now-playing
//      state to maintain here.
//
//   2. Catalog — browse/search/playlist data fetched on demand from
//      /api/music-library/* (Navidrome via the backend proxy) and cached so
//      revisiting a tab is instant. Favorites (star) live in Navidrome and ride
//      the browse payloads' `starred` field; toggling optimistically overrides
//      it locally since the backend emits no favorite WS event for this source.
//
//      Every catalog read is scoped to ONE storage space (`activeLibraryId`, a
//      Navidrome library id — see backend libraries.py), unless the user has
//      turned that off (`settings.music_library.separate_storages`), in which
//      case activeLibraryId stays null and every read spans the lot. That
//      includes playlists and liked songs — Navidrome keeps both catalog-wide,
//      and the backend narrows them when a scope is given, because a playlist
//      spanning a NAS and a USB key is what the filter exists to prevent.
//
//   3. Storage spaces — pushed, not polled. `source/storages_changed` carries
//      the whole list (USB keys and shares alike, each with a live `mounted`
//      flag and its track/album counts) plus whether a Navidrome scan is
//      running. It arrives on every hotplug, share write and scan poll, so
//      plugging a key in or pulling it out reaches every open screen without a
//      refetch — and the settings rows and the library's storage filter are the
//      same list, so they cannot disagree.
import { defineStore } from 'pinia';
import { ref, shallowRef, computed, watch } from 'vue';
import { apiCall } from '@/services/apiCall';
import { useUnifiedAudioStore } from '@/stores/unifiedAudioStore';
import { useSettingsStore } from '@/stores/settingsStore';

const BASE = '/api/music-library';
const ALBUMS_PAGE_SIZE = 40;
// The most GET /albums answers at once (`size`, le=500 in routes.py).
const ALBUMS_READ_MAX = 500;
// Artists arrive in one call, so this paces the RENDER, not the fetch.
const ARTISTS_RENDER_CHUNK = 40;
// Cover sizes (square max dimension Navidrome resizes to), scaled by
// devicePixelRatio (capped at 2) so covers stay crisp on HiDPI screens. The
// player uses the session's full-size artwork as the backend publishes it.
//   - grid: auto-fill never leaves a card wider than ~240px CSS, so the largest
//     cover ever painted is a 2-column phone at @3x — 569 physical px. 300 is
//     the SMALLEST base that still covers it (2 x 300 >= 569, the cap being 2).
//     Lower blurs large phones; higher only buys decoded bytes the kiosk pays
//     for in RAM, at ~230kB retained per cover scrolled past.
//   - row:  MediaRow / picker thumbnails render at ~60px CSS.
const _DPR = Math.min(window.devicePixelRatio || 1, 2);
const COVER_GRID_PX = Math.round(300 * _DPR);
const COVER_ROW_PX = Math.round(80 * _DPR);

export const useMusicLibraryStore = defineStore('musicLibrary', () => {
  const unifiedStore = useUnifiedAudioStore();
  const settingsStore = useSettingsStore();

  // How many times Milō announced a cover found online for an id
  // (source/cover_found). The cover route serves only what Milō holds and
  // never waits on the lookup, so the first ask for such a cover was a 404
  // and the image drawn then stays missing; a new `v` in its URL is what has
  // every view that drew it ask again. Delta-only on purpose: a push missed
  // while the tab slept costs that redraw, nothing else.
  const coverVersions = ref({});

  /** WS: source/cover_found — a cover the library had none for, now held. */
  function handleCoverFound(event) {
    const id = event.data?.cover_id;
    if (!id) return;
    coverVersions.value = { ...coverVersions.value, [id]: (coverVersions.value[id] || 0) + 1 };
  }

  // Proxy URL for a Navidrome cover id (album/song coverArt id). size omitted
  // → original bytes.
  function coverUrl(coverId, size = null) {
    if (!coverId) return '';
    const coverVersion = coverVersions.value[coverId];
    const coverQuery = [size && `size=${size}`, coverVersion && `v=${coverVersion}`]
      .filter(Boolean).join('&');
    return coverQuery ? `${BASE}/cover/${coverId}?${coverQuery}` : `${BASE}/cover/${coverId}`;
  }
  // Small rounded thumbnails in lists and the playlist picker (~60px CSS).
  function thumbUrl(coverId) {
    return coverUrl(coverId, COVER_ROW_PX);
  }
  // Full-width album covers in browse grids.
  function gridUrl(coverId) {
    return coverUrl(coverId, COVER_GRID_PX);
  }

  // =========================================================================
  // STORAGE SPACES — the USB keys and network shares music comes from. One
  // Navidrome library each, so `library_id` is what scopes a catalog read.
  // =========================================================================
  const storages = ref([]);
  const storagesLoaded = ref(false);
  // The storage space being browsed, or null when the spaces are merged into one
  // catalog (the `separate_storages` setting) or none exists yet.
  const activeLibraryId = ref(null);

  // One tab per storage space, or all of them merged. A display choice, stored
  // on the backend so every screen agrees.
  const separateStorages = computed(
    () => settingsStore.musicLibrarySettings.separate_storages !== false
  );

  // Storage spaces that can actually be browsed right now: mounted, and with a
  // library Navidrome has accepted. An unplugged key stays in `storages` — it
  // keeps its library and its index, and the settings screen still lists it —
  // but there is nothing to browse in it.
  const browsableStorages = computed(() =>
    storages.value.filter((s) => s.library_id != null && s.mounted)
  );

  // The USB keys among them, for the settings screen. Same list, same names, so
  // a row and a filter button can never disagree about which key is which.
  const usbDevices = computed(() => storages.value.filter((s) => s.kind === 'usb'));

  // The pushed storage entry of each configured share, by id. The settings rows
  // read their mount state and track count from here rather than from the share
  // config, so an unreachable NAS greys out — and a growing catalog counts up —
  // the moment the backend notices, with no refetch.
  const shareStorages = computed(
    () => new Map(storages.value.filter((s) => s.kind === 'share').map((s) => [s.id, s]))
  );

  // The storage space the user is looking at that has just gone away. Kept
  // selected on purpose: it is what LibraryHome puts the "storage unplugged"
  // message in place of the grid for. Cleared by picking another space.
  const disconnectedStorage = computed(() => {
    if (activeLibraryId.value == null) return null;
    const active = storages.value.find((s) => s.library_id === activeLibraryId.value);
    return active && !active.mounted ? active : null;
  });

  // A storage space that is mounted and has a library, yet holds nothing but
  // tracks Navidrome has flagged as gone. The catalog is empty, but for the
  // opposite reason to "no music here yet": the files are right there and the
  // index disagrees, which only a rescan settles.
  //
  // This is worth naming because it is what a lost scan looks like from the UI,
  // and the generic empty state actively misleads there — it tells someone whose
  // NAS is mounted and full to go connect a NAS. A scan that misses a mount is
  // also invisible everywhere else: it self-heals on a dev machine (inotify sees
  // files appear locally) and only persists on the appliance, where storage
  // arrives by mount and no watcher event ever fires.
  const unindexedStorages = computed(() =>
    browsableStorages.value.filter((s) => !s.track_count && s.missing_count > 0)
  );

  // The one the current view is about: the space being browsed, or — when the
  // spaces are merged — any of them, since a merged catalog is only as complete
  // as all of its members.
  const unindexedStorage = computed(() => {
    if (activeLibraryId.value == null) return unindexedStorages.value[0] || null;
    return (
      unindexedStorages.value.find((s) => s.library_id === activeLibraryId.value) || null
    );
  });

  /**
   * Apply a storage picture — the WS push and the initial GET share this, so
   * both paths land identically.
   */
  function applyStorages({ storages: list, scanning }) {
    if (Array.isArray(list)) {
      storages.value = list;
      storagesLoaded.value = true;
    }
    if (typeof scanning === 'boolean') applyScanning(scanning);
  }

  async function loadStorages({ force = false } = {}) {
    if (storagesLoaded.value && !force) return true;
    const result = await apiCall.get(`${BASE}/storages`, {
      category: 'musicLibrary',
      message: 'Error loading storage spaces',
      logLevel: 'debug',
    });
    if (result.ok) applyStorages(result.data || {});
    return result.ok;
  }

  /** WS: source/storages_changed — a hotplug, a share write, or a scan poll. */
  function handleStoragesEvent(event) {
    applyStorages(event.data || {});
  }

  // Keep the selection somewhere it makes sense. Merged mode has no selection at
  // all; otherwise the rule is "stay put if you still can". A space that is
  // merely unplugged deliberately KEEPS the selection: switching away on its own
  // would swap the view out from under the user with no explanation, where
  // holding it lets LibraryHome say the key was removed. Only a space that has
  // left the list entirely (share deleted, key forgotten) forces a move.
  watch([browsableStorages, separateStorages, storages], () => {
    if (!separateStorages.value) {
      activeLibraryId.value = null;
      return;
    }
    // `!= null` guard first: a storage space Navidrome has not accepted yet also
    // carries library_id null, and would otherwise match a null selection and
    // read as "still listed" — leaving nothing selected at all.
    const stillListed = activeLibraryId.value != null && storages.value.some(
      (s) => s.library_id === activeLibraryId.value
    );
    if (stillListed) return;
    activeLibraryId.value = browsableStorages.value[0]?.library_id ?? null;
  }, { immediate: true });

  // Catalog params for the active storage space.
  const scoped = (params = {}) =>
    activeLibraryId.value == null
      ? params
      : { ...params, library_id: activeLibraryId.value };

  // Every scoped fetch is issued against the storage space that was active when
  // it left, and the user can switch while it is in flight. Capturing the scope
  // and dropping a response that no longer matches is what keeps one storage's
  // albums out of another's grid — the lists below are shared, so a late
  // response would otherwise overwrite (or append to) the wrong catalog.
  const inScope = (scope) => scope === activeLibraryId.value;

  // Overlapping reads of one catalog list land in any order: a scan forces a
  // reload as the album count moves, a storage change or a resync another, and
  // a reload can outlast the next. A response older than the list on screen
  // would put back the list from before; one merely older than the latest
  // issued is still newer than what is shown, and is drawn — holding it back
  // would freeze the grid for a whole scan whose reloads each outlast the next.
  // The loading flag belongs to the latest request alone, and so does `error`.
  //
  // `error` is why the latest read failed, while nothing it asked for is on
  // screen to fall back on: 'starting' for a 503 (the catalog is not answering
  // yet — Navidrome boots with the backend and migrates its database before it
  // listens) or 'failed'. Without it a first read that failed left the skeleton
  // up for good, which looks like a load still under way. `wanted` is whether
  // the list was asked for in this scope at all — loaded, loading or failed —
  // which is what a reload after the catalog comes back, a scan ends or the tab
  // returns refetches: a list that failed is the one that needs it most.
  function requestOrder(loading) {
    let issued = 0;
    let shown = 0;
    let asked = false;
    const error = ref(null);
    return {
      error,
      start() {
        loading.value = true;
        asked = true;
        return ++issued;
      },
      settle(request) {
        if (request === issued) loading.value = false;
      },
      outdated: (request) => request < shown,
      show(request) {
        shown = request;
        error.value = null;
      },
      fail(request, result) {
        if (request !== issued) return;
        error.value = result.error?.status === 503 ? 'starting' : 'failed';
      },
      wanted: () => asked,
      // A scope change: what was asked for in the last one is another storage's.
      forget() {
        asked = false;
        error.value = null;
      },
    };
  }

  // =========================================================================
  // NOW PLAYING (derived from the central mirror)
  // =========================================================================
  const selected = computed(() =>
    unifiedStore.systemState.source === 'music_library' ? unifiedStore.systemState : null
  );
  const details = computed(() =>
    selected.value?.details?.kind === 'music_library' ? selected.value.details : null
  );
  const session = computed(() => selected.value?.session ?? null);

  // The queue around the current track, never the whole of it: a window,
  // `queueIndex` the current one in it.
  // `queueOffset` is where the window starts in the whole queue, whose index
  // is what playIndex / removeFromQueue / moveInQueue take.
  const queue = computed(() => details.value?.queue ?? []);
  const queueIndex = computed(() => details.value?.queue_index ?? -1);
  const queueOffset = computed(() => details.value?.queue_offset ?? 0);
  const queueLength = computed(() => details.value?.queue_length ?? 0);
  const currentTrackId = computed(() => details.value?.track_id ?? null);
  // The page the queue was played from (playContext's `contextId`).
  const currentContextId = computed(() => details.value?.context_id ?? null);
  const phase = computed(() => session.value?.phase ?? null);
  const isPlaying = computed(() => phase.value === 'playing');

  // The queue's current track: live, or the saved queue a play press reopens.
  // Null when there is no queue at all (an explicit stop, a queue played out).
  const nowPlaying = computed(() => {
    const d = details.value;
    if (!d) return null;
    const track = session.value ?? selected.value.resume;
    return {
      trackId: d.track_id,
      title: track?.title ?? null,
      artist: track?.artist ?? null,
      album: track?.album ?? null,
      albumId: d.album_id,
      artistId: d.artist_id,
      albumArtUrl: track?.artwork ?? null,
    };
  });

  // Why the library cannot be browsed right now, or null (drawn by the view
  // itself, not the status card): 'no_storage' (nothing mounted carries a
  // library) or 'catalog_unavailable' (Navidrome is not answering).
  const availability = computed(() =>
    unifiedStore.systemState.availability.music_library ?? null
  );



  // =========================================================================
  // FAVORITES — starred songs behind the virtual "Liked Songs" playlist
  // =========================================================================
  const likedSongs = ref([]);
  const likedSongIds = ref(new Set());
  const likedSongsLoaded = ref(false);
  const likedSongsLoading = ref(false);
  // Two loads overlap when a storage change lands while the view forces one,
  // or a scan's reload while another is in flight: the same ordering as the
  // four lists above. The flag belongs to the latest; an older response that
  // lands first is still drawn — dropped, a scan whose reloads each outlast
  // the next would freeze the list — and one that lands last is dropped.
  const likedSongsOrder = requestOrder(likedSongsLoading);

  async function loadLikedSongs({ force = false } = {}) {
    if (likedSongsLoaded.value && !force) return true;
    const scope = activeLibraryId.value;
    const request = likedSongsOrder.start();
    // Released ahead of the scope check, as loadAlbums does: LikedSongsView
    // gates its spinner on this flag.
    let result;
    try {
      result = await apiCall.get(`${BASE}/starred`, {
        category: 'musicLibrary',
        message: 'Error loading liked songs',
        checkStatus: true,
        params: scoped(),
      });
    } finally {
      likedSongsOrder.settle(request);
    }
    if (likedSongsOrder.outdated(request) || !inScope(scope)) return true;  // superseded, not failed
    const ok = result.ok && Array.isArray(result.data?.songs);
    if (ok) {
      likedSongsOrder.show(request);
      likedSongs.value = result.data.songs;
      likedSongIds.value = new Set(result.data.songs.map((s) => s.id));
      likedSongsLoaded.value = true;
    } else {
      likedSongsOrder.fail(request, result);
    }
    return ok;
  }

  const isSongLiked = (id) => likedSongIds.value.has(id);
  const likedSongsCount = computed(() => likedSongIds.value.size);

  async function setSongFavorite(id, on) {
    if (!id || isSongLiked(id) === on) return true;
    const removed = on ? null : likedSongs.value.find((s) => s.id === id) || null;
    const nextIds = new Set(likedSongIds.value);
    if (on) nextIds.add(id);
    else nextIds.delete(id);
    likedSongIds.value = nextIds;
    if (!on) likedSongs.value = likedSongs.value.filter((s) => s.id !== id);

    const result = await apiCall.post(`${BASE}/${on ? 'star' : 'unstar'}`,
      { id, kind: 'song' }, {
        category: 'musicLibrary',
        message: `Error ${on ? 'starring' : 'unstarring'} song`,
      });

    if (!result.ok || result.data?.status !== 'success') {
      const revert = new Set(likedSongIds.value);
      if (on) revert.delete(id);
      else revert.add(id);
      likedSongIds.value = revert;
      if (removed) likedSongs.value = [...likedSongs.value, removed];
      return false;
    }
    return true;
  }

  // =========================================================================
  // TRANSPORT (thin wrappers over the generic control endpoint)
  // =========================================================================
  const send = (command, data = {}) =>
    unifiedStore.sendCommand('music_library', command, data);

  // Build a gapless queue from an ordered list of Subsonic song dicts, starting
  // at startIndex. shuffle is honoured at play time by the backend. contextId
  // names the page the tracks are listed on (`album:<id>`, `playlist:<id>`,
  // `artist:<id>`, `liked`), which its header's play button recognizes its
  // own queue by; null from a list that is no page of its own.
  function playContext(tracks, startIndex = 0, shuffleOn = false, contextId = null) {
    if (!tracks?.length) return Promise.resolve(false);
    return send('play_context', {
      tracks,
      start_index: startIndex,
      shuffle: shuffleOn,
      context_id: contextId,
      // The storage space these tracks came from. Subsonic song dicts carry no
      // library of their own, so this is the only thing that lets the backend
      // stop playback when this queue's USB key is pulled out.
      library_id: activeLibraryId.value,
    });
  }
  // A shuffled play starts on a random track: the backend keeps the start
  // track first and shuffles the rest behind it.
  function playShuffled(tracks, contextId = null) {
    if (!tracks?.length) return Promise.resolve(false);
    return playContext(tracks, Math.floor(Math.random() * tracks.length), true, contextId);
  }
  const playIndex = (index) => send('play_index', { index });

  // Editing the live queue. Each is listed in `controls` only while it can
  // apply, so nothing is offered with no session to apply it to.
  const controls = computed(() => selected.value?.controls ?? []);
  const canQueue = computed(() => controls.value.includes('add_to_queue'));
  const canRemoveFromQueue = computed(() => controls.value.includes('remove_from_queue'));
  const canMoveInQueue = computed(() => controls.value.includes('move_in_queue'));

  // position: 'next' (right after the current track) or 'end'. The library
  // travels for the same reason as playContext's: pulling its storage out must
  // end a queue that now holds its tracks.
  function addToQueue(tracks, position) {
    if (!tracks?.length) return Promise.resolve(false);
    return send('add_to_queue', { tracks, position, library_id: activeLibraryId.value });
  }
  // The id rides along so a queue that moved since the screen was drawn is
  // refused rather than edited at the wrong row.
  const removeFromQueue = (index, trackId) =>
    editWholeQueue({ index }, send('remove_from_queue', { index, track_id: trackId }));
  const moveInQueue = (fromIndex, toIndex, trackId) => editWholeQueue(
    { from: fromIndex, to: toIndex },
    send('move_in_queue', { from_index: fromIndex, to_index: toIndex, track_id: trackId }),
  );

  // The WHOLE queue, read from GET /queue while a queue view holds it (it
  // loads it; the last holder to let go clears it): the state carries a
  // window of it only, and nothing pushes the rest. The view lists it while it agrees with the
  // state, else the window (queueRows.js::listedQueue).
  // Fed by reads alone, never by a WS delta: the view reads it again whenever
  // the state's queue moves, and on a reconnect.
  const wholeQueue = shallowRef(null);
  // The removes and moves sent since the last read, which its answer may not
  // hold yet; `done` once the backend has answered the command.
  const wholeQueueEdits = shallowRef([]);
  let wholeQueueRead = 0;
  async function loadWholeQueue() {
    const read = ++wholeQueueRead;
    const answered = wholeQueueEdits.value.filter((edit) => edit.done);
    const result = await apiCall.get(`${BASE}/queue`, {
      category: 'musicLibrary',
      message: 'Error loading the queue',
    });
    if (read !== wholeQueueRead || !result.ok) return;
    wholeQueue.value = result.data.queue;
    wholeQueueEdits.value = wholeQueueEdits.value.filter((edit) => !answered.includes(edit));
  }
  // Counted, not a flag: the navigation keeps a popped queue view mounted
  // until its pages settle, so a queue view opened again meanwhile holds the
  // queue while the old one still has to let go — and that letting go must
  // not clear the new view's queue, or drop the read it has on its way.
  let wholeQueueHolders = 0;
  function holdWholeQueue() {
    wholeQueueHolders += 1;
    let holding = true;
    return function release() {
      if (!holding) return;
      holding = false;
      wholeQueueHolders -= 1;
      if (wholeQueueHolders) return;
      wholeQueueRead += 1;
      wholeQueue.value = null;
      wholeQueueEdits.value = [];
    };
  }
  // An edit is laid over the whole queue until a read made after the backend
  // answered it lands, so the list keeps the edit through the round trip; a
  // refused one is dropped at once. It is recorded while a view holds the
  // queue even before its first read has landed: that read was issued before
  // the answer and may not hold the edit, so it must not settle it.
  const wantsWholeQueue = () => Boolean(wholeQueue.value) || wholeQueueHolders > 0;
  function editWholeQueue(edit, request) {
    if (!wantsWholeQueue()) return request;
    wholeQueueEdits.value = [...wholeQueueEdits.value, edit];
    return request.then((ok) => {
      if (ok) edit.done = true;
      else wholeQueueEdits.value = wholeQueueEdits.value.filter((other) => other !== edit);
      if (wantsWholeQueue()) loadWholeQueue();
      return ok;
    });
  }

  // =========================================================================
  // CATALOG — Albums (home Albums tab; getAlbumList2 alphabetical, paged)
  // =========================================================================
  const albums = ref([]);
  const albumsLoading = ref(false);
  const albumsLoaded = ref(false);
  const albumsHasMore = ref(true);
  // Shared with loadMoreAlbums: a next page extends the grid it was asked
  // from, and a reload drawn since makes it another grid's page.
  const albumsOrder = requestOrder(albumsLoading);
  // The next page failed: the grid says so and offers to ask again. Asking on
  // its own would loop, the end of the grid being still on screen.
  const albumsMoreFailed = ref(false);

  // One page of the catalog, or null; `result` keeps what fail() reads.
  async function readAlbumsPage(size, offset, message) {
    const result = await apiCall.get(`${BASE}/albums`, {
      category: 'musicLibrary',
      message,
      checkStatus: true,
      params: scoped({ type: 'alphabeticalByName', size, offset }),
    });
    return { result, page: result.ok && Array.isArray(result.data?.albums) ? result.data.albums : null };
  }

  // The first `count` albums, in as many pages as the route's bound asks for.
  // `albums` is null when one failed or when the request was superseded.
  async function readAlbumsSpan(count, request, scope, message) {
    // By id: a catalog that moves between two pages repeats an album, and a
    // repeated key leaves cards on screen that no reload removes.
    const read = new Map();
    let offset = 0;
    let more = true;
    let result = null;
    while (more && offset < count) {
      if (albumsOrder.outdated(request) || !inScope(scope)) return { result, albums: null, more };
      const size = Math.min(ALBUMS_READ_MAX, count - offset);
      const answer = await readAlbumsPage(size, offset, message);
      result = answer.result;
      if (!answer.page) return { result, albums: null, more };
      for (const album of answer.page) read.set(album.id, album);
      offset += size;
      more = answer.page.length >= size;
    }
    return { result, albums: [...read.values()], more };
  }

  // `force` revalidates in place, exactly like the three loaders below: the grid
  // on screen is replaced when the response lands, never emptied first. Emptying
  // it swaps the grid for the skeleton and remounts every cover, so a scan that
  // found nothing still made the whole page blink. Clearing belongs to a scope
  // change alone — there the albums on screen are another storage's, and holding
  // them would be wrong — and the activeLibraryId watcher does it itself.
  async function loadAlbums({ force = false } = {}) {
    if (albumsLoaded.value && !force) return true;
    const scope = activeLibraryId.value;
    const request = albumsOrder.start();
    // A revalidation re-reads as many albums as are already displayed: asking
    // for the first page alone would shrink the grid under a user who has
    // scrolled it open.
    const size = Math.max(ALBUMS_PAGE_SIZE, albums.value.length);
    // The flag is released in `finally`, ahead of the scope check: a response
    // that lands out of scope is dropped, but the skeleton grid it left up is
    // gated on the flag and nothing would come back to lower it.
    let span;
    try {
      span = await readAlbumsSpan(size, request, scope, 'Error loading albums');
    } finally {
      albumsOrder.settle(request);
    }
    if (albumsOrder.outdated(request) || !inScope(scope)) return true;  // superseded, not failed
    if (!span.albums) {
      albumsOrder.fail(request, span.result);
      return false;
    }
    albumsOrder.show(request);
    albums.value = span.albums;
    albumsMoreFailed.value = false;
    albumsHasMore.value = span.more;
    albumsLoaded.value = true;
    return true;
  }

  // The catalog moves under the grid (a storage being indexed), and a page taken
  // at the grid's own length would then repeat albums or skip some. So the page
  // starts on the last album shown: when it does not, or brings back one already
  // shown, the whole span is read again with the page in it.
  async function loadMoreAlbums() {
    if (albumsLoading.value || !albumsHasMore.value || !albums.value.length) return;
    const scope = activeLibraryId.value;
    const request = albumsOrder.start();
    const shown = albums.value;
    const message = 'Error loading more albums';
    let next = null;
    let more = false;
    try {
      const { page } = await readAlbumsPage(ALBUMS_PAGE_SIZE + 1, shown.length - 1, message);
      if (page) {
        const ids = new Set(shown.map((album) => album.id));
        const added = page.slice(1);
        if (page[0]?.id === shown.at(-1).id && !added.some((album) => ids.has(album.id))) {
          next = [...shown, ...added];
          more = page.length > ALBUMS_PAGE_SIZE;
        } else {
          ({ albums: next, more } = await readAlbumsSpan(
            shown.length + ALBUMS_PAGE_SIZE, request, scope, message
          ));
        }
      }
    } finally {
      albumsOrder.settle(request);
    }
    if (albumsOrder.outdated(request) || !inScope(scope)) return;
    albumsMoreFailed.value = !next;
    if (!next) return;
    albumsOrder.show(request);
    albums.value = next;
    albumsHasMore.value = more;
  }

  // =========================================================================
  // CATALOG — Artists (getArtists → A–Z index buckets, single call)
  // =========================================================================
  const artistIndex = ref([]);
  const artistsLoading = ref(false);
  const artistsLoaded = ref(false);
  const artistsOrder = requestOrder(artistsLoading);
  // Render window over the A–Z index. getArtists returns the WHOLE index in one
  // call (Subsonic has no offset there), so the paging is local: mounting every
  // row in one tick costs ~1.8 ms each — a second of frozen UI at 550 artists,
  // several at NAS scale. Extended by the home view's scroll sentinel, exactly
  // like the albums grid.
  const artistsRendered = ref(ARTISTS_RENDER_CHUNK);

  async function loadArtists({ force = false } = {}) {
    if (artistsLoaded.value && !force) return true;
    const scope = activeLibraryId.value;
    const request = artistsOrder.start();
    let result;
    try {
      result = await apiCall.get(`${BASE}/artists`, {
        category: 'musicLibrary',
        message: 'Error loading artists',
        checkStatus: true,
        params: scoped(),
      });
    } finally {
      artistsOrder.settle(request);
    }
    if (artistsOrder.outdated(request) || !inScope(scope)) return true;  // superseded, not failed
    const ok = result.ok && Array.isArray(result.data?.index);
    if (ok) {
      artistsOrder.show(request);
      artistIndex.value = result.data.index;
      // A first read starts the window at one chunk; a revalidation keeps the
      // one the user scrolled open. Collapsing it threw a list read 200 rows
      // down back to 40 on every reload a scan forced, and the sentinel then
      // mounted the same rows again.
      if (!force) artistsRendered.value = ARTISTS_RENDER_CHUNK;
      artistsLoaded.value = true;
    } else {
      artistsOrder.fail(request, result);
    }
    return ok;
  }

  const artistCount = computed(() =>
    artistIndex.value.reduce((n, bucket) => n + (bucket.artist?.length || 0), 0)
  );

  // Buckets truncated to the window. The budget counts artists, not buckets, so
  // one crowded letter can't blow the window open on its own.
  const displayedArtistIndex = computed(() => {
    let budget = artistsRendered.value;
    const out = [];
    for (const bucket of artistIndex.value) {
      if (budget <= 0) break;
      const artist = (bucket.artist || []).slice(0, budget);
      budget -= artist.length;
      if (artist.length) out.push({ ...bucket, artist });
    }
    return out;
  });

  const artistsHasMore = computed(() => artistsRendered.value < artistCount.value);

  // Local-only: nothing is fetched, the next slice is simply mounted.
  function renderMoreArtists() {
    if (artistsHasMore.value) artistsRendered.value += ARTISTS_RENDER_CHUNK;
  }

  // Letters for the A-Z rail: the WHOLE index's, never the window's — a letter
  // has to be reachable before its rows are mounted. Below one render chunk the
  // list is a screenful or two away and a strip of four letters is furniture,
  // so there is no rail at all.
  const artistRailLetters = computed(() =>
    artistCount.value > ARTISTS_RENDER_CHUNK ? artistIndex.value.map((b) => b.name) : []
  );

  // A rail jump lands on rows the window may not have mounted, so it widens
  // through that bucket first (plus one chunk, so the scroll sentinel is not
  // already at the tail when the jump arrives). Monotonic: dragging down the
  // rail mounts in increments and dragging back up mounts nothing.
  //
  // Jumping near the END therefore mounts what is left in one flush, and pays
  // the whole freeze this chunking exists to spread. That is inherent, not an
  // oversight: the list is one linear column, so where a bucket sits depends on
  // every row before it — reaching Z without mounting A-Y would mean scrolling
  // to a place the document does not have yet. Only virtualising the list would
  // change it, and it is bounded by the same figure as the first paint.
  function renderArtistsThrough(bucketName) {
    let through = 0;
    for (const bucket of artistIndex.value) {
      through += bucket.artist?.length || 0;
      if (bucket.name !== bucketName) continue;
      artistsRendered.value = Math.max(artistsRendered.value, through + ARTISTS_RENDER_CHUNK);
      return;
    }
  }

  // =========================================================================
  // CATALOG — Genres (getGenres, single call)
  // =========================================================================
  const genres = ref([]);
  const genresLoading = ref(false);
  const genresLoaded = ref(false);
  const genresOrder = requestOrder(genresLoading);

  async function loadGenres({ force = false } = {}) {
    if (genresLoaded.value && !force) return true;
    const scope = activeLibraryId.value;
    const request = genresOrder.start();
    let result;
    try {
      result = await apiCall.get(`${BASE}/genres`, {
        category: 'musicLibrary',
        message: 'Error loading genres',
        checkStatus: true,
        params: scoped(),
      });
    } finally {
      genresOrder.settle(request);
    }
    if (genresOrder.outdated(request) || !inScope(scope)) return true;  // superseded, not failed
    const ok = result.ok && Array.isArray(result.data?.genres);
    if (ok) {
      genresOrder.show(request);
      // Alphabetical, skipping the empty-name genre Navidrome can emit.
      genres.value = result.data.genres
        .filter((g) => (g.value || '').trim())
        .sort((a, b) => a.value.localeCompare(b.value));
      genresLoaded.value = true;
    } else {
      genresOrder.fail(request, result);
    }
    return ok;
  }

  // =========================================================================
  // CATALOG — Playlists (getPlaylists, single call)
  // =========================================================================
  const playlists = ref([]);
  const playlistsLoading = ref(false);
  const playlistsLoaded = ref(false);
  const playlistsOrder = requestOrder(playlistsLoading);

  async function loadPlaylists({ force = false } = {}) {
    if (playlistsLoaded.value && !force) return true;
    const scope = activeLibraryId.value;
    const request = playlistsOrder.start();
    let result;
    try {
      result = await apiCall.get(`${BASE}/playlists`, {
        category: 'musicLibrary',
        message: 'Error loading playlists',
        checkStatus: true,
        params: scoped(),
      });
    } finally {
      playlistsOrder.settle(request);
    }
    if (playlistsOrder.outdated(request) || !inScope(scope)) return true;  // superseded, not failed
    const ok = result.ok && Array.isArray(result.data?.playlists);
    if (ok) {
      playlistsOrder.show(request);
      playlists.value = result.data.playlists;
      playlistsLoaded.value = true;
    } else {
      playlistsOrder.fail(request, result);
    }
    return ok;
  }

  // =========================================================================
  // PLAYLIST WRITES (create/rename/add/reorder-remove/delete). Navidrome owns
  // the data; every successful write refreshes the cached playlist list so the
  // tab (names + counts) stays truthful. Drill-down views hold their own copy
  // of a playlist's entries and pass setPlaylistTracks the order an edit was made
  // from and the order it leaves; the backend keeps the entries of an unmounted
  // storage space, which that copy never holds, where they are, and refuses the
  // edit if the playlist no longer shows the first.
  // =========================================================================
  async function createPlaylist(name, songIds = null) {
    // The storage space rides along: a playlist created empty has no track to be
    // placed by later, so this is the only moment it can be tied to one.
    const body = scoped(songIds?.length ? { name, song_ids: songIds } : { name });
    const result = await apiCall.post(`${BASE}/playlists`, body, {
      category: 'musicLibrary',
      message: 'Error creating playlist',
    });
    if (result.ok && result.data?.status === 'success') {
      await loadPlaylists({ force: true });
      return result.data.playlist || null;
    }
    return null;
  }

  // One edit per call — the backend accepts exactly one operation.
  async function editPlaylist(playlistId, payload) {
    const result = await apiCall.put(`${BASE}/playlist/${playlistId}`, payload, {
      category: 'musicLibrary',
      message: 'Error updating playlist',
    });
    const ok = result.ok && result.data?.status === 'success';
    if (ok && playlistsLoaded.value) await loadPlaylists({ force: true });
    return ok;
  }

  // How many times each playlist's entries were written from outside the page
  // that lists them — the "add to playlist" picker, over a track row of that
  // very page or of a page in front of it. PlaylistView holds its own copy of
  // the entries and reads them again when its count moves: a copy left as it
  // was kept a row the picker had removed, and the next edit made from it was
  // refused (409, with its banner) and undone on screen.
  const playlistWrites = ref({});
  function notePlaylistWritten(playlistId) {
    playlistWrites.value = {
      ...playlistWrites.value,
      [playlistId]: (playlistWrites.value[playlistId] ?? 0) + 1,
    };
  }

  // A picker's write: the page showing the playlist reads it again.
  async function editEntries(playlistId, payload) {
    const ok = await editPlaylist(playlistId, payload);
    if (ok) notePlaylistWritten(playlistId);
    return ok;
  }

  const renamePlaylist = (playlistId, name) => editPlaylist(playlistId, { name });
  const addToPlaylist = (playlistId, songIds) =>
    editEntries(playlistId, { song_ids_to_add: songIds });
  // The page's own edit, made from the copy it holds: nothing to read again.
  const setPlaylistTracks = (playlistId, shownIds, trackIds) =>
    editPlaylist(playlistId, { shown_track_ids: shownIds, track_ids: trackIds });
  const removeFromPlaylist = (playlistId, songIds) =>
    editEntries(playlistId, { remove_song_ids: songIds });

  async function deletePlaylist(playlistId) {
    const result = await apiCall.delete(`${BASE}/playlist/${playlistId}`, {
      category: 'musicLibrary',
      message: 'Error deleting playlist',
    });
    if (result.ok && result.data?.status === 'success') {
      await loadPlaylists({ force: true });
      return true;
    }
    return false;
  }

  // Add-to-playlist picker, hosted once at the source root and opened from any
  // track row's ⋯ menu. null = closed; an array of song ids = open for those.
  const addToPlaylistSongIds = ref(null);
  function requestAddToPlaylist(songIds) {
    if (songIds?.length) addToPlaylistSongIds.value = songIds;
  }
  function closeAddToPlaylist() {
    addToPlaylistSongIds.value = null;
  }

  // =========================================================================
  // CATALOG — drill-down fetches (the views hold their own result)
  //
  // Each answers `{ value, error }`: the thing read, or why there is none.
  // 'absent' is the catalog saying it does not exist (a 404); 'unavailable' is
  // any other failure — a 503 while Navidrome restarts, a dropped link — which
  // a retry can mend. Folded into one null, a restart read "Not found".
  // =========================================================================
  const readFailure = (result) =>
    ({ value: null, error: result.error?.status === 404 ? 'absent' : 'unavailable' });
  const readItem = (result, item) =>
    (!result.ok ? readFailure(result)
      : item ? { value: item, error: null } : { value: null, error: 'absent' });

  async function fetchAlbum(albumId) {
    const result = await apiCall.get(`${BASE}/album/${albumId}`, {
      category: 'musicLibrary',
      message: 'Error loading album',
    });
    return readItem(result, result.data?.album);
  }

  // The songs of these albums, in their order: an artist's whole work, which
  // getArtist does not carry (it answers albums only), so one album read per
  // release — merged multi-disc ids included, which fetchAlbum expands. Every
  // album or none: the albums that did load would play as the whole artist.
  // `failed` names the albums that did not load, in the order asked, so the
  // page can say which instead of playing nothing without a word.
  async function fetchAlbumsSongs(albumIds) {
    const reads = await Promise.all(albumIds.map((id) => fetchAlbum(id)));
    const failed = albumIds.filter((_, index) => reads[index].error);
    if (failed.length) {
      return { value: null, error: reads.find((read) => read.error).error, failed };
    }
    return { value: reads.flatMap((read) => read.value.song || []), error: null, failed };
  }

  async function fetchArtist(artistId) {
    const result = await apiCall.get(`${BASE}/artist/${artistId}`, {
      category: 'musicLibrary',
      message: 'Error loading artist',
    });
    return readItem(result, result.data?.artist);
  }

  // Navidrome caps getSongsByGenre at 500 a page, and routes.py's `count` takes
  // no more (`le=500`). The walk below ends on the first page shorter than
  // this, so a lower cap on either side reads as the genre's end, or as a 422.
  const GENRE_SONGS_PAGE = 500;

  // Every song of the genre, page after page until a short one: the genre page
  // plays and shuffles this list and announces its length, so a first page
  // alone was a genre of "500 tracks" whose rest never played. One failed page
  // fails the whole read — a list cut short would tell that same lie again. The
  // scope is fixed once, so a storage switch mid-walk cannot mix two spaces'
  // pages. A full page holding only songs already read is an offset lost on
  // the way, which would answer the same page forever: a failure, not a genre.
  // `isCurrent` (useCatalogRead's) stops the walk between two pages once its
  // page has moved on or closed; what it answers then is discarded.
  async function fetchGenreSongs(genre, isCurrent = () => true) {
    const params = scoped({ genre, count: GENRE_SONGS_PAGE });
    const songs = [];
    const seen = new Set();
    for (;;) {
      const result = await apiCall.get(`${BASE}/genre-songs`, {
        category: 'musicLibrary',
        message: 'Error loading genre',
        params: { ...params, offset: songs.length },
      });
      if (!result.ok) return readFailure(result);
      const page = result.data?.songs || [];
      if (page.length < GENRE_SONGS_PAGE) return { value: [...songs, ...page], error: null };
      if (page.every((song) => seen.has(song.id))) return { value: null, error: 'unavailable' };
      page.forEach((song) => seen.add(song.id));
      songs.push(...page);
      if (!isCurrent()) return { value: null, error: null };
    }
  }

  // The genre's albums, whole: routes.py answers `byGenre` with every page
  // Navidrome holds, merged once, so a box set across Navidrome's 500-album
  // page is one row and nothing past the first page goes missing. Asking for a
  // page here would read a merged page, shorter than its size, as the end.
  async function fetchGenreAlbums(genre) {
    const result = await apiCall.get(`${BASE}/albums`, {
      category: 'musicLibrary',
      message: 'Error loading genre',
      params: scoped({ type: 'byGenre', genre }),
    });
    return result.ok ? { value: result.data?.albums || [], error: null } : readFailure(result);
  }

  async function fetchPlaylist(playlistId) {
    const result = await apiCall.get(`${BASE}/playlist/${playlistId}`, {
      category: 'musicLibrary',
      message: 'Error loading playlist',
    });
    return readItem(result, result.data?.playlist);
  }

  // Which playlists already hold every one of these songs, for the picker's
  // checkmarks. One request: the backend owns the fan-out, so the storage scope
  // is resolved once instead of once per playlist. Nothing is cached — the
  // answer must be fresh, and a stale checkmark re-adds a track. Null when the
  // backend did not answer: read as "in none", every row drew unchecked, and
  // a tap on one already holding the songs added them a second time.
  async function fetchPlaylistsContaining(songIds) {
    if (!songIds?.length) return new Set();
    // URLSearchParams rather than a plain object: axios encodes an array value
    // as `song_id[]=`, which FastAPI's repeated-Query binding rejects with 422.
    const params = new URLSearchParams(scoped());
    songIds.forEach((id) => params.append('song_id', id));
    const result = await apiCall.get(`${BASE}/playlists/containing`, {
      category: 'musicLibrary',
      message: 'Error checking playlist membership',
      params,
    });
    return result.ok ? new Set(result.data?.playlist_ids || []) : null;
  }

  // =========================================================================
  // SEARCH (search3 across artists/albums/songs), state persisted across nav
  // =========================================================================
  const searchTerm = ref('');
  const lastSearchTerm = ref('');
  const searchResults = ref({ artists: [], albums: [], songs: [] });
  const searchLoading = ref(false);
  const hasSearched = ref(false);
  // The search of `lastSearchTerm` failed (Navidrome did not answer it). Its
  // results are not the previous term's: a failure drops them, or the list of
  // the term before stayed on screen under the new one, without a word.
  const searchFailed = ref(false);
  // Each keystroke past the debounce issues its own search3, whose time depends
  // on the term, so two can invert — and unlike a catalog list, results are
  // only right for the term in the field. Held locally too: after the await,
  // only identity tells this search from a newer one, or from a clearSearch.
  let searchAbortController = null;

  async function search() {
    const query = searchTerm.value.trim();
    if (!query) {
      clearSearch();
      return;
    }
    const scope = activeLibraryId.value;
    if (searchAbortController) searchAbortController.abort();
    const ctrl = new AbortController();
    searchAbortController = ctrl;
    searchLoading.value = true;
    const result = await apiCall.get(`${BASE}/search`, {
      category: 'musicLibrary',
      message: 'Error searching library',
      checkStatus: true,
      params: scoped({ query }),
      signal: ctrl.signal,
    });
    if (searchAbortController !== ctrl) return;
    searchAbortController = null;
    searchLoading.value = false;
    if (!inScope(scope)) return;
    lastSearchTerm.value = query;
    searchFailed.value = !result.ok;
    hasSearched.value = result.ok;
    searchResults.value = result.ok
      ? {
        artists: result.data?.artists || [],
        albums: result.data?.albums || [],
        songs: result.data?.songs || [],
      }
      : { artists: [], albums: [], songs: [] };
  }

  function clearSearch() {
    if (searchAbortController) {
      searchAbortController.abort();
      searchAbortController = null;
    }
    searchTerm.value = '';
    lastSearchTerm.value = '';
    searchResults.value = { artists: [], albums: [], songs: [] };
    hasSearched.value = false;
    searchFailed.value = false;
    searchLoading.value = false;
  }

  const searchEmpty = computed(() =>
    !searchResults.value.artists.length &&
    !searchResults.value.albums.length &&
    !searchResults.value.songs.length
  );

  // =========================================================================
  // SCAN STATE (pushed with the storage list; drives the "building…" state)
  // =========================================================================
  const scanning = ref(false);

  function applyScanning(value) {
    scanning.value = value;
  }

  const isScanning = computed(() => scanning.value);

  // Whether Navidrome answers at all. False while it boots, restarts, or comes
  // back from an update — and during that window every count reads zero and
  // every list comes back empty, which is exactly what a storage space holding
  // no music looks like. The view needs the difference: the generic empty state
  // tells someone whose NAS is mounted and full to go connect a NAS. Read from
  // the state's availability, the one place the backend says it.
  const catalogReady = computed(() => availability.value !== 'catalog_unavailable');

  // Tracks indexed in the storage space on screen. This is the honest progress
  // figure: Navidrome's global scan status reports a `count` that does NOT move
  // until a scan ends (it read 2419 — the previous scan's total — for all 18
  // minutes it took to index a 10 000-track iPod, then jumped), whereas the
  // per-library totals behind it grow as folders land. Merged view has no one
  // space to count, so it sums them.
  const activeStorageTrackCount = computed(() => {
    if (activeLibraryId.value == null) {
      return storages.value.reduce((n, s) => n + (s.track_count || 0), 0);
    }
    const active = storages.value.find((s) => s.library_id === activeLibraryId.value);
    return active?.track_count || 0;
  });

  // On-demand rescan ("I added music, refresh now"), and the only kind there is:
  // it indexes what appeared and marks what is gone, which is all a refresh means
  // here — a marked track is already absent from every catalog answer. The watcher
  // can't see changes made on a NAS over CIFS/NFS, so this forces Navidrome to
  // walk. The scan flag comes back on the storages push, so nothing is polled.
  //
  // Never refused: it cannot destroy anything, so an unplugged key is no reason
  // to hold it back. The settings button and the library view both call it.
  async function rescan({ errorRef } = {}) {
    const result = await apiCall.post(`${BASE}/scan`, null, {
      category: 'musicLibrary',
      message: 'Error starting library scan',
      errorRef,
    });
    return result.ok && result.data?.status === 'success';
  }

  // Every catalog list the store keeps, with its loader and its bookkeeping.
  // Declared after the loaders it names; read only by the reloads below.
  const catalogLists = () => [
    [albumsOrder, loadAlbums],
    [artistsOrder, loadArtists],
    [genresOrder, loadGenres],
    [playlistsOrder, loadPlaylists],
    [likedSongsOrder, loadLikedSongs],
  ];

  /**
   * Refetch every list asked for in the current scope — cached, in flight, or
   * failed — the liked songs included: a scan that marks tracks gone changes
   * them as much as the albums, and the Liked Songs row counts them.
   */
  function reloadCachedLists() {
    for (const [order, load] of catalogLists()) {
      if (order.wanted()) load({ force: true });
    }
  }

  // A scan just finished — every cached list is stale (new tracks missing, gone
  // ones still listed). The storages push that flips the flag also carries the
  // new library set, so there is nothing to refetch before this runs.
  watch(isScanning, (now, before) => {
    if (now || !before) return;
    reloadCachedLists();
  });

  // Navidrome answering again is the same kind of event: whatever was fetched
  // while it was down was cached as an empty catalog, and no scan is coming to
  // clear it — a restart is not a scan. Without this the lists stay empty until
  // the source itself is restarted, which is what a Navidrome update looked like
  // from the browser.
  watch(catalogReady, (now, before) => {
    if (!now || before) return;
    reloadCachedLists();
  });

  // …and while it runs, the storage space on screen fills as it is indexed.
  // Driven by its album count rather than a timer: the count only moves when
  // Navidrome has actually committed albums, so this refetches only when there
  // is something new to show, and never on an idle poll. The count is the
  // grid's (box sets merged), read from the backend's merged-album cache: it
  // moves when a background walk of the catalog completes, at most once per
  // cache lifetime (30 s) during a scan, not on every 3 s push. The pace below
  // stays as a bound of its own: reloading every cached list on each move was
  // once ~1,400 requests per client over an 18-minute first index, to a
  // Navidrome busy indexing. The end of the scan reloads them all regardless.
  const SCAN_RELOAD_INTERVAL_MS = 30000;
  let lastScanReload = -Infinity;
  const activeStorageAlbumCount = computed(() => {
    const active = storages.value.find((s) => s.library_id === activeLibraryId.value);
    return active?.album_count ?? null;
  });
  watch(activeStorageAlbumCount, (now, before) => {
    if (!isScanning.value || now == null || before == null || now === before) return;
    const at = Date.now();
    if (at - lastScanReload < SCAN_RELOAD_INTERVAL_MS) return;
    lastScanReload = at;
    reloadCachedLists();
  });

  // Switching storage space invalidates EVERY cached catalog list, playlists and
  // liked songs included: a playlist belongs to the storage space it was created
  // in, and a favourite to the space its track lives on, so nothing here carries
  // over. Whatever was loaded is refetched, so the tab the user is looking at
  // repopulates without a second interaction.
  watch(activeLibraryId, () => {
    // Whatever was asked for, failed lists included: their failure was about
    // the last scope.
    const reload = catalogLists().filter(([order]) => order.wanted()).map(([, load]) => load);
    for (const [order] of catalogLists()) order.forget();
    albums.value = [];
    albumsLoaded.value = false;
    albumsMoreFailed.value = false;
    albumsHasMore.value = true;
    artistIndex.value = [];
    artistsLoaded.value = false;
    genres.value = [];
    genresLoaded.value = false;
    playlists.value = [];
    playlistsLoaded.value = false;
    likedSongs.value = [];
    likedSongIds.value = new Set();
    likedSongsLoaded.value = false;
    clearSearch();
    for (const load of reload) load();
  });

  // =========================================================================
  // NETWORK SHARES (SMB/NFS) — configured in Settings; the backend persists,
  // (re)mounts read-only under /media/milo, and rescans on every write. Non-
  // secret metadata only ({id, type, host, path, name, has_credentials}); the
  // password is write-only (handed to the mount helper, never read back).
  // =========================================================================
  // Config only. Whether a share is mounted right now comes from the storage
  // push (`mountedShareIds`), not from this payload's snapshot — that is what
  // makes a NAS going offline grey its row out without a refetch.
  const shareConfigs = ref([]);
  const sharesLoaded = ref(false);

  const shares = computed(() =>
    shareConfigs.value.map((share) => {
      const storage = shareStorages.value.get(share.id);
      return {
        ...share,
        mounted: !!storage?.mounted,
        track_count: storage?.track_count || 0,
      };
    })
  );

  async function loadShares({ force = false } = {}) {
    if (sharesLoaded.value && !force) return true;
    const result = await apiCall.get(`${BASE}/shares`, {
      category: 'musicLibrary',
      message: 'Error loading network shares',
    });
    const ok = result.ok && Array.isArray(result.data?.shares);
    if (ok) {
      shareConfigs.value = result.data.shares;
      sharesLoaded.value = true;
    }
    return ok;
  }

  // Adding/updating a share (re)mounts it and kicks a rescan; the storage push
  // carries the new mount state and the "building…" flag, so only the config
  // needs refetching here. Returns { ok, mounted, error }: `ok` means the config
  // was saved, `mounted` whether the read-only mount actually succeeded (a share
  // persists either way, but the UI tells the user whether it connected). No
  // throw — the form reads the flags.
  async function addShare(payload, { errorRef } = {}) {
    const result = await apiCall.post(`${BASE}/shares`, payload, {
      category: 'musicLibrary',
      message: 'Error adding network share',
      errorRef,
    });
    if (result.ok && result.data?.status === 'success') {
      await loadShares({ force: true });
      return {
        ok: true,
        mounted: !!result.data.share?.mounted,
        // The wizard follows this share's own indexing from here.
        shareId: result.data.share?.id || null,
      };
    }
    return { ok: false };
  }

  async function updateShare(shareId, payload, { errorRef } = {}) {
    const result = await apiCall.put(`${BASE}/shares/${shareId}`, payload, {
      category: 'musicLibrary',
      message: 'Error updating network share',
      errorRef,
    });
    if (result.ok && result.data?.status === 'success') {
      await loadShares({ force: true });
      return { ok: true, mounted: !!result.data.share?.mounted };
    }
    return { ok: false };
  }

  async function removeShare(shareId, { errorRef } = {}) {
    const result = await apiCall.delete(`${BASE}/shares/${shareId}`, {
      category: 'musicLibrary',
      message: 'Error removing network share',
      errorRef,
    });
    if (result.ok && result.data?.status === 'success') {
      await loadShares({ force: true });
      return true;
    }
    return false;
  }

  // =========================================================================
  // USB KEYS — writes only. The list itself is `usbDevices` up top, a view over
  // the pushed storage spaces, so a key appearing or going reaches the settings
  // screen on the same event the library filter reads. Both writes rely on that
  // push for their refresh: the backend reconciles, then broadcasts.
  // =========================================================================

  // A filesystem UUID is URL-safe, but the fallback identity for a key without
  // one is a kernel device name — encode so it still matches the route.
  const usbPath = (uuid) => `${BASE}/usb-devices/${encodeURIComponent(uuid)}`;

  // Name a known USB key. The name is stored against its filesystem UUID, so it
  // comes back with the key; an empty name restores the disk label.
  async function renameUsbDevice(uuid, name, { errorRef } = {}) {
    const result = await apiCall.put(usbPath(uuid), { name }, {
      category: 'musicLibrary',
      message: 'Error renaming USB device',
      errorRef,
    });
    return result.ok && result.data?.status === 'success';
  }

  // Forget an unplugged key: drops its Navidrome library and its index, which is
  // the only way a key that will never come back stops holding catalog rows.
  async function forgetUsbDevice(uuid, { errorRef } = {}) {
    const result = await apiCall.delete(usbPath(uuid), {
      category: 'musicLibrary',
      message: 'Error forgetting USB device',
      errorRef,
    });
    return result.ok && result.data?.status === 'success';
  }

  // mDNS discovery of SMB/NFS servers on the LAN (a convenience to prefill the
  // add-share form). Resilient: an empty list simply means "type it manually".
  async function discoverServers() {
    const result = await apiCall.get(`${BASE}/shares/discover`, {
      category: 'musicLibrary',
      message: 'Error discovering network servers',
      checkStatus: true,
      logLevel: 'debug',
    });
    return result.ok && Array.isArray(result.data?.servers) ? result.data.servers : [];
  }

  // Walk a server one level for the add-share wizard (SMB shares/folders, NFS
  // exports) WITHOUT mounting. Returns the backend's typed envelope
  // { status: 'ok'|'auth_required'|'unreachable'|'error', entries, message } —
  // credentials are only sent for CIFS and are never persisted client-side.
  async function browseShare({ type, host, path = '', username, password, domain }, { errorRef } = {}) {
    const body = { type, host, path };
    if (type === 'cifs' && (username || password)) {
      Object.assign(body, { username, password, domain });
    }
    const result = await apiCall.post(`${BASE}/shares/browse`, body, {
      category: 'musicLibrary',
      message: 'Error browsing network server',
      errorRef,
      checkStatus: true,
      logLevel: 'debug',
    });
    if (result.ok && result.data?.status) {
      return {
        status: result.data.status,
        entries: Array.isArray(result.data.entries) ? result.data.entries : [],
        message: result.data.message || '',
      };
    }
    return { status: 'error', entries: [], message: '' };
  }

  // =========================================================================
  // UI STATE (persisted across navigation)
  // =========================================================================
  // Survives navigating into an album and back (LibraryHome unmounts there);
  // MusicLibrarySource resets it to 'albums' every time the library is opened.
  const activeTab = ref('albums'); // albums | artists | genres | playlists

  // =========================================================================
  // RESYNC (App.vue reconnect / tab-visible). The storage list and the scan flag
  // are WS deltas, so every push missed while backgrounded is gone for good —
  // refetch them, then re-pull whichever top-level lists are already cached,
  // without clearing what the user is currently looking at.
  // =========================================================================
  async function resync() {
    // Storages first and ALONE: a key plugged in (or pulled) while the tab was
    // backgrounded changes which library the calls below scope to, and issuing
    // them in the same batch would send the old id — those responses land after
    // the switch and write another storage's catalog into the store. It also
    // carries the scan flag, so it heals a scan that started or ended meanwhile.
    if (!(await loadStorages({ force: true }))) return false;
    // Shares are Milō's own config, readable whatever Navidrome is doing.
    const tasks = [];
    if (sharesLoaded.value) tasks.push(loadShares({ force: true }));
    // Navidrome down or stopped from the dock: its lists would only fail, and a
    // failure is retried. The catalogReady watcher reloads them the moment it
    // answers again.
    if (catalogReady.value) {
      for (const [order, load] of catalogLists()) {
        if (order.wanted()) tasks.push(load({ force: true }));
      }
    }
    return (await Promise.all(tasks)).every(Boolean);
  }

  return {
    resync,

    // Helpers
    coverUrl,
    thumbUrl,
    gridUrl,

    // Now playing
    nowPlaying,
    queue,
    queueIndex,
    queueOffset,
    queueLength,
    wholeQueue,
    wholeQueueEdits,
    loadWholeQueue,
    holdWholeQueue,
    currentTrackId, currentContextId,
    phase,
    isPlaying,

    // Favorites (liked songs)
    likedSongs,
    likedSongIds,
    likedSongsCount,
    likedSongsLoading,
    likedSongsLoaded,
    likedSongsError: likedSongsOrder.error,
    loadLikedSongs,
    setSongFavorite,

    // Transport
    playContext,
    playShuffled,
    playIndex,

    // Queue editing
    canQueue,
    canRemoveFromQueue,
    canMoveInQueue,
    addToQueue,
    removeFromQueue,
    moveInQueue,

    // Albums
    albums,
    albumsLoading,
    albumsLoaded,
    albumsError: albumsOrder.error,
    albumsMoreFailed,
    albumsHasMore,
    loadAlbums,
    loadMoreAlbums,

    // Artists
    displayedArtistIndex,
    artistsHasMore,
    renderMoreArtists,
    artistRailLetters,
    renderArtistsThrough,
    artistsLoading,
    artistsLoaded,
    artistsError: artistsOrder.error,
    loadArtists,

    // Genres
    genres,
    genresLoading,
    genresLoaded,
    genresError: genresOrder.error,
    loadGenres,

    // Playlists
    playlists,
    playlistsLoading,
    playlistsLoaded,
    playlistsError: playlistsOrder.error,
    loadPlaylists,
    createPlaylist,
    renamePlaylist,
    addToPlaylist,
    setPlaylistTracks,
    removeFromPlaylist,
    playlistWrites,
    deletePlaylist,
    addToPlaylistSongIds,
    requestAddToPlaylist,
    closeAddToPlaylist,

    // Drill-down fetches
    fetchAlbum,
    fetchAlbumsSongs,
    fetchArtist,
    fetchGenreSongs,
    fetchGenreAlbums,
    fetchPlaylist,
    fetchPlaylistsContaining,

    // Search
    searchTerm,
    lastSearchTerm,
    searchResults,
    searchLoading,
    hasSearched,
    searchFailed,
    searchEmpty,
    search,
    clearSearch,

    // Scan state (pushed with the storage list) and availability (the audio state)
    isScanning,
    availability,
    catalogReady,
    activeStorageTrackCount,
    rescan,

    // Network shares
    shares,
    loadShares,
    addShare,
    updateShare,
    removeShare,
    discoverServers,
    browseShare,

    // USB keys (the list is a view over `storages`)
    usbDevices,
    renameUsbDevice,
    forgetUsbDevice,

    // Storage spaces (the catalog scope)
    storages,
    browsableStorages,
    separateStorages,
    disconnectedStorage,
    unindexedStorage,
    activeLibraryId,
    loadStorages,
    handleStoragesEvent,
    handleCoverFound,

    // UI
    activeTab,
  };
});
