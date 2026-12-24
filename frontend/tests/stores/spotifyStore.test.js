// frontend/tests/stores/spotifyStore.test.js
/**
 * spotifyStore is the browser's memory of one account's library. What can
 * break, silently: a list cached for the last account shown under the next one
 * (a guest's cast replaces the signed-in account mid-browse), a listing that stops at its first
 * partial answer and shows a playlist cut short (or one that asks for its
 * tracks from the start again and draws them twice), and the profile screen
 * opening over music someone is listening to, and Spotify's shelves left titled
 * in the language the interface just left.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { nextTick } from 'vue';
import { setActivePinia, createPinia } from 'pinia';
import { useSpotifyStore } from '@/stores/spotifyStore';
import { useUnifiedAudioStore } from '@/stores/unifiedAudioStore';
import { apiCall } from '@/services/apiCall';
import { i18n } from '@/services/i18n';
import { resetApiCallMock, ok, fail } from '../helpers/apiCallMock';
import { publishState, makeSession } from '../helpers/audioState';

vi.mock('@/services/apiCall', () => import('../helpers/apiCallMock'));

const PLAYLIST = 'spotify:playlist:chill';
const TRACK = 'spotify:track:says';
const HOME = {
  status: 'success', account: 'owner', liked_songs_uri: 'x', shortcuts: [], shelves: [],
  playlists: { mine: [], followed: [] },
};
const homeLocales = () =>
  apiCall.get.mock.calls.filter(([url]) => url === '/api/spotify/home').map(([, options]) => options.params.locale);

function details(overrides = {}) {
  return {
    kind: 'spotify', account: 'owner', signing_in: false,
    context_uri: null, context_name: null, track_uri: null, album_uri: null, artists: [],
    shuffle: false, repeat: 'off', ...overrides,
  };
}

const commandsSent = () =>
  apiCall.post.mock.calls
    .filter(([url]) => url === '/api/audio/control/spotify')
    .map(([, body]) => body);

describe('spotifyStore', () => {
  let store;
  let unified;

  const publish = (overrides) => publishState(unified, { source: 'spotify', service: 'running', ...overrides });

  beforeEach(() => {
    setActivePinia(createPinia());
    resetApiCallMock();
    apiCall.get.mockResolvedValue(ok({ status: 'success', items: [], profiles: [] }));
    apiCall.post.mockResolvedValue(ok({ status: 'success' }));
    unified = useUnifiedAudioStore();
    store = useSpotifyStore();
  });

  // A store outlives its test's pinia: its watchers would answer the next
  // test's language change.
  afterEach(() => store.$dispose());

  it('describes the playing track from the session and the details', () => {
    publish({
      session: makeSession({ title: 'Says', artist: 'Nils Frahm' }),
      details: details({ context_uri: PLAYLIST, track_uri: TRACK, album_uri: 'spotify:album:spaces', artists: [{ name: 'Nils Frahm', uri: 'spotify:artist:nils' }] }),
    });

    expect(store.nowPlaying).toMatchObject({
      title: 'Says', artist: 'Nils Frahm', trackUri: TRACK, contextUri: PLAYLIST,
      albumUri: 'spotify:album:spaces', artists: [{ name: 'Nils Frahm', uri: 'spotify:artist:nils' }],
    });
  });

  it('describes the track left behind when no session plays, so the bar comes back with it', () => {
    publish({
      session: null,
      resume: {
        title: 'Says', artist: 'Nils Frahm', album: 'Spaces', artwork: null,
        duration_ms: 523000, position_ms: 30000, idle: false,
      },
      details: details({ context_uri: PLAYLIST, track_uri: TRACK, album_uri: 'spotify:album:spaces' }),
    });

    expect(store.nowPlaying).toMatchObject({
      title: 'Says', artist: 'Nils Frahm', trackUri: TRACK, contextUri: PLAYLIST,
      albumUri: 'spotify:album:spaces',
    });
    expect(store.isPlaying).toBe(false);
  });

  it('describes nothing with neither a session nor a resume point', () => {
    publish({ session: null, resume: null, details: details() });

    expect(store.nowPlaying).toBeNull();
  });

  it('drops what it loaded for one account when another signs in', async () => {
    publish({ details: details() });
    apiCall.get.mockResolvedValueOnce(ok(HOME));
    await store.loadHome();
    expect(store.home).not.toBeNull();

    publish({ details: details({ account: 'guest' }) });
    await nextTick();

    expect(store.home).toBeNull();
    expect(store.contexts).toEqual({});
  });

  it('keeps the home across a stop, for the same account coming back, without asking again', async () => {
    publish({ details: details() });
    apiCall.get.mockResolvedValueOnce(ok(HOME));
    await store.loadHome();

    publishState(unified, { source: 'none', details: null });
    await nextTick();
    expect(store.home).not.toBeNull();

    publish({ details: details() });
    await nextTick();
    await store.loadHome();

    expect(store.home).not.toBeNull();
    expect(homeLocales()).toHaveLength(1);
  });

  it('drops the home kept across a stop when another account signs in', async () => {
    publish({ details: details() });
    apiCall.get.mockResolvedValueOnce(ok(HOME));
    await store.loadHome();

    publishState(unified, { source: 'none', details: null });
    await nextTick();
    publish({ details: details({ account: 'guest' }) });
    await nextTick();

    expect(store.home).toBeNull();
  });

  it('reads a kept home again once it is old, showing the old one meanwhile', async () => {
    vi.useFakeTimers({ toFake: ['Date'] });
    try {
      publish({ details: details() });
      apiCall.get.mockResolvedValueOnce(ok(HOME));
      await store.loadHome();

      vi.setSystemTime(Date.now() + 11 * 60 * 1000);
      let answer;
      apiCall.get.mockReturnValueOnce(new Promise((resolve) => { answer = resolve; }));
      const reading = store.loadHome();
      expect(store.home).toEqual(HOME);

      answer(ok({ ...HOME, liked_songs_uri: 'y' }));
      await reading;
      expect(homeLocales()).toHaveLength(2);
      expect(store.home.liked_songs_uri).toBe('y');
    } finally {
      vi.useRealTimers();
    }
  });

  it('asks nothing of a stopped daemon on a language change, and reads the kept home at the next sign-in', async () => {
    publish({ details: details() });
    apiCall.get.mockResolvedValueOnce(ok(HOME));
    await store.loadHome();
    publishState(unified, { source: 'none', details: null });
    await nextTick();

    i18n.currentLanguage.value = 'portuguese';
    await nextTick();
    expect(homeLocales()).toHaveLength(1);

    publish({ details: details() });
    await nextTick();
    await store.loadHome();
    expect(homeLocales()).toEqual(['en', 'pt-PT']);
    i18n.currentLanguage.value = 'english';
  });

  it("drops the last account's home still in flight, and loads the next account's", async () => {
    publish({ details: details() });
    let answerOwner;
    apiCall.get.mockReturnValueOnce(new Promise((resolve) => { answerOwner = resolve; }));
    const ownerHome = store.loadHome();

    publish({ details: details({ account: 'guest' }) });
    apiCall.get.mockResolvedValueOnce(ok({ ...HOME, account: 'guest' }));
    await store.loadHome();
    answerOwner(ok(HOME));
    await ownerHome;

    expect(homeLocales()).toHaveLength(2);
    expect(store.home.account).toBe('guest');
    expect(store.homeLoading).toBe(false);
  });

  it("marks the state's account as the active profile, with no list read at a switch", () => {
    const owner = { username: 'owner', name: 'Léo', avatar_url: null };
    const guest = { username: 'guest', name: 'Cla', avatar_url: null };
    store.applyProfiles({ data: { source: 'spotify', profiles: [owner, guest] } });
    publish({ details: details({ account: 'guest' }) });

    expect(store.profiles.filter((p) => p.active).map((p) => p.username)).toEqual(['guest']);
    expect(apiCall.get.mock.calls.filter(([url]) => url === '/api/spotify/profiles')).toEqual([]);
  });

  it('keeps a pushed list over a read that answers after it', async () => {
    let answerRead;
    apiCall.get.mockReturnValueOnce(new Promise((resolve) => { answerRead = resolve; }));
    const read = store.resync();

    const guest = { username: 'guest', name: 'Cla', avatar_url: 'https://i.scdn.co/image/cla' };
    store.applyProfiles({ data: { source: 'spotify', profiles: [guest] } });
    answerRead(ok({ status: 'success', profiles: [] }));

    expect(await read).toBe(true);
    expect(store.profiles.map((p) => p.username)).toEqual(['guest']);
  });

  it("asks for Spotify's home in the interface language, and again when it changes", async () => {
    publish({ details: details() });
    i18n.currentLanguage.value = 'french';
    apiCall.get.mockResolvedValue(ok(HOME));
    await store.loadHome();

    i18n.currentLanguage.value = 'portuguese';
    await nextTick();
    await vi.waitFor(() => expect(homeLocales()).toHaveLength(2));

    expect(homeLocales()).toEqual(['fr', 'pt-PT']);
    i18n.currentLanguage.value = 'english';
  });

  it('drops a home asked in the language the interface left, and asks again', async () => {
    publish({ details: details() });
    const answers = [];
    apiCall.get.mockImplementation(() => new Promise((resolve) => answers.push(resolve)));
    i18n.currentLanguage.value = 'french';
    const first = store.loadHome();

    i18n.currentLanguage.value = 'portuguese';
    await vi.waitFor(() => expect(homeLocales()).toEqual(['fr', 'pt-PT']));
    answers[0](ok({ ...HOME, shelves: ['en français'] }));
    await first;
    expect(store.home).toBeNull();
    answers[1](ok(HOME));
    await vi.waitFor(() => expect(store.home).toEqual(HOME));
    i18n.currentLanguage.value = 'english';
  });

  it("asks a track's radio once for two presses, and again after a failure", async () => {
    // Every ⋯ press asks before its menu opens: a second press must wait on the
    // first request, and a failed one must not leave the radio out for good.
    const RADIO = 'spotify:playlist:radio';
    apiCall.get.mockResolvedValueOnce(fail('unavailable', 503));
    expect(await store.trackRadio(TRACK)).toBeNull();

    apiCall.get.mockResolvedValueOnce(ok({ status: 'success', uri: RADIO }));
    const [first, second] = await Promise.all([store.trackRadio(TRACK), store.trackRadio(TRACK)]);

    expect([first, second]).toEqual([RADIO, RADIO]);
    expect(apiCall.get).toHaveBeenCalledTimes(2);
  });

  it('adds a listing\'s tracks as they are described, asking from what it has', async () => {
    // The route as measured: go-librespot describes a listing front to back,
    // and each answer carries the tracks past `after`.
    const listing = ['a', 'b', 'c', 'd', 'e'].map((n) => ({ uri: `spotify:track:${n}` }));
    let described = 0;
    apiCall.get.mockImplementation(async (url, { params }) => {
      described = Math.min(described + 2, listing.length);
      return ok({
        complete: described === listing.length, cached: described, length: listing.length,
        tracks: listing.slice(params.after, described),
      });
    });

    await store.loadContext(PLAYLIST);

    expect(apiCall.get.mock.calls.map(([, options]) => options.params.after)).toEqual([0, 2, 4]);
    expect(store.contexts[PLAYLIST]).toMatchObject({ complete: true, tracks: listing });
  });

  it('gives a listing up once it stops moving, keeping what it has', async () => {
    apiCall.get
      .mockResolvedValueOnce(ok({ complete: false, cached: 1, length: 9, tracks: [{ uri: TRACK }] }))
      .mockResolvedValue(ok({ complete: false, cached: 1, length: 9, tracks: [] }));

    await store.loadContext(PLAYLIST);

    expect(store.contextErrors[PLAYLIST]).toBe('unavailable');
    expect(store.contexts[PLAYLIST].tracks).toEqual([{ uri: TRACK }]);
  });

  it('stops asking once the page that wanted the listing is gone', async () => {
    const controller = new AbortController();
    apiCall.get.mockImplementation(async () => {
      controller.abort();
      return { ok: false, data: null, error: null };
    });

    await store.loadContext(PLAYLIST, { signal: controller.signal });

    expect(apiCall.get).toHaveBeenCalledTimes(1);
    expect(store.contextErrors[PLAYLIST]).toBeUndefined();
  });

  it('lists the queue from the track playing: it, then what follows, never what came before', () => {
    const entry = (name) => ({ uri: `spotify:track:${name}`, title: name, artist: null, thumbnail: null, duration_ms: null });
    publish({
      session: makeSession({ title: 'c' }),
      details: details({ track_uri: 'spotify:track:c', queue: ['a', 'b', 'c', 'd', 'e'].map(entry), queue_index: 2 }),
    });

    expect(store.upNext.map((t) => t.title)).toEqual(['c', 'd', 'e']);

    // A track with nothing around it (one played on its own) is still what plays.
    publish({
      session: makeSession({ title: 'c', artist: 'Nils Frahm' }),
      details: details({ track_uri: 'spotify:track:c', queue: [], queue_index: null }),
    });
    expect(store.upNext.map((t) => [t.uri, t.title, t.artist])).toEqual([['spotify:track:c', 'c', 'Nils Frahm']]);

    // No session: nothing plays.
    publish({ details: details({ queue: [], queue_index: null }) });
    expect(store.upNext).toEqual([]);
  });

  it("keeps the history read for one account from showing under the next", async () => {
    publish({ details: details() });
    const played = [{ uri: TRACK, title: 'Says', artists: [], context_uri: PLAYLIST, played_at: 1 }];
    apiCall.get.mockResolvedValueOnce(ok({ status: 'success', tracks: played }));
    await store.loadHistory();
    expect(store.history).toEqual(played);

    // Two reads in flight: the later one is the one that lands.
    let first;
    apiCall.get.mockReturnValueOnce(new Promise((resolve) => { first = resolve; }));
    const older = store.loadHistory();
    apiCall.get.mockResolvedValueOnce(ok({ status: 'success', tracks: [] }));
    await store.loadHistory();
    first(ok({ status: 'success', tracks: played }));
    await older;
    expect(store.history).toEqual([]);

    // A guest casts while the history of the owner is in flight.
    let answer;
    apiCall.get.mockReturnValueOnce(new Promise((resolve) => { answer = resolve; }));
    const reading = store.loadHistory();
    publish({ details: details({ account: 'guest' }) });
    answer(ok({ status: 'success', tracks: played }));
    await reading;
    expect(store.history).toEqual([]);
  });

  it('plays a track of the history in the context it played in, or on its own', async () => {
    await store.playFromHistory({ uri: TRACK, context_uri: PLAYLIST });
    await store.playFromHistory({ uri: TRACK, context_uri: null });

    expect(commandsSent()).toEqual([
      { command: 'play_context', data: { uri: PLAYLIST, skip_to_uri: TRACK } },
      { command: 'play_context', data: { uri: TRACK } },
    ]);
  });

  // === Search ===

  const results = (title, incomplete = []) => ({
    status: 'success', query: title,
    tracks: [{ uri: TRACK, title }], artists: [], albums: [], playlists: [], incomplete,
  });

  it('keeps the answer of the latest search, whatever order the answers come back in', async () => {
    let first;
    let second;
    apiCall.get
      .mockReturnValueOnce(new Promise((resolve) => { first = resolve; }))
      .mockReturnValueOnce(new Promise((resolve) => { second = resolve; }));

    store.searchTerm = 'daft';
    const older = store.search();
    store.searchTerm = ' daft punk ';
    const newer = store.search();
    second(ok(results('newer')));
    await newer;
    first(ok(results('older')));
    await older;

    expect(store.searchResults.tracks.map((t) => t.title)).toEqual(['newer']);
    expect(store.lastSearchTerm).toBe('daft punk');
    expect(store.searchLoading).toBe(false);
    const asked = apiCall.get.mock.calls.filter(([url]) => url === '/api/spotify/search');
    expect(asked.map(([, options]) => options.params.q)).toEqual(['daft', 'daft punk']);
  });

  it('tells a daemon that cannot search from Spotify refusing, and a rate limit from both', async () => {
    store.searchTerm = 'daft punk';
    const outcomes = [];
    for (const status of [501, 429, 409, 503]) {
      apiCall.get.mockResolvedValueOnce(fail('refused', status));
      await store.search();
      outcomes.push(store.searchError);
    }
    expect(outcomes).toEqual(['unavailable', 'rate_limited', 'not_signed_in', 'failed']);

    apiCall.get.mockResolvedValueOnce(ok(results('back')));
    await store.search();
    expect(store.searchError).toBeNull();
  });

  it('offers the completions of the term, not the term itself, and none once it is cleared', async () => {
    store.searchTerm = 'Daft Punk';
    apiCall.get.mockResolvedValueOnce(ok({
      status: 'success', query: 'Daft Punk', completions: ['daft punk', 'daft punk tron'],
    }));
    await store.suggest();
    expect(store.completions).toEqual(['daft punk tron']);

    store.clearSearch();
    expect(store.completions).toEqual([]);
    expect(store.searchTerm).toBe('');
  });

  it('drops a completion still on its way once the term is searched', async () => {
    let answer;
    apiCall.get.mockReturnValueOnce(new Promise((resolve) => { answer = resolve; }));
    store.searchTerm = 'daft p';
    const asking = store.suggest();

    store.dropCompletions();
    answer(ok({ status: 'success', query: 'daft p', completions: ['daft punk'] }));
    await asking;

    expect(store.completions).toEqual([]);
  });

  it('asks a query once: not again while it is on its way, nor once answered, unless forced', async () => {
    let answer;
    apiCall.get.mockReturnValueOnce(new Promise((resolve) => { answer = resolve; }));
    store.searchTerm = 'daft punk';
    const first = store.search();
    await store.search();
    answer(ok(results('once')));
    await first;
    await store.search();
    const asked = () => apiCall.get.mock.calls.filter(([url]) => url === '/api/spotify/search').length;
    expect(asked()).toBe(1);

    apiCall.get.mockResolvedValueOnce(ok(results('again')));
    await store.search({ force: true });
    expect(asked()).toBe(2);
  });

  it('asks again a query whose answer left a kind out', async () => {
    store.searchTerm = 'daft punk';
    apiCall.get.mockResolvedValueOnce(ok(results('partial', ['artist'])));
    await store.search();
    apiCall.get.mockResolvedValueOnce(ok(results('whole')));
    await store.search();

    expect(apiCall.get.mock.calls.filter(([url]) => url === '/api/spotify/search')).toHaveLength(2);
    expect(store.searchResults.tracks.map((t) => t.title)).toEqual(['whole']);
  });

  it('keeps a blank term as typed when it clears the results', async () => {
    store.searchTerm = 'daft punk';
    apiCall.get.mockResolvedValueOnce(ok(results('gone')));
    await store.search();

    store.searchTerm = ' ';
    store.clearSearch({ keepTerm: true });
    expect(store.searchTerm).toBe(' ');
    expect(store.hasSearched).toBe(false);
    expect(store.searchResults.tracks).toEqual([]);
  });

  it("clears a failure as soon as the next search leaves, not when it answers", async () => {
    store.searchTerm = 'daft punk';
    apiCall.get.mockResolvedValueOnce(fail('refused', 503));
    await store.search();
    expect(store.searchError).toBe('failed');

    let answer;
    apiCall.get.mockReturnValueOnce(new Promise((resolve) => { answer = resolve; }));
    const retrying = store.search({ force: true });
    expect(store.searchError).toBeNull();
    answer(ok(results('back')));
    await retrying;
  });

  it('offers a completion Spotify repeats once', async () => {
    store.searchTerm = 'daft p';
    apiCall.get.mockResolvedValueOnce(ok({ status: 'success', query: 'daft p', completions: ['daft punk', 'daft punk'] }));
    await store.suggest();
    expect(store.completions).toEqual(['daft punk']);
  });

  it('keeps a search across a change of account: the catalog is the same', async () => {
    publish({ details: details() });
    store.searchTerm = 'daft punk';
    apiCall.get.mockResolvedValueOnce(ok(results('kept')));
    await store.search();

    publish({ details: details({ account: 'guest' }) });
    expect(store.searchResults.tracks.map((t) => t.title)).toEqual(['kept']);
  });
});
