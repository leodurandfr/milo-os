// frontend/tests/pure/playerLines.test.js
/**
 * What the players say around the title, from a source's details — and, of
 * that, whether the playing bar's card draws the source bar.
 *
 * The card draws it for one case only: a station playing a detected song with
 * a title, an artist and a cover of its own, whose card cover is then the
 * song's and says nothing of the station. A song without its own cover leaves
 * the station's logo in the cover slot, and the bar would draw it twice.
 * Every other card names its source already, and a source bar there would be
 * a line of text the card has no height to spare for. The full player draws it always
 * (not decided here).
 *
 * Goes red if a card case starts or stops drawing the source bar, or if the
 * station's label and picture stop travelling with the detection.
 */
import { describe, it, expect } from 'vitest';
import { linesOf, deviceIconOf } from '@/composables/usePlayerMetadata';
import { ICON_NAMES } from '@/components/ui/SvgIcon.vue';

const STATION = { name: 'Radio Nova', favicon: 'https://nova.fr/logo.png' };
const SONG = { title: 'Says', artist: 'Nils Frahm', artwork: 'https://cdn/says.jpg' };

describe('the source bar on the playing bar’s card', () => {
  it('shows a station playing a detected song, with its name and its logo', () => {
    const lines = linesOf({ kind: 'radio', station: STATION, track: SONG });
    expect(lines.barOnCard).toBe(true);
    expect(lines.barLabel).toBe(STATION.name);
    expect(lines.barImage).toContain(encodeURIComponent(STATION.favicon));
  });

  it('shows a station with no logo by its generated avatar (an empty picture)', () => {
    const lines = linesOf({ kind: 'radio', station: { name: 'FIP', favicon: '' }, track: SONG });
    expect(lines.barOnCard).toBe(true);
    expect(lines.barImage).toBe('');
  });

  it('shows where another device plays, since nothing else on the card says it is not here', () => {
    const lines = linesOf({
      kind: 'spotify', account: 'owner', remote: { device_name: 'iPhone', device_type: 'smartphone', paused: true }
    });
    expect(lines.barOnCard).toBe(true);
    expect(lines.barRemote).toEqual({ device: 'iPhone', type: 'smartphone', playing: false });
  });

  it.each([
    ['computer', 'deviceComputer'], ['chromebook', 'deviceComputer'], ['smartphone', 'deviceSmartphone'],
    ['tablet', 'deviceTablet'], ['tv', 'deviceTv'], ['stb', 'deviceTv'], ['cast_video', 'deviceTv'],
    ['game_console', 'deviceGameConsole'], ['automobile', 'deviceCar'], ['car_thing', 'deviceCar'],
    ['smartwatch', 'deviceWatch'], ['speaker', 'deviceSpeaker'], ['avr', 'deviceSpeaker'],
    ['cast_audio', 'deviceSpeaker'], ['unknown', 'deviceSpeaker'], [null, 'deviceSpeaker'],
  ])('draws a %s as %s, as Spotify gives each kind of device its own icon', (type, icon) => {
    expect(deviceIconOf(type)).toBe(icon);
    expect(ICON_NAMES).toContain(icon);
  });

  it.each([
    ['a station with no song detected', { kind: 'radio', station: STATION, track: null }],
    ['a song detected with no cover', { kind: 'radio', station: STATION, track: { ...SONG, artwork: null } }],
    ['a song detected with no artist', { kind: 'radio', station: STATION, track: { ...SONG, artist: null } }],
    ['an episode with the show’s picture', {
      kind: 'podcast',
      episode: { image_url: 'https://cdn/show.jpg', podcast: { name: 'Show', image_url: 'https://cdn/show.jpg' } }
    }],
    ['an episode with a picture of its own', {
      kind: 'podcast',
      episode: { image_url: 'https://cdn/episode.jpg', podcast: { name: 'Show', image_url: 'https://cdn/show.jpg' } }
    }],
    ['a Music Library queue', { kind: 'music_library', queue: [], queue_index: 0 }],
    ['a Spotify account', { kind: 'spotify', account: 'owner' }],
    ['no details at all', null]
  ])('leaves it out for %s', (_name, details) => {
    expect(linesOf(details).barOnCard).toBe(false);
  });

  it('names the station of a song with no cover, but not beside a second copy of its logo', () => {
    const lines = linesOf({ kind: 'radio', station: STATION, track: { ...SONG, artwork: null } });
    expect(lines.barLabel).toBe(STATION.name);
    expect(lines.barImage).toBeNull();
  });

  it('names the station of a bare title the stream sends, which took the station’s place', () => {
    const lines = linesOf({ kind: 'radio', station: STATION, track: { title: 'BBC World Service Online', artist: '', artwork: null } });
    expect(lines.barLabel).toBe(STATION.name);
    expect(lines.barImage).toBeNull();
  });

  it('does not repeat a station whose stream sends its own name as the title', () => {
    const lines = linesOf({ kind: 'radio', station: STATION, track: { title: 'radio nova ', artist: '', artwork: null } });
    expect(lines.barLabel).toBeNull();
  });

  it('leaves the station to the title when no track is named', () => {
    const lines = linesOf({ kind: 'radio', station: STATION, track: null });
    expect(lines.barLabel).toBeNull();
  });
});

describe('the Spotify Jam in the source bar', () => {
  const jam = (...names) => ({ members: names.map(name => ({ name })) });
  const spotify = (details) => linesOf({ kind: 'spotify', account: 'owner', remote: null, ...details });

  it('names nobody while the host is alone: a Jam of one is the account’s own Spotify', () => {
    expect(spotify({ jam: jam('Léo') }).barJam).toBeNull();
    expect(spotify({ jam: null }).barJam).toBeNull();
  });

  it('names the host first, then who joined, up to three', () => {
    expect(spotify({ jam: jam('Léo', 'Cla') }).barJam).toEqual({ names: ['Léo', 'Cla'], others: 0 });
    expect(spotify({ jam: jam('Léo', 'Max', 'Cla') }).barJam).toEqual({ names: ['Léo', 'Max', 'Cla'], others: 0 });
  });

  it('names two and counts the rest past three, so the bar keeps one line', () => {
    expect(spotify({ jam: jam('Léo', 'Max', 'Cla', 'Ana', 'Tom') }).barJam).toEqual({ names: ['Léo', 'Max'], others: 3 });
  });

  it('counts a member Spotify gives no name among the others, in its place', () => {
    expect(spotify({ jam: jam('Léo', null) }).barJam).toEqual({ names: ['Léo'], others: 1 });
    expect(spotify({ jam: jam('Léo', null, 'Cla', 'Max') }).barJam).toEqual({ names: ['Léo'], others: 3 });
  });

  it('never names a guest first: with no name for the host, the account’s label stands', () => {
    expect(spotify({ jam: jam(null, 'Cla') }).barJam).toBeNull();
  });
});
