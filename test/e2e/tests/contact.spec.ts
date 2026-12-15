import path from 'path';
import { expect, type Page, type TestInfo } from '@playwright/test';
import { isBrowserStackIos, test } from '../utils/ios/browserstack-ios-test';
import { configureIosContactMocks, installIosContactMocks, readIosContactSubmission } from '../utils/ios/ios-contact-requests';
import { ContactPage } from '../pages/contact-page';
import {
  ensureWeAreSignedIn,
  isMobileAndroidProject,
  navigateToAccountsHubAndSignIn,
  overridePageData,
} from '../utils/utils';

import {
  PLAYWRIGHT_TAG_E2E_SUITE,
  PLAYWRIGHT_TAG_E2E_PROD_DESKTOP_NIGHTLY,
  PLAYWRIGHT_TAG_E2E_SUITE_MOBILE,
  PLAYWRIGHT_TAG_E2E_PROD_MOBILE_NIGHTLY,
  ACCTS_OIDC_EMAIL,
  ACCTS_OIDC_RECOVERY_EMAIL,
  PRIMARY_THUNDERMAIL_EMAIL,
  TIMEOUT_2_SECONDS,
  TIMEOUT_5_SECONDS,
  TIMEOUT_30_SECONDS,
  ACCTS_TARGET_ENV,
  ACCTS_HUB_URL,
} from '../const/constants';

let contactPage: ContactPage;

const SIGNED_OUT_CONTACT_TEST = 'contact form displayed correctly when not signed in';
const MOCK_PRODUCT_VALUE = 'pro_service_thundermail';
const MOCK_TYPE_VALUE = 'pro_technical';
const TEST_NAME = 'Automated E2E Test';
const TEST_SUBJECT = 'Test Subject';
const TEST_DESC = 'Issue created by automated E2E test'

const usesSavedAuth = (testInfo: TestInfo) => Boolean(testInfo.project.use.storageState);

const verifyFormPostData = async (postData: string | null) => {
  // verify the data captured in the submit form post is as expected
  expect(postData).toContain('email');
  expect(postData).toContain(ACCTS_OIDC_EMAIL);
  expect(postData).toContain('name');
  expect(postData).toContain(TEST_NAME);
  expect(postData).toContain('subject');
  expect(postData).toContain(TEST_SUBJECT);
  expect(postData).toContain('Product');
  expect(postData).toContain(MOCK_PRODUCT_VALUE);
  expect(postData).toContain('type');
  expect(postData).toContain(MOCK_TYPE_VALUE);
  expect(postData).toContain('description');
  expect(postData).toContain(TEST_DESC);
};

const configureIosFormSubmission = async (page: Page, submitResponse: { status: number; body: object }) => {
  // Match the allow-list override used by local route-based tests.
  const allowListResponse = ACCTS_TARGET_ENV === 'dev'
    ? { status: 200, body: { is_on_allow_list: true, has_account: true } }
    : undefined;
  await configureIosContactMocks(page, { submitResponse, allowListResponse });
};

const verifyIosFormPost = async (page: Page, attachmentNames: string[]) => {
  const submission = await readIosContactSubmission(page);
  expect(submission?.contentType).toContain('multipart/form-data');
  await verifyFormPostData(submission?.data ?? null);
  expect(submission?.attachmentNames).toEqual(attachmentNames);
};

const fakeBeingOnAllowListForLocalDev = async (page: Page) => {
  // Both desktop and the local Playwright mobile viewport run against the local dev stack, where
  // the test account is not on the allow list. Stage and production test accounts are allow-listed.
  if (ACCTS_TARGET_ENV !== 'dev') {
    return;
  }

  // fake having our user on the allow list so we can actually submit the contact form
  // only needed when running on local dev stack as our stage/prod test accounts are on allow list
  await page.route('*/**/api/v1/contact/check-email-is-on-allow-list/', async (route) => {
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ is_on_allow_list: true, has_account: true }),
    });
  });
};


