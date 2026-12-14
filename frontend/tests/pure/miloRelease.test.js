// frontend/tests/pure/miloRelease.test.js
/**
 * How Milō's own release reaches the screen: the version string the Updates
 * row and Settings › Info print, and the action the Updates row offers. If
 * these break, a pre-release reads as the stable release it is a candidate
 * for, the two screens disagree about the running version, and a development
 * checkout — or a unit GitHub did not answer — claims to be up to date while
 * nobody checked.
 */
import { describe, it, expect } from 'vitest';
import { stripTagPrefix, miloVersionLabel, miloRowAction } from '@/utils/miloRelease';

describe('stripTagPrefix', () => {
  it('drops the leading v and keeps a pre-release suffix', () => {
    expect(stripTagPrefix('v0.2.0-rc1')).toBe('0.2.0-rc1');
  });
});

describe('miloVersionLabel', () => {
  it('prints the describe string off a tag, never the regex-extracted number', () => {
    // The shape of GET /api/programs/milo/installed, which carries no release_tag.
    const installed = {
      status: 'installed',
      versions: { main: '0.1.1' },
      raw_version: 'v0.1.1-27-g51240bd5',
    };
    expect(miloVersionLabel(installed)).toBe('0.1.1-27-g51240bd5');
  });

  it('prints a pre-release tag whole', () => {
    const installed = { release_tag: 'v0.2.0-rc1', raw_version: 'v0.2.0-rc1', versions: { main: '0.2.0' } };
    expect(miloVersionLabel(installed)).toBe('0.2.0-rc1');
  });

  it('answers null when nothing was read, so the caller prints its own fallback', () => {
    expect(miloVersionLabel(null)).toBeNull();
    expect(miloVersionLabel({ versions: { main: '0.1.1' } })).toBeNull();
  });
});

describe('miloRowAction', () => {
  it('names a development build rather than calling it up to date', () => {
    expect(miloRowAction({ development_build: true, update_available: false })).toBe('developmentBuild');
  });

  it('is up to date on the published tag', () => {
    expect(miloRowAction({ development_build: false, update_available: false })).toBe('upToDate');
  });

  it('offers the update the backend offers', () => {
    expect(miloRowAction({ development_build: false, update_available: true })).toBe('update');
  });

  it('says the check failed rather than up to date when GitHub was not reached', () => {
    // The shape of a unit on a tag whose releases/latest read failed (rate
    // limit, no network): nothing offered, because nothing was asked.
    const milo = {
      development_build: false,
      update_available: false,
      check_failed: true,
      latest: { status: 'error', message: 'API rate limit exceeded' },
    };
    expect(miloRowAction(milo)).toBe('checkFailed');
  });

  it('is up to date only once the check succeeded', () => {
    expect(miloRowAction({ development_build: false, update_available: false, check_failed: false })).toBe('upToDate');
  });

  it('says a release was refused for its signature rather than up to date', () => {
    // The channel published a release no key this unit trusts signed: the
    // backend offers nothing, and "up to date" would hide that it refused one.
    const milo = {
      development_build: false,
      update_available: false,
      check_failed: false,
      refused: 'signature',
      latest: { status: 'success', tag_name: 'v0.3.0' },
    };
    expect(miloRowAction(milo)).toBe('refusedSignature');
  });

  it('says a return was refused for its data format rather than offering it', () => {
    // The withdrawn release moved a file to another schema_version: going back
    // would start that file from its defaults, so the backend offers nothing.
    const milo = {
      development_build: false,
      update_available: false,
      check_failed: false,
      refused: 'schema',
      latest: { status: 'success', tag_name: 'v0.2.0' },
    };
    expect(miloRowAction(milo)).toBe('refusedSchema');
  });

  it('says a release built for an older system was refused rather than offering it', () => {
    // An app update does not put an older system back: the backend refuses
    // the return, and the row names why instead of drawing a button.
    expect(miloRowAction({ development_build: false, update_available: false, refused: 'system' }))
      .toBe('refusedSystem');
  });

  it('offers what the backend offers when it refused nothing', () => {
    expect(miloRowAction({ development_build: false, update_available: true, refused: null })).toBe('update');
  });
});
