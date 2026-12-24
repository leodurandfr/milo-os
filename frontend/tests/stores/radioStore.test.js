// frontend/tests/stores/radioStore.test.js
/**
 * radioStore owns the derived view of the radio source: what "the current
 * station" is (the state's `details.station` enriched by locally-edited
 * favorites), what the recognized track is, progressive rendering of results, the top-stations
 * cache and the network-error retry policy.
 *
 * The pass-through actions (play/stop/favorite) are covered only where the
 * store decides something — the payload enrichment and what a WS delta refetches.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { useRadioStore } from '@/stores/radioStore';
import { useUnifiedAudioStore } from '@/stores/unifiedAudioStore';
import { apiCall } from '@/services/apiCall';
import { RETRY_COUNTRIES } from '@/constants/countries';
import { resetApiCallMock, ok, fail } from '../helpers/apiCallMock';
import { makeSession, publishState } from '../helpers/audioState';

vi.mock('@/services/apiCall', () => import('../helpers/apiCallMock'));

const STATION = (id, extra = {}) => ({
  id,
  name: `Station ${id}`,
  url: `https://stream.example/${id}`,
  country: 'France',
  genre: 'jazz',
  bitrate: 128,
  codec: 'MP3',
  ...extra,
});

/**
 * The store keeps `searchResults` and the raw `favoriteStations` private —
 * publicly they surface as `displayedStations` and the `favoriteStations`
 * computed. Seed them the way the app does: through loadStations() and
 * preloadFavorites().
 */
async function seedSearchResults(store, stations) {
  apiCall.get.mockResolvedValueOnce(ok({ stations, total: stations.length }));
  await store.loadStations();
}

async function seedFavorites(store, stations) {
  apiCall.get.mockResolvedValueOnce(ok({ stations }));
  await store.preloadFavorites({ force: true });
}

const DETAILS_STATION = (id, extra = {}) => ({
  id,
  name: null,
  url: null,
  country: null,
  genre: null,
  favicon: null,
  bitrate: null,
  codec: null,
  ...extra,
});

/** Put the unified store into "radio is playing `station`" without touching the network. */
function playingRadio(station, track = null) {
  publishState(useUnifiedAudioStore(), {
    source: 'radio',
    service: 'running',
    session: makeSession({ phase: 'playing', title: station.name }),
    controls: ['stop'],
    details: { kind: 'radio', station, track },
  });
}

/** The same, for a radio that stopped: still selected, no session, and the
 *  station the backend says `resume_playback` would re-tune. */
function stoppedRadio(station) {
  publishState(useUnifiedAudioStore(), {
    source: 'radio',
    service: 'running',
    controls: ['resume_playback'],
    resume: { title: station.name, artist: null, album: null, artwork: null, duration_ms: null, position_ms: null, idle: false },
    details: { kind: 'radio', station, track: null },
  });
}

