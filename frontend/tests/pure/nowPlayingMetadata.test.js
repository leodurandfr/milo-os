// frontend/tests/pure/nowPlayingMetadata.test.js
/**
 * What AudioPlayerFull names: which record it reads, and
 * what the player keeps as its last-known snapshot. Only the branches that
 * decide something are asserted — handing the helper a full record and reading
 * the keys back would assert the language, not the rule.
 *
 * What breaks when this fails: a CD with no session shows what play would
 * bring back (its resume record), so a reader of the session alone leaves the
 * player on "Unknown Title" over a disc it can play; a reader that ignores the
 * selected source draws another source's track in a player that is leaving;
 * and a disc no lookup identified has no artist, so a snapshot demanding one
 * never stores the title the tracklist lists.
 */
import { describe, it, expect } from 'vitest';
import { nowPlayingOf, nowPlayingSnapshot, remoteRecordOf, untitledTrackOf } from '@/utils/nowPlayingMetadata';
import { makeAudioState, makeSession } from '../helpers/audioState';

const RESUME = {
  title: 'So What', artist: 'Miles Davis', album: 'Kind of Blue', artwork: null,
  duration_ms: 562000, position_ms: 0, idle: false,
};

describe('nowPlayingOf', () => {
  it('reads the session while one runs, over any resume point', () => {
    const session = makeSession({ title: 'Blue in Green' });
    const state = makeAudioState({ source: 'cd', session, resume: RESUME });

    expect(nowPlayingOf(state, 'cd')).toBe(session);
  });

  it('falls back to what play would bring back when no session runs', () => {
    const state = makeAudioState({ source: 'cd', resume: RESUME });

    expect(nowPlayingOf(state, 'cd')).toBe(RESUME);
  });

  it('gives nothing to a view whose source is not the selected one', () => {
    const state = makeAudioState({ source: 'spotify', session: makeSession({ title: 'Hyperballad' }) });

    expect(nowPlayingOf(state, 'cd')).toBeNull();
  });
});

describe('what another device of the account plays', () => {
  const REMOTE = {
    device_name: 'iPhone', device_type: 'smartphone', title: 'Says', artist: 'Nils Frahm',
    album: null, artwork: null, track_uri: 'spotify:track:says', duration_ms: 511000,
    paused: true, position: { ms: 1000, at: 0, rate: 1 },
  };

  it('is the record with neither a session nor a resume point, playing or paused as it is there', () => {
    const state = makeAudioState({ source: 'spotify', details: { kind: 'spotify', remote: REMOTE } });

    const record = nowPlayingOf(state, 'spotify');
    expect(record.title).toBe('Says');
    expect(record.phase).toBe('paused');
    expect(remoteRecordOf({ remote: { ...REMOTE, paused: false } }).phase).toBe('playing');
  });

  it('gives way to a session here', () => {
    const session = makeSession({ title: 'Hyperballad' });
    const state = makeAudioState({ source: 'spotify', session, details: { kind: 'spotify', remote: REMOTE } });

    expect(nowPlayingOf(state, 'spotify')).toBe(session);
  });
});

describe('nowPlayingSnapshot', () => {
  it('names the untitled track of a disc no lookup identified', () => {
    const snap = nowPlayingSnapshot(makeSession({ title: null, artist: null }), 'Morceau 3');

    expect(snap).not.toBeNull();
    expect(snap.title).toBe('Morceau 3');
    // '' and not null: AudioPlayerFull builds `${title}|${artist}` as the key
    // rearming the artwork transition, so the absent artist must not stringify.
    expect(snap.artist).toBe('');
  });

  it('refuses a record with nothing to name, so the previous snapshot stands', () => {
    // A sender still connecting publishes a session with no title.
    expect(nowPlayingSnapshot(makeSession({ phase: 'connected', senders: ['iPhone'] }))).toBeNull();
    expect(nowPlayingSnapshot(null)).toBeNull();
    expect(nowPlayingSnapshot(null, 'Morceau 3')).toBeNull();
  });

  it('prefers a title the record carries over the untitled name', () => {
    expect(nowPlayingSnapshot(makeSession({ title: 'Hyperballad' }), 'Morceau 3').title).toBe('Hyperballad');
  });
});

describe('untitledTrackOf', () => {
  it("reads a CD's current track, and nothing from another source", () => {
    expect(untitledTrackOf({ kind: 'cd', current_track: 3 })).toBe(3);
    expect(untitledTrackOf({ kind: 'cd', current_track: null })).toBeNull();
    expect(untitledTrackOf({ kind: 'music_library', current_track: 3 })).toBeNull();
    expect(untitledTrackOf(null)).toBeNull();
  });
});
