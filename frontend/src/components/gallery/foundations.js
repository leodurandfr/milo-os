// frontend/src/components/gallery/foundations.js
/**
 * The design tokens themselves, as pages of the gallery — the third axis.
 *
 * The catalogue answers "what does this component do", the source pages answer
 * "what does a source look like in every state"; this file answers the question
 * underneath both: what colours, text styles, steps and elevations is any of it
 * allowed to be made of. A reader had to open design-system.css and imagine the
 * result — which is exactly the thing this page exists to stop people doing.
 *
 * ## Parsed, never restated
 *
 * Everything below is read out of `assets/styles/design-system.css` at build
 * time (`?raw`), grouped by the `=== TITLE ===` markers the file already
 * carries. A token added there appears here for free, with no second edit and
 * no chance of a stale copy — the same property the icon grids get from reading
 * their component's own registry.
 *
 * Only the *layout* is declared: which sections a page owns, and how a section
 * is best drawn (a swatch, a bar, a specimen). The guardrail in
 * tests/architecture/gallery.test.js checks that mapping in both directions, so
 * a renamed or new section fails the build rather than silently vanishing from
 * the page.
 *
 * The raw stylesheet is ~20 kB of text in the bundle. It costs an end user
 * nothing: ComponentsView is lazily imported and /components is reachable by URL
 * only.
 *
 * Plain data and no `.vue` import, like catalog.js and sources.js — the
 * guardrail reads this file under Node. `FoundationsPage.vue` draws it.
 */
import css from '@/assets/styles/design-system.css?raw';
import { MOBILE_QUERY } from '@/constants/layout';

/** Prefix that tells a foundation page apart from a catalogue entry in `?c=`. */
export const FOUNDATION_PAGE_PREFIX = 'foundation:';

// Three alternatives, in this order: a section marker, any other comment
// (swallowed whole, so a `--token: value;` written inside prose is not read as a
// declaration), and a declaration.
const DECLARATION_RE = /\/\*\s*===\s*([^=]+?)\s*===\s*\*\/|\/\*[\s\S]*?\*\/|--([\w-]+)\s*:\s*([^;]+);/g;

/**
 * The body of the first `:root {` at or after `from`. Declarations carry no
 * braces and neither does any comment in the file, so the next `}` is the end
 * of the block — the guardrail asserts the parse found the whole thing.
 */
function rootBody(from) {
  const open = css.indexOf('{', css.indexOf(':root', from));
  return css.slice(open + 1, css.indexOf('}', open));
}

/** `:root` body -> [{ title, tokens: [{ name, value }] }], in file order. */
function parseSections(body) {
  const sections = [];
  let current = null;

  DECLARATION_RE.lastIndex = 0;
  let match;
  while ((match = DECLARATION_RE.exec(body)) !== null) {
    const [, heading, name, value] = match;
    if (heading) {
      current = { title: heading, tokens: [] };
      sections.push(current);
    } else if (name && current) {
      current.tokens.push({ name: `--${name}`, value: value.trim().replace(/\s+/g, ' ') });
    }
  }
  return sections;
}

/** Every token section declared on `:root`, in the order the file declares them. */
export const SECTIONS = parseSections(rootBody(0));

/** A block body's declarations, sections ignored: name -> value. */
function declarations(body) {
  const found = {};
  DECLARATION_RE.lastIndex = 0;
  let match;
  while ((match = DECLARATION_RE.exec(body)) !== null) {
    const [, , name, value] = match;
    if (name) found[`--${name}`] = value.trim().replace(/\s+/g, ' ');
  }
  return found;
}

/**
 * A value with every `light-dark(light, dark)` replaced by the branch `theme`
 * paints — the one function a role's two values are written in.
 */
function branch(value, theme) {
  const start = value.indexOf('light-dark(');
  if (start === -1) return value;
  const open = start + 'light-dark('.length;
  let depth = 0;
  let comma = -1;
  let close = open;
  for (; close < value.length; close++) {
    const char = value[close];
    if (char === '(') depth++;
    else if (char === ')') {
      if (depth === 0) break;
      depth--;
    } else if (char === ',' && depth === 0) comma = close;
  }
  const picked = theme === 'light' ? value.slice(open, comma) : value.slice(comma + 1, close);
  return branch(value.slice(0, start) + picked.trim() + value.slice(close + 1), theme);
}

const VALUES = declarations(rootBody(0));
const inTheme = theme => Object.fromEntries(Object.entries(VALUES).map(([name, value]) => [name, branch(value, theme)]));
const LIGHT_VALUES = inTheme('light');
const DARK_VALUES = inTheme('dark');

/**
 * The dark value of every token that has one, name -> value. A color token
 * with no light-dark() is the same in both themes on purpose
 * (tests/architecture/darkTokens.test.js).
 */
export const DARK = Object.fromEntries(
  Object.keys(VALUES).filter(name => VALUES[name].includes('light-dark(')).map(name => [name, DARK_VALUES[name]])
);

/**
 * A value with every `var()` replaced by what it reads in that theme, down to
 * the palette — so a chip can be painted in the theme the page is not in.
 */
