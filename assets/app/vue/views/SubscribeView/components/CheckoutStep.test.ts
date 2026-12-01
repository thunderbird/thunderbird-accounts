// @vitest-environment happy-dom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushPromises, mount } from '@vue/test-utils';
import { ref } from 'vue';
import i18n from '@/composables/i18n';

const paddleMock = vi.hoisted(() => ({ eventCallback: null as null | ((evt: unknown) => Promise<void>) }));
const checkPaymentStatus = vi.hoisted(() => vi.fn());

vi.mock('@paddle/paddle-js', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@paddle/paddle-js')>()),
  initializePaddle: vi.fn(async ({ eventCallback }) => {
    paddleMock.eventCallback = eventCallback;
    return { Checkout: { open: vi.fn() } };
  }),
}));

vi.mock('@/composables/useFetch', () => ({
  useAuthFetch: vi.fn(async (url: string) => {
    const body = url.endsWith('/paddle/info/')
      ? {
          paddle_environment: 'sandbox',
          paddle_plan_info: [{ name: 'Plan', prices: ['pri_1'] }],
          paddle_token: 'token',
          signed_user_id: 'signed',
          discount_id: null,
        }
      : { success: true };
    return { response: ref(new Response(JSON.stringify(body))) };
  }),
}));

vi.mock('../api', () => ({ checkPaymentStatus }));

import CheckoutStep from './CheckoutStep.vue';

const checkoutEvent = (name: string, paymentType = 'card') => ({
  name,
  data: {
    transaction_id: 'txn_123',
    currency_code: 'USD',
    totals: { total: 10, subtotal: 10, tax: 0 },
    recurring_totals: { total: 10 },
    items: [{ price_name: 'Annual' }],
    payment: { method_details: { type: paymentType } },
  },
});

const mountCheckout = async () => {
  const wrapper = mount(CheckoutStep, { global: { plugins: [i18n] } });
  await flushPromises();
  return wrapper;
};

describe('CheckoutStep payment status polling', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    window._page = { csrfToken: 'page-token' };
    window.localStorage?.clear();
    checkPaymentStatus.mockReset();
    checkPaymentStatus.mockResolvedValue('pending');
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('does not poll when the checkout loads', async () => {
    const wrapper = await mountCheckout();
    await paddleMock.eventCallback!(checkoutEvent('checkout.loaded'));
    await paddleMock.eventCallback!(checkoutEvent('checkout.customer.created'));
    await vi.advanceTimersByTimeAsync(60000);

    expect(checkPaymentStatus).not.toHaveBeenCalled();
    wrapper.unmount();
  });

  it('polls once the payment is submitted', async () => {
    const wrapper = await mountCheckout();
    await paddleMock.eventCallback!(checkoutEvent('checkout.loaded'));
    await paddleMock.eventCallback!(checkoutEvent('checkout.payment.initiated'));
    await vi.advanceTimersByTimeAsync(2500);

    expect(checkPaymentStatus).toHaveBeenCalledTimes(1);
    wrapper.unmount();
  });

  it('polls once a pop-up payment method is selected', async () => {
    const wrapper = await mountCheckout();
    await paddleMock.eventCallback!(checkoutEvent('checkout.payment.selected', 'paypal'));
    await vi.advanceTimersByTimeAsync(2500);

    expect(checkPaymentStatus).toHaveBeenCalledTimes(1);
    wrapper.unmount();
  });

  it('does not poll when a card is selected', async () => {
    const wrapper = await mountCheckout();
    await paddleMock.eventCallback!(checkoutEvent('checkout.payment.selected', 'card'));
    await vi.advanceTimersByTimeAsync(60000);

    expect(checkPaymentStatus).not.toHaveBeenCalled();
    wrapper.unmount();
  });

  it('polls after checkout.completed', async () => {
    const wrapper = await mountCheckout();
    await paddleMock.eventCallback!(checkoutEvent('checkout.loaded'));
    await paddleMock.eventCallback!(checkoutEvent('checkout.completed'));
    await vi.advanceTimersByTimeAsync(2500);

    expect(checkPaymentStatus).toHaveBeenCalledTimes(1);
    wrapper.unmount();
  });

  it('stops and asks for a reload when the session is lost', async () => {
    checkPaymentStatus.mockResolvedValue('session-lost');
    const wrapper = await mountCheckout();
    await paddleMock.eventCallback!(checkoutEvent('checkout.payment.initiated'));
    await vi.advanceTimersByTimeAsync(60000);

    expect(checkPaymentStatus).toHaveBeenCalledTimes(1);
    expect(wrapper.text()).toContain(i18n.global.t('views.subscribe.paymentStatus.checkStopped'));
    expect(wrapper.find('a[href="/subscribe"]').exists()).toBe(true);
    wrapper.unmount();
  });

  it('shows the taking-longer message when the poll budget runs out', async () => {
    const wrapper = await mountCheckout();
    await paddleMock.eventCallback!(checkoutEvent('checkout.payment.initiated'));
    await vi.advanceTimersByTimeAsync(10 * 60 * 1000);
    await flushPromises();

    expect(wrapper.text()).toContain(i18n.global.t('views.subscribe.paymentStatus.timedOut'));
    const calls = checkPaymentStatus.mock.calls.length;
    await vi.advanceTimersByTimeAsync(60 * 60 * 1000);
    expect(checkPaymentStatus.mock.calls.length).toBe(calls);
    wrapper.unmount();
  });

  it('stops polling on unmount', async () => {
    const wrapper = await mountCheckout();
    await paddleMock.eventCallback!(checkoutEvent('checkout.payment.initiated'));
    wrapper.unmount();
    await vi.advanceTimersByTimeAsync(60000);

    expect(checkPaymentStatus).not.toHaveBeenCalled();
  });
});
