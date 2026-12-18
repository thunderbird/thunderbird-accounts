// @vitest-environment happy-dom
import { afterEach, describe, expect, it, vi } from 'vitest';
import { flushPromises, mount } from '@vue/test-utils';
import { createMemoryHistory, createRouter } from 'vue-router';
import i18n from '@/composables/i18n';
import { WAFFLE_FLAG } from '@/types';
import ActionsMenu from './ActionsMenu.vue';
import { DOMAIN_STATUS } from '../types';
import { verifyDomain } from '../api';

vi.mock('../api', () => ({ verifyDomain: vi.fn() }));

const mountMenu = (
  status: DOMAIN_STATUS,
  { revamp, setupIncomplete = false }: { revamp: boolean; setupIncomplete?: boolean }
) => {
  (window as any).waffle = { flag_is_active: (flag: string) => revamp && flag === WAFFLE_FLAG.CUSTOM_DOMAINS_REVAMP };

  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/:pathMatch(.*)*', component: { template: '<div />' } }],
  });

  const wrapper = mount(ActionsMenu, {
    props: { domain: { name: 'example.com', status, setupIncomplete } },
    global: { plugins: [i18n, router] },
  });

  return { wrapper, router };
};

const openMenu = async (wrapper: ReturnType<typeof mount>) => {
  await wrapper.find('.kebab-menu-button').trigger('click');
  return wrapper.findAll('.dropdown button').map((button) => button.text());
};

afterEach(() => {
  delete (window as any).waffle;
  vi.mocked(verifyDomain).mockReset();
});

describe('ActionsMenu', () => {
  it('offers only continuing the setup or deleting a domain left before verification', async () => {
    const { wrapper } = mountMenu(DOMAIN_STATUS.PENDING, { revamp: true, setupIncomplete: true });

    expect(await openMenu(wrapper)).toEqual(['Continue setup', 'Delete']);
  });

  it('resumes a domain left before verification on the DNS provider step of the wizard', async () => {
    const { wrapper, router } = mountMenu(DOMAIN_STATUS.PENDING, { revamp: true, setupIncomplete: true });
    await openMenu(wrapper);

    await wrapper.find('.dropdown button').trigger('click');
    await flushPromises();

    expect(router.currentRoute.value.path).toBe('/custom-domains');
    expect(router.options.history.state).toMatchObject({ continueSetupDomain: 'example.com' });
  });

  it.each([DOMAIN_STATUS.PENDING, DOMAIN_STATUS.VERIFIED, DOMAIN_STATUS.FAILED])(
    'keeps the records and verify actions for a %s domain that reached verification',
    async (status) => {
      const { wrapper } = mountMenu(status, { revamp: true });

      const items = await openMenu(wrapper);

      expect(items).toContain('View DNS records');
      expect(items).not.toContain('Continue setup');
    }
  );

  it('keeps the legacy actions for a domain left before verification without the revamp', async () => {
    const { wrapper } = mountMenu(DOMAIN_STATUS.PENDING, { revamp: false, setupIncomplete: true });

    expect(await openMenu(wrapper)).toEqual(['View DNS records', 'Verify', 'Delete']);
  });

  it.each([DOMAIN_STATUS.FAILED, DOMAIN_STATUS.VERIFIED])(
    'queues a verification of a %s domain and shows it in progress',
    async (status) => {
      vi.mocked(verifyDomain).mockResolvedValue({ success: true, queued: true });
      const { wrapper, router } = mountMenu(status, { revamp: true });
      await openMenu(wrapper);

      await wrapper.findAll('.dropdown button')[1].trigger('click');
      await flushPromises();

      expect(verifyDomain).toHaveBeenCalledWith('example.com');
      expect(router.currentRoute.value.path).toBe('/custom-domains');
      expect(router.options.history.state).toMatchObject({ verificationQueuedDomain: 'example.com' });
    }
  );
});