function resolve(value, values, depth = 0) {
  if (!value || depth > 8) return value;
  return value.replace(/var\((--[\w-]+)\)/g, (whole, name) => (
    values[name] ? resolve(values[name], values, depth + 1) : whole
  ));
}

/** The literal paint of a token in each theme. */
export function paint(name) {
  return { light: resolve(LIGHT_VALUES[name], LIGHT_VALUES), dark: resolve(DARK_VALUES[name], DARK_VALUES) };
}

/**
 * The mobile overrides (`MOBILE_QUERY`), name -> value.
 *
 * Shown beside the base value rather than instead of it: this page is read on a
 * desktop browser, which resolves the wide branch, so a reader who is told
 * `--space-06: 32px` and nothing else has no way to learn that it is 24 px on
 * the unit's portrait sibling. Read flat, sections ignored: an override is one
 * wherever it sits in the block, and `--card-grid-columns` sits before the
 * block's first marker.
 */
export const MOBILE = declarations(rootBody(css.indexOf(`@media ${MOBILE_QUERY}`)));

const BY_NAME = Object.fromEntries(SECTIONS.flatMap(section => section.tokens).map(t => [t.name, t.value]));

/** First `prop: …;` in a rule body. */
function declaration(body, prop) {
  return body.match(new RegExp(`(?:^|[;{\\s])${prop}\\s*:\\s*([^;]+);`))?.[1].trim();
}

/** The token a declaration reads, so a specimen can report its own operands. */
function tokenOf(value) {
  return value?.match(/var\((--[\w-]+)\)/)?.[1];
}

function resolved(value) {
  const token = tokenOf(value);
  return token ? { token, value: BY_NAME[token], mobile: MOBILE[token] } : undefined;
}

/**
 * The typography utility classes, read out of the block between the two markers
 * that bound them. They are what a component actually applies — scoped CSS may
 * not redeclare `font-*` — so the class name is the thing worth showing, and the
 * tokens behind it are read from the class rather than paired up by hand.
 */
export const TYPE_STYLES = (() => {
  const from = css.indexOf('=== UTILITY CLASSES ===');
  const utilities = css.slice(from, css.indexOf('=== GLASSMORPHISM ===', from));
  const styles = [];

  for (const [, className, body] of utilities.matchAll(/\.([\w-]+)\s*\{([^}]*)\}/g)) {
    const family = declaration(body, 'font-family');
    if (!family) continue;
    styles.push({
      className,
      // The fallbacks are the CJK and Devanagari faces every style repeats;
      // the first name is the one that carries the design.
      family: family.match(/'([^']+)'/)?.[1] ?? family,
      weight: declaration(body, 'font-weight'),
      size: resolved(declaration(body, 'font-size')),
      lineHeight: resolved(declaration(body, 'line-height')),
      letterSpacing: resolved(declaration(body, 'letter-spacing'))
    });
  }
  return styles;
})();

/**
 * How a section is best drawn. A colour wants a chip over both backgrounds, a
 * step wants a bar you can compare to the one above it, a radius wants a corner.
 */
const KINDS = {
  PALETTE: 'swatch',
  BRAND: 'swatch',
  SURFACES: 'swatch',
  FILLS: 'swatch',
  TEXT: 'swatch',
  GLASS: 'swatch',
  CONTRAST: 'swatch',
  'ON IMAGE': 'swatch',
  KEYBOARD: 'swatch',
  STATUS: 'swatch',
  'SOURCE GRADIENTS': 'swatch',
  SPACING: 'space',
  'CARD GRIDS': 'tokens',
  CONTROLS: 'tokens',
  'BORDER RADIUS': 'radius',
  'TEXT STYLES': 'tokens',
  SHADOWS: 'shadow',
  BLUR: 'blur',
  STATES: 'tokens'
};

/**
 * A `:root` section deliberately absent from every page. The reason is the
 * point, as in catalog.js: it is what the next person has to disagree with in
 * writing before adding one.
 */
export const EXCLUDED_SECTIONS = {
  'EASING PRESETS':
    'A curve cannot be judged from a still image — it has to be replayed, and this page is a printed reference with no interaction at all. Read the springs in the components that apply them.',
  TRANSITIONS:
    'Same as the easings it composes: a duration shown as text is the number already written in design-system.css, and showing it running would make this page a playground.'
};

