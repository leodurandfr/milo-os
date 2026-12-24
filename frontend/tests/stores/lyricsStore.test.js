// frontend/tests/stores/lyricsStore.test.js
/**
 * syncOffsetMs is what lines up the highlight with the sound. Its sign is the
 * whole point: multiroom plays every chunk `buffer_ms` AFTER the source wrote
 * it, so the offset must be negative. It was positive once, which put the lyrics
 * ~1.2 s ahead of the room on the default preset.
 *
 * Pins the store half only — that the offset is negative, tracks the configured
 * buffer, stays out of direct mode, survives a failed read, is asked for again
 * when multiroom appears under an open view, and follows a buffer the settings
 * page applies over the top of that view (which closes nothing, so no edge
 * fires and a re-read would hit a restarting snapserver). The single site that applies
 * it (`LyricsContent.vue`, `currentPosition + syncOffsetMs + RENDER_LEAD_MS`,
 * the lead paying for the 800ms crossfade) is not covered: reaching it means
 * mounting the component, which this suite does not do.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { useLyricsStore, getTrackIdentity } from '@/stores/lyricsStore';
import { nextTick } from 'vue';
import { useUnifiedAudioStore } from '@/stores/unifiedAudioStore';
import { useSnapcastStore } from '@/stores/snapcastStore';
import { apiCall } from '@/services/apiCall';
import { resetApiCallMock, ok, fail } from '../helpers/apiCallMock';
import { makeAudioState, makeSession, publishState } from '../helpers/audioState';

vi.mock('@/services/apiCall', () => import('../helpers/apiCallMock'));

const serverConfig = (bufferMs) => ok({
  status: 'success',
  config: { buffer_ms: bufferMs, codec: 'flac', chunk_ms: 40, sampleformat: '48000:32:2' },
  capabilities: { codecs: ['flac'], presets: [] },
});

// The multiroom page reads the server's config before its form can apply one.
async function openSettingsPage(bufferMs) {
  const snapcast = useSnapcastStore();
  apiCall.get.mockResolvedValueOnce(serverConfig(bufferMs));
  await snapcast.loadServerConfig();
  return snapcast;
}

describe('lyricsStore — sync offset', () => {
  let store;
  let unified;

  beforeEach(() => {
    resetApiCallMock();
    store = useLyricsStore();
    unified = useUnifiedAudioStore();
    publishState(unified, { multiroom_enabled: true });
  });

  it('holds the highlight back by the configured snapcast buffer', async () => {
    apiCall.get.mockResolvedValueOnce(serverConfig(700));
    await store.loadSyncOffset();

    expect(store.syncOffsetMs).toBeLessThan(0);
    expect(store.syncOffsetMs).toBe(-700);
  });

  it('follows the buffer instead of assuming one preset', async () => {
    apiCall.get.mockResolvedValueOnce(serverConfig(180));
    await store.loadSyncOffset();
    expect(store.syncOffsetMs).toBe(-180);

    apiCall.get.mockResolvedValueOnce(serverConfig(1500));
    await store.loadSyncOffset();
    expect(store.syncOffsetMs).toBe(-1500);
  });

  it('applies no offset in direct mode, and reads nothing', async () => {
    apiCall.get.mockResolvedValueOnce(serverConfig(700));
    await store.loadSyncOffset();

    publishState(unified, { multiroom_enabled: false });
    expect(store.syncOffsetMs).toBe(0);

    apiCall.get.mockClear();
    await store.loadSyncOffset();
    expect(apiCall.get).not.toHaveBeenCalled();
  });

  it('reads the buffer when multiroom appears under an already-open view', async () => {
    // No session → loadLyrics() returns before any request, so the only call
    // this test can produce is the server-config one.
    publishState(unified, { multiroom_enabled: false });
    store.open();
    expect(store.syncOffsetMs).toBe(0);

    apiCall.get.mockResolvedValueOnce(serverConfig(700));
    publishState(unified, { multiroom_enabled: true });
    await nextTick();
    await vi.waitFor(() => expect(store.syncOffsetMs).toBe(-700));
  });

  it('adopts a buffer the settings page applied, without re-reading', async () => {
    apiCall.get.mockResolvedValueOnce(serverConfig(180));
    await store.loadSyncOffset();
    expect(store.syncOffsetMs).toBe(-180);

    // The settings modal opens over the view rather than closing it, so no
    // (open x multiroom) edge fires and nothing would re-read. Re-reading is
    // also the wrong move here — the PUT restarts snapserver, so the GET would
    // answer config: null. The real snapcast store is driven, not stubbed.
    const snapcast = await openSettingsPage(180);
    snapcast.serverConfig.buffer_ms = 1500;
    apiCall.get.mockClear();
    apiCall.put.mockResolvedValueOnce(ok({ status: 'success' }));
    await snapcast.applyServerConfig();

    await vi.waitFor(() => expect(store.syncOffsetMs).toBe(-1500));
    expect(apiCall.get).not.toHaveBeenCalled();
  });

  it('asks the backend when the apply failed, never the edit buffer', async () => {
    apiCall.get.mockResolvedValueOnce(serverConfig(180));
    await store.loadSyncOffset();

    // The route is not atomic: it restarts snapserver on the new buffer_ms and
    // only then 502s if the local snapclient refuses ("Configuration saved
    // but … did not restart"). So a failure says nothing about which buffer is
    // live, and the edit buffer must never be adopted on this path — the
    // backend is asked, and here it reports the value step 4 did take.
    const snapcast = await openSettingsPage(180);
    snapcast.serverConfig.buffer_ms = 1500;
    apiCall.put.mockResolvedValueOnce(fail('Configuration saved but snapclient did not restart', 502));
    apiCall.get.mockResolvedValueOnce(serverConfig(1500));
    await snapcast.applyServerConfig();

    await vi.waitFor(() => expect(store.syncOffsetMs).toBe(-1500));
  });

  it('keeps the last buffer when the failed apply never reached the server', async () => {
    apiCall.get.mockResolvedValueOnce(serverConfig(180));
    await store.loadSyncOffset();

    // Same 502, other cause: the config was rejected before step 4, so the
    // server still runs the old buffer and says so.
    const snapcast = await openSettingsPage(180);
    snapcast.serverConfig.buffer_ms = 1500;
    apiCall.put.mockResolvedValueOnce(fail('Snapserver config update failed', 502));
    apiCall.get.mockResolvedValueOnce(serverConfig(180));
    await snapcast.applyServerConfig();
    await nextTick();

    expect(store.syncOffsetMs).toBe(-180);
  });

  it('keeps the last buffer when a read fails while the refused apply is in flight', async () => {
    apiCall.get.mockResolvedValueOnce(serverConfig(180));
    await store.loadSyncOffset();

    // The panel reloads mid-apply while snapserver restarts, so that read
    // answers no config. It says nothing about the write: when the PUT is then
    // refused, the server still runs 180 and the backend is asked, never the
    // unsent buffer adopted.
    const snapcast = await openSettingsPage(180);
    snapcast.serverConfig.buffer_ms = 1500;
    let finishPut;
    apiCall.put.mockReturnValueOnce(new Promise((resolve) => { finishPut = resolve; }));
    const applying = snapcast.applyServerConfig();

    apiCall.get.mockResolvedValueOnce(ok({ status: 'error', config: null, capabilities: { codecs: [], presets: [] } }));
    await snapcast.loadServerConfig();
    expect(snapcast.hasServerConfigChanges).toBe(true);

    apiCall.get.mockResolvedValueOnce(serverConfig(180));
    finishPut(fail('Snapserver config update failed', 502));
    await applying;
    await nextTick();

    expect(store.syncOffsetMs).toBe(-180);
    await vi.waitFor(() => expect(apiCall.get).toHaveBeenCalledTimes(4));
  });

  it('keeps the last known buffer when the read fails', async () => {
    apiCall.get.mockResolvedValueOnce(serverConfig(700));
    await store.loadSyncOffset();

    // Snapserver restarting is exactly when this read fails.
    apiCall.get.mockResolvedValueOnce(fail('Snapcast server not available', 502));
    await store.loadSyncOffset();
    expect(store.syncOffsetMs).toBe(-700);
  });
});


/**
 * The session cache decides how long this tab believes an answer, so it has to
 * agree with what the backend believes. Lyrics that were found never change, so
 * they are kept; "no lyrics" does change — LRCLIB gains entries daily and the
 * backend re-asks after a week — and the kiosk tab stays open for days, so
 * keeping a negative here would outlive the backend's own expiry with no way to
 * clear it short of reloading the page.
 */
