// frontend/tests/composables/lateAnswers.test.js
/**
 * What a mounted view does with an answer, or a gesture, that ends another way
 * than it expected:
 *  - an artist page still loading when the interface language changes: the store
 *    drops the answer on its way, so a page that does not ask again keeps its
 *    skeleton until it is closed;
 *  - a touch the system takes from the phone's bar: read as the end of a swipe
 *    it would change the track, and left alone the next tap does nothing;
 *  - a podcast queue whose read failed: "no episodes" is then false;
 *  - a station's restore answered once its form is closed: it closed whatever
 *    page was open by then.
 *
 * Asserted at the boundary (the requests, the commands, what the view emits)
 * and through a child's props; nothing about the markup.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { mount, flushPromises } from '@vue/test-utils';
import { nextTick } from 'vue';
import { setActivePinia, createPinia } from 'pinia';
import { apiCall } from '@/services/apiCall';
import { i18n } from '@/services/i18n';
import { resetApiCallMock, ok, fail } from '../helpers/apiCallMock';
import SpotifyArtistView from '@/components/spotify/views/SpotifyArtistView.vue';
import SpotifyDiscographyView from '@/components/spotify/views/SpotifyDiscographyView.vue';
import QueueView from '@/components/podcasts/QueueView.vue';
import MessageContent from '@/components/ui/MessageContent.vue';
import SettingsModal from '@/components/settings/SettingsModal.vue';
import RadioSettings from '@/components/settings/categories/radio/RadioSettings.vue';
import ManageStation from '@/components/settings/categories/radio/ManageStation.vue';
import AudioPlayer from '@/components/audio/AudioPlayer.vue';
import { useUnifiedAudioStore } from '@/stores/unifiedAudioStore';
import { publishState, makeSession } from '../helpers/audioState';

vi.mock('@/services/apiCall', () => import('../helpers/apiCallMock'));

// A phone: every width condition holds. Set before the imports, which ask once.
vi.hoisted(() => {
  window.matchMedia = (query) => ({
    matches: query.includes('width'), media: query, addEventListener() {}, removeEventListener() {},
  });
});

const BULK = {
  language: 'english',
  volume_steps: { step_interface_db: 2 },
  rotary_steps: { step_rotary_db: 2 },
  bt_remote_steps: { step_bt_remote_db: 3 },
  ir_remote_steps: { step_ir_remote_db: 2 },
  dock_apps: { enabled_apps: ['radio'] },
  radio_settings: { shazam_enabled: true },
};

const global = { directives: { press: {} } };

describe('views and the answers that come late', () => {
  let wrapper;

  beforeEach(() => {
    setActivePinia(createPinia());
    resetApiCallMock();
  });

  afterEach(() => {
    wrapper?.unmount();
    i18n.currentLanguage.value = 'english';
  });

  it.each([
    ['artist page', SpotifyArtistView],
    ['discography', SpotifyDiscographyView],
  ])('a Spotify %s asks again when the language changes before its answer', async (_, View) => {
    apiCall.get.mockImplementation(() => new Promise(() => {}));
    const uri = 'spotify:artist:nils';
    wrapper = mount(View, { props: { uri }, global });
    await flushPromises();

    i18n.currentLanguage.value = 'french';
    await nextTick();
    await flushPromises();

    const asked = apiCall.get.mock.calls
      .filter(([url]) => url.includes('/artists/'))
      .map(([, options]) => options.params.locale);
    expect(asked).toHaveLength(2);
    expect(asked[1]).toBe('fr');
  });

  it('the podcast queue offers to read again after a failure, and is empty only once read', async () => {
    apiCall.get.mockResolvedValue(fail());
    wrapper = mount(QueueView, { global });
    await vi.waitFor(() => expect(wrapper.findComponent(MessageContent).props('ctaClick')).toBeTypeOf('function'));

    const reads = () => apiCall.get.mock.calls.filter(([url]) => url === '/api/podcast/queue').length;
    expect(reads()).toBe(1);
    apiCall.get.mockResolvedValue(ok({ episodes: [] }));
    wrapper.findComponent(MessageContent).props('ctaClick')();
    await vi.waitFor(() => expect(reads()).toBe(2));
  });

  it.each([
    ['done', () => ok({ status: 'success' })],
    ['refused', () => fail('directory unreachable', 502)],
  ])("a station's restore %s after its form closed leaves the next form alone", async (_, answer) => {
    apiCall.get.mockImplementation(async (url) => (url === '/api/settings/bulk' ? ok(BULK) : fail()));
    let settle;
    apiCall.post.mockImplementation((url, body, { errorRef } = {}) => new Promise((resolve) => {
      settle = () => {
        const result = answer();
        if (!result.ok && errorRef) errorRef.value = 'refused';
        resolve(result);
      };
    }));
    wrapper = mount(SettingsModal, {
      props: { initialView: 'radio' },
      shallow: true,
      global: { ...global, stubs: { Transition: false } },
    });
    await flushPromises();
    const open = async (id) => {
      wrapper.findComponent(RadioSettings).vm.$emit('edit-station', { id, name: id, _canRestore: true });
      await flushPromises();
    };
    await open('s1');
    wrapper.findComponent(ManageStation).vm.$emit('confirm-action');
    await flushPromises();
    expect(settle).toBeTypeOf('function');

    wrapper.vm.$.setupState.back();
    await vi.waitFor(() => expect(wrapper.findComponent(RadioSettings).exists()).toBe(true));
    await open('s2');
    await vi.waitFor(() => expect(wrapper.findComponent(ManageStation).props('station')?.id).toBe('s2'));

    settle();
    await flushPromises();

    const form = wrapper.findComponent(ManageStation);
    expect(form.exists() && form.props('station')?.id).toBe('s2');
    expect(form.props('actionRefusal')).toBeNull();
  });

  it("a touch the system takes from the phone's bar sends nothing, and the next tap opens the player", async () => {
    publishState(useUnifiedAudioStore(), {
      source: 'spotify', service: 'running', controls: ['pause', 'next', 'prev'],
      session: makeSession({ title: 'Says', artist: 'Nils Frahm' }),
    });
    wrapper = mount(AudioPlayer, {
      props: { source: 'spotify', visible: true },
      global: { ...global, stubs: { Teleport: true, Transition: false } },
    });
    await flushPromises();
    const bar = wrapper.find('.audio-player');
    const at = (x) => ({ touches: [{ clientX: x, clientY: 10 }], changedTouches: [{ clientX: x, clientY: 10 }] });

    await bar.trigger('touchstart', at(300));
    await bar.trigger('touchmove', at(100));
    await bar.trigger('touchcancel', at(100));
    await bar.trigger('touchstart', at(200));
    await bar.trigger('touchend', at(200));
    await bar.trigger('click');

    expect(apiCall.post).not.toHaveBeenCalled();
    expect(wrapper.emitted('expand')).toHaveLength(1);
  });
});
