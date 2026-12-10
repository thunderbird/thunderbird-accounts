<script setup lang="ts">
import { useI18n } from 'vue-i18n';
import { LoadingSkeleton, NoticeBar, NoticeBarTypes, VisualDivider } from '@thunderbirdops/services-ui';
import { initializePaddle, PaddleEventData, CheckoutEventNames } from '@paddle/paddle-js';
import CardContainer from '@/components/CardContainer.vue';
import { onUnmounted, ref } from 'vue';
import { useLocalStorage } from '@vueuse/core';
import { PADDLE_TRANSACTION_STORAGE_KEY, PAYMENT_STATUS_ERRORS_UNTIL_NOTICE, POPUP_PAYMENT_TYPES } from '@/defines';
import { useAuthFetch } from '@/composables/useFetch';
import { checkPaymentStatus, saveCheckoutTransaction } from '../api';
import { createPaymentStatusPoller } from '../paymentStatusPoller';
import type { PaymentStatusStopReason } from '../types';

const { t } = useI18n();

const csrfToken = window._page.csrfToken;

const initCurrencyFormatter = (code: string) => {
  return new Intl.NumberFormat(undefined, {
    style: 'currency',
    currency: code,
  });
};

const DEFAULT_PAYMENT_TYPE = 'card';
// Paddle.js emits this when the Apple Pay modal is closed without paying; @paddle/paddle-js 1.6 has no constant for it.
const CHECKOUT_PAYMENT_DISMISSED = 'checkout.payment.dismissed';
const SHORT_WAIT_MS = 2500;

// We don't need these to be reactive
let currencyFormatter = initCurrencyFormatter('USD');
let paddle = null;
let reloadHandler: number | null = null;
let transactionId = null;
let paymentType = DEFAULT_PAYMENT_TYPE;
let isResumingTransaction = false;
let syncedTransactionId: string | null = null;
let syncedPaymentType: string | null = null;
let paymentSubmitted = false;
let hasResyncedTransaction = false;
let isUnmounted = false;
// Bumped on every start or stop, so an awaited resync can tell whether polling was changed meanwhile.
let pollingAttempt = 0;

const storedTransactionId = useLocalStorage<string | null>(PADDLE_TRANSACTION_STORAGE_KEY, null);

const planName = ref();
const planSystemError = ref(false);
const paymentComplete = ref(false);
const paddleLoading = ref(true);
const paddleUnknownError = ref(false);
const pollConnectivityError = ref(false);
const pollStopReason = ref<PaymentStatusStopReason | null>(null);

// Placeholder information for the skeletons
const order_summary = ref({
  currency_code: 'USD',
  total: 'US$000.00',
  planName: 'Placeholder plan name',
  planDuration: null,
  planDurationLong: null,
  quantity: 1,
  subtotal: 'US$000.00',
  taxes: 'US$000.00',
  dueToday: 'US$000.00',
  dueOnRenewal: 'US$000.00',
});

/**
 * Sends the current transaction id and payment type to the session, which is-done reads.
 */
const syncTransaction = async () => {
  const result = await saveCheckoutTransaction(transactionId, paymentType);
  if (result === 'saved') {
    syncedTransactionId = transactionId;
    syncedPaymentType = paymentType;
  } else if (result === 'session-lost' && !isUnmounted) {
    paymentStatusPoller.stop();
    pollStopReason.value = 'session-lost';
  }
};

const onPollStop = async (reason: PaymentStatusStopReason) => {
  pollConnectivityError.value = false;
  if (reason === 'done') {
    // Remove the Paddle checkout form, and after a short wait reload the page.
    paymentComplete.value = true;
    storedTransactionId.value = null;
    reloadHandler = window.setTimeout(() => {
      window.location.reload();
    }, SHORT_WAIT_MS);
    return;
  }
  if (reason === 'no-transaction' && !hasResyncedTransaction) {
    hasResyncedTransaction = true;
    const attempt = pollingAttempt;
    await syncTransaction();
    if (!isUnmounted && attempt === pollingAttempt && pollStopReason.value !== 'session-lost') {
      paymentStatusPoller.start();
    }
    return;
  }
  console.warn('Payment status polling stopped: ', reason);
  if (reason === 'timed-out' && !paymentSubmitted) {
    return;
  }
  pollStopReason.value = reason;
};

/**
 * Work-around for Paddle's checkout.completed event not working with PayPal checkouts, 
 * and their successUrl not working as intended...
 *
 * Polls is-done once a payment is initiated or a pop-up payment method is selected. onPollStop reloads the
 * window once the transaction is paid or completed, so the payment verification screen takes over.
 */
