import { expect, type Locator, type Page } from '@playwright/test';
import {
  ACCTS_HOST,
  ACCTS_HUB_URL,
  ACCTS_OIDC_EMAIL,
  DASHBOARD_CURRENT_SUBSCRIPTION_CUSTOM_DOMAINS,
  DASHBOARD_CURRENT_SUBSCRIPTION_EMAIL_ADDRESSES,
  DASHBOARD_CURRENT_SUBSCRIPTION_MAIL_STORAGE,
  DASHBOARD_CURRENT_SUBSCRIPTION_PRICE,
  DASHBOARD_CURRENT_SUBSCRIPTION_SEND_STORAGE,
  IMAP_PORT,
  IMAP_TLS,
  JMAP_PORT,
  JMAP_TLS,
  PADDLE_HOST,
  PRIMARY_THUNDERMAIL_EMAIL,
  SMTP_PORT,
  SMTP_TLS,
  TIMEOUT_2_SECONDS,
  TIMEOUT_5_SECONDS,
  TIMEOUT_30_SECONDS,
  TIMEOUT_60_SECONDS,
} from '../const/constants';
import { TBAcctsOIDCPage } from './tb-accts-oidc-page';
import { sanitizeUrlForDiagnostics, waitForVueApp } from '../utils/utils';

interface ServiceUrls {
  mail: string;
  appointment: string;
  send: string;
}

type PopupExpectedElementAssertion =
  | {
      expectedElementName: string;
      expectedElement: (page: Page) => Locator;
    }
  | {
      expectedElementName?: never;
      expectedElement?: never;
    };

type PopupPageAssertion = {
  serviceName: string;
  link: Locator;
  expectedUrl: string;
  additionalExpectedElements?: Array<{
    expectedElementName: string;
    expectedElement: (page: Page) => Locator;
  }>;
} & PopupExpectedElementAssertion;

type PasswordChangeState = 'loading' | 'reauthentication-required' | 'update-password';

const escapeRegExp = (value: string) => value.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
const hasTls = (tls: string) => Boolean(tls && tls !== 'None' && tls !== 'undefined');
const formatPort = (port: number, tls: string) => `${port}${hasTls(tls) ? ' (SSL/TLS)' : ''}`;

export class DashboardPage {
  readonly page: Page;
  readonly isMobileAndroid: boolean;
  readonly myAccountHeading: Locator;
  readonly myAccountCard: Locator;
  readonly welcomeContainer: Locator;
  readonly planInfoContainer: Locator;
  readonly subscriptionErrorText: Locator;
  readonly displayNameSection: Locator;
  readonly appPasswordSection: Locator;
  readonly accountDeletionHeading: Locator;
  readonly thunderbirdAppsHeading: Locator;
  readonly currentSubscriptionHeading: Locator;
  readonly currentSubscriptionSection: Locator;
  readonly getStartedHeading: Locator;
  readonly getStartedSection: Locator;
  readonly passwordChangeLink: Locator;
  readonly updatePasswordHeader: Locator;
  readonly deleteAccountLink: Locator;
  readonly thundermailLink: Locator;
  readonly appointmentLink: Locator;
  readonly sendLink: Locator;
  readonly manageSubscriptionButton: Locator;
  readonly userMenuManageSubscriptionLink: Locator;
  readonly userAvatar: Locator;
  readonly supportLink: Locator;
  readonly logoutLink: Locator;
  readonly contactHeader: Locator;

