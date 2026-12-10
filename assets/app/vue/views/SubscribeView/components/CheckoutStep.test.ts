// @vitest-environment happy-dom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushPromises, mount } from '@vue/test-utils';
import { ref } from 'vue';
import i18n from '@/composables/i18n';

const paddleMock = vi.hoisted(() => ({ eventCallback: null as null | ((evt: unknown) => Promise<void>) }));
const checkPaymentStatus = vi.hoisted(() => vi.fn());
const saveCheckoutTransaction = vi.hoisted(() => vi.fn());

vi.mock('@paddle/paddle-js', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@paddle/paddle-js')>()),
  initializePaddle: vi.fn(async ({ eventCallback }) => {
    paddleMock.eventCallback = eventCallback;
    return { Checkout: { open: vi.fn() } };
  }),
}));

vi.mock('@/composables/useFetch', () => ({
  useAuthFetch: vi.fn(async () => {
    const body = {
      paddle_environment: 'sandbox',
      paddle_plan_info: [{ name: 'Plan', prices: ['pri_1'] }],
      paddle_token: 'token',
      signed_user_id: 'signed',
      discount_id: null,
    };
    return { response: ref(new Response(JSON.stringify(body))) };
  }),
}));

vi.mock('../api', () => ({ checkPaymentStatus, saveCheckoutTransaction }));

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
    (window as any)._page = { csrfToken: 'page-token' };
    saveCheckoutTransaction.mockReset();
    saveCheckoutTransaction.mockResolvedValue('saved');
    vi.spyOn(console, 'warn').mockImplementation(() => {});
    window.localStorage?.clear();
    checkPaymentStatus.mockReset();
    checkPaymentStatus.mockResolvedValue('pending');
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  const fire = (name: string, paymentType = 'card') => paddleMock.eventCallback!(checkoutEvent(name, paymentType));
  const t = (key: string) => i18n.global.t(key);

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

  it.each(['paypal', 'alipay', 'bancontact', 'ideal', 'mb-way', 'south-korea-local-card', 'upi'])(
    'polls once the pop-up payment method %s is selected',
    async (paymentType) => {
      const wrapper = await mountCheckout();
      await fire('checkout.payment.selected', paymentType);
      await vi.advanceTimersByTimeAsync(2500);

      expect(checkPaymentStatus).toHaveBeenCalledTimes(1);
      wrapper.unmount();
    }
  );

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
    await fire('checkout.payment.initiated');
    await vi.advanceTimersByTimeAsync(10 * 60 * 1000);
    await flushPromises();

    expect(wrapper.text()).toContain(t('views.subscribe.paymentStatus.timedOut'));
    expect(checkPaymentStatus).toHaveBeenCalledTimes(34);
    await vi.advanceTimersByTimeAsync(60 * 60 * 1000);
    expect(checkPaymentStatus).toHaveBeenCalledTimes(34);
    wrapper.unmount();
  });

  it('reloads once the payment is done', async () => {
    const reload = vi.fn();
    vi.stubGlobal('location', { ...window.location, reload });
    checkPaymentStatus.mockResolvedValue('done');
    const wrapper = await mountCheckout();
    await fire('checkout.payment.initiated');
    await vi.advanceTimersByTimeAsync(2500);

    expect(wrapper.text()).toContain(t('views.subscribe.paymentComplete'));
    expect(wrapper.text()).not.toContain(t('views.subscribe.paymentStatus.checkStopped'));
    expect(reload).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(2500);
    expect(reload).toHaveBeenCalledTimes(1);
    wrapper.unmount();
  });

  it('shows the connectivity notice after three errors in a row and clears it on success', async () => {
    checkPaymentStatus
      .mockResolvedValueOnce('error')
      .mockResolvedValueOnce('error')
      .mockResolvedValueOnce('error')
      .mockResolvedValueOnce('pending');
    const wrapper = await mountCheckout();
    await fire('checkout.payment.initiated');
    const notice = t('views.subscribe.paddleUnknownError');

    await vi.advanceTimersByTimeAsync(2500 + 3750);
    expect(wrapper.text()).not.toContain(notice);
    await vi.advanceTimersByTimeAsync(5625);
    expect(wrapper.text()).toContain(notice);
    await vi.advanceTimersByTimeAsync(8437.5);
    expect(wrapper.text()).not.toContain(notice);
    wrapper.unmount();
  });

  it('keeps a Paddle checkout error visible while polling succeeds', async () => {
    const wrapper = await mountCheckout();
    await fire('checkout.payment.initiated');
    await paddleMock.eventCallback!({ name: 'checkout.error', data: null });
    await vi.advanceTimersByTimeAsync(2500 + 3750);

    expect(wrapper.text()).toContain(t('views.subscribe.paddleUnknownError'));
    wrapper.unmount();
  });

  it('restarts with a fresh budget when a payment follows a timed-out pop-up selection', async () => {
    const wrapper = await mountCheckout();
    await fire('checkout.payment.selected', 'paypal');
    await vi.advanceTimersByTimeAsync(10 * 60 * 1000);
    await flushPromises();
    expect(wrapper.text()).not.toContain(t('views.subscribe.paymentStatus.timedOut'));
    const calls = checkPaymentStatus.mock.calls.length;

    await fire('checkout.payment.initiated', 'paypal');
    await vi.advanceTimersByTimeAsync(2500);
    expect(checkPaymentStatus).toHaveBeenCalledTimes(calls + 1);
    wrapper.unmount();
  });

  it('stops polling when the user switches from a pop-up method to card', async () => {
    const wrapper = await mountCheckout();
    await fire('checkout.payment.selected', 'paypal');
    await fire('checkout.payment.selected', 'card');
    await vi.advanceTimersByTimeAsync(60000);

    expect(checkPaymentStatus).not.toHaveBeenCalled();
    wrapper.unmount();
  });

  it('stops polling when the payment fails', async () => {
    const wrapper = await mountCheckout();
    await fire('checkout.payment.initiated');
    await fire('checkout.payment.failed');
    await vi.advanceTimersByTimeAsync(60000);

    expect(checkPaymentStatus).not.toHaveBeenCalled();
    wrapper.unmount();
  });

  it('re-sends the transaction once when is-done has no transaction id', async () => {
    checkPaymentStatus.mockResolvedValue('no-transaction');
    const wrapper = await mountCheckout();
    await fire('checkout.payment.initiated');
    const txSetCalls = () => saveCheckoutTransaction.mock.calls.length;
    const before = txSetCalls();

    await vi.advanceTimersByTimeAsync(2500);
    expect(txSetCalls()).toBe(before + 1);
    expect(wrapper.text()).not.toContain(t('views.subscribe.paymentStatus.checkStopped'));

    await vi.advanceTimersByTimeAsync(2500);
    expect(checkPaymentStatus).toHaveBeenCalledTimes(2);
    expect(wrapper.text()).toContain(t('views.subscribe.paymentStatus.checkStopped'));
    await vi.advanceTimersByTimeAsync(60000);
    expect(checkPaymentStatus).toHaveBeenCalledTimes(2);
    wrapper.unmount();
  });

  it('does not restart after the session is lost', async () => {
    checkPaymentStatus.mockResolvedValue('session-lost');
    const wrapper = await mountCheckout();
    await fire('checkout.payment.initiated');
    await vi.advanceTimersByTimeAsync(2500);
    await fire('checkout.payment.initiated');
    await vi.advanceTimersByTimeAsync(60000);

    expect(checkPaymentStatus).toHaveBeenCalledTimes(1);
    wrapper.unmount();
  });

  it('still polls when saving the transaction fails', async () => {
    saveCheckoutTransaction.mockResolvedValue('error');
    const wrapper = await mountCheckout();
    await fire('checkout.payment.initiated');
    await vi.advanceTimersByTimeAsync(2500);

    expect(checkPaymentStatus).toHaveBeenCalledTimes(1);
    wrapper.unmount();
  });

  it('stops and asks for a reload when saving the transaction loses the session', async () => {
    saveCheckoutTransaction.mockResolvedValue('session-lost');
    const wrapper = await mountCheckout();
    await fire('checkout.payment.initiated');
    await vi.advanceTimersByTimeAsync(60000);

    expect(checkPaymentStatus).not.toHaveBeenCalled();
    expect(wrapper.text()).toContain(t('views.subscribe.paymentStatus.checkStopped'));
    wrapper.unmount();
  });

  it('does not restart when the re-sent transaction loses the session', async () => {
    checkPaymentStatus.mockResolvedValue('no-transaction');
    const wrapper = await mountCheckout();
    await fire('checkout.payment.initiated');
    saveCheckoutTransaction.mockResolvedValue('session-lost');
    await vi.advanceTimersByTimeAsync(60000);

    expect(checkPaymentStatus).toHaveBeenCalledTimes(1);
    expect(wrapper.text()).toContain(t('views.subscribe.paymentStatus.checkStopped'));
    wrapper.unmount();
  });

  it('does not poll for events that arrive after unmount', async () => {
    const wrapper = await mountCheckout();
    await fire('checkout.loaded');
    wrapper.unmount();
    await fire('checkout.payment.initiated');
    await vi.advanceTimersByTimeAsync(60000);

    expect(checkPaymentStatus).not.toHaveBeenCalled();
  });

  it('stops polling on unmount', async () => {
    const wrapper = await mountCheckout();
    await paddleMock.eventCallback!(checkoutEvent('checkout.payment.initiated'));
    wrapper.unmount();
    await vi.advanceTimersByTimeAsync(60000);

    expect(checkPaymentStatus).not.toHaveBeenCalled();
  });
});