describe('radioStore', () => {
  let store;

  beforeEach(() => {
    resetApiCallMock();
    store = useRadioStore();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  describe('currentStation', () => {
    it('is null when radio is not the selected source', () => {
      // Another source's state carries no radio details; a stale radio
      // payload under another source must not surface either.
      publishState(useUnifiedAudioStore(), {
        source: 'spotify',
        service: 'running',
        session: makeSession({ title: 'Some track' }),
        details: { kind: 'radio', station: DETAILS_STATION('s1', { name: 'Leftover' }), track: null },
      });

      expect(useUnifiedAudioStore().systemState.source).toBe('spotify');
      expect(store.currentStation).toBeNull();
    });

    it('is null while radio has no station to show', () => {
      publishState(useUnifiedAudioStore(), { source: 'radio', service: 'running' });

      expect(store.currentStation).toBeNull();
    });

    it('builds the station from the state details', () => {
      playingRadio(DETAILS_STATION('s1', { name: 'FIP', country: 'France' }));

      expect(store.currentStation).toMatchObject({
        id: 's1',
        name: 'FIP',
        country: 'France',
      });
    });

    it('prefers the local favorite record over the state details', async () => {
      // A rename done in the UI updates favoriteStations immediately; the
      // backend state still carries the old name until the next broadcast.
      await seedFavorites(store, [STATION('s1', { name: 'My renamed station' })]);
      playingRadio(DETAILS_STATION('s1', { name: 'Stale name' }));

      expect(store.currentStation.name).toBe('My renamed station');
    });
  });

  describe('trackInfo', () => {
    it('exposes the recognized track while radio plays', () => {
      playingRadio(
        DETAILS_STATION('s1'),
        { title: 'So What', artist: 'Miles Davis', artwork: 'https://art/1.jpg' },
      );

      expect(store.trackInfo).toEqual({
        title: 'So What',
        artist: 'Miles Davis',
        artwork: 'https://art/1.jpg',
      });
    });

    it('is null when no track has been recognized', () => {
      playingRadio(DETAILS_STATION('s1'));

      expect(store.trackInfo).toBeNull();
    });

    it('drops the recognized track when the station stops, and keeps the station', () => {
      // The two layers part company on a stop. The station is the identity and
      // the backend republishes it — it is what `resume_playback` re-tunes, and
      // what keeps the player on screen without the component snapshotting it.
      // The recognized song annotates a stream that is running.
      playingRadio(DETAILS_STATION('s1', { name: 'FIP' }), { title: 'So What', artist: null, artwork: null });

      stoppedRadio(DETAILS_STATION('s1', { name: 'FIP' }));

      expect(store.currentStation).toMatchObject({ id: 's1', name: 'FIP' });
      expect(store.trackInfo).toBeNull();
    });

    it('drops the recognized track as soon as radio stops being selected', () => {
      playingRadio(DETAILS_STATION('s1'), { title: 'So What', artist: null, artwork: null });
      expect(store.trackInfo).not.toBeNull();

      publishState(useUnifiedAudioStore(), { source: 'none' });

      expect(store.trackInfo).toBeNull();
      expect(store.currentStation).toBeNull();
    });
  });

  describe('progressive rendering', () => {
    beforeEach(async () => {
      await seedSearchResults(store, Array.from({ length: 100 }, (_, i) => STATION(`s${i}`)));
    });

    it('displays the first page and flags favorites', async () => {
      await seedFavorites(store, [STATION('s3')]);

      expect(store.displayedStations).toHaveLength(40);
      expect(store.hasMoreStations).toBe(true);
      expect(store.displayedStations.find(s => s.id === 's3').is_favorite).toBe(true);
      expect(store.displayedStations.find(s => s.id === 's4').is_favorite).toBe(false);
    });

    it('loadMore extends the page and stops at the result count', () => {
      store.loadMore();
      expect(store.displayedStations).toHaveLength(80);

      store.loadMore();
      expect(store.displayedStations).toHaveLength(100);
      expect(store.hasMoreStations).toBe(false);

      store.loadMore();
      expect(store.displayedStations).toHaveLength(100);
    });
  });

  it('exposes favorites in the order the backend sent them, each marked favorite', async () => {
    await seedFavorites(store, [
      STATION('b', { name: 'Zeta' }),
      STATION('a', { name: 'Alpha' }),
    ]);

    // Deliberately un-alphabetical. The grid, Milo-Mac and Milo-iOS show one
    // list, ordered by the backend; a sort here would fork it.
    expect(store.favoriteStations.map(s => s.name)).toEqual(['Zeta', 'Alpha']);
    expect(store.favoriteStations.every(s => s.is_favorite)).toBe(true);
  });

  describe('loadStations', () => {
    it('stores results and clears the loading flag', async () => {
      apiCall.get.mockResolvedValueOnce(ok({ stations: [STATION('s1')], total: 1 }));

      const promise = store.loadStations();
      expect(store.loading).toBe(true);

      await promise;
      expect(store.loading).toBe(false);
      expect(store.hasError).toBe(false);
      expect(store.displayedStations).toHaveLength(1);
    });

    /**
     * Typing in the search box fires one loadStations per keystroke, each
     * aborting the last. The cancelled call used to run the shared epilogue on
     * its way out — clearing `loading` and nulling the controller — so the
     * search still in flight lost its spinner and could no longer be cancelled
     * by the keystroke after it.
     */
    it('a superseded search leaves the newer one loading', async () => {
      const resolvers = [];
      apiCall.get.mockImplementation(() => new Promise(resolve => resolvers.push(resolve)));

      const first = store.loadStations();
      const second = store.loadStations();
      expect(resolvers).toHaveLength(2);

      // apiCall swallows an AbortController cancellation into this exact shape.
      resolvers[0]({ ok: false, data: null, error: null });
      expect(await first).toBe(false);

      // It bows out in silence — no error banner, no retry loop — and the
      // spinner still belongs to the search that is actually running.
      expect(store.hasError).toBe(false);
      expect(store.searchUnavailable).toBe(false);
      expect(store.loading).toBe(true);

      resolvers[1](ok({ stations: [STATION('s1')], total: 1 }));
      await second;
      expect(store.loading).toBe(false);
      expect(store.displayedStations).toHaveLength(1);
    });

    it('a superseded search leaves the newer one abortable', async () => {
      const signals = [];
      const resolvers = [];
      apiCall.get.mockImplementation((url, { signal }) => {
        signals.push(signal);
        return new Promise(resolve => resolvers.push(resolve));
      });

      const first = store.loadStations();
      store.loadStations();
      resolvers[0]({ ok: false, data: null, error: null });
      await first;

      // A third keystroke must still cancel the second request.
      store.loadStations();
      expect(signals[1].aborted).toBe(true);
    });

    it('serves the unfiltered top-stations list from cache on the second call', async () => {
      apiCall.get.mockResolvedValueOnce(ok({ stations: [STATION('s1')], total: 1 }));
      await store.loadStations();

      await store.loadStations();

      expect(apiCall.get).toHaveBeenCalledTimes(1);
      expect(store.displayedStations).toHaveLength(1);
    });

    it('a search that lands after the field was cleared back to the cached top stations is dropped', async () => {
      // Emptying the field is served from the cache with no request of its
      // own, so nothing else retires the search still in flight: landing, it
      // drew jazz stations under an empty field.
      apiCall.get.mockResolvedValueOnce(ok({ stations: [STATION('top1')], total: 1 }));
      await store.loadStations();
      let resolveSearch;
      apiCall.get.mockImplementationOnce(() => new Promise(resolve => { resolveSearch = resolve; }));
      store.searchQuery = 'jazz';
      const search = store.loadStations();

      store.searchQuery = '';
      await store.loadStations();
      resolveSearch(ok({ stations: [STATION('jazz1')], total: 1 }));
      await search;

      expect(store.displayedStations.map(s => s.id)).toEqual(['top1']);
      expect(store.loading).toBe(false);
    });

    it('refetches once the top-stations cache has expired', async () => {
      vi.useFakeTimers();
      apiCall.get.mockResolvedValue(ok({ stations: [STATION('s1')], total: 1 }));

      await store.loadStations();
      vi.advanceTimersByTime(3 * 60 * 1000 + 1);
      await store.loadStations();

      expect(apiCall.get).toHaveBeenCalledTimes(2);
    });

    it('bypasses the cache as soon as a filter is active', async () => {
      apiCall.get.mockResolvedValue(ok({ stations: [STATION('s1')], total: 1 }));
      await store.loadStations();

      store.searchQuery = 'jazz';
      await store.loadStations();

      expect(apiCall.get).toHaveBeenCalledTimes(2);
      expect(apiCall.get).toHaveBeenLastCalledWith(
        '/api/radio/stations',
        expect.objectContaining({ params: expect.objectContaining({ query: 'jazz' }) }),
      );
    });

    it('flags the search unavailable when the directory reports api_error', async () => {
      apiCall.get.mockResolvedValueOnce(ok({ api_error: true, stations: [], total: 0 }));

      const result = await store.loadStations();

      expect(result).toBe(false);
      expect(store.searchUnavailable).toBe(true);
      expect(store.hasError).toBe(true);
    });

    it('flags the search unavailable when the request fails at TCP level (status null)', async () => {
      apiCall.get.mockResolvedValueOnce(fail('Network Error', null));

      await store.loadStations();

      expect(store.searchUnavailable).toBe(true);
      expect(store.hasError).toBe(true);
    });

    it('leaves the search available on an HTTP error status', async () => {
      apiCall.get.mockResolvedValueOnce(fail('Bad request', 400));

      await store.loadStations();

      expect(store.hasError).toBe(true);
      expect(store.searchUnavailable).toBe(false);
    });

  });

  /**
   * The directory retry is armed by the search and must end with it: left
   * running, every attempt flipped the search's `loading` back on behind the
   * favorites grid, twelve times over while radio-browser.info was down.
   */
  describe('leaveSearch', () => {
    beforeEach(() => {
      vi.useFakeTimers();
      publishState(useUnifiedAudioStore(), { source: 'radio', service: 'running' });
    });

    it('leaving the search stops the directory retry and leaves loading false', async () => {
      apiCall.get.mockResolvedValue(ok({ api_error: true, stations: [], total: 0 }));
      await store.loadStations();

      store.leaveSearch();
      await vi.advanceTimersByTimeAsync(60_000);

      expect(apiCall.get).toHaveBeenCalledTimes(1);
      expect(store.loading).toBe(false);
    });

    it('leaving the search mid-request aborts it and arms no retry', async () => {
      let signal;
      let resolve;
      apiCall.get.mockImplementation((url, options) => {
        signal = options.signal;
        return new Promise(r => { resolve = r; });
      });

      const pending = store.loadStations();
      store.leaveSearch();
      expect(signal.aborted).toBe(true);
      expect(store.loading).toBe(false);

      // apiCall swallows an AbortController cancellation into this exact shape.
      resolve({ ok: false, data: null, error: null });
      await pending;
      await vi.advanceTimersByTimeAsync(60_000);

      expect(apiCall.get).toHaveBeenCalledTimes(1);
      expect(store.hasError).toBe(false);
    });
  });

  describe('preloadFavorites', () => {
    it('fetches once and marks favorites initialised', async () => {
      apiCall.get.mockResolvedValue(ok({ stations: [STATION('s1')] }));

      await store.preloadFavorites();
      await store.preloadFavorites();

      expect(apiCall.get).toHaveBeenCalledTimes(1);
      expect(store.favoritesInitialized).toBe(true);
    });

    it('refetches when forced, as the resync path does', async () => {
      apiCall.get.mockResolvedValue(ok({ stations: [STATION('s1')] }));
      await store.preloadFavorites();

      await store.preloadFavorites({ force: true });

      expect(apiCall.get).toHaveBeenCalledTimes(2);
      // Favorites stay initialised during the refetch so the view keeps its data.
      expect(store.favoritesInitialized).toBe(true);
    });
  });

  describe('play / favorite payloads', () => {
    // Play goes through the one command transport, as the player's buttons do:
    // a refusal then raises the same banner (commandError) from the grid.
    it('sends the full station object when the store already knows it', async () => {
      // Lets the backend play a station that is not in its own catalog
      // (custom or search-only result) without a second lookup.
      const station = STATION('s1');
      await seedSearchResults(store, [station]);
      apiCall.post.mockResolvedValueOnce(ok({ status: 'success' }));

      await store.playStation('s1');

      expect(apiCall.post).toHaveBeenCalledWith(
        '/api/audio/control/radio',
        { command: 'play_station', data: { station_id: 's1', station } },
        expect.anything(),
      );
    });

    it('falls back to the bare id for an unknown station', async () => {
      apiCall.post.mockResolvedValueOnce(ok({ status: 'success' }));

      await store.playStation('unknown');

      expect(apiCall.post).toHaveBeenCalledWith(
        '/api/audio/control/radio',
        { command: 'play_station', data: { station_id: 'unknown' } },
        expect.anything(),
      );
    });

    it('reports a refused play as the player reports a refused command', async () => {
      apiCall.post.mockResolvedValueOnce(fail('MPV not connected', 400));

      expect(await store.playStation('s1')).toBe(false);
      expect(useUnifiedAudioStore().commandError).toEqual({ source: 'radio', command: 'play_station' });
    });

    it('reports a refused stop the same way', async () => {
      apiCall.post.mockResolvedValueOnce(fail('MPV not connected', 400));

      expect(await store.stopPlayback()).toBe(false);
      expect(apiCall.post).toHaveBeenCalledWith(
        '/api/audio/control/radio', { command: 'stop', data: {} }, expect.anything(),
      );
      expect(useUnifiedAudioStore().commandError).toEqual({ source: 'radio', command: 'stop' });
    });

    it('toggleFavorite removes a station that is already a favorite', async () => {
      await seedFavorites(store, [STATION('s1')]);
      apiCall.delete.mockResolvedValueOnce(ok({ status: 'success' }));

      await store.toggleFavorite('s1');

      expect(apiCall.delete).toHaveBeenCalledWith('/api/radio/favorites/s1', expect.anything());
      expect(apiCall.post).not.toHaveBeenCalled();
    });

    it('toggleFavorite adds a station that is not yet a favorite', async () => {
      apiCall.post.mockResolvedValueOnce(ok({ status: 'success' }));

      await store.toggleFavorite('s1');

      expect(apiCall.post).toHaveBeenCalledWith(
        '/api/radio/favorites',
        { station_id: 's1' },
        expect.anything(),
      );
      expect(apiCall.delete).not.toHaveBeenCalled();
    });
  });

  describe('custom stations', () => {
    it('keeps the local results intact when the removal fails', async () => {
      await seedSearchResults(store, [STATION('custom1')]);
      apiCall.delete.mockResolvedValueOnce(fail('Not found', 404));

      expect(await store.removeCustomStation('custom1')).toBe(false);
      expect(store.displayedStations).toHaveLength(1);
    });

    it('reports a refused creation as a verdict, carrying no text', async () => {
      // The route raises a 400 on a refused creation — a 200 carrying a false
      // flag is a shape it cannot produce. The detail is English and apiCall
      // has already logged it; carrying it back would put it on screen ahead
      // of `radio.manageStation.addFailed`, which is the string the user's
      // language has.
      apiCall.post.mockResolvedValueOnce(fail('Invalid URL', 400));

      const result = await store.addCustomStation({ name: 'Bad', url: 'invalid' });

      expect(result).toEqual({ success: false });
    });

    it('sends the creation as multipart form data', async () => {
      apiCall.post.mockResolvedValueOnce(ok({ status: 'success', station: STATION('custom1') }));

      await store.addCustomStation({ name: 'My Station', url: 'https://stream.example' });

      const [url, body, options] = apiCall.post.mock.calls[0];
      expect(url).toBe('/api/radio/custom');
      expect(body).toBeInstanceOf(FormData);
      expect(body.get('name')).toBe('My Station');
      // Defaults to enabled — the backend expects the field on every creation.
      expect(body.get('shazam_enabled')).toBe('true');
      expect(options.headers).toEqual({ 'Content-Type': 'multipart/form-data' });
    });
  });

  describe('handleFavoriteEvent', () => {
    it('adds without touching the loading flag the search view reads', async () => {
      // The ⊕ is tapped from the search view, and `loading` is shared with
      // it: refetching through loadStations() would blank the results grid the
      // user is looking at. The favorites still have to be re-read, because the
      // backend decides where the new station sits.
      await seedSearchResults(store, [STATION('s1'), STATION('s2')]);
      let loadingWhileFetching = false;
      apiCall.get.mockImplementationOnce(async () => {
        loadingWhileFetching = store.loading;
        return ok({ stations: [STATION('s1')] });
      });

      await store.handleFavoriteEvent('s1', true);

      expect(loadingWhileFetching).toBe(false);
      expect(store.favoriteStations.map(s => s.id)).toEqual(['s1']);
      expect(store.displayedStations).toHaveLength(2);
    });

    it('a favorite removed while browsing search results leaves the search loading flag alone', async () => {
      // The ✓ in the bar (or Milo-Mac / Milo-iOS) releases a favorite while the
      // search view is open: the refetch must not blank the results grid.
      await seedSearchResults(store, [STATION('s1'), STATION('s2')]);
      await seedFavorites(store, [STATION('s1'), STATION('s2')]);
      let loadingWhileFetching = null;
      apiCall.get.mockImplementationOnce(async () => {
        loadingWhileFetching = store.loading;
        return ok({ stations: [STATION('s2')] });
      });

      await store.handleFavoriteEvent('s1', false);

      expect(loadingWhileFetching).toBe(false);
      expect(store.favoriteStations.map(s => s.id)).toEqual(['s2']);
      expect(store.displayedStations).toHaveLength(2);
    });

    it('a favorite removed after a failed search keeps the search error showing', async () => {
      await seedFavorites(store, [STATION('s1'), STATION('s2')]);
      apiCall.get.mockResolvedValueOnce(fail('Bad request', 400));
      await store.loadStations();
      apiCall.get.mockResolvedValueOnce(ok({ stations: [STATION('s2')] }));

      await store.handleFavoriteEvent('s1', false);

      expect(store.hasError).toBe(true);
      expect(store.favoriteStations.map(s => s.id)).toEqual(['s2']);
    });

    it('a forced favorites refetch does not join a request that left before the event', async () => {
      // A resync's GET may have been answered before the removal reached the
      // backend: joining it would keep the station that was just released.
      let answerFirst;
      apiCall.get.mockImplementationOnce(
        () => new Promise(resolve => { answerFirst = resolve; }),
      );
      const firstFetch = store.preloadFavorites({ force: true });
      let firstAnsweredBeforeSecondLeft = false;
      apiCall.get.mockImplementationOnce(async () => {
        firstAnsweredBeforeSecondLeft = store.favoriteStations.length === 2;
        return ok({ stations: [STATION('s2')] });
      });

      const removal = store.handleFavoriteEvent('s1', false);
      answerFirst(ok({ stations: [STATION('s1'), STATION('s2')] }));
      await Promise.all([firstFetch, removal]);

      expect(apiCall.get).toHaveBeenCalledTimes(2);
      expect(firstAnsweredBeforeSecondLeft).toBe(true);
      expect(store.favoriteStations.map(s => s.id)).toEqual(['s2']);
    });

    it('keeps an edited station under "Modified stations" when its favorite is removed', async () => {
      // An edit outlives its favorite on the backend: a station released by
      // mistake keeps the image the user chose, listed in Réglages.
      apiCall.get.mockResolvedValueOnce(ok({ s1: STATION('s1', { name: 'Renamed' }) }));
      await store.loadRadioSettingsData();
      apiCall.get.mockClear();
      apiCall.get.mockResolvedValue(ok({ stations: [] }));

      await store.handleFavoriteEvent('s1', false);

      expect(store.customStations.s1.name).toBe('Renamed');
      expect(apiCall.get).not.toHaveBeenCalledWith('/api/radio/custom', expect.anything());
    });
  });

  describe('handleMetadataModified', () => {
    it('updates the station in both the favorites and the search list', async () => {
      await seedFavorites(store, [STATION('s1')]);
      await seedSearchResults(store, [STATION('s1'), STATION('s2')]);
      apiCall.get.mockResolvedValueOnce(ok({ stations: [{ ...STATION('s1'), name: 'Renamed' }] }));

      await store.handleMetadataModified({ ...STATION('s1'), name: 'Renamed' });

      expect(store.favoriteStations[0].name).toBe('Renamed');
      expect(store.favoriteStations[0].is_favorite).toBe(true);
      expect(store.displayedStations[0].name).toBe('Renamed');
      expect(store.displayedStations[1].name).toBe('Station s2');
    });

    it('refetches the favorites after a rename, because the name is the sort key', async () => {
      // The rename lands in the grid immediately, but it also moves the station
      // in the backend's order, which is the grid's. Only
      // the backend can say where it went now, so the list is re-read rather
      // than re-sorted here.
      await seedFavorites(store, [STATION('s1', { name: 'Alpha' }), STATION('s2', { name: 'Beta' })]);
      apiCall.get.mockResolvedValueOnce(ok({
        stations: [STATION('s2', { name: 'Beta' }), STATION('s1', { name: 'Zeta' })],
      }));

      await store.handleMetadataModified({ ...STATION('s1'), name: 'Zeta' });

      expect(apiCall.get).toHaveBeenLastCalledWith(
        '/api/radio/stations',
        expect.objectContaining({ params: { favorites_only: true } }),
      );
      expect(store.favoriteStations.map(s => s.name)).toEqual(['Beta', 'Zeta']);
    });

    it('leaves a station that is not a favorite alone, with no refetch', async () => {
      await seedSearchResults(store, [STATION('s1')]);
      apiCall.get.mockClear();

      await store.handleMetadataModified({ ...STATION('s1'), name: 'Renamed' });

      expect(apiCall.get).not.toHaveBeenCalled();
    });

    it('leaves the custom dict alone until the settings view has asked for it', () => {
      // Editing a station is what creates a custom entry, so the dict must
      // refresh — but only once something is displaying it. Refetching for a
      // view that was never opened is a request nobody reads.
      store.handleMetadataModified(STATION('s1'));

      expect(apiCall.get).not.toHaveBeenCalled();
    });

    it('refreshes the custom dict once it has been loaded', async () => {
      apiCall.get.mockResolvedValueOnce(ok({ custom1: STATION('custom1') }));
      await store.loadRadioSettingsData();
      apiCall.get.mockResolvedValueOnce(ok({ custom1: { ...STATION('custom1'), name: 'Renamed' } }));

      store.handleMetadataModified({ ...STATION('custom1'), name: 'Renamed' });
      await vi.waitFor(() => expect(store.customStations.custom1.name).toBe('Renamed'));

      // The dict is refetched, not patched: the event carries the station, not
      // whether it has just become a custom entry.
      expect(apiCall.get).toHaveBeenLastCalledWith('/api/radio/custom', expect.anything());
    });
  });

  describe('loadCountries', () => {
    // The search's country filter and the custom-station form read the list
    // from here. A failure that read as "still loading" left the dropdown
    // promising a list nothing was fetching, with no way to ask again.
    const COUNTRIES = [{ name: 'France', iso_3166_1: 'FR', stationcount: 900 }];

    it('says a failed list failed, and loads it on the next ask', async () => {
      apiCall.get.mockResolvedValueOnce(fail('All mirrors unreachable', 503));
      expect(await store.loadCountries()).toBe(false);
      expect(store.countriesStatus).toBe('failed');
      expect(store.countries).toEqual([]);

      apiCall.get.mockResolvedValueOnce(ok(COUNTRIES));
      expect(await store.loadCountries()).toBe(true);
      expect(store.countriesStatus).toBe('loaded');
    });

    it('reads an empty answer as a failure: the route answers one when RadioBrowser is unreachable', async () => {
      apiCall.get.mockResolvedValueOnce(ok([]));
      expect(await store.loadCountries()).toBe(false);
      expect(store.countriesStatus).toBe('failed');
    });

    it('asks once for every caller, and never again once the list is in', async () => {
      // The search and the form open it independently; a second request while
      // one is in flight would race it to the same refs.
      let answer;
      apiCall.get.mockReturnValueOnce(new Promise(resolve => { answer = resolve; }));
      const first = store.loadCountries();
      const second = store.loadCountries();
      expect(store.countriesStatus).toBe('loading');
      answer(ok(COUNTRIES));
      expect(await Promise.all([first, second])).toEqual([true, true]);

      await store.loadCountries();
      expect(apiCall.get).toHaveBeenCalledTimes(1);
      expect(apiCall.get).toHaveBeenCalledWith('/api/radio/countries', expect.anything());
    });

    const countryRequests = () =>
      apiCall.get.mock.calls.filter(([url]) => url === '/api/radio/countries').length;

    async function failCountries() {
      apiCall.get.mockResolvedValueOnce(fail('All mirrors unreachable', 503));
      await store.loadCountries();
    }

    it("the search's Retry line asks for the list again and filters nothing", async () => {
      // A retry line taken for a country ran a search filtered on a country
      // nobody has, and drew an empty directory.
      await failCountries();
      store.countryFilter = 'DE';
      apiCall.get.mockResolvedValueOnce(ok(COUNTRIES));

      expect(store.setCountryFilter(RETRY_COUNTRIES)).toBe(false);
      expect(store.countryFilter).toBe('DE');
      expect(countryRequests()).toBe(2);

      expect(store.setCountryFilter('FR')).toBe(true);
      expect(store.countryFilter).toBe('FR');
    });

    it("the station form's Retry line asks for the list again and keeps the country held", async () => {
      // The custom-station form saved whatever its dropdown held as the
      // station's countrycode.
      await failCountries();
      apiCall.get.mockResolvedValueOnce(ok(COUNTRIES));

      expect(store.pickCountry(RETRY_COUNTRIES, 'DE')).toBe('DE');
      expect(countryRequests()).toBe(2);
      expect(store.pickCountry('FR', 'DE')).toBe('FR');
    });

    it("the directory's Retry asks again for the countries that failed with it, not for those in", async () => {
      await failCountries();
      apiCall.get.mockResolvedValueOnce(ok(COUNTRIES));
      apiCall.get.mockResolvedValueOnce(ok({ stations: [STATION(1)], total: 1 }));
      await store.retryDirectory();
      expect(store.countriesStatus).toBe('loaded');
      expect(apiCall.get).toHaveBeenLastCalledWith('/api/radio/stations', expect.anything());

      apiCall.get.mockResolvedValueOnce(ok({ stations: [STATION(1)], total: 1 }));
      store.countryFilter = 'FR';
      await store.retryDirectory();
      expect(countryRequests()).toBe(2);
    });
  });
});

describe('radioStore — an edit saved with an image', () => {
  let store;
  const image = new File(['x'], 'small.png', { type: 'image/png' });
  const sent = () => apiCall.post.mock.calls.map(([, body]) => [body.get('name'), body.has('image')]);

  beforeEach(() => {
    resetApiCallMock();
    store = useRadioStore();
  });

  it('is kept when the server refuses the image, and says why it did', async () => {
    // The refusal covers the whole request: every later edit carried the same
    // image and was lost with it, the one sent on leaving included.
    apiCall.post.mockImplementation(async (url, body) =>
      (body.has('image') ? fail('Image too small', 400) : ok({ station: {} })));

    const outcome = await store.saveStation({ name: 'FIP Jazz' }, image);

    expect(sent()).toEqual([['FIP Jazz', true], ['FIP Jazz', false]]);
    expect(outcome).toEqual({ success: true, imageRefusal: 'Image too small' });
  });

  it('does not blame the image for a refusal of the fields', async () => {
    apiCall.post.mockResolvedValue(fail('Invalid URL', 400));

    expect(await store.saveStation({ name: 'FIP' }, image)).toEqual({ success: false, imageRefusal: null });
  });

  it('keeps the image for the next save when the write itself failed', async () => {
    apiCall.post.mockResolvedValue(fail('Disk full', 500));
    const errorRef = { value: null };

    expect(await store.saveStation({ name: 'FIP' }, image, { errorRef })).toEqual({ success: false, imageRefusal: null });
    expect(sent()).toHaveLength(1);
    expect(errorRef.value).toBe('Disk full');
  });
});
