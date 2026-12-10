# Keycloak

Keycloak configuration and data for Thunderbird Accounts. Everything in `data/import` is for local development only:
the secrets and users there are not intended for a live or staging environment.

## Layout

| Path | Purpose | In git? |
| --- | --- | --- |
| `data/import/` | Dev seed: realm and user JSON for `master` and `tbpro`. | Yes |
| `data/export/` | Local output of `kc.sh export`. | No (contents ignored) |
| `data/backups/` | Point-in-time snapshots kept for rollback. | Yes, temporarily |
| `config-cli/` | Declarative realm configuration for `tbpro`. | Yes |
| `themes/` | The `tbpro` login theme. | Yes |
| `providers/` | Locally-built provider jars (e.g. the MFA provider). | No |

## `data/import`: dev seed

`Dockerfile.keycloak` copies this directory into the image, and `kc.sh start-dev --import-realm`
(`scripts/entry-keycloak.sh`) loads every file in it on container start. Keycloak only imports a realm that doesn't already exist, so editing these files has no effect on an existing dev database. To change a drifted dev realm or user, use `kcadm.sh` or recreate the Keycloak database.

Every file here must be a full realm (`*-realm.json`) or a users file (`*-users-N.json`). Don't put partial exports or other artifacts here, because they are loaded on start and baked into the image.

## `data/export`: local exports

`docker-compose.yml` mounts this directory at `/opt/keycloak/data/export`. To export the realm, uncomment the `entrypoint: '/opt/keycloak/bin/kc.sh export --dir /opt/keycloak/data/export'` line on the `keycloak` service in `docker-compose.yml` and start the container.

This directory is gitignored.

## `data/backups`: rollback snapshots

Files here capture a piece of realm configuration as it was before a change, for potential
manual rollback.

Name each file for what it holds and the change it precedes, such as `tbpro-user-profile-pre-1451.json`.

## `config-cli`: realm configuration as code

The YAML files here are applied to the `tbpro` realm by [keycloak-config-cli](https://github.com/adorsys/keycloak-config-cli).
`scripts/entry-keycloak.sh` runs `scripts/apply-cli-config.sh` for each file on every Keycloak start, locally and in deploys. The reconcile is declarative and fail-soft: it overwrites changes made by hand in the admin UI, and a failed run is logged without stopping Keycloak.

The root `README.md` lists what is managed this way.

## `themes`

The `tbpro` theme, built with `keycloak-vite.config.mjs`. The directory is volume mounted for local development.
