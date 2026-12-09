// @vitest-environment happy-dom
import { afterEach, describe, expect, it } from 'vitest';
import { mount } from '@vue/test-utils';
import { createMemoryHistory, createRouter } from 'vue-router';
import i18n from '@/composables/i18n';
import FooterBar from './FooterBar.vue';

const mountFooterBar = () => {
  (window as any)._page = { isAuthenticated: false };

  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/:pathMatch(.*)*', component: { template: '<div />' } }],
  });

  return mount(FooterBar, {
    global: {
      plugins: [i18n, router],
    },
  });
};

afterEach(() => {
  delete (window as any)._page;
});

describe('FooterBar', () => {
  it('names Thunderbird Technologies Corporation in the copyright line', () => {
    const wrapper = mountFooterBar();
    const copyright = wrapper.find('.mozilla-navigation-content p');

    expect(copyright.text()).toContain('Thunderbird Technologies Corporation. Proudly part of the Mozilla family.');
    expect(copyright.text()).not.toContain('MZLA');
    expect(copyright.findAll('a')).toHaveLength(0);
  });
});
