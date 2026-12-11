// @vitest-environment happy-dom
import { createPinia, setActivePinia } from 'pinia';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { i18n } from '@/composables/i18n';
import { captureError } from '../api';
import { SIGN_UP_STEPS, useSignUpFlowStore } from './signUpFlowStore';

vi.mock('../api', () => ({ captureStep: vi.fn(), captureError: vi.fn() }));

const initialLocale = i18n.locale.value;

beforeEach(() => {
  setActivePinia(createPinia());
  i18n.mergeLocaleMessage('test', {
    views: {
      error: { fallbackError: 'Translated fallback' },
      mail: { views: { signUp: { step2: { passwordRequirementsError: 'Translated password error' } } } },
    },
  });
  i18n.locale.value = 'test';
});

afterEach(() => {
  i18n.locale.value = initialLocale;
  vi.restoreAllMocks();
  vi.clearAllMocks();
});

describe('signup', () => {
  it('shows a localized password policy error and stays on the password step', async () => {
    const store = useSignUpFlowStore();
    const response = Response.json(
      { type: 'invalidPasswordMinLengthMessage', error: 'Invalid password: minimum length 12.' },
      { status: 400 }
    );
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(response);

    expect(await store.submit()).toBe(false);
    expect(store.errorMessage).toBe('Translated password error');
    expect(store.step).toBe(SIGN_UP_STEPS.PASSWORD);
    expect(captureError).toHaveBeenCalledWith('Translated password error');
  });

  it.each(['{}', 'null', '<html>Server error</html>'])('uses the localized fallback for %s', async (body) => {
    const store = useSignUpFlowStore();
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response(body, { status: 500 }));

    expect(await store.submit()).toBe(false);
    expect(store.errorMessage).toBe('Translated fallback');
  });

  it('uses the localized fallback when the signup request fails', async () => {
    const store = useSignUpFlowStore();
    vi.spyOn(globalThis, 'fetch').mockRejectedValue(new TypeError('Failed to fetch'));

    expect(await store.submit()).toBe(false);
    expect(store.errorMessage).toBe('Translated fallback');
    expect(captureError).toHaveBeenCalledWith('Translated fallback');
  });

  it('preserves a localized rate limit message on the password step', async () => {
    const store = useSignUpFlowStore();
    store.step = SIGN_UP_STEPS.PASSWORD;
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(Response.json({ detail: 'Translated limit' }, { status: 429 }));

    expect(await store.submit()).toBe(false);
    expect(store.errorMessage).toBe('Translated limit');
    expect(store.step).toBe(SIGN_UP_STEPS.PASSWORD);
  });

  it('does not submit a language preference, even with an old signup session', async () => {
    sessionStorage.setItem('accounts/signupFlow/lang', 'en');
    const store = useSignUpFlowStore();
    const fetch = vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response());

    expect(await store.submit()).toBe(true);
    const body = JSON.parse(fetch.mock.calls[0][1].body as string);
    expect(body).not.toHaveProperty('lang');
    expect(body).not.toHaveProperty('locale');
    sessionStorage.removeItem('accounts/signupFlow/lang');
  });
});
