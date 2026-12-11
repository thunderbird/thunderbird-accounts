# Thunderbird Accounts

> [!IMPORTANT]
> Thunderbird Accounts is still in active development and is not ready for any active use.

[![Documentation Status](https://readthedocs.com/projects/thunderbird-thunderbird-pro-services/badge/?version=latest)](https://pro-services-docs.thunderbird.net/en/latest/?badge=latest)

There is codebase documentation available at [https://pro-services-docs.thunderbird.net/en/latest](https://pro-services-docs.thunderbird.net/en/latest).

This project uses [uv](https://github.com/astral-sh/uv).

Thunderbird Accounts is a Django 5.2 application. Please read up on Django before diving in.

Docker is the recommended way to run the server.

## Services & Ports used

During development it's great to have these handy!

| Service    | Exposed Port | Remarks                                       |
|------------|--------------|-----------------------------------------------|
| postgres   | 5433         | Accounts DB                                   |
| kcpostgres | 5434         | Keycloak DB                                   |
| redis      | 6380         | Redis                                         |
| redis      | 8071         | Redis Insights                                |
| accounts   | 8087         | Accounts Web                                  |
| flower     | 5555         | Celery task monitoring                        |
| vite-dev   | 5173         | Used on Account's frontend for hot-reloading. |
| mailpit    | 8025         | Mailpit Web                                   |
| mailpit    | 1025         | Mailpit SMTP                                  |
| stalwart   | 443          | Stalwart Admin                                |
| stawart    | 8080         | Stalwart Admin                                |
| stalwart   | 8081         | Stalwart JMAP                                 |
| stalwart   | 143          | Stalwart IMAP                                 |
| stalwart   | 993          | Stalwart IMAP TLS                             |
| stalwart   | 25           | Stalwart SMTP                                 |
| stalwart   | 465          | Stalwart SMTP TLS                             |

## Before you begin

Make sure you have [uv](https://github.com/astral-sh/uv) up and running.

Add the following to `/etc/hosts`:

```text
127.0.0.1 keycloak
127.0.0.1 stalwart
```

## Getting Started

Ensure you have uv setup and the project bootstrapped by running:

```bash
uv sync
uv run bootstrap.py
```

This will create a virtual environment if needed and sync the latest project dependencies to your local environment.

The command is safe to run again after future schema changes.

The project comes with some optional dependencies such as cli tools, tools for building the docs, and tools for working with our Subscription app powered by Paddle.

These can be installed be appending `--extra <optional dependency>` like so:

```bash
uv sync --extra cli --extra docs --extra subscription
```

## Python linting

Ruff is the source of truth for Python linting. Read `pyproject.toml` and `pulumi/ruff.toml` for the active rules.

## Re-bootstrapping the project

If you find your environment in a troubled state (it happens) you can add the option `--from-scratch` to bootstrap like
so:

```bash
uv run bootstrap.py --from-scratch
```

This will overwrite your local `.env` with the contents of `.env.example`, copy over a fresh copy of the stalwart config
from `config.toml.example` to `mail/etc/config.toml` and delete your stalwart's internal db `mail/data`.

Additionally, you'll want to remove the volumes for both postgres and kcpostgres to clear accounts and keycloak's
database.

## OIDC / Authentication

Accounts integrates [mozilla-django-oidc](https://github.com/mozilla/mozilla-django-oidc). Included in this repo is a
basic development config for keycloak, and a keycloak environment defined in docker-compose.yml. There's nothing
stopping you from using a different OIDC provider. Please refer to the package documentation and your local `.env` file
for settings you may need to change.

For local Docker usage, keep the default `keycloak` hostname in `.env`. If your browser redirects to
`http://keycloak:8999`, that is expected; check the `/etc/hosts` entry above if the page does not load.

## Running

Once you have the project bootstrapped you'll want to actually run the project via docker:

```bash
docker compose up --build -V
```

(Note: If you're not attached to the docker group you may need to add sudo before the above command.)

### After making changes

Most source files are mounted into the development containers:

* Changes under `assets/` should hot-reload through the `vite-dev` service.
* Changes under `src/thunderbird_accounts/` should restart the `accounts` service automatically through Uvicorn reload.
* Changes to Django templates should also be picked up by the reload process.

If a change does not appear to take effect, restart only the affected service:

```bash
docker compose restart accounts
docker compose restart vite-dev
```

Rebuild only when changing image or dependency inputs such as `Dockerfile`, `pyproject.toml`, `uv.lock`, `package.json`, or `package-lock.json`:

```bash
docker compose up --build
```

The first boot may take a while as:

* Keycloak imports realm / user information from `keycloak/data/import`
* Accounts pulls the latest Paddle product and subscription information (if you have the Paddle setup.)

Please wait until the containers are fully booted before continuing.

## Working with Git worktrees

Git worktrees are useful for working on multiple branches checkouts at the same time.

If the branch you are working on has the same major dependencies as main, you re-use the same Docker
volumes, environment file and mail storage to save time vs bootstrapping a completely unique
environment. To do that, run the following from a new worktree:

```bash
# Symlink (or copy) the main branch .env here
ln -s /path/to/main/thunderbird-accounts/.env .env

# Remove the `mail` folder and symlink that the main mail storage as well.:
rm -rf mail &&  ln -s /path/to/main/thunderbird-accounts/mail mail

# The `-p` flag stands for "project-name" and makes sure the same volumes get re-used.
docker compose -p thunderbird-accounts up --build
```

## Logging in

A variety of basic development admin accounts are provided to help folks boot the project and start working.

### Accounts Dashboard

You can access the login / dashboard at [http://localhost:8087/](http://localhost:8087/). If you
are not logged in you will be taken to a keycloak login screen. You can use the following credentials to proceed:

```
Username: admin@example.org
Password: admin
```

From here you can create an email account.

The default admin user is also setup you use Django's admin panel available
at [http://localhost:8087/admin/](http://localhost:8087/admin/).

If local Paddle setup is not configured, you may need to create a product [http://localhost:8087/admin/subscription/product/add](http://localhost:8087/admin/subscription/product/add/) and an associated subscription plan [http://localhost:8087/admin/subscription/plan/add/](http://localhost:8087/admin/subscription/plan/add/).

### Stalwart

Stalwart is located at [http://localhost:8080/](http://localhost:8080/). Currently, there is
a [bug](https://github.com/stalwartlabs/webadmin/issues/52) preventing instances connected to an external OIDC directory
server from logging into the admin panel.

If you need to access the admin panel you can modify your `mail/etc/config.toml` and edit `[storage].directory` from
`kc` to `internal`, and restart the docker container.

From there you can login with the following credentials:

```
Username: admin
Password: accounts
```

You generally won't need to connect to Stalwart's admin panel unless you need to verify account status or debug api
calls. Make sure to change the `[storage].directory` key back to `kc` and restart the docker container when you're
finished.

### Keycloak

Keycloak is the auth/OIDC provider that is setup by default. Two realms are imported the default `master` realm and the `tbpro` realm.

If you like to login to Keycloak's admin interface you can access that at [http://keycloak:8999/admin/master/console/](http://keycloak:8999/admin/master/console/)
with the following credentials:

```
Username: admin
Password: admin
```

From there you can switch to the tbpro realm and access settings that will affect Account's and Stalwart's login.

** Change realm settings in code **

For consistency, more management of Keycloak is moving from ClickOps to code.  [`keycloak/config-cli/`](./keycloak/config-cli)`*.yaml` where the data is stored and [`scripts/apply-cli-config.sh`](./scripts/apply-cli-config.sh) for how we apply it. Changes applied here will overwrite anything changed by hand in the admin UI!

Currently managed in code:

 - MFA
 - Client audience mappers
 - client scope mappers

New settings updates to Keycloak should follow this pattern.

You can access a simple user management portal under the tbpro realm available
at [http://keycloak:8999/realms/tbpro/account](http://keycloak:8999/realms/tbpro/account). Since this within the tbpro
realm you can login to any account you created for accounts including admin@example.org.

## Testing translations locally

The German, French, Italian, and Japanese catalogs for Accounts and the Keycloak
`tbpro` login theme live in [thundermail-l10n](https://github.com/thunderbird/thundermail-l10n).
From the Accounts checkout, import the catalogs from a local checkout of that
repository. The script needs Node.js and, for Accounts, GNU gettext (`msgfmt`).

```sh
node scripts/prepare-locales.mjs accounts /path/to/thundermail-l10n
node scripts/prepare-locales.mjs keycloak /path/to/thundermail-l10n
```

Restart Accounts, Vite, and Keycloak after importing. Set your browser's
preferred language and open `/contact` to check Vue. To check Django, open
`/admin/login/` and check the page language and the translated “Thunderbird
Accounts Admin Panel” heading. To check Keycloak, open a fresh login session in
that language and check the sign-in and password-reset pages. The local Compose stack
mounts the generated catalogs and theme from the checkout. For an existing local
realm without config-cli credentials, enable German, French, Italian, and
Japanese in the `tbpro` realm's localization settings.

To test a container build with a particular catalog revision, pass the full
`thundermail-l10n` commit SHA as `--build-arg L10N_REVISION=<sha>` to `docker build`.

## Legal Documents

Legal documents (Terms of Service, Privacy Policy) are stored as markdown source files under
`assets/legal/` and served to the frontend as pre-rendered HTML within `src/thunderbird_accounts/legal/templates/`.

### Directory structure

```
assets/legal/
├── tos/
│   └── v1.0/
│       ├── en.md        # Markdown source (source of truth)
└── privacy/
    └── v1.0/
        ├── en.md

src/thunderbird_accounts/legal/templates/
├── tos/
│   └── v1.0/
│       └── en.html      # Pre-rendered HTML (served by the API)
└── privacy/
    └── v1.0/
        └── en.html
```

Each version directory can contain multiple locale files (e.g. `de.md`, `fr.md`). The API falls
back to `en.html` when a requested locale is not available.

### Adding a new document version

1. Create a new versioned directory, e.g. `assets/legal/tos/v2.0/`
2. Write the markdown source file, e.g. `en.md`
3. Run the conversion command to generate the HTML:
   ```bash
   uv run python manage.py convert_legal_docs
   ```
4. Commit both the `.md` and `.html` files
5. In Django admin, create or update the `LegalDocument` record -- set `content_path` (e.g.
   `tos/v2.0`), `version`, and check `is_current`. Saving will automatically unset `is_current` on
   the previous version of the same document type.
6. If adding new locales, update the SUPPORTED_LEGAL_LANGUAGES value in settings.py

### Regenerating HTML from markdown

If you edit an existing markdown file, re-run the conversion command to update the HTML:

```bash
uv run python manage.py convert_legal_docs
```

This converts all `*.md` files under `assets/legal/` and writes a sibling `.html` for each.

## Creating additional apps

Apps are feature of django we can use to create re-usable modules with. We mostly just use them to separate out and
organize components.
Apps can depend on and/or require other internal apps, there's no hard rule here.

Ensure to nest all internal apps inside `src/thunderbird_accounts` by appending the destination path after the command:

`mkdir -p src/thunderbird_accounts/<app name> && ./manage.py startapp <app name> src/thunderbird_accounts/<app name>`

Once the app is created go to `src/thunderbird_accounts/<app name>/apps.py` and prepend `thunderbird_accounts.` to
AuthConfig.name so it looks like `thunderbird_accounts.<app name>`.

## Building documentation locally

Ensure you have the requirements in docs installed and run the following command in the project's root folder:

```shell
uv run sphinx-build docs build

# Or by running a handy shell script
./build-and-run-docs.sh
```

## Feature Flags

We now use django-waffle for feature flags. These are documented [here](https://pro-services-docs.thunderbird.net/en/latest/feature-flags).

## Running tests and linting checks

Make sure that the containers are already running.

To run the tests:

```shell
# run-tests will execute the following command:
# docker compose exec accounts uv run python manage.py test thunderbird_accounts

# Run all tests:
./run-tests.sh thunderbird_accounts

# Run a specific test:
./run-tests.sh thunderbird_accounts.mail.tests

# Run tests with coverage. Report is storged in `./coverage/htmlcov`
./runs-tests-and-generate-coverage.sh thunderbird_accounts
```
Please see the [E2E tests README](./test/e2e/README.md) for how to run E2E tests.

Aside from the tests, you should run the following commands to check locally:

```shell
uv run ruff check
uv run ruff format --check
```


## Accessing the Flower Web Interface

We run Flower to surface information about Celery tasks. This service exposes a web interface on
port 5555. In development, you can access this at `http://localhost:5555` after bringing services
online with `docker-compose`. In Thunderbird's live (protected) environments, we have to create an
SSH proxy through a bastion.

How to build a bastion is documented in the Pulumi config files themselves. Once you have one that
allows traffic from your IP, you'll need to gather some info:

- Your bastion's public IP address (`$BASTION_IP`)
- The DNS address for the Flower load balancer in the environment (`$FLOWER_LB_DBS`)
- An available local port to forward through, let's say `8443`.

Open an SSH proxy to the bastion server:

```bash
ssh -L 8443:$FLOWER_LB_DNS:443 ec2-user@$BASTION_IP
```

Our live environments all use TLS, so you will need to browse to https://localhost:8443/. You will
have to push past an SSL certificate hostname mismatch alert, but then you will find yourself at the
Flower landing page, listing Celery workers on the network.

## Deploying

Changes to the Accounts or Keycloak image on `main` publish to GHCR and create
a numbered GitHub draft release. Kargo promotes the image pair to `tb-dev` and
`tb-stage`. Publish the draft only after Kargo verifies the matching Freight in
`tb-stage`. Publishing requests promotion of that Freight to `tb-prod`.

See the [CI image pipeline](docs/ci/image-publish-pipeline.md) and the
[Keycloak deployment guide](docs/keycloak/how-to-deploy-to-prod.rst).
