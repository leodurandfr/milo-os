// frontend/src/utils/coverPrint.js
// Whether two decoded covers are the same picture, whatever their URLs.
//
// A URL is not a picture. An iPod's files each carry their own copy of the
// album's cover, so Navidrome names one per track (`mf-<track id>`): measured,
// every track of an album answers the same bytes under a different id, and a
// player that read a new URL as a new cover faded the same image into itself
// at every "next". A library whose cover sits beside the files names one per
// album, which is why the NAS never showed it.
//
// So the players compare what decoded: a print — the cover drawn down to a
// few pixels — taken from the image already loaded, at no request. Identical
// bytes print identically; a small tolerance absorbs the same picture decoded
// at another size. A cover the canvas may not read (another origin: a Qobuz
// CDN URL) has no print, and counts as a new picture, as every cover did.

const PRINT_SIDE = 16;
// Mean difference per color channel, out of 255, under which two prints are
// one picture. Identical files print 0.
const SAME_PICTURE_MAX_MEAN_DIFF = 2;

let canvas = null;

/**
 * @param {HTMLImageElement} img - a decoded image
 * @returns {Uint8ClampedArray|null} its print, or null when it cannot be read
 */
export function coverPrint(img) {
  try {
    canvas ??= document.createElement('canvas');
    canvas.width = PRINT_SIDE;
    canvas.height = PRINT_SIDE;
    const context = canvas.getContext('2d', { willReadFrequently: true });
    if (!context) return null;
    context.drawImage(img, 0, 0, PRINT_SIDE, PRINT_SIDE);
    return context.getImageData(0, 0, PRINT_SIDE, PRINT_SIDE).data;
  } catch {
    // A cover from another origin taints the canvas (SecurityError): no print,
    // so it is treated as a new picture — the behaviour before prints existed.
    return null;
  }
}

/**
 * @param {Uint8ClampedArray|null} a
 * @param {Uint8ClampedArray|null} b
 * @returns {boolean} true only when both prints exist and match
 */
export function samePicture(a, b) {
  if (!a || !b || a.length !== b.length || a.length === 0) return false;
  let diff = 0;
  let channels = 0;
  for (let i = 0; i < a.length; i += 4) {
    diff += Math.abs(a[i] - b[i]) + Math.abs(a[i + 1] - b[i + 1]) + Math.abs(a[i + 2] - b[i + 2]);
    channels += 3;
  }
  return diff / channels <= SAME_PICTURE_MAX_MEAN_DIFF;
}
