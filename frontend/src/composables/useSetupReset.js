// frontend/src/composables/useSetupReset.js
// The setup reset (POST /api/system/reset-setup), pressed twice.
//
// Two screens send it: Settings › System › Maintenance › Reset configuration,
// and the "Another Milō detected" takeover, where it is the way to make either
// of the two servers a speaker of the other — the reset reboots into
// milo-first-boot, whose role detection finds the remaining server's
// `_milo._tcp` over Ethernet and converts the card. The takeover sends it to
// this unit, or through it to the other one (`url`). One implementation: the
// buttons must not drift into several resets.
import { ref } from 'vue';
import { apiCall } from '@/services/apiCall';

/**
 * Settings › System › Maintenance also sends the system's Repair and Factory
 * reset this way (POST /api/programs/milo/repair, /factory-reset): two presses
 * too, but what follows is a Milō update's screen, not a reboot of this page,
 * so the button gives its state back once the request is answered
 * (`holdUntilGone: false`).
 *
 * @param {string} [url] - the route that resets: this unit's by default
 * @param {{message?: string, holdUntilGone?: boolean}} [options]
 * @returns {{
 *   armed: import('vue').Ref<boolean>,
 *   running: import('vue').Ref<boolean>,
 *   error: import('vue').Ref<string|null>,
 *   press: () => Promise<void>,
 *   disarm: () => void,
 * }}
 *   `armed` after the first press (the button asks for confirmation), `running`
 *   once the reset is sent and until the page goes away with the reboot — it
 *   drops only when the request failed, with `error` set.
 */
export function useSetupReset(url = '/api/system/reset-setup', options = {}) {
  const { message = 'Failed to reset the setup', holdUntilGone = true } = options;
  const armed = ref(false);
  const running = ref(false);
  const error = ref(null);

  /** Back to the first step: the takeover's two buttons are never armed at once. */
  function disarm() {
    armed.value = false;
  }

  async function press() {
    if (running.value) return;
    // Two-step, like every other irreversible action here: the first press
    // only changes the label.
    if (!armed.value) {
      armed.value = true;
      return;
    }
    armed.value = false;
    running.value = true;
    error.value = null;

    const result = await apiCall.post(url, null, {
      category: 'system',
      message,
      errorRef: error,
    });
    // The unit reboots into first-boot detection; the button stays in its
    // running state — until the page goes away with it, when it is this one.
    if (!result.ok || !holdUntilGone) running.value = false;
  }

  return { armed, running, error, press, disarm };
}
