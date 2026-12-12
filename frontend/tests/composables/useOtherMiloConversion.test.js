// frontend/tests/composables/useOtherMiloConversion.test.js
/**
 * "Make it a speaker" on the other unit's card of the "Other Milō detected"
 * takeover, followed until the other unit is settled.
 *
 * What breaks when these fail: the button reads "Restarting as a speaker…" for
 * good when the other came back a server (the bug this follow exists for), the
 * conflict is cleared while the other is still a server, or a unit that became
 * a speaker leaves the takeover up until the five-minute re-check.
 *
 * The HTTP boundary is the apiCall mock; the real `useTimer` runs under fake
 * timers, in a host mounted only for its lifecycle.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { defineComponent, h } from 'vue';
import { mount } from '@vue/test-utils';

vi.mock('@/services/apiCall', () => import('../helpers/apiCallMock'));

import { apiCall } from '@/services/apiCall';
import { resetApiCallMock, ok, fail } from '../helpers/apiCallMock';
import { useOtherMiloConversion, POLL_INTERVAL_MS, MAX_POLLS } from '@/composables/useOtherMiloConversion';

const SERVER = ok({ status: 'success', data: { name: 'milo.local', ip: '192.168.1.42', identity: { set_up: true } } });
const QUIET = ok({ status: 'success', data: { name: 'milo.local', ip: '192.168.1.42', identity: null } });

function mountConversion() {
  const onGone = vi.fn();
  let conversion;
  mount(defineComponent({
    setup() {
      conversion = useOtherMiloConversion({ onGone });
      return () => h('div');
    },
  }));
  return { conversion, onGone };
}

async function sendReset(conversion) {
  apiCall.post.mockResolvedValueOnce(ok({ status: 'success' }));
  await conversion.press();
  await conversion.press();
}

/** One poll answered with `answer`. */
async function poll(answer) {
  apiCall.get.mockResolvedValueOnce(answer);
  await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS);
}

describe('useOtherMiloConversion', () => {
  beforeEach(() => {
    resetApiCallMock();
    vi.useFakeTimers();
  });
  afterEach(() => vi.useRealTimers());

  it('relays the reset to the other unit, never this one', async () => {
    const { conversion } = mountConversion();
    await sendReset(conversion);
    expect(apiCall.post.mock.calls[0][0]).toBe('/api/system/other-milo/reset-setup');
    expect(conversion.running.value).toBe(true);
  });

  it('gives the button back when the other comes back a server', async () => {
    const { conversion, onGone } = mountConversion();
    await sendReset(conversion);

    await poll(SERVER); // still up, before its reboot
    expect(conversion.running.value).toBe(true);
    await poll(QUIET); // rebooting
    await poll(SERVER); // back, still a server

    expect(conversion.running.value).toBe(false);
    expect(conversion.stillServer.value).toBe(true);
    expect(onGone).not.toHaveBeenCalled();
  });

  it('clears the conflict once the other stays quiet: it serves no Milō API, a speaker now', async () => {
    const { conversion, onGone } = mountConversion();
    await sendReset(conversion);

    for (let i = 0; i < MAX_POLLS; i++) await poll(QUIET);

    expect(onGone).toHaveBeenCalledTimes(1);
    expect(conversion.running.value).toBe(false);
    expect(conversion.stillServer.value).toBe(false);
  });

  it('gives the button back when the other never rebooted', async () => {
    const { conversion, onGone } = mountConversion();
    await sendReset(conversion);

    for (let i = 0; i < MAX_POLLS; i++) await poll(SERVER);

    expect(conversion.running.value).toBe(false);
    expect(conversion.stillServer.value).toBe(true);
    expect(onGone).not.toHaveBeenCalled();
  });

  it('follows nothing when the relay was refused', async () => {
    const { conversion } = mountConversion();
    apiCall.post.mockResolvedValueOnce(fail('No other Milō to reach on this network'));
    await conversion.press();
    await conversion.press();

    await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS * 3);
    expect(apiCall.get).not.toHaveBeenCalled();
    expect(conversion.running.value).toBe(false);
  });

  it('forgets "still a server" at the next attempt', async () => {
    const { conversion } = mountConversion();
    await sendReset(conversion);
    for (let i = 0; i < MAX_POLLS; i++) await poll(SERVER);
    expect(conversion.stillServer.value).toBe(true);

    await conversion.press();
    expect(conversion.stillServer.value).toBe(false);
  });
});
