import { getCsrfToken } from '@/csrf';
import { AuthRedirectError, AuthSessionError, useAuthFetch } from '@/composables/useFetch';
import { PaymentStatusResult } from './types';

const DONE_STATUSES = ['completed', 'paid'];

/**
 * Asks the backend whether the session's Paddle transaction is done.
 * Redirects are not followed: an expired session redirects to the identity provider cross-origin.
 */
export const checkPaymentStatus = async (): Promise<PaymentStatusResult> => {
  let response: Response | null;
  try {
    ({
      response: { value: response },
    } = await useAuthFetch('/api/v1/subscription/paddle/tx/is-done/', {
      mode: 'same-origin',
      credentials: 'include',
      method: 'POST',
      redirect: 'manual',
      headers: {
        'X-CSRFToken': getCsrfToken() ?? '',
      },
    }));
  } catch (e) {
    if (e instanceof AuthRedirectError || e instanceof AuthSessionError) {
      return 'session-lost';
    }
    console.error('Error checking payment status: ', e);
    return 'error';
  }

  if (!response) {
    return 'error';
  }
  // 403 covers both a lost login and a CSRF token that no longer matches the session.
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

  if (DONE_STATUSES.includes(status as string)) {
    return 'done';
  }
  if (status === 'no-id?') {
    return 'no-transaction';
  }
  return 'pending';
};
