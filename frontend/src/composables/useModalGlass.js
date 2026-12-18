// frontend/src/composables/useModalGlass.js
// Whether a section wears the glass. A modal has no shell of its own: what it
// lays straight on its veil — the header, a section card, a state card, a
// speaker row — is each a pane of .glass-shell. A section held by another one
// is not: glass on glass would stack two tones. So the first glass section in
// a modal claims it, and every section below it reads the claim and stays
// opaque, on the opaque scope the glass gives what it holds.
//
// The claim is provided to the calling component's whole subtree, so only a
// component whose root IS the section may make it. A view that draws one
// section among siblings (NetworkSettings' connection card) passes
// { claim: false }: claiming there would leave its sibling sections opaque.
import { inject, provide } from 'vue';

const IN_MODAL_GLASS = Symbol('inModalGlass');

export function useModalGlass({ claim = true } = {}) {
  const glass = inject('inModal', false) && !inject(IN_MODAL_GLASS, false);
  if (glass && claim) provide(IN_MODAL_GLASS, true);
  return glass;
}
