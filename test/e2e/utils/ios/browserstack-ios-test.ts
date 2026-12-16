import { stripVTControlCharacters } from 'node:util';
import { test as base, type Page, type TestInfo } from '@playwright/test';
import { TIMEOUT_60_SECONDS } from '../../const/constants';

export const IOS_SAFARI_PROJECT = 'ios-safari';
export const useBrowserStackIos = process.env.ACCOUNTS_BROWSERSTACK_IOS === '1';

export function isBrowserStackIos(testInfo: TestInfo): boolean {
  return useBrowserStackIos && testInfo.project.name === IOS_SAFARI_PROJECT;
}

function browserStackFailureReason({ error, status }: Pick<TestInfo, 'error' | 'status'>): string {
  // Full errors can contain expected and actual values, credentials and redirect URLs.
  // Send only the first message line after removing sensitive values.
  let message = stripVTControlCharacters(error?.message ?? '');
  for (const value of [
    process.env.ACCTS_OIDC_EMAIL,
    process.env.ACCTS_OIDC_PWORD,
    process.env.ACCTS_OIDC_RECOVERY_EMAIL,
    process.env.PRIMARY_THUNDERMAIL_EMAIL,
    process.env.BROWSERSTACK_USERNAME,
    process.env.BROWSERSTACK_ACCESS_KEY,
  ]) {
    if (value) message = message.replaceAll(value, '[redacted]');
  }

  const summary = message.split(/\r?\n/).map(line => line.trim()).find(Boolean)
    ?.replace(/(?:https?|wss?):\/\/\S+/gi, '[url]')
    .replace(/[\w.+%-]+@[\w.-]+\.[a-z]{2,}/gi, '[email]')
    .slice(0, 500);
  return summary || (status === 'timedOut' ? 'Playwright test timed out.' : 'Playwright test failed.');
}

async function setSessionMetadata(
  page: Page,
  command: { action: 'setSessionName'; arguments: { name: string } }
    | { action: 'setSessionStatus'; arguments: { status: 'passed' | 'failed'; reason?: string } },
) {
  try {
    // BrowserStack handles the executor argument on the active session.
    await page.evaluate(() => {}, `browserstack_executor: ${JSON.stringify(command)}`);
  } catch {
    // A reporting error must not obscure the Playwright result or interrupt cleanup.
    console.warn(`BrowserStack iOS reporting failed for ${command.action}.`);
  }
}

// The iOS npm scripts opt into this fixture. Other runs use Playwright's original test object.
// iOS specs get the remote page through this fixture and its context through page.context().
// Requesting Playwright's built-in browser or context fixture would open a second connection.
export const test = useBrowserStackIos
  ? base.extend({
    // Device provisioning and Safari startup can take most of the test timeout.
    // The fixture has a separate budget so sign-in and test steps keep their full time.
    page: [async ({ playwright, browserName, connectOptions, actionTimeout, navigationTimeout }, use, testInfo) => {
      if (!isBrowserStackIos(testInfo) || !connectOptions) {
        throw new Error('The iOS session fixture requires the BrowserStack ios-safari project and SDK connection options.');
      }

      // The SDK supplies the endpoint for the configured iPhone. connect() waits
      // for BrowserStack to provision the device and initialize remote Safari.
      // Real iOS allows one context and one page per session, so even with one
      // worker each test attempt needs a fresh connection.
      //
      // "Failed to execute initialize" is a handshake error before the fixture
      // has a browser to close or a page to report through. Let Playwright's
      // retry request a new session in a fresh worker. The failed session's
      // Automate logs are needed to diagnose the remote startup failure.
      const browser = await playwright[browserName].connect(connectOptions.wsEndpoint, connectOptions);
      try {
        const context = await browser.newContext();
        try {
          context.setDefaultTimeout(actionTimeout);
          context.setDefaultNavigationTimeout(navigationTimeout);
          const page = await context.newPage();
          await setSessionMetadata(page, { action: 'setSessionName', arguments: { name: testInfo.title } });

          // Playwright borrows the page for beforeEach, the test body and afterEach.
          // When those finish, the fixture resumes with the same open page and owns teardown.
          await use(page);

          // BrowserStack accepts pass or fail. Playwright records skips in its own report.
          if (testInfo.status === 'passed') {
            await setSessionMetadata(page, { action: 'setSessionStatus', arguments: { status: 'passed' } });
          } else if (testInfo.status !== 'skipped') {
            const reason = browserStackFailureReason(testInfo);
            await setSessionMetadata(page, { action: 'setSessionStatus', arguments: { status: 'failed', reason } });
          }
        } finally {
          // Closing the context releases its only page even when setup or the test fails.
          await context.close();
        }
      } finally {
        // Release the BrowserStack device even if context creation or cleanup throws.
        await browser.close();
      }
    }, { scope: 'test', timeout: 3 * TIMEOUT_60_SECONDS }],
  })
  : base;
