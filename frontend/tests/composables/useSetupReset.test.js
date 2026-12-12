// frontend/tests/composables/useSetupReset.test.js
/**
 * The setup reset pressed twice — shared by Settings › System › Maintenance and
 * the "Another Milō detected" takeover, where it is the way to make the unit a
 * speaker of the other server.
 *
 * What breaks when these fail: a single press erases the unit's settings and
 * reboots it (no confirmation), a second press sends a second reset while the
 * first is rebooting the unit, or a refused reset leaves the button spinning
 * for good with nothing to press again.
 */
import { describe, it, expect, beforeEach, vi } from 'vitest';

vi.mock('@/services/apiCall', () => import('../helpers/apiCallMock'));

import { apiCall } from '@/services/apiCall';
import { resetApiCallMock, ok, fail } from '../helpers/apiCallMock';
import { useSetupReset } from '@/composables/useSetupReset';

describe('useSetupReset', () => {
  beforeEach(() => resetApiCallMock());

  it('sends nothing on the first press, only asks for confirmation', async () => {
    const reset = useSetupReset();
    await reset.press();
    expect(apiCall.post).not.toHaveBeenCalled();
    expect(reset.armed.value).toBe(true);
    expect(reset.running.value).toBe(false);
  });

  it('sends the reset on the second press and stays running for the reboot', async () => {
    apiCall.post.mockResolvedValueOnce(ok({ status: 'success' }));
    const reset = useSetupReset();
    await reset.press();
    await reset.press();
    expect(apiCall.post).toHaveBeenCalledTimes(1);
    expect(apiCall.post.mock.calls[0][0]).toBe('/api/system/reset-setup');
    expect(reset.running.value).toBe(true);
    expect(reset.armed.value).toBe(false);
  });

  it('never sends a second reset while the first is under way', async () => {
    apiCall.post.mockResolvedValueOnce(ok({ status: 'success' }));
    const reset = useSetupReset();
    await reset.press();
    await reset.press();
    await reset.press();
    await reset.press();
    expect(apiCall.post).toHaveBeenCalledTimes(1);
  });

  it('gives the button back when the reset is refused', async () => {
    // A Milō update in progress answers 409 (api/programs.py::refuse_while_milo_updates).
    apiCall.post.mockResolvedValueOnce(fail('A Milō update is in progress', 409));
    const reset = useSetupReset();
    await reset.press();
    await reset.press();
    expect(reset.running.value).toBe(false);
    expect(reset.armed.value).toBe(false);
  });
});
