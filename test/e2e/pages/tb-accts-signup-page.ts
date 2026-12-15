import { type Page, type Locator, expect } from '@playwright/test';
import { ACCTS_HUB_URL, ACCTS_SIGN_UP_URL, TIMEOUT_10_SECONDS, TIMEOUT_30_SECONDS } from '../const/constants';

export class TbAcctsSignUpPage {
  readonly page: Page;
  readonly isMobileAndroid: boolean;
  readonly stepId: Locator;
  readonly formTitle: Locator;
  readonly formSubtitle: Locator;
  readonly noticeBar: Locator | null;
  readonly errorNoticeBar: Locator | null;
  readonly userNameInput: Locator | null;
  readonly passwordInput: Locator | null;
  readonly passwordConfirmInput: Locator | null;
  readonly fullUsernameInput: Locator | null;
  readonly localeReadonlyInput: Locator;
  readonly zoneInfoInput: Locator;
  readonly submitButton: Locator;

  constructor(page: Page, isMobileAndroid: boolean = false, private readonly browserStackIos = false) {
    this.page = page;
    this.isMobileAndroid = isMobileAndroid;
    this.stepId = this.page.getByTestId('step-id');
    this.formTitle = this.page.getByTestId('title');
    this.formSubtitle = this.page.getByTestId('subtitle');
    this.noticeBar = this.page.getByTestId('notice-bar');
    this.errorNoticeBar = null; // This will need to be retrieved on error pages
    this.userNameInput = this.page.getByTestId('username-input');
    this.passwordInput = this.page.getByTestId('password-input');
    this.passwordConfirmInput = this.page.getByTestId('confirm-password-input');
    this.fullUsernameInput = this.page.getByTestId('full-username-readonly-input');
    this.localeReadonlyInput = this.page.getByTestId('locale-readonly-input');
    this.zoneInfoInput = this.page.getByTestId('zoneinfo-readonly-input');
    this.submitButton = this.page.getByTestId('submit-button');
  }

  /**
   * Clear cookies, this is generally used to remove any authenticated status.
   */
  async clearCookies() {
    await this.page.context().clearCookies();
    // Ensure we're cookieless.
    expect(await this.page.context().cookies()).toEqual([])
  }

  /**
   * Create an allow list entry with the provided email.
   * This will create a temporary test entry, the entry and user will be cleaned up by the server after a period of time.
   * 
   * Note: You must be on a page that has a csrfToken available for this to work.
   */
  async _createAllowListEntry(email: string) {
    if (this.browserStackIos) {
      // The iOS request bridge can fail with an internal fetch error. Send the
      // same POST from Safari, where the signed-in page has its session and CSRF token.
      return this.page.evaluate(async ({ email, accountsOrigin, timeout }) => {
        if (location.origin !== accountsOrigin) {
          throw new Error('The allow-list request requires a page on the Accounts origin.');
        }
        const csrfToken = (window as Window & { _page?: { csrfToken?: string } })._page?.csrfToken;
        if (!csrfToken) {
          throw new Error('The Accounts page did not provide a CSRF token for the allow-list request.');
        }
        const response = await fetch('/api/v1/testing/allow-list/', {
          method: 'POST',
          mode: 'same-origin',
          credentials: 'same-origin',
          headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrfToken },
          body: JSON.stringify({ email }),
          signal: AbortSignal.timeout(timeout),
        });
        if (!response.ok) {
          throw new Error(`The allow-list request returned HTTP ${response.status}.`);
        }
        return response.json();
      }, { email, accountsOrigin: new URL(ACCTS_HUB_URL).origin, timeout: TIMEOUT_30_SECONDS });
    }

