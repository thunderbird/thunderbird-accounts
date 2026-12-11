// @vitest-environment happy-dom
import { afterEach, expect, it, vi } from 'vitest';
import { flushPromises, mount } from '@vue/test-utils';
import { CheckoutEventNames, initializePaddle, type PaddleEventData } from '@paddle/paddle-js';
import { createI18n } from 'vue-i18n';
import en from '@/locales/en.json';
import CheckoutStep from './CheckoutStep.vue';

vi.mock('@paddle/paddle-js', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@paddle/paddle-js')>()),
  initializePaddle: vi.fn().mockResolvedValue({ Checkout: { open: vi.fn() } }),
}));

vi.mock('@/composables/useFetch', () => ({
  useAuthFetch: async () => ({
    response: { value: Response.json({ paddle_plan_info: [{ name: 'Early Bird', prices: ['pri_test'] }] }) },
  }),
}));

afterEach(() => {
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

it('uses the active language for checkout and labels only recognized billing periods', async () => {
  vi.stubGlobal('_page', { csrfToken: 'test' });
  const lineItems = {
    ...en.views.subscribe.lineItems,
    annual: 'Annuel',
    annualLong: 'Abonnement annuel',
    monthly: 'Mensuel',
    monthlyLong: 'Abonnement mensuel',
  };
  const i18n = createI18n({
    legacy: false,
    locale: 'fr',
    messages: { fr: { views: { subscribe: { ...en.views.subscribe, lineItems } } } },
  });
  const wrapper = mount(CheckoutStep, { global: { plugins: [i18n] } });
  await flushPromises();

  const options = vi.mocked(initializePaddle).mock.calls[0][0];
  expect(options.checkout.settings.locale).toBe('fr');
  const totals = { total: 60, subtotal: 60, tax: 0 };
  for (const [item, short, long] of [
    [{ price_name: 'Annual' }, 'Annuel', 'Abonnement annuel'],
    [{ billing_cycle: { interval: 'month', frequency: 1 } }, 'Mensuel', 'Abonnement mensuel'],
    [{ billing_cycle: { interval: 'month', frequency: 3 }, price_name: 'Quarterly' }, 'Quarterly', undefined],
  ] as const) {
    await options.eventCallback({
      name: CheckoutEventNames.CHECKOUT_LOADED,
      data: {
        currency_code: 'EUR',
        items: [item],
        totals,
        recurring_totals: totals,
        payment: { method_details: { type: 'card' } },
      } as PaddleEventData['data'],
    });
    await flushPromises();
    expect(wrapper.get('.summary__plan-duration').text()).toBe(short);
    const description = wrapper.find('.summary__plan-duration-long');
    expect(description.exists() ? description.text() : undefined).toBe(long);
  }
  wrapper.unmount();
});