  constructor(page: Page, isMobileAndroid: boolean = false, private readonly browserStackIos = false) {
    this.page = page;
    this.isMobileAndroid = isMobileAndroid;
    this.myAccountHeading = this.page.getByRole('heading', { name: 'Account settings' });
    this.myAccountCard = this.page.locator('.my-account-card');
    this.welcomeContainer = this.page.locator('.welcome-container');
    this.planInfoContainer = this.page.locator('.plan-info-container');
    this.subscriptionErrorText = this.page.getByText('Failed to load subscription information');
    this.displayNameSection = this.myAccountCard.locator('.display-name-container');
    this.appPasswordSection = this.myAccountCard.getByTestId('app-password-manager');
    this.accountDeletionHeading = this.page.getByRole('heading', { name: 'Account Deletion' });
    this.thunderbirdAppsHeading = this.page.getByRole('heading', { name: 'Thunderbird Apps' });
    this.currentSubscriptionHeading = this.page.getByRole('heading', { name: 'Current Subscription' });
    this.currentSubscriptionSection = this.page.locator('section').filter({ has: this.currentSubscriptionHeading });
    this.getStartedHeading = this.page.getByRole('heading', { name: 'Get started with Thundermail' });
    this.getStartedSection = this.page.locator('section').filter({ has: this.getStartedHeading });
    this.passwordChangeLink = this.page.locator('a[href="/reset-password/"]');
    this.updatePasswordHeader = this.page.getByRole('heading', { name: 'Update password' });
    this.deleteAccountLink = this.page.getByRole('link', { name: 'Contact support' });
    this.thundermailLink = this.page.locator('.service-icon-link').filter({ hasText: 'Mail' });
    this.appointmentLink = this.page.locator('.service-icon-link').filter({ hasText: 'Appointment' });
    this.sendLink = this.page.locator('.service-icon-link').filter({ hasText: 'Send' });
    this.manageSubscriptionButton = this.page.getByRole('link', { name: 'Manage subscription' });
    this.userAvatar = this.page.getByRole('banner').locator('.avatar');

    // Scope menu links to the user menu dropdown
    const userMenuDropdown = this.page.getByRole('banner').locator('.user-menu .dropdown');
    this.userMenuManageSubscriptionLink = userMenuDropdown.getByRole('link', { name: 'Manage subscription', exact: true });
    this.supportLink = userMenuDropdown.getByRole('link', { name: 'Support', exact: true });
    this.logoutLink = userMenuDropdown.getByRole('link', { name: 'Sign out', exact: true });
    this.contactHeader = this.page.getByRole('heading', { name: 'Submit a request' });
  }

  async navigateToDashboard() {
    if (this.browserStackIos) {
      try {
        await this.page.goto(`${ACCTS_HUB_URL}/dashboard`, { waitUntil: 'domcontentloaded' });
      } catch (error) {
        // BrowserStack can miss the navigation event even when Safari has
        // rendered the dashboard. Require the actual route and heading below.
        if (!(error instanceof Error) || !error.message.includes('browserstack_error: Timed out waiting for event')) {
          throw error;
        }
      }
      await this.waitForIosAccountsPage('/dashboard', this.myAccountHeading);
      return;
    }

    await this.page.goto(`${ACCTS_HUB_URL}/dashboard`);
    await this.waitForPageToSettle();
    // This test expects that the signed-in user already has a tb pro subscription setup
    // so the dashboard is displayed after sign-in and not the tb pro subscription page
    await expect.poll(async () => new URL(this.page.url()).pathname).toBe('/dashboard');
  }

  async verifyDashboardSignedIn() {
    // just verify we are signed in and header appears
    await expect(this.myAccountHeading).toBeVisible( { timeout: TIMEOUT_30_SECONDS });
    await expect(this.accountDeletionHeading).toBeVisible();
    await expect(this.thunderbirdAppsHeading).toBeVisible();
  }

  async verifyWelcomeHeaderDisplayed() {
    await expect(this.welcomeContainer.getByText('Welcome')).toBeVisible();
    await expect(this.welcomeContainer).toContainText(PRIMARY_THUNDERMAIL_EMAIL);

    const userDisplayName = await this.page.evaluate(() => (window as any)._page?.userDisplayName || '');
    await expect(this.welcomeContainer.locator('.name')).toBeVisible();
    if (userDisplayName) {
      await expect(this.welcomeContainer.locator('.name')).toContainText(userDisplayName);
    }

    await expect(this.subscriptionErrorText).not.toBeVisible();
    await expect(this.planInfoContainer.locator('.plan-name')).toBeVisible({ timeout: TIMEOUT_30_SECONDS });
    await expect(this.planInfoContainer.locator('.plan-storage')).toContainText(
      new RegExp(`of\\s+${escapeRegExp(DASHBOARD_CURRENT_SUBSCRIPTION_MAIL_STORAGE)}`),
    );
  }

