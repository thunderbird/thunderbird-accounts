// @vitest-environment happy-dom
import { afterEach, describe, expect, it } from 'vitest';

import { getCsrfToken } from './csrf';

describe('getCsrfToken', () => {
  afterEach(() => {
    document.cookie = 'csrftoken=; expires=Thu, 01 Jan 1970 00:00:00 GMT';
  });

  it('reads the cookie on every call', () => {
    window._page = { csrfToken: 'page-token' };
    document.cookie = 'csrftoken=first';
    expect(getCsrfToken()).toBe('first');

    document.cookie = 'csrftoken=rotated';
    expect(getCsrfToken()).toBe('rotated');
  });

  it('ignores cookies whose name only ends in csrftoken', () => {
    window._page = { csrfToken: 'page-token' };
    document.cookie = 'notcsrftoken=other';
    expect(getCsrfToken()).toBe('page-token');
  });

  it('falls back to the page token when the cookie is unreadable', () => {
    window._page = { csrfToken: 'page-token' };
    expect(getCsrfToken()).toBe('page-token');
  });
});
