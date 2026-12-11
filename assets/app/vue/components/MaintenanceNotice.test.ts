// @vitest-environment happy-dom
import { afterEach, describe, expect, it, vi } from 'vitest';
import { flushPromises, mount } from '@vue/test-utils';
import { i18n } from '@/composables/i18n';
import { KEYCLOAK_URL } from '@/defines';
import MaintenanceNotice from './MaintenanceNotice.vue';

const initialLocale = i18n.locale.value;

// The tbpro login theme's defaults, as returned with no realm overrides set.
const THEME_DEFAULTS = {
  maintenanceNotice: '',
  maintenanceNoticeType: 'warning',
  maintenanceNoticeStatusUrl: '',
  maintenanceNoticeStatusText: 'Status',
};

const mountWithMessages = async (overrides: Record<string, string>) => {
  const messages = { ...THEME_DEFAULTS, ...overrides, otherKey: 'ignored' };
  const fetchMock = vi.fn().mockResolvedValue({
    ok: true,
    json: async () => Object.entries(messages).map(([key, value]) => ({ key, value })),
  });
  vi.stubGlobal('fetch', fetchMock);

  const wrapper = mount(MaintenanceNotice);
  await flushPromises();
  return { wrapper, fetchMock };
};

afterEach(() => {
  i18n.locale.value = initialLocale;
  vi.unstubAllGlobals();
});

describe('MaintenanceNotice', () => {
  it('shows the notice from the tbpro login messages', async () => {
    const { wrapper, fetchMock } = await mountWithMessages({
      maintenanceNotice: '  Thundermail is down for maintenance.  ',
      maintenanceNoticeType: 'critical',
      maintenanceNoticeStatusUrl: 'https://status.example.org/',
    });

    expect(fetchMock).toHaveBeenCalledWith(`${KEYCLOAK_URL}/resources/tbpro/login/en`);
    const notice = wrapper.find('[data-testid="maintenance-notice"]');
    expect(notice.attributes('role')).toBe('status');
    expect(notice.classes()).toContain('critical');
    expect(notice.text()).toBe('Thundermail is down for maintenance. Status');
    const link = wrapper.find('[data-testid="maintenance-notice-status-url"]');
    expect(link.attributes()).toMatchObject({
      href: 'https://status.example.org/',
      target: '_blank',
      rel: 'noopener',
    });
  });

  it('requests the active language and displays the localized notice and status link', async () => {
    i18n.locale.value = 'fr';
    const { wrapper, fetchMock } = await mountWithMessages({
      maintenanceNotice: 'Maintenance en cours.',
      maintenanceNoticeStatusUrl: 'https://status.example.org/',
      maintenanceNoticeStatusText: 'État des services',
    });

    expect(fetchMock).toHaveBeenCalledExactlyOnceWith(`${KEYCLOAK_URL}/resources/tbpro/login/fr`);
    expect(wrapper.text()).toBe('Maintenance en cours. État des services');
  });

  it('keeps an English incident visible when there is no translated notice', async () => {
    i18n.locale.value = 'fr';
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(Response.json([{ key: 'maintenanceNotice', value: '' }]))
      .mockResolvedValueOnce(Response.json([{ key: 'maintenanceNotice', value: 'Maintenance' }]));
    vi.stubGlobal('fetch', fetchMock);

    const wrapper = mount(MaintenanceNotice);
    await flushPromises();

    expect(fetchMock).toHaveBeenNthCalledWith(2, `${KEYCLOAK_URL}/resources/tbpro/login/en`);
    expect(wrapper.text()).toBe('Maintenance');
  });

  it('shows nothing when no notice is set', async () => {
    const { wrapper } = await mountWithMessages({ maintenanceNotice: '   ' });

    expect(wrapper.find('[data-testid="maintenance-notice"]').exists()).toBe(false);
  });

  it('applies the login page rules to the type and status URL', async () => {
    const { wrapper } = await mountWithMessages({
      maintenanceNotice: 'Maintenance',
      maintenanceNoticeType: 'Critical',
      maintenanceNoticeStatusUrl: 'javascript:alert(1)',
    });

    expect(wrapper.find('[data-testid="maintenance-notice"]').classes()).toContain('warning');
    expect(wrapper.find('[data-testid="maintenance-notice-status-url"]').exists()).toBe(false);
  });

  it('shows nothing when Keycloak cannot be reached', async () => {
    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new TypeError('Failed to fetch')));

    const wrapper = mount(MaintenanceNotice);
    await flushPromises();

    expect(wrapper.find('[data-testid="maintenance-notice"]').exists()).toBe(false);
  });
});
