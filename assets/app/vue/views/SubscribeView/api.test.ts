// @vitest-environment happy-dom
import { afterEach, describe, expect, it, vi } from 'vitest';

import { checkPaymentStatus } from './api';

const jsonResponse = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });

describe('checkPaymentStatus', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    document.cookie = 'csrftoken=; expires=Thu, 01 Jan 1970 00:00:00 GMT';
  });

  it.each([
    ['completed', 'done'],
    ['paid', 'done'],
    ['draft', 'pending'],
    ['ready', 'pending'],
    ['no-id?', 'no-transaction'],
  ])('maps status %s to %s', async (status, expected) => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(jsonResponse({ status })));
    expect(await checkPaymentStatus()).toBe(expected);
  });

  it('does not follow redirects and sends the current CSRF cookie', async () => {
    window._page = { csrfToken: 'page-token' };
    document.cookie = 'csrftoken=cookie-token';
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse({ status: 'draft' }));
    vi.stubGlobal('fetch', fetchMock);

    await checkPaymentStatus();

    const options = fetchMock.mock.calls[0][1] as RequestInit;
    expect(options.method).toBe('POST');
    expect(options.redirect).toBe('manual');
    expect(new Headers(options.headers).get('X-CSRFToken')).toBe('cookie-token');
  });

  it('treats a redirect as a lost session', async () => {
    const redirect = { type: 'opaqueredirect', status: 0, ok: false } as Response;
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(redirect));
    expect(await checkPaymentStatus()).toBe('session-lost');
  });

  it.each([401, 403])('treats %s as a lost session', async (status) => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response('<html>Forbidden</html>', { status })));
    expect(await checkPaymentStatus()).toBe('session-lost');
  });

  it('treats a JSON auth error as a lost session', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(jsonResponse({ type: 'auth_error', error: 'expired' }, 403)));
    expect(await checkPaymentStatus()).toBe('session-lost');
  });

  it.each([
    ['a server error', () => Promise.resolve(new Response('oops', { status: 500 }))],
    ['a non-JSON body', () => Promise.resolve(new Response('<html></html>', { status: 200 }))],
    ['a network failure', () => Promise.reject(new TypeError('Failed to fetch'))],
  ])('treats %s as a retryable error', async (_label, fetchImpl) => {
    vi.spyOn(console, 'error').mockImplementation(() => {});
    vi.stubGlobal('fetch', vi.fn().mockImplementation(fetchImpl));
    expect(await checkPaymentStatus()).toBe('error');
  });
});
