import {
  PAYMENT_STATUS_POLL_BACKOFF_FACTOR,
  PAYMENT_STATUS_POLL_INITIAL_DELAY_MS,
  PAYMENT_STATUS_POLL_MAX_DELAY_MS,
  PAYMENT_STATUS_POLL_TOTAL_MS,
} from '@/defines';
import { PaymentStatusResult, PaymentStatusStopReason } from './types';

export interface PaymentStatusPollerOptions {
  checkStatus: () => Promise<PaymentStatusResult>;
  onStop: (reason: PaymentStatusStopReason) => void;
  onConsecutiveErrors?: (count: number) => void;
  initialDelayMs?: number;
  maxDelayMs?: number;
  backoffFactor?: number;
  totalMs?: number;
  doc?: Document;
}

export interface PaymentStatusPoller {
  start: () => void;
  stop: () => void;
  isRunning: () => boolean;
}

/**
 * Polls the payment status with exponential backoff until it is done, the session is lost, the
 * transaction id is missing, or the total wait budget is used up. Polling pauses while the
 * document is hidden; hidden time does not count against the budget.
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

    if (result === 'done' || result === 'session-lost' || result === 'no-transaction') {
      finish(result);
      return;
    }

    consecutiveErrors = result === 'error' ? consecutiveErrors + 1 : 0;
    onConsecutiveErrors(consecutiveErrors);
    schedule();
  };

  const schedule = () => {
    if (!running || inFlight || timer !== null || doc.hidden) {
      return;
    }
    if (waitedMs >= totalMs) {
      finish('timed-out');
      return;
    }

    const waitMs = Math.min(delayMs, totalMs - waitedMs);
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
      schedule();
    }
  }

  return {
    start: () => {
      if (running) {
        return;
      }
      running = true;
      doc.addEventListener('visibilitychange', onVisibilityChange);
      schedule();
    },
    stop: teardown,
    isRunning: () => running,
  };
};