const paymentStatusPoller = createPaymentStatusPoller({
  checkStatus: checkPaymentStatus,
  onStop: onPollStop,
  onConsecutiveErrors: (count) => {
    pollConnectivityError.value = count >= PAYMENT_STATUS_ERRORS_UNTIL_NOTICE;
  },
});

const startPaymentStatusPolling = (submitted: boolean) => {
  if (isUnmounted || !transactionId || pollStopReason.value === 'session-lost') {
    return;
  }
  pollingAttempt += 1;
  paymentSubmitted = paymentSubmitted || submitted;
  pollStopReason.value = null;
  hasResyncedTransaction = false;
  paymentStatusPoller.start();
};

const stopPaymentStatusPolling = () => {
  pollingAttempt += 1;
  paymentStatusPoller.stop();
  paymentSubmitted = false;
  pollConnectivityError.value = false;
  if (pollStopReason.value === 'timed-out') {
    pollStopReason.value = null;
  }
};

onUnmounted(() => {
  isUnmounted = true;
  paymentStatusPoller.stop();
  if (reloadHandler) {
    window.clearTimeout(reloadHandler);
    reloadHandler = null;
  }
});

const normalizePaymentType = (type: string | undefined) => (type ?? '').replace(/-/g, '_');

/**
 * "Open" the checkout, which just really involves passing Paddle some settings for the iframe that is loaded inline.
 * Here we'll set the checkout product (paddleItems) and the signed user id which will be used to track the transaction.
 *
 * If we already have a transaction id from a previous mount (stored in session storage), resume that transaction
 * instead of passing items/discountId, so Paddle doesn't spin up a new draft transaction on every reload.
 * @param paddleItems
 * @param signedUserId
 */
const openCheckout = (paddleItems: any, signedUserId: string, discountId: string | null) => {
  const checkoutOptions: any = {
    customData: {
      // This will tie the transaction and subscription to our user uuid
      signed_user_id: signedUserId,
    },
  };

  if (storedTransactionId.value) {
    isResumingTransaction = true;
    transactionId = storedTransactionId.value;
    checkoutOptions.transactionId = storedTransactionId.value;
  } else {
    checkoutOptions.items = paddleItems;
    checkoutOptions.discountId = discountId;
  }

  paddle.Checkout.open(checkoutOptions);
};

/**
 * Callback to handle Paddle checkout events
 * We use this to update our cart with real data as the user clicks and types around the Paddle checkout iframe.
 * Additionally on dev we need to keep a copy of the transaction id so we can later look it up and manually run the
 * webhook call to activate subscription features, as we cannot get webhooks locally.
 * @param evt
 */
const onPaddleEvent = async (evt: PaddleEventData) => {
  if (evt?.name == CheckoutEventNames.CHECKOUT_COMPLETED) {
    paymentComplete.value = true;
    storedTransactionId.value = null;
    startPaymentStatusPolling(true);
    return;
  }

  if (
    evt?.name == CheckoutEventNames.CHECKOUT_PAYMENT_FAILED ||
    evt?.name == CheckoutEventNames.CHECKOUT_PAYMENT_ERROR ||
    evt?.name == CHECKOUT_PAYMENT_DISMISSED
  ) {
    stopPaymentStatusPolling();
  }

  if (evt?.name == CheckoutEventNames.CHECKOUT_ERROR) {
    if (isResumingTransaction) {
      storedTransactionId.value = null;
      isResumingTransaction = false;
      window.location.reload();
      return;
    }

    paddleUnknownError.value = true;
    return;
  }

  if (!evt?.name || !evt?.data) {
    return;
  }

  // Just update the cart, every checkout.* event has all the information on it.
  if (evt.name.indexOf('checkout.') === 0) {
    const data = evt.data;

    // Transaction ID should only update if we're not falsey.
    if (data?.transaction_id) {
      transactionId = data?.transaction_id ?? null;
      storedTransactionId.value = transactionId;
    }

    // Payment type is only reliably updated on payment selected.
    if (evt.name == 'checkout.payment.selected') {
      paymentType = data.payment.method_details.type;
    }

    // Decide before awaiting the save, so a later event's start or stop is not overridden.
    // The first check runs after the initial delay, and a missing session transaction is re-sent once.
    if (evt.name == CheckoutEventNames.CHECKOUT_PAYMENT_INITIATED) {
      startPaymentStatusPolling(true);
    } else if (evt.name == CheckoutEventNames.CHECKOUT_PAYMENT_SELECTED) {
      if (POPUP_PAYMENT_TYPES.includes(normalizePaymentType(data.payment?.method_details?.type))) {
        startPaymentStatusPolling(false);
      } else {
        stopPaymentStatusPolling();
      }
    } else if (evt.name == CheckoutEventNames.CHECKOUT_LOADED && isResumingTransaction) {
      // A resumed transaction may have a pop-up payment in progress from before the reload.
      startPaymentStatusPolling(false);
    }

    if (transactionId && (syncedTransactionId !== transactionId || syncedPaymentType !== paymentType)) {
      await syncTransaction();
    }

    currencyFormatter = initCurrencyFormatter(data.currency_code);

    order_summary.value = {
      currency_code: data.currency_code,
      total: currencyFormatter.format(data.totals.total),
      planName: planName.value,
      planDuration: data.items[0].price_name,
      planDurationLong: t('views.subscribe.lineItems.annualLong').toLowerCase(),
      quantity: 1,
      subtotal: currencyFormatter.format(data.totals.subtotal),
      taxes: currencyFormatter.format(data.totals.tax),
      dueToday: currencyFormatter.format(data.totals.total),
      dueOnRenewal: currencyFormatter.format(data.recurring_totals.total),
    };
    paddleLoading.value = false;
  }
};

