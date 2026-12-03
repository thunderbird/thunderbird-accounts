import {
  PAYMENT_STATUS_POLL_BACKOFF_FACTOR,
  PAYMENT_STATUS_POLL_INITIAL_DELAY_MS,
  PAYMENT_STATUS_POLL_MAX_DELAY_MS,
  PAYMENT_STATUS_POLL_TOTAL_MS,
} from '@/defines';
import type {
  PaymentStatusPoller,
  PaymentStatusPollerOptions,
  PaymentStatusResult,
  PaymentStatusStopReason,
} from './types';

const TERMINAL_RESULTS: PaymentStatusResult[] = ['done', 'session-lost', 'no-transaction'];

/**
 * Polls the payment status with exponential backoff until it reaches a terminal result or the
 * total wait budget is used up. Polling pauses while the document is hidden; hidden time does not
 * count against the budget. start() always begins a fresh budget.
 */
export const createPaymentStatusPoller = ({
  checkStatus,
  onStop,
  onConsecutiveErrors = () => {},
  initialDelayMs = PAYMENT_STATUS_POLL_INITIAL_DELAY_MS,
  maxDelayMs = PAYMENT_STATUS_POLL_MAX_DELAY_MS,
  backoffFactor = PAYMENT_STATUS_POLL_BACKOFF_FACTOR,
  totalMs = PAYMENT_STATUS_POLL_TOTAL_MS,
  doc = document,
}: PaymentStatusPollerOptions): PaymentStatusPoller => {
  let running = false;
  let inFlight = false;
  let timer: ReturnType<typeof setTimeout> | null = null;
  let delayMs = initialDelayMs;
  let waitedMs = 0;
  let consecutiveErrors = 0;

  const clearTimer = () => {
    if (timer !== null) {
      clearTimeout(timer);
      timer = null;
    }
  };

  const teardown = () => {
    running = false;
    clearTimer();
    doc.removeEventListener('visibilitychange', onVisibilityChange);
  };

  const finish = (reason: PaymentStatusStopReason) => {
    teardown();
    onStop(reason);
  };

  const poll = async () => {
    inFlight = true;
    let result: PaymentStatusResult;
    try {
      result = await checkStatus();
    } catch {
      result = 'error';
    } finally {
      inFlight = false;
    }

    if (!running) {
      return;
    }

    if (TERMINAL_RESULTS.includes(result)) {
      finish(result as PaymentStatusStopReason);
      return;
    }

    consecutiveErrors = result === 'error' ? consecutiveErrors + 1 : 0;
    onConsecutiveErrors(consecutiveErrors);
    schedule(delayMs);
  };

  const schedule = (nextDelayMs: number) => {
    if (!running || inFlight || timer !== null || doc.hidden) {
      return;
    }
    if (waitedMs >= totalMs) {
      finish('timed-out');
      return;
    }

    const waitMs = Math.min(nextDelayMs, totalMs - waitedMs);
    timer = setTimeout(() => {
      timer = null;
      waitedMs += waitMs;
      delayMs = Math.min(delayMs * backoffFactor, maxDelayMs);
      void poll();
    }, waitMs);
  };

  function onVisibilityChange() {
    if (doc.hidden) {
      clearTimer();
    } else {
      schedule(Math.min(delayMs, initialDelayMs));
    }
  }

  return {
    start: () => {
      delayMs = initialDelayMs;
      waitedMs = 0;
      consecutiveErrors = 0;
      clearTimer();
      if (!running) {
        running = true;
        doc.addEventListener('visibilitychange', onVisibilityChange);
      }
      schedule(delayMs);
    },
    stop: teardown,
  };
};