const contactFields = {
  success: true,
  ticket_fields: [
    {
        "id": 1001,
        "title": "Subject",
        "description": "",
        "required": true,
        "type": "subject"
    },
    {
        "id": 2001,
        "title": "Description",
        "description": "Please shared detailed information about your issue or request.",
        "required": true,
        "type": "description"
    },
    {
        "id": 3001,
        "title": "Product",
        "description": "Which service do you need help with?",
        "required": true,
        "type": "tagger",
        "custom_field_options": [
            {
                "id": 4001,
                "name": "Account Hub",
                "value": "pro_service_account_hub"
            },
            {
                "id": 5001,
                "name": "Appointment",
                "value": "pro_service_appointment"
            },
            {
                "id": 6001,
                "name": "Send",
                "value": "pro_service_send"
            },
            {
                "id": 7001,
                "name": "Thundermail",
                "value": MOCK_PRODUCT_VALUE
            }
        ]
    },
    {
        "id": 8001,
        "title": "Type of request",
        "description": "Let us know what we can help you with today.",
        "required": true,
        "type": "tagger",
        "custom_field_options": [
            {
                "id": 9001,
                "name": "Accounts & Login \t",
                "value": "pro_accounts"
            },
            {
                "id": 10001,
                "name": "Provide Feedback or Request Features",
                "value": "pro_feedback"
            },
            {
                "id": 11001,
                "name": "Payments & Billing \t",
                "value": "pro_bililng"
            },
            {
                "id": 12001,
                "name": "Technical",
                "value": MOCK_TYPE_VALUE
            },
            {
                "id": 13001,
                "name": " Something else",
                "value": "pro_not_listed"
            }
        ]
    }
  ]
};

test.beforeEach(async ({ page }, testInfo) => {
  const browserStackIos = isBrowserStackIos(testInfo);
  contactPage = new ContactPage(page, browserStackIos);

  if (browserStackIos) {
    await installIosContactMocks(page, new URL(ACCTS_HUB_URL).origin, contactFields);
    // This scenario can use its fresh iPhone session as-is, without signing in
    // and depending on Safari to clear the login state again.
    if (testInfo.title === SIGNED_OUT_CONTACT_TEST) return;
  } else {
    // mock the /contact/fields endpoint to return predictable values for the form
    await page.route('*/**/contact/fields', async (route) => {
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify(contactFields)
      });
    });
  }

  if (usesSavedAuth(testInfo)) {
    // Desktop projects load the browser context saved by auth.desktop.setup.ts.
    await ensureWeAreSignedIn(page);
  } else {
    // Mobile projects cannot load saved browser context, so each test must sign in independently.
    await navigateToAccountsHubAndSignIn(page, {
      isMobileAndroid: isMobileAndroidProject(testInfo.project.name),
      browserStackIos,
    });
  }
});

