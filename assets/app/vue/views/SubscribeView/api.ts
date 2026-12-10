import { PAYMENT_STATUS_REQUEST_TIMEOUT_MS } from '@/defines';
import type { PaymentStatusResult, SaveTransactionResult } from './types';

const DONE_STATUSES = ['completed', 'paid'];

/**
 * A 403 `auth_error` without a refresh_url is a token refresh that failed for a reason that may be
 * temporary (see OIDCRefreshSession in authentication/middleware.py), so it is retried.
 */
const isTemporaryAuthError = async (response: Response) => {
  try {
    const body = await response.clone().json();
    return body?.type === 'auth_error' && !body?.refresh_url;
  } catch {
    return false;
  }
};

/**
 * Sends a same-origin Paddle transaction request without following redirects or the auth_error
 * refresh_url. Returns the response, or 'session-lost' / 'error' when there is nothing to read.
 */
const requestPaddleTransaction = async (
  path: string,
  init: RequestInit
): Promise<Response | 'session-lost' | 'error'> => {
  let response: Response;
  try {
    response = await fetch(path, {
      ...init,
      mode: 'same-origin',
      credentials: 'include',
      redirect: 'manual',
      signal: AbortSignal.timeout(PAYMENT_STATUS_REQUEST_TIMEOUT_MS),
      headers: {
        Accept: 'application/json',
        'X-CSRFToken': window._page?.csrfToken ?? '',
      },
    });
  } catch (e) {
    console.error(`Error requesting ${path}: `, e);
    return 'error';
  }

  if (response.type === 'opaqueredirect' || response.status === 401) {
    return 'session-lost';
  }
  if (response.status === 403) {
    return (await isTemporaryAuthError(response)) ? 'error' : 'session-lost';
  }
  return response;
};

/**
 * Stores the checkout's transaction id and payment type in the session, which is-done reads.
 */
export const saveCheckoutTransaction = async (txid: string, paymentType: string): Promise<SaveTransactionResult> => {
  const response = await requestPaddleTransaction('/api/v1/subscription/paddle/tx/set/', {
    method: 'PUT',
    body: JSON.stringify({ payment_type: paymentType, txid }),
  });
  if (typeof response === 'string') {
    return response;
  }
  return response.ok ? 'saved' : 'error';
};

/**
 * Asks the backend whether the session's Paddle transaction is done.
 */
export const checkPaymentStatus = async (): Promise<PaymentStatusResult> => {
  const response = await requestPaddleTransaction('/api/v1/subscription/paddle/tx/is-done/', { method: 'POST' });
  if (typeof response === 'string') {
    return response;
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