  async verifyDashboardDisplayed() {
    await this.verifyWelcomeHeaderDisplayed();

    await expect(this.myAccountCard).toContainText(ACCTS_OIDC_EMAIL);
    await expect(this.currentSubscriptionHeading).toBeVisible({ timeout: TIMEOUT_30_SECONDS });
    await expect(this.currentSubscriptionSection).toContainText(DASHBOARD_CURRENT_SUBSCRIPTION_PRICE);
    await expect(this.currentSubscriptionSection).toContainText(
      new RegExp(`${escapeRegExp(DASHBOARD_CURRENT_SUBSCRIPTION_MAIL_STORAGE)}\\s*of Mail Storage`),
    );
    await expect(this.currentSubscriptionSection).toContainText(
      new RegExp(`${escapeRegExp(DASHBOARD_CURRENT_SUBSCRIPTION_SEND_STORAGE)}\\s*of Send Storage`),
    );
    await expect(this.currentSubscriptionSection).toContainText(
      new RegExp(`${escapeRegExp(DASHBOARD_CURRENT_SUBSCRIPTION_EMAIL_ADDRESSES)}\\s*Email Addresses`),
    );
    await expect(this.currentSubscriptionSection).toContainText(
      new RegExp(`${escapeRegExp(DASHBOARD_CURRENT_SUBSCRIPTION_CUSTOM_DOMAINS)}\\s*Custom Domains`),
    );
    await expect(this.passwordChangeLink).toBeVisible();
    await expect(this.deleteAccountLink).toBeVisible();
    await expect(this.thundermailLink).toBeVisible();
    await expect(this.appointmentLink).toBeVisible();
    await expect(this.sendLink).toBeVisible();
    await expect(this.manageSubscriptionButton).toBeVisible({ timeout: TIMEOUT_30_SECONDS });

    await this.verifyDisplayNameFormOpensAndCancels();
  }

  async createAppPassword(name: string) {
    await this.appPasswordSection.getByRole('button', { name: 'Create app password', exact: true }).click();
    await this.appPasswordSection.getByRole('textbox', { name: /^App or device name/ }).fill(name);
    await this.appPasswordSection.getByRole('button', { name: 'Generate app password', exact: true }).click();

    const handoff = this.appPasswordSection.getByTestId('app-password-handoff');
    await expect(handoff.getByRole('heading', { name: `App password for ${name}`, exact: true })).toBeVisible();
    const username = handoff.getByTestId('app-password-username');
    await expect(username).toBeVisible();
    await expect(username).toHaveText(ACCTS_OIDC_EMAIL);
    const password = handoff.getByTestId('generated-app-password');
    await expect(password).toBeVisible();
    if (this.browserStackIos) {
      await this.verifyIosAppPasswordClipboard(handoff);
    } else {
      const hasDisplayedPassword = await password.evaluate((element) => Boolean(element.textContent?.trim()));
      expect(hasDisplayedPassword, 'the displayed app password should be nonblank').toBe(true);

      // Keep the password in the browser and record the result of the native write.
      const clipboardWrite = await password.evaluateHandle((element) => {
        const displayedPassword = element.textContent;
        const clipboard = navigator.clipboard;
        const writeText = clipboard.writeText;
        const result = { copiedDisplayedPassword: false };
        clipboard.writeText = async (text) => {
          clipboard.writeText = writeText;
          await writeText.call(clipboard, text);
          result.copiedDisplayedPassword = text === displayedPassword;
        };
        return result;
      });
      await handoff.getByTestId('copy-app-password').click();
      await expect(handoff.getByTestId('copy-status')).toHaveText('Copied!');
      const copiedDisplayedPassword = await clipboardWrite.evaluate((result) => result.copiedDisplayedPassword);
      await clipboardWrite.dispose();
      expect(copiedDisplayedPassword, 'the native clipboard write should copy the displayed app password').toBe(true);
    }

    await handoff.getByRole('button', { name: 'Done, I’ve saved it', exact: true }).click();
    await expect(handoff).toBeHidden();
    await expect(this.appPasswordEntry(name)).toBeVisible();
  }