test.describe('contact support form on browser', {
  tag: [
    PLAYWRIGHT_TAG_E2E_SUITE,
    PLAYWRIGHT_TAG_E2E_PROD_DESKTOP_NIGHTLY,
    PLAYWRIGHT_TAG_E2E_SUITE_MOBILE,
    PLAYWRIGHT_TAG_E2E_PROD_MOBILE_NIGHTLY,
  ],
}, () => {
  test('contact form pre-fills primary thundermail email when signed in with active subscription', async ({ page }) => {
    const activeSubscriptionPageData = {
      hasActiveSubscription: true,
      userEmail: PRIMARY_THUNDERMAIL_EMAIL,
      recoveryEmail: ACCTS_OIDC_RECOVERY_EMAIL,
    };

    await overridePageData(page, activeSubscriptionPageData);
    await contactPage.navigateToContactPage();
    await contactPage.verifyFormDisplayed();

    // locator.toHaveValue is not supported in BrowserStack iOS, so use inputValue on all platforms.
    const emailValue = await contactPage.emailInput.inputValue();
    expect(emailValue).toBe(PRIMARY_THUNDERMAIL_EMAIL);
  });

  test('contact form pre-fills recovery email when signed in without active subscription', async ({ page }) => {
    const inactiveSubscriptionPageData = {
      hasActiveSubscription: false,
      userEmail: PRIMARY_THUNDERMAIL_EMAIL,
      recoveryEmail: ACCTS_OIDC_RECOVERY_EMAIL,
    };

    await overridePageData(page, inactiveSubscriptionPageData);
    await contactPage.navigateToContactPage();
    await contactPage.verifyFormDisplayed();

    // Keep this assertion compatible with BrowserStack iOS; see the active-subscription test above.
    const emailValue = await contactPage.emailInput.inputValue();
    expect(emailValue).toBe(ACCTS_OIDC_RECOVERY_EMAIL);
  });

  test(SIGNED_OUT_CONTACT_TEST, async ({ page }, testInfo) => {
    const browserStackIos = isBrowserStackIos(testInfo);
    if (!browserStackIos) {
      // clear authentication state for this test
      await page.context().clearCookies();
      await page.reload();
      await page.waitForTimeout(TIMEOUT_5_SECONDS);
    }
    await contactPage.navigateToContactPage();

    // check that the contact form is visible
    await contactPage.verifyFormDisplayed();

    // not signed in, so check that email is not pre-filled
    if (browserStackIos) {
      // Read both inputs and the server's auth flag in the current document.
      // Return booleans so any prefilled account details stay in Safari.
      await expect.poll(() => page.evaluate(() => ({
        isAuthenticated: (window as Window & { _page?: { isAuthenticated: boolean } })._page?.isAuthenticated,
        emailEmpty: document.querySelector<HTMLInputElement>('input[data-testid="contact-email-input"]')?.value === '',
        nameEmpty: document.querySelector<HTMLInputElement>('input[data-testid="contact-name-input"]')?.value === '',
      })), { message: 'The signed-out contact page should have empty email and name fields.' }).toEqual({
        isAuthenticated: false,
        emailEmpty: true,
        nameEmpty: true,
      });
    } else {
      await expect(contactPage.emailInput).toBeEmpty();
      await expect(contactPage.nameInput).toBeEmpty();
    }
  });

  test('able to submit contact form successfully', async ({ page }, testInfo) => {
    const browserStackIos = isBrowserStackIos(testInfo);
    if (!browserStackIos) await fakeBeingOnAllowListForLocalDev(page);

    // go to the contact / submit an issue form and wait for it to load
    await contactPage.navigateToContactPage();

    if (browserStackIos) {
      await configureIosFormSubmission(page, { status: 200, body: { success: true } });
    } else {
      // capture the POST /contact/submit and mock the response
      await page.route('*/**/contact/submit', async (route, request) => {
        const postData = request.postData();
        expect(postData).not.toBeNull();

        const contentType = request.headers()['content-type'];
        expect(contentType).toContain('multipart/form-data');

        // verify that the posted FormData contains the expected fields
        await verifyFormPostData(postData);

        // send a fake response to the contact submit request
        await route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({ success: true }),
        });
      });
    }

    // fill out the contact form
    await contactPage.fillContactForm(
      ACCTS_OIDC_EMAIL,
      TEST_NAME,
      TEST_SUBJECT,
      MOCK_PRODUCT_VALUE,
      MOCK_TYPE_VALUE,
      TEST_DESC,
    );

    // submit the form, scroll back to top to capture message after submit (for screenshot if test fails)
    if (browserStackIos) await configureIosContactMocks(page);
    await contactPage.submitForm();

    // check for success message
    await expect(contactPage.successMessage).toBeVisible({ timeout: TIMEOUT_30_SECONDS });
    if (browserStackIos) await verifyIosFormPost(page, []);
  });

  test('form validation prevents submission', async ({ page }, testInfo) => {
    const browserStackIos = isBrowserStackIos(testInfo);
    // go to the contact / submit an issue form and wait for it to load
    await contactPage.navigateToContactPage();
    if (browserStackIos) await configureIosContactMocks(page);
    await contactPage.submitForm();
    await expect(contactPage.successMessage).not.toBeVisible();
    if (browserStackIos) expect(await readIosContactSubmission(page)).toBeNull();
  });

  test('shows waitlist warning when email has no account', async ({ page }, testInfo) => {
    const browserStackIos = isBrowserStackIos(testInfo);
    if (!browserStackIos) {
      await page.route('*/**/api/v1/contact/check-email-is-on-allow-list/', async (route) => {
        await route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({ is_on_allow_list: false, has_account: false }),
        });
      });
    }

    await contactPage.navigateToContactPage();
    if (browserStackIos) {
      await configureIosContactMocks(page, {
        allowListResponse: { status: 200, body: { is_on_allow_list: false, has_account: false } },
      });
    }

    // Trigger the debounced allow-list validation.
    await contactPage.emailInput.fill('not-on-allow-list@example.com');

    await expect(contactPage.allowListWarning).toBeVisible({ timeout: TIMEOUT_30_SECONDS });
    await expect(contactPage.joinWaitlistLink).toContainText('waitlist');
    await expect(contactPage.submitButton).toBeEnabled();
  });

  test('error handling works correctly', async ({ page }, testInfo) => {
    const browserStackIos = isBrowserStackIos(testInfo);
    if (!browserStackIos) await fakeBeingOnAllowListForLocalDev(page);

    // go to the contact / submit an issue form and wait for it to load
    await contactPage.navigateToContactPage();
    if (browserStackIos) {
      await configureIosFormSubmission(page, {
        status: 500,
        body: { success: false, error: 'Failed to submit contact form. Please try again.' },
      });
    } else {
      // capture the POST /contact/submit and mock an error response
      await page.route('*/**/contact/submit', async (route, _request) => {
        // send an error response
        await route.fulfill({
          status: 500,
          contentType: 'application/json',
          body: JSON.stringify({
            success: false,
            error: 'Failed to submit contact form. Please try again.'
          }),
        });
      });
    }

    // fill out the contact form
    await contactPage.fillContactForm(
      ACCTS_OIDC_EMAIL,
      TEST_NAME,
      TEST_SUBJECT,
      MOCK_PRODUCT_VALUE,
      MOCK_TYPE_VALUE,
      TEST_DESC,
    );

    // submit the form
    if (browserStackIos) await configureIosContactMocks(page);
    await contactPage.submitForm();

    // check for error message
    await expect(contactPage.errorMessage).toBeVisible();
    if (browserStackIos) await verifyIosFormPost(page, []);
  });

  test('able to submit contact form with attachments', async ({ page }, testInfo) => {
    const browserStackIos = isBrowserStackIos(testInfo);
    if (!browserStackIos) await fakeBeingOnAllowListForLocalDev(page);

    // go to the contact / submit an issue form and wait for it to load
    await contactPage.navigateToContactPage();
    if (browserStackIos) {
      await configureIosFormSubmission(page, { status: 200, body: { success: true } });
    } else {
      // capture the POST /contact/submit and mock the response
      await page.route('*/**/contact/submit', async (route, request) => {
        const postData = request.postData();
        expect(postData).not.toBeNull();

        const contentType = request.headers()['content-type'];
        expect(contentType).toContain('multipart/form-data');

        // verify that the posted FormData contains the expected fields
        await verifyFormPostData(postData);
        expect(postData).toContain('attachments');
        expect(postData).toContain('test-attachment.txt');

        // send a fake response to the contact submit request
        await route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({ success: true }),
        });
      });
    }

    // fill out the contact form
    await contactPage.fillContactForm(
      ACCTS_OIDC_EMAIL,
      TEST_NAME,
      `${TEST_SUBJECT} with File Attachment`,
      MOCK_PRODUCT_VALUE,
      MOCK_TYPE_VALUE,
      `${TEST_DESC} with File Attachment`,
    );

    // upload a test file
    const testFilePath = path.join(__dirname, '../test-files/test-attachment.txt');
    await contactPage.uploadFile(testFilePath);

    // submit the form
    if (browserStackIos) await configureIosContactMocks(page);
    await contactPage.submitForm();

    // check for success message
    await expect(contactPage.successMessage).toBeVisible();
    if (browserStackIos) await verifyIosFormPost(page, ['test-attachment.txt']);
  });

  test('file upload UI works correctly', async ({ page }, testInfo) => {
    // go to the contact / submit an issue form and wait for it to load
    await contactPage.navigateToContactPage();
    // Upload a test file
    const testFilePath = path.join(__dirname, '../test-files/test-attachment.txt');
    await contactPage.uploadFile(testFilePath);

    // Check that the file appears in the attachment list
    await expect(page.getByText('test-attachment.txt')).toBeVisible();
    await expect(page.getByText('1 file(s) selected. Drag & drop more files here, or click to upload')).toBeVisible();

    // Check that the remove button is present
    const removeButton = page.locator('.remove-attachment-btn').first();
    await expect(removeButton).toBeVisible({ timeout: TIMEOUT_30_SECONDS });

    // Remove the attachment
    await removeButton.click();
    if (isBrowserStackIos(testInfo)) {
      // The iOS bridge can spend the full matcher timeout confirming that an
      // attachment is gone. Poll visibility directly and stop when it disappears.
      await expect.poll(() => page.getByText('test-attachment.txt').isVisible(), {
        timeout: TIMEOUT_30_SECONDS,
        message: 'The removed attachment should disappear from the contact form.',
      }).toBe(false);
      await expect.poll(() => page.getByText('Drag & drop files here, or click to upload').isVisible(), {
        message: 'The upload prompt should return after the attachment is removed.',
      }).toBe(true);
    } else {
      await page.waitForTimeout(TIMEOUT_2_SECONDS);

      // Check that the file is removed from the list
      await expect(page.getByText('test-attachment.txt')).not.toBeVisible({ timeout: TIMEOUT_30_SECONDS });
      await expect(page.getByText('Drag & drop files here, or click to upload')).toBeVisible();
    }
  });
});
