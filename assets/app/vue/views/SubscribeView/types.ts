/** Outcome of one is-done check. */
export type PaymentStatusResult = 'done' | 'pending' | 'session-lost' | 'no-transaction' | 'error';

/** Outcome of saving the checkout transaction to the session. */
export type SaveTransactionResult = 'saved' | 'session-lost' | 'error';

/** Why polling stopped without the caller stopping it. */
export type PaymentStatusStopReason = Exclude<PaymentStatusResult, 'pending' | 'error'> | 'timed-out';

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
}