  async removeAppPassword(name: string) {
    const entry = this.appPasswordEntry(name);
    const removeButton = this.browserStackIos ? entry : entry.getByRole('button', { name: `Remove ${name}`, exact: true });
    await removeButton.click();

    const dialog = this.appPasswordSection.getByRole('dialog', { name: 'Remove app password?', exact: true });
    await expect(dialog.getByTestId('revoke-description')).toContainText(`“${name}”`);
    await dialog.getByRole('button', { name: 'Remove app password', exact: true }).click();

    const status = this.appPasswordSection.getByTestId('app-password-status');
    await expect(status).toBeVisible();
    await expect(status).toHaveText(`“${name}” was removed.`);
    await expect(entry).toHaveCount(0);
  }

  async removeAppPasswordIfPresent(name: string) {
    if (this.browserStackIos) {
      // Start cleanup on a fresh dashboard. This clears any unfinished handoff
      // that disables Remove and waits for the dashboard before reading the list.
      await this.navigateToDashboard();
    } else {
      await this.page.reload();
    }
    // The badge is rendered only after the app password list loads successfully.
    await expect(this.appPasswordSection.getByTestId('badge')).toHaveText(/^(Set|Not set)$/);
    if (await this.appPasswordEntry(name).count()) {
      await this.removeAppPassword(name);
    }
}

  async verifyGetStartedComponents() {
    await this.getStartedSection.scrollIntoViewIfNeeded();
    await expect(this.getStartedHeading).toBeVisible();
    await expect(this.getStartedSection).toContainText('Connect your new email address to start sending and receiving.');

    await this.verifyPinToggle();
    await this.verifyDesktopSetupTab();
    await this.verifyMobileSetupTab();
    await this.verifyOtherAppsSetupTab();
  }

  async verifyPasswordChangeNavigation() {
    await this.passwordChangeLink.click({ timeout: TIMEOUT_30_SECONDS });

    const signInPage = new TBAcctsOIDCPage(this.page, this.isMobileAndroid, this.browserStackIos);
    const passwordChangeResult: { state: PasswordChangeState } = { state: 'loading' };

    try {
      await expect.poll(
        async () => {
          if (await this.updatePasswordHeader.isVisible().catch(() => false)) {
            passwordChangeResult.state = 'update-password';
            return passwordChangeResult.state;
          }

          const [
            isSignInHeaderVisible,
            isEmailInputVisible,
            isPasswordInputVisible,
            isSignInButtonVisible,
          ] = await Promise.all([
            signInPage.signInHeaderText.isVisible().catch(() => false),
            signInPage.emailInput.isVisible().catch(() => false),
            signInPage.passwordInput.isVisible().catch(() => false),
            signInPage.signInButton.isVisible().catch(() => false),
          ]);

          // Keycloak can require fresh credentials before a sensitive app-initiated action.
          // Treat the complete sign-in form as an expected state instead of waiting indefinitely
          // for the password form that only appears after reauthentication succeeds.
          if (
            isSignInHeaderVisible
            && isEmailInputVisible
            && isPasswordInputVisible
            && isSignInButtonVisible
          ) {
            passwordChangeResult.state = 'reauthentication-required';
          }

          return passwordChangeResult.state;
        },
        {
          timeout: TIMEOUT_60_SECONDS,
          message: 'waiting for the update-password action or its reauthentication challenge',
        },
      ).toMatch(/^(reauthentication-required|update-password)$/);
    } catch (error) {
      const pageTitle = await this.page.title().catch(() => '<unavailable>');
      throw new Error(
        `Password change did not reach an expected Keycloak state. `
        + `Final URL: ${sanitizeUrlForDiagnostics(this.page.url())}. `
        + `Page title: '${pageTitle}'.`,
        { cause: error },
      );
    }

    if (passwordChangeResult.state === 'reauthentication-required') {
      // signIn preserves the Android-only force-click workaround supplied to this page object.
      await signInPage.signIn();
    }

    await expect(this.updatePasswordHeader).toBeVisible({ timeout: TIMEOUT_60_SECONDS });
  }

  async verifyDeleteAccountNavigationOnly() {
    await this.deleteAccountLink.click();
    await this.verifyContactScreenDisplayed();
  }