describe('lyricsStore — what loadLyrics asks for, and what it keeps', () => {
  let store;
  let unified;

  const lyricsFor = (title, artist) => {
    publishState(unified, {
      source: 'spotify',
      service: 'running',
      session: makeSession({ title, artist, album: 'Some Album', duration_ms: 181000 }),
    });
  };

  beforeEach(() => {
    resetApiCallMock();
    store = useLyricsStore();
    unified = useUnifiedAudioStore();
    publishState(unified, { multiroom_enabled: false });
  });

  it('asks on artist, title and duration — never the album', async () => {
    lyricsFor('Laguna', 'Moussa');
    apiCall.get.mockResolvedValueOnce(ok({ status: 'success', found: false, synced: null, plain: null }));

    await store.loadLyrics();

    const [url, options] = apiCall.get.mock.calls[0];
    expect(url).toBe('/api/lyrics');
    expect(options.params).toEqual({ artist: 'Moussa', title: 'Laguna', duration: 181000 });
  });

  it('serves found lyrics from the session cache on a second look', async () => {
    lyricsFor('Laguna', 'Moussa');
    apiCall.get.mockResolvedValueOnce(ok({
      status: 'success', found: true, synced: [{ t: 0, line: 'a' }], plain: 'a',
    }));

    await store.loadLyrics();
    await store.loadLyrics();

    expect(apiCall.get).toHaveBeenCalledTimes(1);
    expect(store.found).toBe(true);
  });

  it('asks again for a track that had no lyrics', async () => {
    lyricsFor('Laguna', 'Moussa');
    apiCall.get.mockResolvedValue(ok({ status: 'success', found: false, synced: null, plain: null }));

    await store.loadLyrics();
    await store.loadLyrics();

    expect(apiCall.get).toHaveBeenCalledTimes(2);
  });

  it('asks again after an unreachable LRCLIB, which is not an answer at all', async () => {
    lyricsFor('Laguna', 'Moussa');
    apiCall.get.mockResolvedValue(fail('unreachable'));

    await store.loadLyrics();
    await store.loadLyrics();

    expect(apiCall.get).toHaveBeenCalledTimes(2);
    expect(store.found).toBe(false);
  });

  // The empty state reads `unavailable` to choose between two opposite messages:
  // "this track has no lyrics" (close the view) and "the service refused" (reopen
  // it). They were one screen, so a 503 burst reached the reader as a statement
  // about their track — which is how a track LRCLIB had all along was reported
  // as having no lyrics.
  it('marks a refused lookup unavailable, not lyricless', async () => {
    lyricsFor('The Message', 'Dr. Dre Feat. Mary J. Blige');
    apiCall.get.mockResolvedValue(fail('unreachable'));

    await store.loadLyrics();

    expect(store.unavailable).toBe(true);
    expect(store.found).toBe(false);
  });

  it('leaves a genuine no-match alone, which is an answer about the track', async () => {
    lyricsFor('Laguna', 'Moussa');
    apiCall.get.mockResolvedValue(ok({ status: 'success', found: false, synced: null, plain: null }));

    await store.loadLyrics();

    expect(store.unavailable).toBe(false);
    expect(store.found).toBe(false);
  });

  it('clears the outage once the service answers again', async () => {
    lyricsFor('Laguna', 'Moussa');
    apiCall.get.mockResolvedValueOnce(fail('unreachable'));
    await store.loadLyrics();

    apiCall.get.mockResolvedValueOnce(ok({
      status: 'success', found: true, synced: [{ t: 0, line: 'a' }], plain: 'a',
    }));
    await store.loadLyrics();

    expect(store.unavailable).toBe(false);
    expect(store.found).toBe(true);
  });
});


/**
 * Only a session names a track. A resume point still carries a title and an
 * artist, but nothing is playing: looking it up would show lyrics scrolling
 * against a playhead that does not move.
 */
describe('lyricsStore — the track identity a state names', () => {
  it('names nothing without a session, even with a resume point', () => {
    const state = makeAudioState({
      source: 'music_library',
      resume: { title: 'Laguna', artist: 'Moussa', album: null, artwork: null,
        duration_ms: 181000, position_ms: 42000, idle: false },
    });
    expect(getTrackIdentity(state)).toEqual({ artist: '', title: '' });
  });
});
