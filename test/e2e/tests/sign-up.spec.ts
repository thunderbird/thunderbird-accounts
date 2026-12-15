import { expect, type Page } from '@playwright/test';
import { isBrowserStackIos, test } from '../utils/ios/browserstack-ios-test';
import { TbAcctsSignUpPage } from '../pages/tb-accts-signup-page';
import {
  authFile,
  isAllowListEnabled,
  isMobileAndroidProject,
  navigateToAccountsHubAndSignIn,
  waitForVueApp,
} from '../utils/utils';

import {
  PLAYWRIGHT_TAG_E2E_SUITE,
  PLAYWRIGHT_TAG_E2E_PROD_DESKTOP_NIGHTLY,
  TB_PRO_WAIT_LIST_URL,
  ACCTS_CONTACT_URL,
  TIMEOUT_30_SECONDS,
  PLAYWRIGHT_TAG_E2E_SUITE_MOBILE,
  PLAYWRIGHT_TAG_E2E_PROD_MOBILE_NIGHTLY,
} from '../const/constants';

let signUpPage: TbAcctsSignUpPage;

const WAITLIST_WITH_EMAIL_TEST = 'sign-up flow punts user to wait list if not on allow list';
const WAITLIST_WITHOUT_EMAIL_TEST = 'sign-up flow punts user to wait list if they dont pass an email in';

async function expectIosWaitlistRedirect(page: Page, email: string | null) {
  // BrowserStack iOS can miss the navigation event when Safari crosses to tb.pro.
  // Poll the current document and compare the query value inside Safari.
  await expect.poll(() => page.evaluate((expectedEmail) => ({
    origin: location.origin,
    isWaitlistPath: location.pathname.endsWith('/waitlist/'),
    emailMatches: (new URLSearchParams(location.search).get('email') ?? '') === expectedEmail,
  }), email ?? '').catch(() => null), {
    timeout: TIMEOUT_30_SECONDS,
    message: 'Safari should reach the waitlist with the expected email query.',
  }).toEqual({
    origin: new URL(TB_PRO_WAIT_LIST_URL).origin,
    isWaitlistPath: true,
    emailMatches: true,
  });
}

// be sure to re-enable these tests once 986 is resolved
//test.skip(true, 'Temporarily disabled due to issue 986');

test.beforeEach(async ({ page }, testInfo) => {
  const isMobileAndroid = isMobileAndroidProject(testInfo.project.name);
  const browserStackIos = isBrowserStackIos(testInfo);
  const signedOutIosCase = browserStackIos
    && (testInfo.title === WAITLIST_WITH_EMAIL_TEST || testInfo.title === WAITLIST_WITHOUT_EMAIL_TEST);

  // The iOS waitlist cases need only the public allow-list flag and can use the
  // fresh signed-out session without waiting on a Keycloak round trip.
  if (!signedOutIosCase) {
    console.log('inside authenticate setup, about to call navigate and sign in');
    // Perform authentication steps
    await navigateToAccountsHubAndSignIn(page, { isMobileAndroid, browserStackIos });

    // The iOS test uses its current session's cookies for the allow-list request.
    // End of authentication steps, save the auth
    if (!browserStackIos) {
      await page.context().storageState({ path: authFile });
    }
  }

  signUpPage = new TbAcctsSignUpPage(page, isMobileAndroid, browserStackIos);
  // We need to land on a page that we can stay on to retrieve a csrftoken.
  // The public contact page also exposes the allow-list flag to signed-out sessions.
  await page.goto(ACCTS_CONTACT_URL);

  test.skip(!(await isAllowListEnabled(page)), 'Only enabled if backend\'s .env includes USE_ALLOW_LIST=True');
});