  async verifyServiceAppsLoadAfterNavigation() {
    const serviceUrls = await this.getConfiguredServiceUrls();
    // Mail, Appointment and Send are all configured external services that open in popups.
    await this.verifyPopupServiceAppLoads({
      serviceName: 'Mail',
      link: this.thundermailLink,
      expectedUrl: serviceUrls.mail,
      // Mail does not currently expose a stable authenticated-only element for this cross-service check,
      // so its popup intentionally verifies only that navigation settles on the configured service origin.
    });
    await this.verifyPopupServiceAppLoads({
      serviceName: 'Appointment',
      link: this.appointmentLink,
      expectedUrl: serviceUrls.appointment,
      additionalExpectedElements: [{
        expectedElementName: 'Need help? Visit support',
        expectedElement: page => page.locator('footer').getByRole('link', { name: /visit support/i }),
      }],
      expectedElementName: 'Copy booking link',
      expectedElement: page => page.getByRole('button', { name: /copy booking link/i }),
    });
    await this.verifyPopupServiceAppLoads({
      serviceName: 'Send',
      link: this.sendLink,
      expectedUrl: serviceUrls.send,
      additionalExpectedElements: [{
        expectedElementName: 'Need help? Visit support',
        expectedElement: page => page.locator('footer').getByRole('link', { name: /visit support/i }),
      }],
      expectedElementName: 'Recover access',
      expectedElement: page => page.getByTestId('recover-access-button'),
    });
  }

  async verifyManageSubscriptionOpensPortal() {
    if (this.browserStackIos) {
      // Verify the link's new-tab contract, then follow its redirect in Safari's only page.
      const portalPath = '/api/v1/subscription/paddle/portal/';
      await this.verifyDashboardLinkHref(this.manageSubscriptionButton, portalPath);
      await expect(this.manageSubscriptionButton).toHaveAttribute('target', '_blank');
      await this.page.goto(new URL(portalPath, ACCTS_HUB_URL).href, { waitUntil: 'domcontentloaded' });
      // Poll a boolean so the authenticated portal URL stays in the browser.
      await expect.poll(() => this.page.evaluate((host) => (
        location.protocol === 'https:' && location.hostname === host
      ), PADDLE_HOST), { message: 'Paddle customer portal should load' }).toBe(true);
      await this.navigateToDashboard();
      return;
    }

    const [popup] = await Promise.all([
      this.page.waitForEvent('popup'),
      this.manageSubscriptionButton.click(),
    ]);

    await expect.poll(async () => popup.url()).not.toBe('about:blank');
    await expect.poll(async () => popup.url()).toContain('https');
    expect(new URL(popup.url()).host).toContain(PADDLE_HOST);
    await popup.close();
  }

  async verifyUserMenuControls() {
    await this.userAvatar.click();
    await expect(this.supportLink).toBeVisible();
    await expect(this.logoutLink).toBeVisible();
    await this.verifyDashboardLinkHref(this.logoutLink, '/logout/');
    await this.verifyDashboardLinkHref(this.userMenuManageSubscriptionLink, '/api/v1/subscription/paddle/portal/');

    await this.supportLink.click();
    await this.verifyContactScreenDisplayed();
  }

  private async verifyDisplayNameFormOpensAndCancels() {
    await expect(this.displayNameSection).toContainText('Display name');
    await this.displayNameSection.getByRole('button', { name: 'Change' }).click();
    await expect(this.displayNameSection.getByTestId('display-name-input')).toBeVisible();
    await expect(this.displayNameSection.getByRole('button', { name: 'Save' })).toBeVisible();
    await this.displayNameSection.getByRole('button', { name: 'Cancel' }).click();
    await expect(this.displayNameSection.getByTestId('display-name-input')).not.toBeVisible();
  }

  private appPasswordEntry(name: string) {
    if (this.browserStackIos) {
      // Match the uniquely named Remove button directly. The iOS bridge can
      // find the filtered list row but fail to resolve a button chained to it.
      return this.appPasswordSection.getByRole('button', { name: `Remove ${name}`, exact: true });
    }
    return this.appPasswordSection.getByRole('list', { name: 'Your app passwords', exact: true })
      .getByRole('listitem')
      .filter({ has: this.page.getByText(name, { exact: true }) });
  }

