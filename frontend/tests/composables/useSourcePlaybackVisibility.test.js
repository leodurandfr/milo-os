// frontend/tests/composables/useSourcePlaybackVisibility.test.js
/**
 * `useSourcePlaybackVisibility` decides whether a browser source's player pane
 * is on screen, and what it draws while it leaves.
 *
 * Both halves have already failed once. The pane used to hide on the READY
 * transition, which forced radio, podcast and the music library to each keep a
 * sticky copy of what they had just lost — three copies of one fact on three
 * lifetimes, none of them the published state. The backend publishes what a
 * stop would resume now, so the pane follows content rather than state.
 *
 * Removing those copies then re-introduced what they had legitimately bought:
 * on an ending, the backend publishes nothing, so binding the pane straight to
 * the live value blanked its artwork and title MID-FADE — the podcast fell to
 * "No episode" over the mic placeholder while the leave animation played. The
 * latch below is what stops that, and nothing in this suite could see it.
 *
 * The store is the real one, driven through the handler the WebSocket calls.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { setActivePinia, createPinia } from 'pinia';
import { defineComponent, h, ref, nextTick } from 'vue';
import { mount } from '@vue/test-utils';

vi.mock('@/services/apiCall', () => import('../helpers/apiCallMock'));

import { useUnifiedAudioStore } from '@/stores/unifiedAudioStore';
import { useSourcePlaybackVisibility } from '@/composables/useSourcePlaybackVisibility';
import { WAIT_INDICATOR_DELAY_MS } from '@/composables/useDelayedFlag';
import { makeSession, publishState } from '../helpers/audioState';

/** Podcast selected and running, in `overrides`' shape. */
function publish(store, overrides) {
  publishState(store, { source: 'podcast', service: 'running', ...overrides });
}

const PLAYING = { session: makeSession({ phase: 'playing', title: 'Episode 12' }) };

const EPISODE = { uuid: 'ep1', name: 'Episode 12' };

const IDLE_RESUME = {
  title: 'Episode 12', artist: null, album: null, artwork: null,
  duration_ms: 2400000, position_ms: 192000, idle: true,
};

/** Let the composable's two requestAnimationFrame hops land. */
async function settle() {
  await nextTick();
  await new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)));
  await nextTick();
}

describe('useSourcePlaybackVisibility', () => {
  let store;
  let content;
  let api;
  let wrapper;

  // Mounted in a host only for the lifecycle the spinner's timer hangs off.
  beforeEach(() => {
    setActivePinia(createPinia());
    store = useUnifiedAudioStore();
    content = ref(null);
    wrapper = mount(defineComponent({
      setup() {
        api = useSourcePlaybackVisibility('podcast', { content: () => content.value });
        return () => h('div');
      },
    }));
  });

  afterEach(() => {
    wrapper.unmount();
    vi.useRealTimers();
  });

  it('shows the pane once the source has something to draw', async () => {
    publish(store, PLAYING);
    content.value = EPISODE;
    await settle();

    expect(api.shouldShowPlayer.value).toBe(true);
    expect(api.displayed.value).toStrictEqual(EPISODE);
  });

  it('has the pane from the first render when the source opens with something to draw', () => {
    // Opened on a station or a paused track: the pane comes in with the page,
    // not a second animation after it.
    publish(store, PLAYING);
    let opened;
    const host = mount(defineComponent({
      setup() {
        opened = useSourcePlaybackVisibility('podcast', { content: () => EPISODE });
        return () => h('div');
      },
    }));

    expect(opened.shouldShowPlayer.value).toBe(true);
    host.unmount();
  });

  it('slides in what arrives once the source is open, from a painted frame', async () => {
    publish(store, PLAYING);
    content.value = EPISODE;
    await nextTick();
    expect(api.shouldShowPlayer.value).toBe(false);

    await settle();
    expect(api.shouldShowPlayer.value).toBe(true);
  });

  it('keeps the pane through a stop that leaves something to resume', async () => {
    publish(store, PLAYING);
    content.value = EPISODE;
    await settle();

    // A stop short of the auto-stop delay: no session left, but the episode a
    // play press reopens is still published, so the store still names it.
    publish(store, {
      resume: {
        title: 'Episode 12', artist: null, album: null, artwork: null,
        duration_ms: 2400000, position_ms: 192000, idle: false,
      },
    });
    await settle();

    expect(api.shouldShowPlayer.value).toBe(true);
    expect(api.isPlaying.value).toBe(false);
  });

  it('puts the pane away once the auto-stop delay has passed, until something plays', async () => {
    publish(store, PLAYING);
    content.value = EPISODE;
    await settle();

    // The store still names the episode: what play brings back is kept.
    publish(store, { resume: IDLE_RESUME });
    await settle();
    expect(api.shouldShowPlayer.value).toBe(false);
    expect(api.displayed.value).toStrictEqual(EPISODE);
    api.onAfterHide();
    expect(api.displayed.value).toBeNull();

    publish(store, PLAYING);
    await settle();
    expect(api.shouldShowPlayer.value).toBe(true);
    expect(api.displayed.value).toStrictEqual(EPISODE);
  });

  it('opens with no pane on a page loaded after the delay', async () => {
    publish(store, { resume: IDLE_RESUME });
    let opened;
    const host = mount(defineComponent({
      setup() {
        opened = useSourcePlaybackVisibility('podcast', { content: () => EPISODE });
        return () => h('div');
      },
    }));
    await settle();

    expect(opened.shouldShowPlayer.value).toBe(false);
    host.unmount();
  });

  it('holds what it was drawing until the pane has finished leaving', async () => {
    publish(store, PLAYING);
    content.value = EPISODE;
    await settle();

    // An ending publishes no resume identity at all.
    content.value = null;
    await settle();

    expect(api.shouldShowPlayer.value).toBe(false);
    // The leave is still running: blanking here is the bug this exists for.
    expect(api.displayed.value).toStrictEqual(EPISODE);

    api.onAfterHide();
    expect(api.displayed.value).toBeNull();
  });

  it('does not blank a pane that came back inside its own leave', async () => {
    publish(store, PLAYING);
    content.value = EPISODE;
    await settle();
    content.value = null;
    await settle();

    // Play pressed again before the leave finished — the pane is live again,
    // and the late `after-hide` from the cancelled leave must not empty it.
    const next = { uuid: 'ep2', name: 'Episode 13' };
    content.value = next;
    await settle();
    api.onAfterHide();

    expect(api.displayed.value).toStrictEqual(next);
  });

  it('reads the transport glyph from its own session\'s phase only', async () => {
    // The pane's play button spins once a load outlasts the indicator delay;
    // another source's session is not this pane's, playing or not.
    vi.useFakeTimers();
    publish(store, { session: makeSession({ phase: 'loading' }) });
    await nextTick();
    vi.advanceTimersByTime(WAIT_INDICATOR_DELAY_MS);
    expect(api.isBuffering.value).toBe(true);
    expect(api.isPlaying.value).toBe(false);

    publish(store, PLAYING);
    expect(api.isPlaying.value).toBe(true);

    publishState(store, { source: 'spotify', service: 'running', session: makeSession({ phase: 'playing' }) });
    expect(api.isPlaying.value).toBe(false);
  });

  it('hides the pane when another source takes the air', async () => {
    publish(store, PLAYING);
    content.value = EPISODE;
    await settle();

    publish(store, { source: 'spotify' });
    await settle();

    expect(api.shouldShowPlayer.value).toBe(false);
  });
});
