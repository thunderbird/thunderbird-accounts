// @vitest-environment happy-dom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { checkPaymentStatus, saveCheckoutTransaction } from './api';

const jsonResponse = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });

describe('checkPaymentStatus', () => {
  beforeEach(() => {
    (window as any)._page = { csrfToken: 'page-token' };
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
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

  it('posts to is-done without following redirects', async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse({ status: 'draft' }));
    vi.stubGlobal('fetch', fetchMock);

    await checkPaymentStatus();

    const [url, options] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe('/api/v1/subscription/paddle/tx/is-done/');
    expect(options.method).toBe('POST');
    expect(options.redirect).toBe('manual');
    expect(options.signal).toBeInstanceOf(AbortSignal);
    expect(new Headers(options.headers).get('X-CSRFToken')).toBe('page-token');
  });

  it('treats a redirect as a lost session', async () => {
    const redirect = { type: 'opaqueredirect', status: 0, ok: false } as Response;
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(redirect));
    expect(await checkPaymentStatus()).toBe('session-lost');
  });

  it('retries a 403 auth error without a refresh URL', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(jsonResponse({ type: 'auth_error', error: 'timeout' }, 403)));
    expect(await checkPaymentStatus()).toBe('error');
  });

  it.each([401, 403])('treats %s as a lost session', async (status) => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response('<html>Forbidden</html>', { status })));
    expect(await checkPaymentStatus()).toBe('session-lost');
  });

  it('treats a JSON auth error as a lost session without navigating', async () => {
    const body = { type: 'auth_error', error: 'expired', refresh_url: '/oidc/authenticate/' };
    const assign = vi.fn();
    vi.stubGlobal('location', { ...window.location, assign });
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(jsonResponse(body, 403)));

    expect(await checkPaymentStatus()).toBe('session-lost');
    expect(assign).not.toHaveBeenCalled();
  });

  it.each([
    ['a server error', () => Promise.resolve(jsonResponse({ status: 'paid' }, 500))],
    ['a non-JSON body', () => Promise.resolve(new Response('<html></html>', { status: 200 }))],
    ['a network failure', () => Promise.reject(new TypeError('Failed to fetch'))],
    ['a timeout', () => Promise.reject(new DOMException('timed out', 'TimeoutError'))],
  ])('treats %s as a retryable error', async (_label, fetchImpl) => {
    vi.spyOn(console, 'error').mockImplementation(() => {});
    vi.stubGlobal('fetch', vi.fn().mockImplementation(fetchImpl));
    expect(await checkPaymentStatus()).toBe('error');
  });
});

describe('saveCheckoutTransaction', () => {
  beforeEach(() => {
    (window as any)._page = { csrfToken: 'page-token' };
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it('puts the transaction to tx/set without following redirects', async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse({ success: true }));
    vi.stubGlobal('fetch', fetchMock);

    expect(await saveCheckoutTransaction('txn_123', 'paypal')).toBe('saved');

    const [url, options] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe('/api/v1/subscription/paddle/tx/set/');
    expect(options.method).toBe('PUT');
    expect(options.redirect).toBe('manual');
    expect(options.credentials).toBe('include');
    expect(options.signal).toBeInstanceOf(AbortSignal);
    expect(JSON.parse(options.body as string)).toEqual({ payment_type: 'paypal', txid: 'txn_123' });
    expect(new Headers(options.headers).get('X-CSRFToken')).toBe('page-token');
  });

  it('treats a JSON auth error as a lost session without navigating', async () => {
    const body = { type: 'auth_error', error: 'expired', refresh_url: '/oidc/authenticate/' };
    const assign = vi.fn();
    vi.stubGlobal('location', { ...window.location, assign });
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(jsonResponse(body, 403)));

    expect(await saveCheckoutTransaction('txn_123', 'card')).toBe('session-lost');
    expect(assign).not.toHaveBeenCalled();
  });

  it('treats a redirect as a lost session', async () => {
    const redirect = { type: 'opaqueredirect', status: 0, ok: false } as Response;
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(redirect));
    expect(await saveCheckoutTransaction('txn_123', 'card')).toBe('session-lost');
  });

  it('retries a 403 auth error without a refresh URL', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(jsonResponse({ type: 'auth_error', error: 'timeout' }, 403)));
    expect(await saveCheckoutTransaction('txn_123', 'card')).toBe('error');
  });

  it.each([
    ['a server error', () => Promise.resolve(jsonResponse({}, 500))],
    ['a network failure', () => Promise.reject(new TypeError('Failed to fetch'))],
  ])('treats %s as an error', async (_label, fetchImpl) => {
    vi.spyOn(console, 'error').mockImplementation(() => {});
    vi.stubGlobal('fetch', vi.fn().mockImplementation(fetchImpl));
    expect(await saveCheckoutTransaction('txn_123', 'card')).toBe('error');
  });
});
