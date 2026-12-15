# Thunderbird Accounts E2E Tests

Guide for running the Thunderbird Accounts E2E tests.

## Installation

First install the E2E suite (includes Playwright):

```bash
cd test/e2e
npm ci
```

Next install the Playwright browsers (Playwright uses it's own bundled browers) still in `test/e2e`:

```bash
npx playwright install
```

## E2E Test Prerequisites

The E2E tests require an existing TB Pro (keycloak) account used to sign-in to TB Accounts, and reads this from your local .env file.

In addition, you will need the env vars for the Paddle sandbox (found in the Services vault in 1Password)

## Running the E2E tests against your local dev environment

### Add Paddle env vars

In the top level `.env` file, add the values from the "Paddle Sandbox env vars" secure note.

```dotenv
PADDLE_TOKEN=<token>
PADDLE_API_KEY=<token>
PADDLE_ENV=sandbox
```

### Add TB Pro Account Information

When running the TB Accounts local dev stack setup your existing local OIDC/Keycloak credentials in your .env file as follows.

First copy over the provided `.env.dev.example` to a local `.env`:

```bash
cd test/e2e
cp .env.dev.example .env
```

Then edit your local `.env` file and provide the following values:

```dotenv
ACCTS_HUB_URL=<URL-for-TB-Accts-Hub>
ACCTS_OIDC_EMAIL=<existing-tbpro-user-email>
ACCTS_OIDC_PWORD=<existing-tbpro-password>
ACCTS_OIDC_RECOVERY_EMAIL=<existing-tbpro-user-recovery-email>
PRIMARY_THUNDERMAIL_EMAIL=<primary-thundermail-email-address>
```

## Setup Paddle backend for subscription tests (optional)

Retrieve the 3 product ids from the Paddle secure note in 1password and run the following command with each product id 
while docker is running:

```bash
docker-compose exec backend ./manage.py create_plan_for_e2e_test <Plan Name> <Product ID>

# Example/
docker-compose exec backend ./manage.py create_plan_for_e2e_test Low pro_23edfsndfgjsn3kjn234n
```

### Run the tests

To run the E2E tests headless (still in `test/e2e`):

```bash
npm run e2e-test
```

To run the E2E tests with a UI so you can watch the tests run (still in `test/e2e`):

```bash
npm run e2e-test-headed
```

To run the E2E tests in debug mode (still in `test/e2e`):

```bash
npm run e2e-test-debug
```

#### Skipping Paddle tests

If you don't want to or cannot setup the backend for Paddle you can skip the Paddle specific tests by adding the param 
`--grep-invert @paddle` to the test command. 

```bash
npm run e2e-test -- --grep-invert @paddle
```

## Running on a Local Playwright Emulated Mobile Browser View

You can run the E2E tests on your local machine on emulated mobile browser views provided by Playwright (as installed above). Note: This is not a real device emulator, it just uses a local plawyright browser and sets the browser screen size to match a mobile device, etc. More info about mobile emulation [is here](https://playwright.dev/docs/emulation).

To run the E2E tests on an emulated Google Pixel 7 mobile browser view (still in `test/e2e`):

```bash
npx playwright test --grep e2e-mobile-suite --project=Google-Pixel-7-View --headed
```

Note that for project you can use any of the project/browser names as listed in the [playwright.config.ts](./playwright.config.ts) file (but the browser must be installed on your local machine).

## Running the E2E tests against the stage environmnent

`Prerequisite`: When running the tests on the stage env, the TB Accounts test account must have a Thundermail email address already set up.

First copy over the provided `.env.stage.example` to a local `.env`:

```bash
cd test/e2e
cp .env.stage.example .env
```

Then edit your local `.env` file and provide the following values:

```dotenv
ACCTS_HUB_URL=<URL-for-TB-Accts-Hub>
ACCTS_OIDC_EMAIL=<existing-tbpro-user-email>
ACCTS_OIDC_PWORD=<exisiting-tbro-password>
ACCTS_OIDC_RECOVERY_EMAIL=<existing-tbpro-user-recovery-email>
PRIMARY_THUNDERMAIL_EMAIL=<primary-thundermail-email-address>
```

To run the E2E tests headless (still in `test/e2e`):

```bash
npm run e2e-test
```

To run the E2E tests with a UI so you can watch the tests run (still in `test/e2e`):

```bash
npm run e2e-test-headed
```

To run the E2E tests in debug mode (still in `test/e2e`):

```bash
npm run e2e-test-debug
```

To run the deployment-analysis E2E tests, follow the above setup instructions and then run:

```bash
npm run deployment-analysis-e2e
```

Or to watch the tests run:

```bash
npm run deployment-analysis-e2e-headed
```

## Running on BrowserStack

You can run the E2E tests from your local machine pointed at the stage environment, but against browsers provided in the BrowserStack Automate cloud.

<b>For security reasons when running the tests on BrowserStack I recommend that you use a dedicated TB Pro test account (NOT your own personal TB Pro account.</b>

Once you have credentials for an existing TB Accounts test account, edit your local `.env` file (that you first copied from `.env.stage.example`) and add these details (more information found above):

```dotenv
ACCTS_HUB_URL=<URL-for-TB-Accts-Hub>
ACCTS_OIDC_EMAIL=<existing-tbpro-user-email>
ACCTS_OIDC_PWORD=<exisiting-tbro-password>
PRIMARY_THUNDERMAIL_EMAIL=<primary-thundermail-email-address>
```

Also in order to run on BrowserStack you need to provide your BrowserStack credentials. Sign into your BrowserStack account and navigate to your `User Profile` and find your auth username and access key. In your local terminal export the following env vars to set the BrowserStack credentials that the tests will use:

```bash
export BROWSERSTACK_USERNAME=<your-browserstack-user-name>
```

```bash
export BROWSERSTACK_ACCESS_KEY=<your-browserstack-access-key>
```

To run the E2E tests on BrowserStack (still in `test/e2e`):

```bash
npm run e2e-test-browserstack-desktop-firefox
```

Or on mobile:

```bash
npm run e2e-tests-mobile-browserstack-android-chrome
```

After the tests finish in your local console you'll see a link to the BrowserStack test session; when signed into your BrowserStack account you'll be able to use that link to see the test session results including video playback.

### iPhone 17 Safari on BrowserStack

Run these commands from `test/e2e` with the BrowserStack credentials above and a
subscribed test account for the chosen environment. With the stage settings in
`.env`, run the mobile suite.

```bash
npm run e2e-tests-mobile-browserstack-ios-safari
```

With the production settings in `.env`, run the production mobile nightly suite
or narrow it to the email settings smoke test.

```bash
npm run prod-nightly-tests-mobile-browserstack-ios-safari
npm run prod-nightly-tests-mobile-browserstack-ios-safari -- email-settings.spec.ts
```

The SDK selects a real iPhone 17 running Safari on iOS 26. BrowserStack allows
one context and one page per real iOS session. The
[iOS fixture](utils/ios/browserstack-ios-test.ts) creates a fresh session for
each attempt, hands Playwright the page for the test and its hooks, reports the
result, and releases the session before the next attempt. Each test that needs
authentication signs in on its own page. The session fixture has its own
three-minute timeout so slow device startup leaves time for sign-in and the test.

The iOS project allows one retry even when run locally. If Safari fails during
the BrowserStack handshake, Playwright can retry in a fresh worker and request a
new session. A successful retry is reported as flaky. Pass `--retries=0` after
`--` to inspect only the first attempt.

Dashboard link checks verify the new-tab attributes and load each destination in
the existing Safari page. The app-password test verifies the value passed to a
stubbed clipboard write because Safari requires user activation for native
clipboard access. The [iOS contact request helper](utils/ios/ios-contact-requests.ts)
stubs the support endpoints inside the page so the tests can inspect form data
without creating real tickets.

In BrowserStack Automate, open the **Thunderbird Accounts** project and find the
latest **TB Accounts Nightly Tests iOS Safari** build for production or **TB Accounts E2E Tests iOS Safari**
for stage. Sessions are named after their Playwright tests. GitHub Actions also
shows the Playwright summary for the nightly workflow.

The iOS workflow runs at 05:00 UTC and supports manual dispatch. The six
production BrowserStack nightly workflows share the
`e2e-browserstack-production-account` queue so only one uses the production test
account at a time.

## Debugging E2E Test Failures

Here is some advice for how to investigate E2E test failures.

### E2E Tests Failing on your Local Dev Environment

If you are running the E2E tests on your local machine against your local development environment and the tests are failing, you can:

- Look at the playwright HTML report by running `npx playwright show-report` in test/e2e/
- Run the tests again this time in debug (UI) mode (see above)
  - In the debug mode browser expand each test that was ran, and review each test step to trace the test progress and failure
  - Look at the corresponding screenshots to get a visual of where and when the tests actually failed
  - Try to correlate the test failure with any local code changes

### E2E Tests Failing in CI on your PR Check

If you pushed to a branch or PR and the resulting Github pull request E2E test job check is failing, you can:

- In your PR scroll down to the 'Checks' section and click on the failed E2E test job
- Expand the E2E test step to review the existing Playwright logs and failure details
- In the console view click on `Summary` (top left) to see the list of passed, failed, and skipped tests
- For BrowserStack jobs, expand the E2E test step in GitHub Actions and search its logs for the link to the corresponding BrowserStack session, where you can view the test videos
- For the local-stack validation job, download the `playwright-report` artifact from the workflow summary, extract it, and open `index.html` in your browser. The artifact is retained for 7 days

We archive the Playwright HTML report only for the validation workflow, where the E2E tests run against the local stack. We cannot archive the HTML report when E2E tests run against stage or production in CI because the report may contain secrets used to sign in to those environments.
