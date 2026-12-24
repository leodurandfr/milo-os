// frontend/tests/architecture/fontRanges.test.js
/**
 * A browser downloads a font for any character its `unicode-range` names, and
 * for any character at all when it names none: one emoji or one Cyrillic title
 * then fetched the 4 MB Chinese font, per weight, on every phone. So the script
 * fonts each name a range. And a range that lost a block draws part of the
 * Chinese or Hindi interface in another face: every character of those two
 * locales past the Latin and punctuation blocks is in one.
 */
import { describe, it, expect } from 'vitest';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';

const SRC = resolve(dirname(fileURLToPath(import.meta.url)), '../../src');
const css = readFileSync(resolve(SRC, 'assets/styles/design-system.css'), 'utf8');

const faces = [...css.matchAll(/@font-face\s*\{([^}]*)\}/g)]
  .map(([, body]) => ({
    family: /font-family:\s*'([^']+)'/.exec(body)[1],
    ranges: [...(/unicode-range:([^;]+);/.exec(body)?.[1] ?? '').matchAll(/U\+([0-9A-F]+)(?:-([0-9A-F]+))?/g)]
      .map(([, from, to]) => [parseInt(from, 16), parseInt(to ?? from, 16)]),
  }))
  .filter(({ family }) => family.startsWith('Noto'));

const covers = (face, char) => face.ranges.some(([from, to]) => char >= from && char <= to);

describe('the script fonts', () => {
  it('are the two Chinese weights and Devanagari', () => {
    expect(faces.map((f) => f.family).sort()).toEqual(['Noto Sans Devanagari', 'Noto Sans SC', 'Noto Sans SC']);
  });

  it.each([
    ['an emoji', 0x1F600], ['Cyrillic', 0x0416], ['Greek', 0x03A9], ['Hangul', 0xAC00], ['a music note', 0x266A],
    ['a typographic hyphen', 0x2010], ['a Vietnamese letter', 0x1EBF],
  ])('are not downloaded for %s', (_, char) => {
    for (const face of faces) expect(covers(face, char), face.family).toBe(false);
  });

  it.each([['chinese', 'Noto Sans SC', 0x2E80], ['hindi', 'Noto Sans Devanagari', 0x0900]])(
    'draw every character of the %s interface', (locale, family, first) => {
      const text = readFileSync(resolve(SRC, `locales/${locale}.json`), 'utf8');
      // Punctuation (U+2000-2E7F) is the Latin font's.
      const chars = [...new Set(text)].map((c) => c.codePointAt(0))
        .filter((c) => c >= first && !(c >= 0x2000 && c < 0x2E80));
      expect(chars.length).toBeGreaterThan(40);
      for (const face of faces.filter((f) => f.family === family)) {
        expect(chars.filter((c) => !covers(face, c)).map((c) => String.fromCodePoint(c))).toEqual([]);
      }
    });
});