  private async verifyIosAppPasswordClipboard(handoff: Locator) {
    // Safari gates native clipboard writes on user activation. The remote click
    // can be rejected, so stub one write and verify the app passes the displayed
    // password to it. Record only the comparison and leave the secret in Safari.
    await this.page.evaluate(() => {
      const handoffElement = document.querySelector<HTMLElement>('[data-testid="app-password-handoff"]');
      const displayedPassword = handoffElement?.querySelector('[data-testid="generated-app-password"]')?.textContent;
      if (!handoffElement || !displayedPassword?.trim()) {
        throw new Error('The displayed app password should be nonblank.');
      }
      const clipboard = navigator.clipboard;
      const writeText = clipboard.writeText;
      clipboard.writeText = async (text) => {
        clipboard.writeText = writeText;
        handoffElement.dataset.e2eClipboardMatches = String(text === displayedPassword);
      };
    });
    await handoff.getByTestId('copy-app-password').click();
    await expect(handoff.getByTestId('copy-status')).toHaveText('Copied!');
    await expect(handoff).toHaveAttribute('data-e2e-clipboard-matches', 'true');
  }

  private async verifyPinToggle() {
    const unpinButton = this.getStartedSection.getByRole('button', { name: 'Unpin' });
    await expect(unpinButton).toBeVisible();
    await unpinButton.click();
    await expect(this.getStartedSection.getByRole('button', { name: 'Pin' })).toBeVisible();
    await this.getStartedSection.getByRole('button', { name: 'Pin' }).click();
    await expect(unpinButton).toBeVisible();
  }

  private async verifyDesktopSetupTab() {
    await this.getStartedSection.getByRole('tab', { name: 'Desktop' }).click();
    await expect(this.getStartedSection.getByRole('tab', { name: 'Desktop' })).toHaveAttribute('aria-selected', 'true');
    await expect(this.getStartedSection).toContainText(/Automatic Configuration|Connect Thunderbird Desktop/);
    await expect(this.getStartedSection).toContainText('Download Thunderbird Desktop');

    const downloadLink = this.getStartedSection.getByRole('link', { name: 'Download' });
    await expect(downloadLink).toBeVisible();
    await expect(downloadLink).toHaveAttribute('href', /thunderbird\.net\/thunderbird\/all/);
    await expect(downloadLink).toHaveAttribute('target', '_blank');
  }

  private async verifyMobileSetupTab() {
    await this.getStartedSection.getByRole('tab', { name: 'Mobile' }).click();
    await expect(this.getStartedSection.getByRole('tab', { name: 'Mobile' })).toHaveAttribute('aria-selected', 'true');
    await expect(this.getStartedSection).toContainText('Scan QR Code');
    await expect(this.getStartedSection).toContainText('Download Thunderbird for Android');
    await expect(this.getStartedSection).toContainText('Need iOS Help?');

    const scanQrCodeButton = this.getStartedSection.getByRole('button', { name: 'Scan QR Code' });
    await expect(scanQrCodeButton).toBeVisible();
    await scanQrCodeButton.click();
    await expect(this.getStartedSection.getByRole('img', { name: /QR Code/i })).toBeVisible();

    const downloadLink = this.getStartedSection.getByRole('link', { name: 'Download' });
    await expect(downloadLink).toHaveAttribute('href', /play\.google\.com\/store\/apps\/details/);
    await expect(downloadLink).toHaveAttribute('target', '_blank');

    const supportLink = this.getStartedSection.getByRole('link', { name: 'Visit Support Article' });
    await expect(supportLink).toHaveAttribute('href', /support\.tb\.pro/);
    await expect(supportLink).toHaveAttribute('target', '_blank');
  }

  private async verifyOtherAppsSetupTab() {
    await this.getStartedSection.getByRole('tab', { name: 'Other' }).click();
    await expect(this.getStartedSection.getByRole('tab', { name: 'Other' })).toHaveAttribute('aria-selected', 'true');
    await expect(this.getStartedSection).toContainText('Automatic Configuration');
    await expect(this.getStartedSection).toContainText('Manual Configuration');
    await expect(this.getStartedSection).toContainText('Need Help?');

    const appPasswordLink = this.getStartedSection.getByRole('link', { name: 'app password' });
    await this.verifyDashboardLinkHref(appPasswordLink, '#app-password-container');

    const supportLink = this.getStartedSection.getByRole('link', { name: 'Visit Support Article' });
    await expect(supportLink).toHaveAttribute('href', /support\.tb\.pro/);
    await expect(supportLink).toHaveAttribute('target', '_blank');

    await this.verifyServerSettingsValues(this.getStartedSection);
  }

