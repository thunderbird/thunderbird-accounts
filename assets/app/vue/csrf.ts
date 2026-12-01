const CSRF_COOKIE_NAME = 'csrftoken';

/**
 * Returns the CSRF token for a request. The cookie is read on every call so a token rotated by a
 * login in another tab is used. When the cookie is HttpOnly (CSRF_COOKIE_HTTPONLY) it can't be
 * read, and the token rendered into the page is returned instead.
 */
export const getCsrfToken = (): string | undefined => {
  const prefix = `${CSRF_COOKIE_NAME}=`;
  const cookie = document.cookie
    .split(';')
    .map((part) => part.trim())
    .find((part) => part.startsWith(prefix));
  if (cookie) {
    return decodeURIComponent(cookie.slice(prefix.length));
  }
  return window._page?.csrfToken;
};