/**
 * Retrieve the paddle info (environment, plans, client token, and signed user id) and initialize the paddle checkout
 * module.
 */
const setupPaddle = async () => {
  const { response } = await useAuthFetch('/api/v1/subscription/paddle/info/', {
    mode: 'same-origin',
    credentials: 'include',
    method: 'POST',
    headers: {
      'X-CSRFToken': csrfToken,
    },
  });

  const {
    paddle_environment: paddleEnvironment,
    paddle_plan_info: paddlePlanInfo,
    paddle_token: paddleToken,
    signed_user_id: signedUserId,
    discount_id: discountId,
  } = await response.value.json();

  if (paddlePlanInfo.length === 0) {
    planSystemError.value = true;
  }

  // We'll just grab the first plan and use those prices (really it's just 1 price here)
  const paddleItems = paddlePlanInfo[0]['prices'].map((priceId) => ({
    quantity: 1,
    priceId,
  }));

  planName.value = paddlePlanInfo[0]['name'];

  initializePaddle({
    environment: paddleEnvironment,
    token: paddleToken,
    eventCallback: onPaddleEvent,
    checkout: {
      settings: {
        successUrl: `${window.location.origin}/subscription/paddle/complete/`,
        displayMode: 'inline',
        frameTarget: 'paddle-checkout',
        frameInitialHeight: 992,
        frameStyle: 'width: 100%; background-color: transparent; border: none;',
        variant: 'one-page',
      },
    },
  }).then((paddleInstance) => {
    if (!paddleInstance) {
      console.error('Could not retrieve the paddle instance', paddleInstance);
      paddleUnknownError.value = true;
      return;
    }
    // Set the component-wide paddle object
    paddle = paddleInstance;
    openCheckout(paddleItems, signedUserId, discountId);
  });
};

setupPaddle();
</script>

<script lang="ts">
export default {
  name: 'CheckoutStep',
};
</script>

