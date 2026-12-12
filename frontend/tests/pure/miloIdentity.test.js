// frontend/tests/pure/miloIdentity.test.js
/**
 * `identityFacts` — the line under each of the two servers on the "Another
 * Milō detected" takeover, which is what the owner tells the unit in use from
 * the one just added by before erasing one of them.
 *
 * What breaks when these fail: the unit added today reads like an old one (no
 * "today"), a unit with speakers reads "No speakers", or a server that did not
 * answer is described with facts nobody sent.
 */
import { describe, it, expect } from 'vitest';
import { identityFacts, olderOfTwo } from '@/utils/miloIdentity';

// Names the key and its parameters, so the test reads which wording was chosen.
const t = (key, params) => (params ? `${key} ${JSON.stringify(params)}` : key);
const K = 'system.hostnameConflict.';

const texts = (facts) => facts.map((f) => f.text);

function unit(overrides = {}) {
  return { in_service_since: null, set_up: true, speakers: 0, audio_card: null, ...overrides };
}

describe('identityFacts', () => {
  it('lists nothing for a server that did not say what it holds', () => {
    expect(identityFacts(null, { t, locale: 'fr-FR' })).toEqual([]);
  });

  it('says "today" for a unit that went into service today, where the screen is', () => {
    const since = new Date(2026, 11, 12, 9, 0).toISOString();
    const now = new Date(2026, 11, 12, 21, 0);
    const facts = identityFacts(unit({ in_service_since: since }), { t, locale: 'fr-FR', now });
    expect(facts[0].text).toBe(`${K}inServiceToday`);
  });

  it('dates an older unit in the language of the screen', () => {
    const since = new Date(2026, 8, 1, 9, 0).toISOString();
    const now = new Date(2026, 11, 12, 21, 0);
    const [fact] = identityFacts(unit({ in_service_since: since }), { t, locale: 'fr-FR', now });
    const date = new Intl.DateTimeFormat('fr-FR', { dateStyle: 'medium' }).format(new Date(since));
    expect(fact.text).toBe(`${K}inServiceSince ${JSON.stringify({ date })}`);
  });

  it('leaves the date out when the unit has none, rather than inventing one', () => {
    const facts = identityFacts(unit({ in_service_since: 'not a date' }), { t, locale: 'en' });
    expect(texts(facts).some((f) => f.startsWith(`${K}inService`))).toBe(false);
  });

  it('says a unit is not set up only when it is not', () => {
    expect(texts(identityFacts(unit({ set_up: false }), { t, locale: 'en' }))).toContain(`${K}notSetUp`);
    expect(texts(identityFacts(unit({ set_up: true }), { t, locale: 'en' }))).not.toContain(`${K}notSetUp`);
  });

  it('counts the speakers, and says when there are none', () => {
    expect(texts(identityFacts(unit({ speakers: 0 }), { t, locale: 'en' }))).toContain(`${K}noSpeakers`);
    expect(texts(identityFacts(unit({ speakers: 2 }), { t, locale: 'en' })))
      .toContain(`${K}speakers ${JSON.stringify({ count: 2 })}`);
  });
});

describe('olderOfTwo', () => {
  const at = (iso) => unit({ in_service_since: iso });

  it('names the unit that went into service first, from either side', () => {
    expect(olderOfTwo(at('2026-11-22T17:08:54+00:00'), at('2026-12-12T08:00:00+00:00'))).toBe('self');
    expect(olderOfTwo(at('2026-12-12T08:00:00+00:00'), at('2026-11-22T17:08:54+00:00'))).toBe('other');
  });

  it('labels neither when a date is missing, or the other did not answer', () => {
    expect(olderOfTwo(at(null), at('2026-11-22T17:08:54+00:00'))).toBeNull();
    expect(olderOfTwo(at('2026-11-22T17:08:54+00:00'), null)).toBeNull();
  });
});