test.describe('sign up form on browser', {
  tag: [PLAYWRIGHT_TAG_E2E_SUITE, PLAYWRIGHT_TAG_E2E_PROD_DESKTOP_NIGHTLY, PLAYWRIGHT_TAG_E2E_SUITE_MOBILE, PLAYWRIGHT_TAG_E2E_PROD_MOBILE_NIGHTLY],
}, () => {
  test('form successfully submits', async ({ page }) => {    
    const testUsername: string = crypto.randomUUID().replaceAll('-', '');
    const testEmail: string = `${testUsername}@example.com`;
    const testPassword: string = 'this-is-my-password-and-it-is-long';

    await signUpPage.setupTest(testEmail);
    await waitForVueApp(page);

    await signUpPage.fillForm(testUsername, testPassword, testPassword);
    await signUpPage.submitForm();

    await expect.poll(() => signUpPage.readStepId()).toBe('step-check-your-mail');
  });

  test('sign-up flow starts on confirm plan step', async ({ page }, testInfo) => {
    const testEmail: string = `${crypto.randomUUID().replaceAll('-', '')}@example.com`;

    await signUpPage.setupTest(testEmail);
    await waitForVueApp(page);

    if (isBrowserStackIos(testInfo)) {
      // The real iOS bridge lacks toHaveValue, so use the same poll as step transitions.
      await expect.poll(() => signUpPage.readStepId()).toBe('step-confirm-plan');
    } else {
      await expect(signUpPage.stepId).toHaveValue('step-confirm-plan');
    }
    await expect(signUpPage.formTitle).toHaveText('Confirm plan');
  });

  test('step username fails with bad username', async ({ page }, testInfo) => {
    // Local part of an email address cannot contain the '@' character.
    const testUsername: string = 'IM@A@BAD@LOCAL@PART@OF@AN@EMAIL';
    const testEmail: string = `${crypto.randomUUID().replaceAll('-', '')}@example.com`;

    await signUpPage.setupTest(testEmail);
    await waitForVueApp(page);

    await signUpPage.confirmPlan();
    await signUpPage.userNameInput?.fill(testUsername);

    const errorText = page.getByText('This username is not valid. Try another one.');
    await expect(errorText).toBeVisible();
    await expect(signUpPage.submitButton).toBeDisabled();
    if (isBrowserStackIos(testInfo)) {
      await expect.poll(() => signUpPage.readStepId()).toBe('step-username');
    } else {
      await expect(signUpPage.stepId).toHaveValue('step-username');
    }
  });

  test('step password fails with password length below minimum', async ({ page }) => {
    const testUsername: string = crypto.randomUUID().replaceAll('-', '');
    const testEmail: string = `${testUsername}@example.com`;
    const testPassword: string = 'this-is-my-password-and-it-is-long';
    const testConfirmPassword: string = 'yay';

    await signUpPage.setupTest(testEmail);
    await waitForVueApp(page);

    await signUpPage.fillForm(testUsername, testPassword, testConfirmPassword);
    await signUpPage.submitForm();

    const errorText = page.getByText('12 characters');
    await expect(errorText).toBeVisible();
  });

  test('step password fails with password mismatch', async ({ page }) => {
    const testUsername: string = crypto.randomUUID().replaceAll('-', '');
    const testEmail: string = `${testUsername}@example.com`;
    const testPassword: string = 'this-is-my-password-and-it-is-long';
    const testConfirmPassword: string = 'this-is-my-password-and-it-is-long-tpyo';

    await signUpPage.setupTest(testEmail);
    await waitForVueApp(page);

    await signUpPage.fillForm(testUsername, testPassword, testConfirmPassword);
    await signUpPage.submitForm();

    const errorText = page.getByText('Password and confirm password must match.');
    await expect(errorText).toBeVisible();
  });

  test(WAITLIST_WITH_EMAIL_TEST, async ({ page }, testInfo) => {
    const testEmail: string = `${crypto.randomUUID().replaceAll('-', '')}@example.com`;

    await signUpPage.setupTest(testEmail, false);

    if (isBrowserStackIos(testInfo)) {
      await expectIosWaitlistRedirect(page, testEmail);
      return;
    }

    // tb.pro may insert a locale prefix (e.g. /en-US/waitlist/) when redirecting
    await page.waitForLoadState('domcontentloaded');
    const waitListOrigin = new URL(TB_PRO_WAIT_LIST_URL).origin;
    await page.waitForURL(
      url => url.origin === waitListOrigin
        && url.pathname.endsWith('/waitlist/')
        && url.searchParams.get('email') === testEmail,
    );
  });

  test(WAITLIST_WITHOUT_EMAIL_TEST, async ({ page }, testInfo) => {
    await signUpPage.setupTest(null, false);

    if (isBrowserStackIos(testInfo)) {
      await expectIosWaitlistRedirect(page, null);
      return;
    }

    // tb.pro may insert a locale prefix (e.g. /en-US/waitlist/) when redirecting
    await page.waitForLoadState('domcontentloaded');
    const waitListOrigin = new URL(TB_PRO_WAIT_LIST_URL).origin;
    await page.waitForURL(
      url => url.origin === waitListOrigin
        && url.pathname.endsWith('/waitlist/')
        && !url.searchParams.get('email'),
    );
  });
});