/** Prose a section deserves beyond its own token list. */
const NOTES = {
  PALETTE: 'The only neutrals written as values, and private to design-system.css: a component reads a role below, never a step. Every chip on this page is drawn twice, light then dark, each half on that theme\'s --color-surface and half on its --color-contrast, so an alpha reads as what it is.',
  SURFACES: 'From the ground up. In light a surface is white and what it holds sinks below it; in dark each layer is a step lighter than the one under it — on a screen and inside a modal alike.',
  CONTRAST: 'Dark in both themes, so what is drawn on it — the glint, the fill, the white text — is the same in both.',
  'ON IMAGE': 'Drawn over artwork, which does not change with the theme, so neither do these. The backdrop pair is what AudioPlayerFull draws under its blurred cover, in the dark theme only.',
  'SOURCE GRADIENTS': 'The tint AudioSourceLayout washes behind a browsing source. Three one-off brand colours, which is why they are gradients here and not tokens in a ramp.',
  SPACING: 'A step that shrinks in the mobile layout shows its mobile value beside the base one — and --space-05-fixed is the one that deliberately does not.',
  'CARD GRIDS': 'A count, not a measurement: the square-artwork grids take their column count from the viewport, because the player pane narrows their container without narrowing the screen. The steps above 1600px are in design-system.css beside the token.',
  CONTROLS: 'The thickness of a slider\'s rail, and of every box drawn in its place — a multiroom row\'s skeleton, its offline and external-volume labels — so a row keeps its shape whatever it shows.',
  'TEXT STYLES': 'The raw operands. What a component applies is the utility class below, never these directly.',
  BLUR: 'Drawn as backdrop-filter over a fixed backdrop, which is how every one of them is used.',
  STATES: 'One rule for a control that cannot be used now, whatever it is: the whole control at this opacity, keeping its shape and color, so it still says what it would do.'
};

function sectionBlock(title) {
  const section = SECTIONS.find(entry => entry.title === title);
  if (!section) return null;

  return {
    title,
    kind: KINDS[title],
    note: NOTES[title],
    tokens: section.tokens.map(token => ({ ...token, value: LIGHT_VALUES[token.name], dark: DARK[token.name], paint: paint(token.name), mobile: MOBILE[token.name] }))
  };
}

/**
 * The four pages, each naming the `:root` sections it owns. Splitting colours
 * from type from measurement from elevation keeps a page one screen tall, which
 * is the same fix the sidebar was for: a single "Foundations" page would be the
 * four-screen scroll this gallery was built to replace.
 */
const PAGES = [
  {
    id: 'colors',
    title: 'Colours',
    summary: 'Every color the app is allowed to be, in both themes: the gray palette the neutrals are picked from, then the roles a component reads — surfaces, fills, text, glass, contrast, what is drawn on an image — and the brand, status and gradient colors that belong to no ramp.',
    sections: ['PALETTE', 'BRAND', 'SURFACES', 'FILLS', 'TEXT', 'GLASS', 'CONTRAST', 'ON IMAGE', 'KEYBOARD', 'STATUS', 'SOURCE GRADIENTS'],
    extras: []
  },
  {
    id: 'typography',
    title: 'Typography',
    summary: 'Two families and the utility classes that apply them. Typography is applied by class — scoped CSS may not redeclare font-size, line-height or letter-spacing — so the class names below are the whole vocabulary a component has.',
    sections: ['TEXT STYLES'],
    extras: [
      {
        title: 'UTILITY CLASSES',
        kind: 'specimen',
        note: 'Rendered at the size this browser resolves. The mobile column is what the same class draws in the mobile layout.',
        styles: TYPE_STYLES
      }
    ]
  },
  {
    id: 'spacing',
    title: 'Spacing & radius',
    summary: 'The two measurement scales: the spacing steps, five of which shrink on a portrait viewport, and the corner radii, ending at a pill. Every gap and every corner in the app is one of these — plus the column count the artwork grids share, and the rail thickness every slider shares.',
    sections: ['SPACING', 'BORDER RADIUS', 'CARD GRIDS', 'CONTROLS'],
    extras: []
  },
  {
    id: 'elevation',
    title: 'Elevation & blur',
    summary: 'What lifts a surface off the one below it: the shadow casts across their intents (ambient, raised, the artwork halo, hairline, the glass edge), the blur radii, and the glass material that combines a tint, a blur and a rim.',
    sections: ['SHADOWS', 'BLUR', 'STATES'],
    extras: [
      {
        title: 'GLASSMORPHISM',
        kind: 'glass',
        note: 'Applied as a class. .glass-shell is floating chrome (the dock, the volume HUD, a glass button): the theme\'s glass tone over a blur, a ring and a drop outside, and a lit rim drawn above the content; on a contrast surface it is a color-scheme: dark scope, which gives it the dark tone and rim in both themes. .glass-pane is a settings panel on a modal\'s flat veil: a tone a step off the page, a hairline ring and a softer rim, with no blur of its own and no drop. Drawn here over the same backdrop as the blur steps.',
        variants: [
          { label: '.glass-shell', classes: 'glass-shell' },
          { label: '.glass-pane', classes: 'glass-pane' }
        ]
      }
    ]
  }
];

export const FOUNDATION_PAGES = PAGES.map(page => ({
  id: `${FOUNDATION_PAGE_PREFIX}${page.id}`,
  title: page.title,
  summary: page.summary,
  sections: page.sections,
  blocks: [...page.sections.map(sectionBlock).filter(Boolean), ...page.extras]
}));

export function isFoundationId(id) {
  return typeof id === 'string' && id.startsWith(FOUNDATION_PAGE_PREFIX);
}

export function foundationPageById(id) {
  return FOUNDATION_PAGES.find(page => page.id === id);
}