  private async verifyDashboardLinkHref(link: Locator, expectedHref: string) {
    if (this.browserStackIos) {
      // BrowserStack iOS can return a resolved URL for a relative href. Compare
      // the full destination so a link to another page or origin still fails.
      const dashboardUrl = `${ACCTS_HUB_URL}/dashboard`;
      await expect.poll(async () => {
        const href = await link.getAttribute('href');
        return href === null ? null : new URL(href, dashboardUrl).href;
      }, { message: `Dashboard link should resolve to ${expectedHref}.` }).toBe(new URL(expectedHref, dashboardUrl).href);
    } else {
      await expect(link).toHaveAttribute('href', expectedHref);
    }
  }

  private async verifyServerSettingsValues(container: Locator) {
    const incomingServerCard = container.locator('.server-settings-card').filter({ hasText: 'Incoming server' });
    const outgoingServerCard = container.locator('.server-settings-card').filter({ hasText: 'Outgoing server' });

    await incomingServerCard.getByRole('button', { name: 'IMAP' }).click();
    await this.verifyServerCardValues(incomingServerCard, ACCTS_HOST, formatPort(IMAP_PORT, IMAP_TLS));

    await incomingServerCard.getByRole('button', { name: 'JMAP' }).click();
    await this.verifyServerCardValues(incomingServerCard, ACCTS_HOST, formatPort(JMAP_PORT, JMAP_TLS));

    await outgoingServerCard.getByRole('button', { name: 'SMTP' }).click();
    await this.verifyServerCardValues(outgoingServerCard, ACCTS_HOST, formatPort(SMTP_PORT, SMTP_TLS));
  }

  private async verifyServerCardValues(serverCard: Locator, expectedServer: string, expectedPort: string) {
    const serverValue = serverCard
      .locator('.server-detail-item')
      .filter({ hasText: 'SERVER:' })
      .locator('.server-detail-item-value span');
    const portValue = serverCard
      .locator('.server-detail-item')
      .filter({ hasText: 'PORT:' })
      .locator('.server-detail-item-value span');

    await expect(serverValue).toHaveText(expectedServer);
    await expect(portValue).toContainText(expectedPort);
  }

  private async verifyContactScreenDisplayed() {
    if (this.browserStackIos) {
      await this.waitForIosAccountsPage('/contact', this.contactHeader);
      return;
    }

    await this.waitForPageToSettle();
    await expect.poll(async () => new URL(this.page.url()).pathname).toMatch(/^\/contact\/?$/);
    await expect(this.contactHeader).toBeVisible({ timeout: TIMEOUT_30_SECONDS });
  }

  private async waitForIosAccountsPage(pathname: string, heading: Locator) {
    // The iOS bridge can report the previous URL after Safari renders the destination.
    // Read the current document's route and require its visible heading before continuing.
    const expectedRoute = new URL(pathname, ACCTS_HUB_URL).href;
    await expect.poll(async () => ({
      route: await this.page.evaluate(() => location.origin + location.pathname.replace(/\/$/, '')).catch(() => ''),
      headingVisible: await heading.isVisible().catch(() => false),
    }), {
      timeout: TIMEOUT_30_SECONDS,
      message: `Safari should display the Accounts page at ${pathname}.`,
    }).toEqual({ route: expectedRoute, headingVisible: true });
  }

  private async waitForPageToSettle() {
    await waitForVueApp(this.page);
    await this.page.waitForLoadState('networkidle', { timeout: TIMEOUT_5_SECONDS }).catch(() => {});
    await this.page.waitForTimeout(TIMEOUT_2_SECONDS);
  }

  private async getConfiguredServiceUrls(): Promise<ServiceUrls> {
    return await this.page.evaluate(() => ({
      mail: (window as any)._page?.webmailUrl,
      appointment: (window as any)._page?.tbProAppointmentUrl,
      send: (window as any)._page?.tbProSendUrl,
    }));
  }

