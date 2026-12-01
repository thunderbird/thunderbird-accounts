/** Outcome of one is-done check. */
export type PaymentStatusResult = 'done' | 'pending' | 'session-lost' | 'no-transaction' | 'error';

/** Why polling stopped without the caller stopping it. */
export type PaymentStatusStopReason = 'done' | 'session-lost' | 'no-transaction' | 'timed-out';
