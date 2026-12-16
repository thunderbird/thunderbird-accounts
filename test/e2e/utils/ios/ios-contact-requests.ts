import { expect, type Page } from '@playwright/test';

type ContactResponse = { status: number; body: object };
type ContactMocks = {
  fetch: typeof window.fetch;
  allowListResponse?: ContactResponse;
  submitResponse?: ContactResponse;
  submission?: { contentType: string | null; data: string | null; attachmentNames: string[] };
};

declare global {
  interface Window {
    e2eIosContactMocks?: ContactMocks;
  }
}

export async function installIosContactMocks(page: Page, accountsOrigin: string, fields: object) {
  // BrowserStack iOS can omit fetch/XHR events. Intercept the form's same-origin
  // fetch calls before Vue starts so a mocked submission cannot reach support.
  await page.addInitScript(({ accountsOrigin, fields }) => {
    if (location.origin !== accountsOrigin) return;

    const originalFetch = window.fetch.bind(window);
    const mockedFetch: typeof window.fetch = async (input, init) => {
      const url = new URL(input instanceof Request ? input.url : input, location.href);
      if (url.origin !== accountsOrigin) return originalFetch(input, init);

      const method = (init?.method ?? (input instanceof Request ? input.method : 'GET')).toUpperCase();
      if (method === 'GET' && url.pathname === '/contact/fields') {
        return Response.json(fields);
      }
      if (method === 'POST' && url.pathname === '/api/v1/contact/check-email-is-on-allow-list/' && mocks.allowListResponse) {
        const { body, status } = mocks.allowListResponse;
        return Response.json(body, { status });
      }
      if (url.pathname === '/contact/submit') {
        // A new document starts with no configured response. Return a stub error
        // in that case so even an unexpected submit stays inside the test.
        const { body, status } = mocks.submitResponse ?? {
          body: { success: false, error: 'E2E test has no configured submission response.' },
          status: 500,
        };
        const request = new Request(input instanceof Request ? input : url, init);
        const contentType = request.headers.get('content-type');
        const form = await request.formData();
        const data = form.get('data');
        const attachmentNames = form.getAll('attachments').flatMap(file => file instanceof File ? [file.name] : []);
        mocks.submission = { contentType, data: typeof data === 'string' ? data : null, attachmentNames };
        return Response.json(body, { status });
      }
      return originalFetch(input, init);
    };
    const mocks: ContactMocks = { fetch: mockedFetch };
    window.e2eIosContactMocks = mocks;
    window.fetch = mockedFetch;

    // Cancel the native form action before hydration. Once Vue is ready, its
    // submit handler still runs and its fetch call is handled by the stub above.
    document.addEventListener('submit', event => {
      if (event.target instanceof HTMLFormElement && new URL(event.target.action).pathname === '/contact/submit') {
        event.preventDefault();
      }
    }, { capture: true });
  }, { accountsOrigin, fields });
}

export async function configureIosContactMocks(
  page: Page,
  responses: Pick<ContactMocks, 'allowListResponse' | 'submitResponse'> = {},
) {
  // Responses are scoped to the current document. Confirm it still owns the
  // fetch stub immediately before the test clicks Submit.
  const active = await page.evaluate((responses) => {
    const mocks = window.e2eIosContactMocks;
    if (!mocks || window.fetch !== mocks.fetch) return false;
    Object.assign(mocks, responses);
    return true;
  }, responses);
  expect(active, 'iOS contact request mocks should be active in this document').toBe(true);
}

export async function readIosContactSubmission(page: Page) {
  return page.evaluate(() => window.e2eIosContactMocks?.submission ?? null);
}
