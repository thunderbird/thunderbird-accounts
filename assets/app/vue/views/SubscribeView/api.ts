import { PAYMENT_STATUS_REQUEST_TIMEOUT_MS } from '@/defines';
import type { PaymentStatusResult } from './types';

const DONE_STATUSES = ['completed', 'paid'];

/**
 * Asks the backend whether the session's Paddle transaction is done. Redirects are not followed,
 * and auth failures are returned as 'session-lost' instead of navigating away.
 */
export const checkPaymentStatus = async (): Promise<PaymentStatusResult> => {
  let response: Response;
  try {
    response = await fetch('/api/v1/subscription/paddle/tx/is-done/', {
      mode: 'same-origin',
      credentials: 'include',
      method: 'POST',
      redirect: 'manual',
      signal: AbortSignal.timeout(PAYMENT_STATUS_REQUEST_TIMEOUT_MS),
      headers: {
        Accept: 'application/json',
        'X-CSRFToken': window._page?.csrfToken ?? '',
      },
    });
  } catch (e) {
    console.error('Error checking payment status: ', e);
    return 'error';
  }

  if (response.type === 'opaqueredirect' || response.status === 401 || response.status === 403) {
    return 'session-lost';
  }
  if (!response.ok) {
    return 'error';
  }

  let status: unknown;
  try {
    ({ status } = await response.json());
  } catch (e) {
    console.error('Error reading payment status: ', e);
    return 'error';
  }

  if (typeof status === 'string' && DONE_STATUSES.includes(status)) {
    return 'done';
  }
  if (status === 'no-id?') {
    return 'no-transaction';
  }
  return 'pending';
};
