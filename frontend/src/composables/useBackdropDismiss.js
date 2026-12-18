// A click fires on the common ancestor of press and release, so a drag that starts
// inside (a slider thumb) and ends on the backdrop reads as a backdrop click: dismiss
// only when the press started on the backdrop too. Bind onPointerdown in the capture
// phase — a thumb stops its own pointerdown from propagating.
// `isBackdrop` says which targets are the backdrop; by default only the element
// the handlers are bound to. A modal passes its own empty boxes too: with no
// shell, the room it leaves around its sections shows the veil.
export function useBackdropDismiss(dismiss, isBackdrop = (event) => event.target === event.currentTarget) {
  let pressedBackdrop = false;

  return {
    onPointerdown(event) {
      pressedBackdrop = isBackdrop(event);
    },
    onClick(event) {
      if (pressedBackdrop && isBackdrop(event)) dismiss();
      pressedBackdrop = false;
    }
  };
}
