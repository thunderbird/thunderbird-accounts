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

#. Open and merge the upgrade PR with upstream links and test results. Read
   `Version-specific steps`_ first: some upgrades need holds in place before
   the merge.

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
migrated the database. 26.8.2 also makes the Admin REST API reject
``tb-accounts-admin`` tokens until that client has the ``kc-admin-api`` scope.
Fresh imports get it from ``master-realm.json``; upgraded databases need the
kcadm step below.

Before merging:

#. Hold Kargo auto-promotion for ``tb-dev`` and ``tb-stage`` with a PR to
   ``argocd/kargo/tb-accounts/project.yaml`` in platform-infrastructure. A hand
   edit is reverted by self-heal. Confirm it is live with
   ``kubectl -n tb-accounts get projectconfig tb-accounts -o jsonpath='{.spec.promotionPolicies}'``.
#. Set ``updateStrategy: OnDelete`` on the ``keycloak-customer`` StatefulSet in
   each ``env/<env>`` overlay of ``keycloak-customer-deploy``. Pausing the Argo
   CD Application does not hold: its parent app-of-apps self-heals it, and
   Kargo's sync re-applies ``replicas: 2``.

Per environment (tb-dev, then tb-stage, then tb-prod), in one window:

#. Freeze merges to ``env/<env>``. Until the kcadm step is done, any sync runs
   the ``keycloak-accounts-client`` PostSync Job against 26.8.2, where it gets
   401 and fails the sync.
#. Create a Neon branch of the environment's live Keycloak branch as the
   restore point.
#. Promote the Freight whose Keycloak digest is the merge commit's build. Under
   ``OnDelete`` the spec changes but the 26.7.5 pods keep running, so Argo CD
   reports Healthy and Kargo's verification passes against the old pods.
   Neither proves anything yet.
#. Straight away, delete both pods together. They start on 26.8.2, and
   Keycloak's database lock serializes the migration. An eviction before this
   point would bring one pod up on 26.8.2 next to a 26.7.5 pod.
#. Once both pods are Ready, run the kcadm step below.
#. Restart the pods one at a time, so the startup config-cli runs that got 401
   on first boot run again. Then re-sync, so the PostSync Job reruns.
#. Check that ``tb-accounts-admin`` can reach the Admin API (the in-pod
   command after the kcadm block returns the realm, not 401) and that
   config-cli logged no 401. The startup scripts log a 401 and carry on, so a Ready pod
   proves nothing. Then check sign-in, MFA, sign-up, forgot-password, logout,
   and that ``/realms/tbpro/scim/v2/Users`` returns 404.
#. Re-run verification with ``kargo verify stage <env> --project tb-accounts``
   and wait for it to pass.
#. Revert ``OnDelete`` on ``env/<env>``, then turn that Stage's auto-promotion
   back on. Keep ``tb-stage`` held until its own window is done.

The kcadm step runs inside a ``keycloak-customer`` pod, because the public host
returns 403 for ``/admin`` and ``/realms/master``. Log in through ``admin-cli``
as a master admin user, which the upgrade gives the scope: the user in the
``keycloak-customer-admin`` secret, or a temporary one from
``kc.sh bootstrap-admin user`` (in a separate container with
``KC_CACHE=local`` and other ports) if that login fails. kcadm prompts for the
password.

.. code-block:: shell

   kubectl -n keycloak-customer exec -it keycloak-customer-0 -- bash
   cd /opt/keycloak/bin
   ./kcadm.sh config credentials --server http://localhost:8080 --realm master --user <admin>
   CID=$(./kcadm.sh get clients -r master -q clientId=tb-accounts-admin --fields id --format csv --noquotes)
   SID=$(./kcadm.sh get client-scopes -r master --fields id,name --format csv --noquotes | grep ',kc-admin-api$' | cut -d, -f1)
   ./kcadm.sh update "clients/$CID/default-client-scopes/$SID" -r master

To check it from the same pod, log in as ``tb-accounts-admin`` with its own
config file:

.. code-block:: shell

   ./kcadm.sh config credentials --config /tmp/sa.cfg --server http://localhost:8080 --realm master \
     --client tb-accounts-admin --secret "$KEYCLOAK_ADMIN_CLIENT_SECRET"
   ./kcadm.sh get realms/tbpro --config /tmp/sa.cfg --fields realm
   rm /tmp/sa.cfg

Don't set ``--spi-admin--audience-check-enabled=false`` instead: it turns off
the CVE-2026-19688 fix.

To roll back, promote the previous Freight. Under ``OnDelete`` the pods keep
running. That Freight also rolls back the Accounts image, so check for Django
migrations in between. Restore the live Neon branch from the restore point in
place, so the endpoint and PrivateLink stay the same. Then delete both pods
together and re-run verification. A 26.7.5 pod on a migrated database returns
500 on the login page, so reverting the image is not a rollback on its own.
