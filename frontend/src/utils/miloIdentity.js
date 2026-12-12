// frontend/src/utils/miloIdentity.js
// The facts the "Another Milō detected" takeover lists on each of the two
// servers' cards (GET /api/system/identity, and the other's through
// GET /api/system/other-milo): when it went into service, how many speakers it
// drives, whether its setup is done, its audio card. They are what the owner
// tells the unit in use from the one just added by, before erasing one of them.

/** Whether two instants fall on the same calendar day, where the screen is. */
function sameLocalDay(a, b) {
  return a.getFullYear() === b.getFullYear()
    && a.getMonth() === b.getMonth()
    && a.getDate() === b.getDate();
}

/** The in-service instant, or null when the unit has none that parses. */
export function inServiceDate(identity) {
  const since = identity?.in_service_since ? new Date(identity.in_service_since) : null;
  return since && !Number.isNaN(since.getTime()) ? since : null;
}

/**
 * @param {{in_service_since: string|null, set_up: boolean, speakers: number, audio_card: string|null}|null} identity
 * @param {{t: Function, locale: string, now?: Date}} options - `locale` a BCP 47 tag
 * @returns {{id: string, icon: string, text: string}[]} in reading order; empty
 *   when the unit did not say
 */
export function identityFacts(identity, { t, locale, now = new Date() }) {
  if (!identity) return [];
  const facts = [];

  const since = inServiceDate(identity);
  if (since) {
    facts.push({
      id: 'since',
      icon: 'clockCounterClockwise',
      text: sameLocalDay(since, now)
        ? t('system.hostnameConflict.inServiceToday')
        : t('system.hostnameConflict.inServiceSince', {
          date: new Intl.DateTimeFormat(locale, { dateStyle: 'medium' }).format(since),
        }),
    });
  }
  facts.push({
    id: 'speakers',
    icon: 'multiroom',
    text: identity.speakers > 0
      ? t('system.hostnameConflict.speakers', { count: identity.speakers })
      : t('system.hostnameConflict.noSpeakers'),
  });
  if (!identity.set_up) facts.push({ id: 'setup', icon: 'settings', text: t('system.hostnameConflict.notSetUp') });
  if (identity.audio_card) facts.push({ id: 'card', icon: 'hardware', text: identity.audio_card });
  return facts;
}

/**
 * Which of the two went into service first, once both say when: `'self'`,
 * `'other'`, or null when a date is missing or both are the same instant.
 * A fact, not a verdict — the screen labels the cards with it and leaves the
 * choice to the owner.
 */
export function olderOfTwo(own, other) {
  const a = inServiceDate(own);
  const b = inServiceDate(other);
  if (!a || !b || a.getTime() === b.getTime()) return null;
  return a < b ? 'self' : 'other';
}