  private async verifyPopupServiceAppLoads({
    serviceName,
    link,
    expectedUrl,
    additionalExpectedElements = [],
    expectedElementName,
    expectedElement,
  }: PopupPageAssertion) {
    expect(expectedUrl).toBeTruthy();
    await link.scrollIntoViewIfNeeded();
    await this.verifyDashboardLinkHref(link, expectedUrl);
    await expect(link).toHaveAttribute('target', '_blank');

    if (this.browserStackIos) {
      // Real iOS sessions expose one controllable page. The link contract is checked
      // above, then the destination and its signed-in controls are checked in that page.
      await this.page.goto(expectedUrl, { waitUntil: 'domcontentloaded' });
      const expectedOrigin = new URL(expectedUrl).origin;
      await expect.poll(
        () => this.page.evaluate(() => location.origin).catch(() => ''),
        { timeout: TIMEOUT_60_SECONDS, message: `waiting for ${serviceName} to reach its configured origin` },
      ).toBe(expectedOrigin);
      if (expectedElement) {
        await expect(expectedElement(this.page), expectedElementName).toBeVisible({ timeout: TIMEOUT_60_SECONDS });
      }
      for (const check of additionalExpectedElements) {
        await expect(check.expectedElement(this.page), check.expectedElementName).toBeVisible({ timeout: TIMEOUT_60_SECONDS });
      }
      await this.navigateToDashboard();
      return;
    }

    const [popup] = await Promise.all([
      this.page.waitForEvent('popup'),
      link.click({ timeout: TIMEOUT_30_SECONDS }),
    ]);

    const expectedOrigin = new URL(expectedUrl).origin;
    const waitDescription = expectedElement ? 'authentication to complete' : 'service navigation to complete';

    try {
      try {
        // A service origin can appear briefly before OIDC redirects the popup to a login page.
        // For services with an authenticated-only control, poll it together with the URL so that
        // transient navigation cannot pass before the OIDC flow has actually completed.
        await expect
          .poll(
            async () => ({
              isExpectedOrigin: this.getUrlOrigin(popup.url()) === expectedOrigin,
              isAuthenticatedSignalVisible: expectedElement
                ? await expectedElement(popup)
                    .isVisible()
                    .catch(() => false)
                : true,
            }),
            {
              timeout: TIMEOUT_60_SECONDS,
              message: `waiting for ${serviceName} ${waitDescription}`,
            }
          )
          .toEqual({
            isExpectedOrigin: true,
            isAuthenticatedSignalVisible: true,
          });
      } catch (error) {
        const actualUrl = popup.isClosed() ? '<popup closed>' : sanitizeUrlForDiagnostics(popup.url());
        const pageTitle = popup.isClosed() ? '<unavailable>' : await popup.title().catch(() => '<unavailable>');
        const visibleHeadings = popup.isClosed()
          ? []
          : await popup
              .locator('h1:visible, h2:visible, h3:visible')
              .allInnerTexts()
              .catch(() => []);
        const headingSummary =
          visibleHeadings
            .map((heading) => heading.replace(/\s+/g, ' ').trim())
            .filter(Boolean)
            .slice(0, 3)
            .join(' | ') || '<none>';
        const authenticatedSignal = expectedElementName ? ` and visible '${expectedElementName}'` : '';
        const failedAction = expectedElement ? 'authentication' : 'navigation';

        throw new Error(
          `${serviceName} ${failedAction} did not complete. ` +
            `Expected ${sanitizeUrlForDiagnostics(expectedUrl)}${authenticatedSignal}, ` +
            `but the popup finished at ${actualUrl}. ` +
            `Page title: '${pageTitle}'. Visible headings: '${headingSummary}'.`,
          { cause: error }
        );
      }

      console.log(`${serviceName} popup settled at ${sanitizeUrlForDiagnostics(popup.url())}`);

      for (const additionalExpectedElement of additionalExpectedElements) {
        await expect(
          additionalExpectedElement.expectedElement(popup),
          `${additionalExpectedElement.expectedElementName} should be visible after navigating to ${expectedUrl}`,
        ).toBeVisible({ timeout: TIMEOUT_60_SECONDS }); // browserstack is super slow
      }
    } finally {
      // Always close the popup so a failed service check cannot affect the next dashboard action.
      if (!popup.isClosed()) {
        await popup.close().catch(() => {});
      }
    }
  }

  private getUrlOrigin(url: string): string | null {
    try {
      return new URL(url).origin;
    } catch {
      return null;
    }
  }
}
