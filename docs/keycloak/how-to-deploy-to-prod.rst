=================================
Updating and deploying Keycloak
=================================

A Keycloak image change on ``main`` publishes to GHCR and creates a numbered
GitHub draft release. Kargo promotes the Accounts and Keycloak image pair to
``tb-dev`` and ``tb-stage``. Publishing the draft requests promotion to
``tb-prod``.

.. warning::

   Never put credential values, tokens, personal data, realm exports, or
   environment files in documentation, commits, PRs, screenshots, or shared
   logs.

1. Upgrade and test
-------------------

#. Read the `release notes <https://github.com/keycloak/keycloak/releases>`__
   and `migration guide
   <https://www.keycloak.org/docs/latest/upgrading/#migration-changes>`__ for
   every version crossed. Check database, OIDC, authentication-flow, theme,
   startup-option, and server-SPI changes.

#. Update both image stages in ``Dockerfile.keycloak``:

   .. code-block:: dockerfile

      FROM quay.io/keycloak/keycloak:<new-version> AS mfa-release
      ...
      FROM quay.io/keycloak/keycloak:<new-version> AS mfa-local

   Keep them equal and never use ``latest``. Do not update the informational
   ``keycloakVersion`` field in realm exports.

#. If an API used by ``keycloak-mfa-rest`` changed, release a compatible
   provider and update its version and checksum. Update config-cli only when
   required by its compatibility notes or tests.

#. Validate:

   .. code-block:: shell

      docker manifest inspect quay.io/keycloak/keycloak:<new-version>
      docker compose build keycloak
      docker compose up -d keycloak kcpostgres
      curl --fail http://localhost:9000/health/ready

#. Run the end-to-end suite from ``test/e2e/README.md``. Ensure the theme, OIDC,
   introspection, MFA/recovery, and mail-authentication tests did not skip.

#. Open and merge the upgrade PR with upstream links and test results.

2. Verify staging
-----------------

Confirm that ``publish-images`` succeeded for the intended commit. In the
`Kargo Accounts project <https://kargo.pi.thunderbird.net/project/tb-accounts>`__,
find the Freight with the expected Accounts and Keycloak image digests. Confirm
it is verified and current in ``tb-stage`` before running
``e2e-tests-browserstack-stage.yml`` manually from GitHub Actions. Confirm the
suite passed and use Kargo promotion history to confirm that Freight stayed
current throughout the run. Separately check login, MFA, introspection, mail
authentication, and Keycloak configuration reconciliation.

3. Promote and verify production
--------------------------------

Publish the GitHub draft for that commit. Confirm that the
``promote-release-to-tb-prod`` workflow succeeds and Kargo shows the expected
Freight as current in ``tb-prod``.

Check `Keycloak discovery
<https://auth.tb.pro/realms/tbpro/.well-known/openid-configuration>`__ and
`Accounts health <https://accounts.tb.pro/health>`__. Check the Keycloak
rollout and configuration reconciliation logs in Argo CD. Use the dedicated
test account to sign in, complete MFA, confirm the custom theme and configured
MFA methods, then send and read a test message.

Rollback
--------

Ask the Kargo operator to select the previous verified Freight. Check Keycloak's
migration guidance before reverting an image across a database migration. Use
the approved database-restore procedure if the migration requires it.

Version-specific steps
----------------------

26.7.x to 26.8.x
~~~~~~~~~~~~~~~~

Rolling updates are not supported: no 26.7 pod may run once a 26.8 pod has
migrated the database. Hold Kargo auto-promotion for ``tb-dev`` and
``tb-stage`` before merging, or the merge rolls both. In each environment, take
a Neon branch of its database, then stop both pods together and start them on
the new image. Pausing the ``keycloak-customer`` Application does not hold,
because its parent app-of-apps self-heals it and Kargo's sync re-applies
``replicas: 2``.

From 26.8.2 the Admin REST API rejects tokens without the ``kc-admin-api``
scope. The upgrade adds it to ``admin-cli`` but not to ``tb-accounts-admin``, so
Accounts admin calls and config-cli get 401 until it is added. Fresh imports
get it from ``master-realm.json``. On each upgraded database, run as an
``admin-cli`` user:

.. code-block:: shell

   kcadm.sh config credentials --server <keycloak-url> --realm master --user <admin>
   CID=$(kcadm.sh get clients -r master -q clientId=tb-accounts-admin --fields id --format csv --noquotes)
   SID=$(kcadm.sh get client-scopes -r master --fields id,name --format csv --noquotes | grep ',kc-admin-api$' | cut -d, -f1)
   kcadm.sh update "clients/$CID/default-client-scopes/$SID" -r master

Then check that a ``tb-accounts-admin`` token lists ``kc-admin-api`` in
``scope`` and that ``GET /admin/realms/tbpro`` returns 200. config-cli logs a
401 and carries on, so a Ready pod does not prove this worked. Don't set
``--spi-admin--audience-check-enabled=false`` instead: it turns off the
CVE-2026-19688 fix.
