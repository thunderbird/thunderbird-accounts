// @vitest-environment happy-dom
import { flushPromises, mount } from '@vue/test-utils';
import { afterEach, describe, expect, it, vi } from 'vitest';
import i18n from '@/composables/i18n';
import { setAccountLanguage } from '../api';
import AccountLanguage from './AccountLanguage.vue';

vi.mock('../api', () => ({ setAccountLanguage: vi.fn() }));

const mountSelector = (accountLanguage: string | null) => {
  window._page = {
    accountLanguage,
    accountLanguageChoices: { en: 'English', fr: 'Français' },
    serverMessages: [],
  };
  return mount(AccountLanguage, { attachTo: document.body, global: { plugins: [i18n] } });
};

afterEach(() => {
  vi.resetAllMocks();
  vi.restoreAllMocks();
  document.body.replaceChildren();
});

describe('AccountLanguage', () => {
  it.each([[null, 'fr', 'fr'], ['fr', '', null]])(
    'saves the selected preference when starting with %s',
    async (initial, selection, expected) => {
      const syncUrl = 'https://keycloak.example.org/authorize?prompt=none';
      vi.mocked(setAccountLanguage).mockResolvedValue(syncUrl);
      const fetch = vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response());
      const reload = vi.spyOn(window.location, 'reload').mockImplementation(() => {});
      const wrapper = mountSelector(initial);
      const select = wrapper.get('select');
      const save = wrapper.get('button[type="submit"]');

      expect(wrapper.get('h2').text()).toBe('Display language');
      expect(select.attributes('aria-label')).toBe('Display language');
      expect(select.get('option[value=""]').text()).toBe('Use browser settings');
      expect(select.element.value).toBe(initial ?? '');
      expect(save.element.hasAttribute('disabled')).toBe(true);
      await select.setValue(selection);
      await save.trigger('click');
      await flushPromises();

      expect(setAccountLanguage).toHaveBeenCalledExactlyOnceWith(expected);
      expect(fetch).toHaveBeenCalledExactlyOnceWith(syncUrl, {
        credentials: 'include',
        mode: 'no-cors',
        signal: expect.any(AbortSignal),
      });
      expect(reload).toHaveBeenCalledOnce();
      wrapper.unmount();
    },
  );

  it('reloads when the saved preference has no cookie sync URL', async () => {
    const reload = vi.spyOn(window.location, 'reload').mockImplementation(() => {});
    vi.mocked(setAccountLanguage).mockResolvedValue(null);
    const wrapper = mountSelector('fr');

    await wrapper.get('select').setValue('');
    await wrapper.get('button[type="submit"]').trigger('click');
    await flushPromises();

    expect(reload).toHaveBeenCalledOnce();
    wrapper.unmount();
  });

  it('reloads after saving even when the Keycloak request fails', async () => {
    vi.mocked(setAccountLanguage).mockResolvedValue('https://keycloak.example.org/authorize?prompt=none');
    vi.spyOn(globalThis, 'fetch').mockRejectedValue(new TypeError('request failed'));
    const reload = vi.spyOn(window.location, 'reload').mockImplementation(() => {});
    const wrapper = mountSelector('fr');

    await wrapper.get('select').setValue('');
    await wrapper.get('button[type="submit"]').trigger('click');
    await flushPromises();

    expect(reload).toHaveBeenCalledOnce();
    expect(wrapper.find('[role="alert"]').exists()).toBe(false);
    wrapper.unmount();
  });

  it('keeps the selected value and allows retry after a save fails', async () => {
    vi.mocked(setAccountLanguage).mockRejectedValue(new Error('request failed'));
    const wrapper = mountSelector('fr');

    await wrapper.get('select').setValue('en');
    await wrapper.get('button[type="submit"]').trigger('click');
    await flushPromises();

    expect(wrapper.get('select').element.value).toBe('en');
    expect(wrapper.get('[role="alert"]').text()).toBe('An error occurred');
    expect(wrapper.get('button[type="submit"]').element.hasAttribute('disabled')).toBe(false);
    wrapper.unmount();
  });
});
