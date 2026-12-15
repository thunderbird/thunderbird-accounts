# Dependency remediation: repo config

The `dependency-remediation:remediate` skill reads this file first. Keep it short: only facts the
skill cannot read from the repo. Policy lives in the services-support-captain runbook, not here.

## Ecosystems

| Directory | Manager | Skill file |
|---|---|---|
| `/` (`pyproject.toml`, `uv.lock`) | uv | `uv.md` |
| `/` (`package.json`, `package-lock.json`) | npm | `npm.md` |
| `test/e2e/` (`package.json`, `package-lock.json`) | npm | `npm.md` |

`pulumi/requirements.txt` and `docs/requirements.txt` have no lockfile; they are installed by the
infrastructure and docs builds only, not by the application image.

Manifests whose alerts are not ours to fix, with the reason and the condition to revisit (the
skill dismisses these as `not_used`): none.

## Sensitive packages

- auth: `django` (sessions, CSRF, auth), `mozilla-django-oidc`, `pyjwt`, `djangorestframework-simplejwt`, `itsdangerous`,
  `argon2-cffi`
- crypto: `cryptography`
- storage: `psycopg`, `redis`, `hiredis`
- payments: `paddle-python-sdk`, `@paddle/paddle-js`, `dinero.js`

## Test environment

- Backend tests run inside the `accounts` container of the Docker Compose stack
  (`docker compose up -d postgres redis accounts`), which needs `.env` (from `.env.example`).
- Frontend unit tests need `npm ci` in the repo root.
- E2E needs the full stack, `npm ci` and `npx playwright install firefox` in `test/e2e`,
  `test/e2e/.env` (from `.env.dev.example`), a `keycloak` alias for 127.0.0.1 in `/etc/hosts`,
  and Paddle/FxA secrets that exist only in CI.

## Checks and suites

| Where | Command | Runs on PRs? | Covers |
|---|---|---|---|
| `/` | `./run-tests.sh` (`manage.py test thunderbird_accounts` in the `accounts` container) | yes (`validate-accounts`) | Django backend |
| `/` | `docker compose exec accounts uv run ruff check` and `ruff format --check` | yes (`validate-accounts`) | Python lint and format |
| `/` | `npm run build` and `npm run build-theme` | yes (`validate-accounts`) | Vite build of the app and the Keycloak theme |
| `/` | `npm run test:frontend` | no | Vue unit tests (vitest) |
| `/` | `npx eslint assets/app/` (the `lint` script runs `--fix`) | no | Frontend lint |
| `test/e2e` | `npm run e2e-test` | yes (`run-e2e-tests-local`), not for fork PRs | Playwright against the local stack |
| `test/e2e` | BrowserStack and production suites | no (nightly / manual) | Cross-browser and production e2e |

Known failures on the default branch (compare, don't block): none recorded.

## Post-change steps

None. The `version` fields in `package.json` and `pyproject.toml` change only in release commits.

## CI gotchas

- `validate.yml` path filters include `package.json`, `package-lock.json`, `pyproject.toml`,
  `uv.lock` and `test/e2e/**`, so lockfile-only changes still run the backend tests and e2e.
- `run-e2e-tests-local` is skipped for PRs from forks (no secrets); open PRs from a branch in
  this repository.
- Vitest and ESLint do not run in CI; run them locally and post the result in the QA Log.
- `npm run lint` and `npm run format` rewrite files; `npm run build` writes into the served
  static directory. Revert those before committing.
