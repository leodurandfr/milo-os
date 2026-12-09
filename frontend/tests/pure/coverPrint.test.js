// frontend/tests/pure/coverPrint.test.js
/**
 * samePicture decides whether a player swaps its cover. Too loose, and a new
 * album's cover never replaces the last one; too strict, and an iPod album
 * fades its cover into itself at every track (each track names its own copy).
 */
import { describe, it, expect } from 'vitest';
import { samePicture } from '@/utils/coverPrint';

function print(...rgb) {
  const data = new Uint8ClampedArray(16 * 16 * 4);
  for (let i = 0; i < data.length; i += 4) data.set([...rgb, 255], i);
  return data;
}

describe('samePicture', () => {
  it('holds identical prints as one picture', () => {
    expect(samePicture(print(10, 20, 30), print(10, 20, 30))).toBe(true);
  });

  it('absorbs the drift of the same picture decoded at another size', () => {
    expect(samePicture(print(10, 20, 30), print(11, 21, 29))).toBe(true);
  });

  it('tells two pictures apart', () => {
    expect(samePicture(print(10, 20, 30), print(40, 20, 30))).toBe(false);
  });

  it('claims nothing about a print it does not have', () => {
    expect(samePicture(null, print(10, 20, 30))).toBe(false);
    expect(samePicture(print(10, 20, 30), null)).toBe(false);
    expect(samePicture(null, null)).toBe(false);
  });

  it('ignores the alpha channel', () => {
    const a = print(10, 20, 30);
    const b = print(10, 20, 30);
    b[3] = 0;
    expect(samePicture(a, b)).toBe(true);
  });
});
