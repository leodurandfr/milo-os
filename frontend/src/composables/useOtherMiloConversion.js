// frontend/src/composables/useOtherMiloConversion.js
// "Make it a speaker" on the other unit's card of the "Other Milō detected"
// takeover: the setup reset relayed to it, then followed until it is settled.
//
// The other unit reboots out from under this page, so nothing here goes away
// with it (as this unit's own reset does): without a follow, the button said
// "Restarting as a speaker…" for good. So once the reset is sent, the other is
// asked what it holds (`GET /api/system/other-milo`) until it is settled:
//   - it went quiet and answers again as a server: the conversion did not take
//     (no wired link at the reboot, most often) — the button comes back, with
//     `stillServer` to say so;
//   - it never rebooted within the wait: the same;
//   - it went quiet and stays so: it serves no Milō API any more, a speaker
//     now — `onGone` (the takeover's re-check, which clears the conflict).
import { ref } from 'vue';
import { apiCall } from '@/services/apiCall';
import { useSetupReset } from '@/composables/useSetupReset';
import { useTimer } from '@/composables/useTimer';
import { nextRebootStep } from '@/utils/rebootPoll';

// A Pi reboot and the first-boot conversion take a minute or two (milo-first-boot's
// mDNS probe included); three minutes leaves room without leaving the owner waiting.
export const POLL_INTERVAL_MS = 5000;
export const MAX_POLLS = 36;

/**
 * @param {{onGone: () => void}} options
 * @returns {{
 *   armed: import('vue').Ref<boolean>,
 *   running: import('vue').Ref<boolean>,
 *   error: import('vue').Ref<string|null>,
 *   stillServer: import('vue').Ref<boolean>,
 *   press: () => Promise<void>,
 *   disarm: () => void,
 * }} the reset's own state, and `stillServer` once the other came back a server
 */
export function useOtherMiloConversion({ onGone }) {
  const reset = useSetupReset('/api/system/other-milo/reset-setup');
  const stillServer = ref(false);
  const timer = useTimer();

  function follow() {
    let polls = 0;
    let wentDown = false;
    let busy = false;
    const handle = timer.setInterval(async () => {
      if (busy) return;
      busy = true;
      polls++;
      const result = await apiCall.get('/api/system/other-milo', {
        category: 'system',
        message: 'Following the other Milō\'s restart',
        logLevel: 'debug',
      });
      busy = false;
      // Answering is answering as a Milō server: a speaker serves no identity.
      const pingOk = result.ok && result.data?.data?.identity != null;
      const step = nextRebootStep({ pingOk, wentDown, polls, maxPolls: MAX_POLLS });
      if (step === 'down') {
        wentDown = true;
      } else if (step === 'reload' || step === 'timeout') {
        timer.clear(handle);
        reset.running.value = false;
        if (step === 'timeout' && wentDown) {
          onGone();
        } else {
          stillServer.value = true;
        }
      }
    }, POLL_INTERVAL_MS);
  }

  async function press() {
    if (reset.running.value) return;
    if (!reset.armed.value) stillServer.value = false;
    await reset.press();
    if (reset.running.value) follow();
  }

  return { ...reset, stillServer, press };
}