    try {
      const csrfToken = await this.page.evaluate('window?._page?.csrfToken') as string;

      const response = await this.page.request.fetch(`${ACCTS_HUB_URL}/api/v1/testing/allow-list/`, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'X-CSRFToken': csrfToken,
          'Origin': ACCTS_HUB_URL,
          'Referer': this.page.url(),
        },
        data: JSON.stringify({
          email
        })
      });
      return await response.json();
    } catch(ex) {
      // Force a fail here
      expect(true, `There was an error creating the allow list entry: ${ex}.`).toBeFalsy();
    }
  }

  /**
   * Create an allow list entry with the given email or skip it if addEmailToAllowList is false.
   * After clear the cookies (auth) and navigate to the signUp page.
   */
  async setupTest(email: string | null, addEmailToAllowList: boolean = true) {
    if (addEmailToAllowList && email) {
      const response = await this._createAllowListEntry(email);
      await expect(response['success'], `Error creating allow list entry: ${JSON.stringify(response)}`).toBeTruthy();
    }
    await this.clearCookies();
    await this.navigateToPage(email || '');
  }

  /**
   * Navigate to the sign up flow
   * 
   * This requires an email address on the allow list. Make sure to create that ahead of time!
   */
  async navigateToPage(email: string|null) {
    const url = email ? `${ACCTS_SIGN_UP_URL}?email=${encodeURIComponent(email)}` : ACCTS_SIGN_UP_URL;
    await this.page.goto(url);
  }

  async readStepId(): Promise<string | null> {
    if (this.browserStackIos) {
      // Vue replaces the hidden input between steps. Look it up and read its
      // value in one Safari call so the bridge cannot read a detached element.
      // Return null while the input is absent so the caller's poll can continue.
      return this.page.evaluate(() => document.querySelector<HTMLInputElement>('input[data-testid="step-id"]')?.value ?? null);
    }
    return this.stepId.inputValue();
  }
  
  /**
   * Advances from the confirm plan step to the username step.
   */
  async confirmPlan() {
    await expect.poll(() => this.readStepId()).toBe('step-confirm-plan');

    await this.submitForm();

    await expect.poll(
      () => this.readStepId(),
      {
        timeout: TIMEOUT_10_SECONDS,
        message: 'waiting for the next step (username) to appear',
      }
    ).toBe('step-username');
  }

  /**
   * Fills the form out with the given values.
   * 
   * The form will only be filled out if the steps values are filled out.
   * Ex/ Username, Password, and PasswordConfirm are not-undefined, but verificationEmail is undefined.
   * The form will advance up until the email verification step and then exit. 
   * 
   * This relies on the locators being lazy loaded.
   */
  async fillForm(username: string, password?: string, passwordConfirm?: string) {
    await this.confirmPlan();

    await this.userNameInput?.fill(username);
    await this.submitForm();

    if (!password || !passwordConfirm) {
      return;
    }
    
    // we expect to be on the next step; need time for the next page/step to load (will timeout if fails)
    await expect.poll(
      () => this.readStepId(),
      {
        timeout: TIMEOUT_10_SECONDS,
        message: 'waiting for the next step (password) to appear',
      }
    ).toBe('step-password');

    await this.passwordInput?.fill(password);
    await this.passwordConfirmInput?.fill(passwordConfirm);
  }

  async submitForm() {
    await expect(this.submitButton).toBeVisible({ timeout: TIMEOUT_30_SECONDS });
    await expect(this.submitButton).toBeEnabled({ timeout: TIMEOUT_30_SECONDS });
    console.log(`clicking '${await this.submitButton.innerText()}' button`);

    if (this.isMobileAndroid) {
      // BrowserStack Android has historically failed to deliver normal clicks after the virtual
      // keyboard moves the signup form. Keep the workaround for Android-targeted projects, and
      // force the click only after proving that validation considers the button visible and enabled.
      await this.submitButton.click({ force: true, clickCount: 1 });
    } else {
      // Desktop and iOS retain Playwright's actionability checks so covered or unstable controls
      // fail at the click with a useful explanation.
      await this.submitButton.click({ timeout: TIMEOUT_30_SECONDS });
    }
  }
}