<template>
  <div class="subscribe-view">
    <h2>{{ t('views.subscribe.title') }}</h2>
    <notice-bar v-if="paddleUnknownError" :type="NoticeBarTypes.Critical" role="alert">{{
      t('views.subscribe.paddleUnknownError')
      }}</notice-bar>
    <notice-bar v-else-if="pollConnectivityError" :type="NoticeBarTypes.Warning" role="alert">{{
      t('views.subscribe.paymentStatus.connectivity')
      }}</notice-bar>
    <notice-bar v-if="pollStopReason === 'timed-out'" :type="NoticeBarTypes.Warning" role="alert">
      {{ t('views.subscribe.paymentStatus.timedOut') }}
      <a href="/subscribe">{{ t('views.subscribe.paymentStatus.reload') }}</a>
    </notice-bar>
    <notice-bar v-else-if="pollStopReason" :type="NoticeBarTypes.Warning" role="alert">
      {{ t('views.subscribe.paymentStatus.checkStopped') }}
      <a href="/subscribe">{{ t('views.subscribe.paymentStatus.reload') }}</a>
    </notice-bar>
    <notice-bar v-if="planSystemError" :type="NoticeBarTypes.Critical">{{
      t('views.subscribe.planSystemError')
      }}</notice-bar>
    <div class="container">
      <card-container class="summary-card">
        <ul class="summary">
          <li class="summary__total-price">
            <loading-skeleton :is-loading="paddleLoading">
              <h3>{{ order_summary.total }}</h3>
            </loading-skeleton>
          </li>
          <li class="summary__plan-duration-long">
            <loading-skeleton :is-loading="paddleLoading">
              {{ order_summary.planDurationLong }}
            </loading-skeleton>
          </li>
          <li aria-hidden="true" class="visual-divider">
            <visual-divider></visual-divider>
          </li>
          <li class="summary__plan_name">
            <loading-skeleton :is-loading="paddleLoading">
              {{ order_summary.planName }}
            </loading-skeleton>
          </li>
          <li class="summary__plan-duration">
            <loading-skeleton :is-loading="paddleLoading">
              {{ order_summary.planDuration }}
            </loading-skeleton>
          </li>
          <li class="summary__total-amount">
            <loading-skeleton :is-loading="paddleLoading">
              {{ t('views.subscribe.lineItems.quantity', [order_summary.quantity]) }}
            </loading-skeleton>
          </li>
          <li class="summary__line-item">
            <p>{{ t('views.subscribe.lineItems.subtotal') }}</p>
            <p class="summary__cost-amount">
              <loading-skeleton :is-loading="paddleLoading">
                {{ order_summary.subtotal }}
              </loading-skeleton>
            </p>
          </li>
          <li aria-hidden="true" class="visual-divider">
            <visual-divider></visual-divider>
          </li>
          <li class="summary__line-item">
            <p>{{ t('views.subscribe.lineItems.taxes') }}</p>
            <p class="summary__cost-amount">
              <loading-skeleton :is-loading="paddleLoading">
                {{ order_summary.taxes }}
              </loading-skeleton>
            </p>
          </li>
          <li class="summary__line-item">
            <p>{{ t('views.subscribe.lineItems.dueOn', [t('views.subscribe.lineItems.today').toLowerCase()]) }}</p>
            <p class="summary__cost-amount">
              <loading-skeleton :is-loading="paddleLoading">
                {{ order_summary.dueToday }}
              </loading-skeleton>
            </p>
          </li>
          <li class="summary__line-item">
            <p>{{ t('views.subscribe.lineItems.dueOn', [t('views.subscribe.lineItems.renewal').toLowerCase()]) }}</p>
            <p class="summary__cost-amount">
              <loading-skeleton :is-loading="paddleLoading">
                {{ order_summary.dueOnRenewal }}
              </loading-skeleton>
            </p>
          </li>
        </ul>
      </card-container>
      <card-container class="checkout-container">
        <h3>{{ t('views.subscribe.checkoutHeading') }}</h3>
        <!-- Paddle's checkout will just disappear into the void once it starts redirecting us to successUrl.
             It looks ugly, so show a small message in its place. -->
        <p v-if="paymentComplete">{{ t('views.subscribe.paymentComplete') }}</p>
        <div v-else class="paddle-checkout"></div>
      </card-container>
    </div>
  </div>
</template>

<style scoped>
.subscribe-view {
  width: 100%;

  /* Used in the notice-bar component */
  .notice-bar {
    margin-bottom: 1rem;
  }

  .container {
    width: 100%;
    gap: 1rem;
    display: flex;
    flex-direction: column;
  }

  h2 {
    font-family: metropolis;
    font-weight: 400;
    font-size: 1.5rem;
    line-height: 1.2;
    color: var(--colour-ti-highlight);
    margin-block-end: 1rem;
  }

  .checkout-container {
    width: 100%;
    min-height: 1090px;
  }

  .summary-card {
    width: 100%;
    min-height: 340px;
  }

  .summary {
    display: flex;
    flex-direction: column;
    gap: 16px;

    .summary__total-price {
      font-size: 1.5rem;
      flex-grow: 0;
      color: var(--colour-ti-base);
      margin-bottom: -1rem;
      font-weight: normal !important;
    }

    .summary__line-item {
      display: flex;
      justify-content: space-between;
      font-size: 0.875rem;
      line-height: 1.23;
      color: var(--colour-ti-secondary);
    }

    .summary__plan-duration-long {
      color: var(--colour-ti-muted);
      font-size: 0.688rem;
      line-height: 1.2;
    }

    .summary__plan_name {
      font-weight: 600;
      font-size: 1rem;
      line-height: 1.188rem;
      letter-spacing: 0.48px;
    }

    .summary__plan-duration {
      color: var(--colour-ti-muted);
      font-weight: bold;
      font-size: 0.75rem;
      line-height: 1rem;
    }

    .summary__total-amount {
      font-size: 1rem;
      font-weight: 600;
      letter-spacing: 0.48px;
      color: var(--colour-ti-secondary);
    }

    .summary__plan-duration {
      margin-top: -1rem;
    }

    .visual-divider {
      margin-top: -0.75rem;
    }

    .summary__cost-amount {
      color: var(--colour-ti-secondary);
      font-size: 0.813rem;
      font-weight: 600;
      letter-spacing: 0.39px;
    }
  }
}

@media (min-width: 1024px) {
  .subscribe-view {
    .container {
      align-items: flex-start;
      flex-direction: row;
      gap: 2rem;
    }

    .checkout-container {
      max-width: 60%;
    }

    .summary-card {
      max-width: 60%;
    }
  }
}
</style>
