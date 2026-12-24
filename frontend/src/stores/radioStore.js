// frontend/src/stores/radioStore.js
import { defineStore } from 'pinia';
import { ref, computed } from 'vue';
import { useUnifiedAudioStore } from './unifiedAudioStore';
import { logger } from '@/services/logger';
import { apiCall } from '@/services/apiCall';
import { RETRY_COUNTRIES } from '@/constants/countries';

export const useRadioStore = defineStore('radio', () => {
  // === STATE ===

  // Search results (simple array from API)
  const searchResults = ref([]);

  // How many stations to display (progressive rendering)
  const displayedCount = ref(40);

  // Total available from last search

  // Favorite stations (dedicated storage, loaded from backend)
  const favoriteStations = ref([]);

  // UI state
  const loading = ref(false);
  const hasError = ref(false);
  // Named after the outcome rather than a cause, because it has two: the
  // directory (radio-browser.info) answering `api_error`, and the backend
  // itself being unreachable. Either way the *search* is what stops working —
  // favourites are local and a tuned stream comes from the station's own host,
  // so neither is affected. A dead link is a different fact again, reported at
  // the source level by the state's `availability.radio`.
  const searchUnavailable = ref(false);
  const favoritesInitialized = ref(false);

  // Auto-retry timer for network errors — bounded: it gives up after
  // MAX_RETRY_ATTEMPTS or as soon as the user leaves the radio source
  // (the store never unmounts), the error state offers a manual retry.
  let retryTimer = null;
  let retryAttempts = 0;
  const RETRY_INTERVAL_MS = 5000;
  const MAX_RETRY_ATTEMPTS = 12;

  // Active filters
  const searchQuery = ref('');
  const countryFilter = ref('');
  const genreFilter = ref('');

  // Custom stations dict for settings view (modified + manually added).
  // Only fetched once the settings view has asked for it; the loaded flag gates
  // the WS refresh and the resync so an unopened view costs nothing.
  const customStations = ref({});
  const customStationsLoaded = ref(false);

  // The search filter's genres, served by the backend (GET /api/radio/genres).
  const genres = ref([]);

  // The search filter's countries, served by the backend from RadioBrowser
  // (GET /api/radio/countries) — so, unlike the genres, they can fail. Held
  // here for the app's life, as the genres are: asked once, and again only
  // after a failure. `countriesStatus` is what the dropdowns say meanwhile:
  // 'idle' | 'loading' | 'loaded' | 'failed'.
  const countries = ref([]);
  const countriesStatus = ref('idle');
  let countriesRequest = null;

  // Top stations cache (3 minutes, memory only)
  const topStationsCache = ref(null);
  const topStationsCacheTimestamp = ref(null);
  const CACHE_DURATION_MS = 3 * 60 * 1000; // 3 minutes

  // AbortController to cancel ongoing requests
  let currentAbortController = null;

  // === COMPUTED PROPERTIES ===

  // The radio's content, while radio is the selected source: the station
  // (tuned, or the one `resume_playback` would re-tune) and the song
  // recognized in its stream.
  const radioDetails = computed(() => {
    const state = useUnifiedAudioStore().systemState;
    if (state.source !== 'radio' || state.details?.kind !== 'radio') return null;
    return state.details;
  });

  // The station on the wire, enriched with the local favorite record — a rename
  // done in the UI lands there at once, before the backend's next state.
  const currentStation = computed(() => {
    const station = radioDetails.value?.station;
    if (!station?.id) return null;
    const local = favoriteStations.value.find(s => s.id === station.id);
    return {
      id: station.id,
      name: local?.name ?? station.name,
      url: local?.url ?? station.url,
      country: local?.country ?? station.country,
      genre: local?.genre ?? station.genre,
      favicon: local?.favicon ?? station.favicon,
      bitrate: local?.bitrate ?? station.bitrate,
      codec: local?.codec ?? station.codec,
    };
  });

  // The recognized song (in-band, Radio France or Shazam). A stopped radio carries none.
  const trackInfo = computed(() => {
    const track = radioDetails.value?.track;
    if (!track?.title) return null;
    return {
      title: track.title,
      artist: track.artist || '',
      artwork: track.artwork || null,
    };
  });

  // Displayed stations (slice of search results for progressive rendering)
  const displayedStations = computed(() => {
    return searchResults.value
      .slice(0, displayedCount.value)
      .map(station => ({
        ...station,
        is_favorite: isFavorite(station.id)
      }));
  });

  const hasMoreStations = computed(() => {
    return displayedCount.value < searchResults.value.length;
  });

  // Display order is the backend's, not ours: `/api/radio/stations` already
  // returns the favorites sorted by name, the order Milo-Mac and Milo-iOS show
  // too. A second sort here would let the grid disagree with them.
  const enrichedFavorites = computed(() => {
    return favoriteStations.value.map(station => ({ ...station, is_favorite: true }));
  });

  // === HELPER FUNCTIONS ===

  /**
   * Check if a station is in favorites
   */
  function isFavorite(stationId) {
    return favoriteStations.value.some(s => s.id === stationId);
  }

  /**
   * Check if top stations cache is valid
   */
  function isTopStationsCacheValid() {
    if (!topStationsCache.value || !topStationsCacheTimestamp.value) {
      return false;
    }
    const cacheAge = Date.now() - topStationsCacheTimestamp.value;
    return cacheAge < CACHE_DURATION_MS;
  }

  // === ACTIONS ===

  /**
   * Set loading state (used by components to indicate loading before async operations)
   */
  function setLoading(value) {
    loading.value = value;
  }

  /**
   * Reset search filters to defaults
   */
  function resetFilters() {
    searchQuery.value = '';
    countryFilter.value = '';
    genreFilter.value = '';
  }

  /**
   * Leave the search view: what it armed ends with it. Its retry and its
   * request in flight both drive `loading`, so either one outliving the view
   * would keep flipping a flag nothing on screen reads any more.
   */
  function leaveSearch() {
    stopRetry();
    if (currentAbortController) {
      currentAbortController.abort();
      // Nulled so the cancelled request bows out as superseded: still current,
      // it would fall into the failure branch with no error to read.
      currentAbortController = null;
    }
    loading.value = false;
    resetFilters();
  }

  function startRetry() {
    if (retryTimer !== null) return;
    retryAttempts = 0;
    retryTimer = setInterval(() => {
      if (loading.value) return; // Prevent concurrent requests
      const unifiedStore = useUnifiedAudioStore();
      if (unifiedStore.systemState.source !== 'radio' || retryAttempts >= MAX_RETRY_ATTEMPTS) {
        stopRetry();
        return;
      }
      retryAttempts += 1;
      logger.debug('radio', `Auto-retrying after network error (${retryAttempts}/${MAX_RETRY_ATTEMPTS})...`);
      loadStations();
    }, RETRY_INTERVAL_MS);
  }

  function stopRetry() {
    if (retryTimer !== null) {
      clearInterval(retryTimer);
      retryTimer = null;
    }
  }

  // Guard against concurrent preload calls
  let preloadPromise = null;

  /**
   * Load the favorites list — at app boot (fire-and-forget, like
   * podcastStore.preloadSubscriptionsList), so they are there the moment Radio
   * opens, and again on every refetch (WS delta, rename, resync).
   *
   * force=true refetches even when already initialized (reconnect/tab-visible
   * resync, a favorite_* WS delta) and chains a fresh GET after any in-flight
   * one: a request that left before the change may answer without it.
   * favoritesInitialized stays true during the refetch so FavoritesView
   * doesn't flash skeletons.
   */
  async function preloadFavorites({ force = false } = {}) {
    if (favoritesInitialized.value && !force) return true;
    if (preloadPromise && !force) return preloadPromise;
    const previous = preloadPromise;
    const mine = (async () => {
      // Its own caller hears how it ended; this one only needs it settled.
      if (previous) await previous.catch(() => false);
      const result = await apiCall.get('/api/radio/stations', {
        category: 'radio',
        message: 'Error preloading favorites',
        params: { favorites_only: true },
      });
      if (result.ok) {
        favoriteStations.value = result.data.stations;
        favoritesInitialized.value = true;
        logger.debug('radio', `Preloaded ${favoriteStations.value.length} favorites`);
      }
      return result.ok;
    })();
    preloadPromise = mine;
    const loaded = await mine;
    if (preloadPromise === mine) preloadPromise = null;
    return loaded;
  }

  /**
   * Load stations according to active filters. The favorites have their own
   * path, preloadFavorites, which never touches the grid's `loading` flag.
   */
  async function loadStations() {
    loading.value = true;
    hasError.value = false;

    // Check if this is a top stations request (no filters)
    const isTopStationsRequest = !searchQuery.value && !countryFilter.value && !genreFilter.value;

    // Use cache for top stations if valid
    if (isTopStationsRequest && isTopStationsCacheValid()) {
      const cacheAge = Math.round((Date.now() - topStationsCacheTimestamp.value) / 1000);
      logger.debug('radio', `Using cached top stations (age: ${cacheAge}s)`);

      // A search still in flight is older than this answer: landing after it,
      // it would draw its results under the field just emptied.
      if (currentAbortController) {
        currentAbortController.abort();
        currentAbortController = null;
      }
      searchResults.value = topStationsCache.value;
      displayedCount.value = 40;
      loading.value = false;
      return true;
    }

    // Cancel previous request if exists
    if (currentAbortController) {
      logger.debug('radio', 'Cancelling previous search request');
      currentAbortController.abort();
    }

    // Held locally as well: after the await, `currentAbortController` may already
    // belong to a newer search, and only identity tells the two apart.
    const ctrl = new AbortController();
    currentAbortController = ctrl;
    const signal = ctrl.signal;

    // Clear old data before API call
    searchResults.value = [];
    displayedCount.value = 40;

    const params = { favorites_only: false };
    if (searchQuery.value) params.query = searchQuery.value;
    if (countryFilter.value) params.country = countryFilter.value;
    if (genreFilter.value) params.genre = genreFilter.value;

    logger.debug('radio', 'Fetching stations from API');
    const result = await apiCall.get('/api/radio/stations', {
      category: 'radio',
      message: 'Error loading stations',
      params,
      signal
    });

    // Superseded: a newer search aborted this one and now owns both the spinner
    // and the controller. Clearing them here would end its loading state early
    // and leave it unabortable.
    if (currentAbortController !== ctrl) {
      logger.debug('radio', 'Search request cancelled');
      return false;
    }

    loading.value = false;
    currentAbortController = null;

    if (result.ok) {
      if (result.data.api_error) {
        searchUnavailable.value = true;
        hasError.value = true;
        startRetry();
        return false;
      }

      searchUnavailable.value = false;
      stopRetry();
      searchResults.value = result.data.stations;
      displayedCount.value = 40;

      if (isTopStationsRequest) {
        topStationsCache.value = result.data.stations;
        topStationsCacheTimestamp.value = Date.now();
        logger.debug('radio', `Cached ${result.data.stations.length} top stations`);
      }

      logger.debug('radio', `Loaded ${result.data.stations.length} stations`);
      return true;
    }

    hasError.value = true;
    searchResults.value = [];

    // No answer at all (status null), or nginx answering for a backend that is
    // down or restarting (502/503/504) → keep retrying
    if (result.error.status === null || [502, 503, 504].includes(result.error.status)) {
      searchUnavailable.value = true;
      startRetry();
    } else {
      stopRetry();
    }
    return false;
  }

  /**
   * Load more stations (increment displayed count)
   */
  function loadMore() {
    const increment = 40;
    const newCount = Math.min(displayedCount.value + increment, searchResults.value.length);
    const added = newCount - displayedCount.value;

    displayedCount.value = newCount;
    logger.debug('radio', `Load more: displaying ${displayedCount.value} / ${searchResults.value.length} stations (added ${added})`);
  }

  // Play and stop go where the player's buttons go: the one command transport
  // (POST /api/audio/control/radio), so a refusal raises the same banner from
  // the grid as from the player. /api/radio/play and /stop stay for Milo-Mac.

  /** Play a station, with its object when the store knows it (custom or search-only). */
  async function playStation(stationId) {
    let station = searchResults.value.find(s => s.id === stationId);
    if (!station) station = favoriteStations.value.find(s => s.id === stationId);
    const params = station ? { station_id: stationId, station } : { station_id: stationId };
    return useUnifiedAudioStore().sendCommand('radio', 'play_station', params);
  }

  /** Stop playback. */
  async function stopPlayback() {
    return useUnifiedAudioStore().sendCommand('radio', 'stop');
  }

  /**
   * Add a station to favorites
   */
  async function addFavorite(stationId) {
    let station = searchResults.value.find(s => s.id === stationId);
    if (!station) station = favoriteStations.value.find(s => s.id === stationId);
    const payload = station ? { station_id: stationId, station } : { station_id: stationId };
    const result = await apiCall.post('/api/radio/favorites', payload, {
      category: 'radio',
      message: 'Error adding favorite',
    });
    return result.ok;
  }

  /**
   * Remove a station from favorites
   */
  async function removeFavorite(stationId) {
    const result = await apiCall.delete(`/api/radio/favorites/${stationId}`, {
      category: 'radio',
      message: 'Error removing favorite',
    });
    return result.ok;
  }

  /**
   * Toggle favorite status
   */
  async function toggleFavorite(stationId) {
    if (isFavorite(stationId)) {
      return await removeFavorite(stationId);
    } else {
      return await addFavorite(stationId);
    }
  }

  /**
   * Add a custom station
   */
  async function addCustomStation(stationData, { errorRef } = {}) {
    const formData = new FormData();
    formData.append('name', stationData.name);
    formData.append('url', stationData.url);
    formData.append('country', stationData.country || '');
    formData.append('countrycode', stationData.countrycode || '');
    formData.append('genre', stationData.genre || '');
    formData.append('bitrate', stationData.bitrate || 0);
    formData.append('codec', stationData.codec || '');
    formData.append('shazam_enabled', (stationData.shazam_enabled !== false).toString());

    if (stationData.image) {
      formData.append('image', stationData.image);
    }

    const result = await apiCall.post('/api/radio/custom', formData, {
      category: 'radio',
      message: 'Error adding custom station',
      errorRef,
      headers: { 'Content-Type': 'multipart/form-data' }
    });

    // The route raises on failure, so result.ok is the whole verdict.
    if (!result.ok) {
      // apiCall has already logged the backend's detail: what comes back here
      // is the verdict, and the wording is the component's to translate.
      return { success: false };
    }
    logger.info('radio', 'Custom station added', result.data.station);
    return { success: true, station: result.data.station };
  }

  /**
   * Remove a custom station
   */
  /**
   * Save a station's edit. `fields` go as they are; `image` is the one just
   * picked, or null.
   *
   * The backend refuses the whole request over an image it cannot use (under
   * 50 px, corrupted), so a refused one is sent again without it: the edit is
   * saved, and `imageRefusal` says why the image was not. A second refusal is
   * the fields' own, and the image is not to blame. Only on a 400: a 500 is the
   * write failing, where the image is still good.
   */
  async function saveStation(fields, image, { errorRef } = {}) {
    const send = (withImage, options) => {
      const formData = new FormData();
      for (const [name, value] of Object.entries(fields)) formData.append(name, value);
      if (withImage) formData.append('image', image);
      return apiCall.post('/api/radio/favorites/modify-metadata', formData, {
        category: 'radio',
        message: 'Auto-save failed',
        ...options,
      });
    };

    if (!image) return { success: (await send(false, { errorRef })).ok, imageRefusal: null };

    const result = await send(true);
    if (result.ok) {
      return { success: true, imageRefusal: null, favicon: result.data.station?.favicon };
    }
    if (result.error?.status !== 400) {
      if (errorRef) errorRef.value = result.error?.detail ?? null;
      return { success: false, imageRefusal: null };
    }
    const { ok } = await send(false, { errorRef });
    return { success: ok, imageRefusal: ok ? result.error.detail : null };
  }

  async function removeCustomStation(stationId, { errorRef } = {}) {
    const result = await apiCall.delete(`/api/radio/custom/${stationId}`, {
      category: 'radio',
      message: 'Error removing custom station',
      errorRef,
    });
    // The route raises on failure, so result.ok is the whole verdict. The
    // grid follows the favorite_removed event the deletion announces.
    if (result.ok) {
      logger.info('radio', `Custom station removed: ${stationId}`);
      return true;
    }
    return false;
  }

  /**
   * Fetch custom stations dict from API (for settings view)
   */
  async function fetchCustomStations() {
    const result = await apiCall.get('/api/radio/custom', {
      category: 'radio',
      message: 'Error loading custom stations',
    });
    // A failure keeps what was shown: an empty map would read as "no custom
    // stations". The flag still flips, so resync() keeps asking for them.
    if (result.ok) customStations.value = result.data || {};
    customStationsLoaded.value = true;
    return result.ok;
  }

  async function loadGenres() {
    const result = await apiCall.get('/api/radio/genres', {
      category: 'radio',
      message: 'Error loading genres',
      checkStatus: true,
    });
    if (result.ok && Array.isArray(result.data.genres)) {
      genres.value = result.data.genres;
    }
  }

  /**
   * Load the countries, unless they are in or on their way: a second caller
   * shares the request in flight. Answers whether they are in.
   *
   * An empty list is a failure: the route answers one when RadioBrowser is
   * unreachable and it holds no cached list, and the directory always lists
   * countries.
   */
  function loadCountries() {
    if (countriesStatus.value === 'loaded') return Promise.resolve(true);
    countriesRequest ??= (async () => {
      countriesStatus.value = 'loading';
      const result = await apiCall.get('/api/radio/countries', {
        category: 'radio',
        message: 'Error loading countries',
      });
      const loaded = result.ok && Array.isArray(result.data) && result.data.length > 0;
      if (loaded) countries.value = result.data;
      // apiCall saw a success and said nothing: say why the dropdown offers Retry.
      else if (result.ok) logger.warn('radio', 'No countries served (RadioBrowser unreachable, nothing cached)');
      countriesStatus.value = loaded ? 'loaded' : 'failed';
      countriesRequest = null;
      return loaded;
    })();
    return countriesRequest;
  }

  /**
   * What a country dropdown holds once `value` is picked from it, `current`
   * being what it held. The line offered after the list failed to load
   * (RETRY_COUNTRIES) asks for the list again and is no country: the
   * dropdown keeps `current`. Any other value is the country picked.
   */
  function pickCountry(value, current) {
    if (value !== RETRY_COUNTRIES) return value;
    loadCountries();
    return current;
  }

  /**
   * The search's country dropdown: answers whether the filter moved, i.e.
   * whether there is a new search to run — never after the retry line, which
   * would otherwise filter the search on a country nobody has.
   */
  function setCountryFilter(value) {
    const country = pickCountry(value, countryFilter.value);
    if (country === countryFilter.value) return false;
    countryFilter.value = country;
    return true;
  }

  /**
   * The directory's Retry button: what failed with the directory is asked
   * again — its stations, and the countries unless they are in already
   * (loadCountries is a no-op then, and shares a request in flight).
   */
  function retryDirectory() {
    loadCountries();
    return loadStations();
  }

  /**
   * Load radio settings data (custom stations only — favorites are already
   * kept fresh via preload + WebSocket events)
   */
  async function loadRadioSettingsData() {
    await fetchCustomStations();
  }

  /**
   * Handle favorite added/removed event from WebSocket
   */
  async function handleFavoriteEvent(stationId, isFavoriteNow) {
    logger.info('radio', `Syncing favorite status: ${stationId} = ${isFavoriteNow}`);

    // Refetched rather than edited in place: the list comes ordered by the
    // backend, and an append would park a new station at the end of the grid
    // rather than at its real position. Through preloadFavorites, not
    // loadStations: the ⊕ and ✓ are usually tapped from the search view, whose
    // results share the `loading` flag — reloading through it would blank the
    // grid the user is looking at. On a removal the custom dict is left alone:
    // an edit outlives its favorite.
    await preloadFavorites({ force: true });
  }

  /**
   * Handle metadata modified event from WebSocket
   */
  async function handleMetadataModified(updatedStation) {
    logger.debug('radio', `Station metadata modified: ${updatedStation.id}`);

    // Update in favoriteStations
    const favIndex = favoriteStations.value.findIndex(s => s.id === updatedStation.id);
    if (favIndex !== -1) {
      favoriteStations.value = [
        ...favoriteStations.value.slice(0, favIndex),
        { ...updatedStation, is_favorite: true },
        ...favoriteStations.value.slice(favIndex + 1)
      ];
    }

    // Update in searchResults
    const searchIndex = searchResults.value.findIndex(s => s.id === updatedStation.id);
    if (searchIndex !== -1) {
      searchResults.value = [
        ...searchResults.value.slice(0, searchIndex),
        { ...searchResults.value[searchIndex], ...updatedStation },
        ...searchResults.value.slice(searchIndex + 1)
      ];
    }

    // Editing a station is what promotes it to (or updates it in) the custom
    // dict, so the whole dict is refetched rather than patched in place: the
    // event carries the station, not whether it is now a custom entry.
    if (customStationsLoaded.value) fetchCustomStations();

    // Last, because the three updates above are local and must not wait on a
    // request: the splice refreshed the card where it already sat, but a rename
    // moves the station in the backend's order, which is the grid's.
    // Resynced silently (see handleFavoriteEvent on the flag).
    if (favIndex !== -1) await preloadFavorites({ force: true });
  }

  async function resync() {
    const outcomes = await Promise.all([
      preloadFavorites({ force: true }),
      customStationsLoaded.value ? fetchCustomStations() : true,
    ]);
    return outcomes.every(Boolean);
  }

  return {
    resync,
    // State
    currentStation,
    trackInfo,
    loading,
    hasError,
    searchUnavailable,
    favoritesInitialized,
    searchQuery,
    countryFilter,
    genreFilter,

    // Getters
    displayedStations,
    hasMoreStations,
    favoriteStations: enrichedFavorites,
    customStations,
    genres,
    countries,
    countriesStatus,

    // Actions
    preloadFavorites,
    loadStations,
    loadRadioSettingsData,
    loadGenres,
    loadCountries,
    pickCountry,
    setCountryFilter,
    retryDirectory,
    loadMore,
    playStation,
    stopPlayback,
    toggleFavorite,
    addCustomStation,
    saveStation,
    removeCustomStation,
    setLoading,
    leaveSearch,
    handleFavoriteEvent,
    handleMetadataModified
  };
});
