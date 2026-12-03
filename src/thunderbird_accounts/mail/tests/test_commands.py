import datetime
from io import StringIO
from unittest.mock import Mock, patch

from django.conf import settings
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test import TestCase, override_settings, skipUnlessDBFeature
from django.test.utils import CaptureQueriesContext

from thunderbird_accounts.authentication.exceptions import RoleMappingError
from thunderbird_accounts.authentication.models import User
from thunderbird_accounts.mail.exceptions import AccountNotFoundError, AccountSetError
from thunderbird_accounts.mail.management.commands.link_orphaned_stalwart_account import stalwart_id_forms
from thunderbird_accounts.mail.models import Account, Email
from thunderbird_accounts.mail.types.stalwart import Account as StalwartAccount
from thunderbird_accounts.subscription.models import Plan, Subscription

ROLE = settings.KEYCLOAK_MAIL_ACCESS_ROLE
ROLE_REPRESENTATION = {'id': 'role-uuid', 'name': ROLE}
SCOPE = settings.KEYCLOAK_PRE_PROVISIONING_SCOPE


@override_settings(OIDC_RP_CLIENT_ID='tb-accounts')
@patch('thunderbird_accounts.mail.management.commands.backfill_mail_access_role.KeycloakClient')
class BackfillMailAccessRoleCommandTests(TestCase):
    """Pins who is granted, who is reported as locked out, and the exemption check."""

    def setUp(self):
        domain = settings.PRIMARY_EMAIL_DOMAIN
        self.provisioned = User.objects.create(username=f'provisioned@{domain}', oidc_id='oidc-provisioned')
        Account.objects.create(name=self.provisioned.username, user=self.provisioned, stalwart_id='1')
        self.already_granted = User.objects.create(username=f'granted@{domain}', oidc_id='oidc-granted')
        Account.objects.create(name=self.already_granted.username, user=self.already_granted, stalwart_id='2')
        # Paying, but never linked to a Stalwart principal (with and without a local Account row).
        self.unlinked = User.objects.create(username=f'unlinked@{domain}', oidc_id='oidc-unlinked')
        Account.objects.create(name=self.unlinked.username, user=self.unlinked)
        Subscription.objects.create(user=self.unlinked, status=Subscription.StatusValues.ACTIVE)
        self.no_account = User.objects.create(username=f'noaccount@{domain}', oidc_id='oidc-noaccount')
        Subscription.objects.create(user=self.no_account, status=Subscription.StatusValues.ACTIVE)
        # Not reported: cancelled without a mailbox, and linked without a Keycloak identity.
        cancelled = User.objects.create(username=f'cancelled@{domain}', oidc_id='oidc-cancelled')
        Subscription.objects.create(user=cancelled, status=Subscription.StatusValues.CANCELED)
        legacy = User.objects.create(username=f'legacy@{domain}')
        Account.objects.create(name=legacy.username, user=legacy, stalwart_id='3')

    def _run(self, *args):
        out, err = StringIO(), StringIO()
        call_command('backfill_mail_access_role', *args, stdout=out, stderr=err)
        return out.getvalue(), err.getvalue()

    def _configure(self, keycloak_cls, granted=(), accounts_scopes=(SCOPE, 'profile')):
        keycloak = keycloak_cls.return_value
        keycloak.get_realm_role.return_value = ROLE_REPRESENTATION
        keycloak.get_client_default_scope_names.return_value = list(accounts_scopes)
        keycloak.get_realm_role_member_ids.return_value = set(granted)
        return keycloak

    def test_grants_linked_users_without_the_role(self, keycloak_cls):
        keycloak = self._configure(keycloak_cls, granted=('oidc-granted',))

        out, err = self._run()

        keycloak.grant_realm_role.assert_called_once_with('oidc-provisioned', ROLE, role=ROLE_REPRESENTATION)
        keycloak.get_client_default_scope_names.assert_called_once_with('tb-accounts')
        self.assertIn(f'granted {ROLE}: {self.provisioned.username}', out)
        self.assertIn(f'1 granted, 1 already had {ROLE}, 0 failed, 2 active subscribers', out)
        self.assertEqual(err, '')

    def test_dry_run_reads_but_never_grants(self, keycloak_cls):
        keycloak = self._configure(keycloak_cls)

        out, _ = self._run('--dry-run')

        keycloak.grant_realm_role.assert_not_called()
        self.assertIn(f'would grant {ROLE}: {self.provisioned.username}', out)
        for user in (self.unlinked, self.no_account):
            self.assertIn(f'active subscription without a linked mailbox: {user.username}', out)
        self.assertNotIn('cancelled@', out)
        self.assertNotIn('legacy@', out)
        self.assertIn('dry run: 2 granted, 0 already had', out)

    def test_failed_grant_fails_the_command(self, keycloak_cls):
        keycloak = self._configure(keycloak_cls)
        keycloak.grant_realm_role.side_effect = [RoleMappingError(error='boom', role_name=ROLE), None]

        with self.assertRaises(CommandError) as ctx:
            self._run()

        self.assertIn('1 role grant(s) failed', str(ctx.exception))
        self.assertEqual(keycloak.grant_realm_role.call_count, 2)

    def test_missing_accounts_exemption_blocks_the_real_run(self, keycloak_cls):
        keycloak = self._configure(keycloak_cls, accounts_scopes=('profile',))

        with self.assertRaises(CommandError) as ctx:
            self._run()
        self.assertIn('lock users out of accounts', str(ctx.exception))
        keycloak.grant_realm_role.assert_not_called()

        keycloak.get_realm_role.side_effect = RoleMappingError(error='Error<404>', role_name=ROLE)
        out, err = self._run('--dry-run')
        self.assertIn(f'lacks the {SCOPE} default scope', err)
        self.assertIn('Error<404>', err)
        self.assertIn(f'would grant {ROLE}: {self.provisioned.username}', out)


LINK_COMMAND = 'thunderbird_accounts.mail.management.commands.link_orphaned_stalwart_account'
PRIMARY = 'tm.test'
SECONDARY = 'tb.test'
USERNAME = f'orphan@{PRIMARY}'
ALIAS = f'orphan@{SECONDARY}'
QUOTA = 1234


def stalwart_principal(
    principal_id='fay', aliases=(), quota=None, email_address=USERNAME, permissions='Inherit', roles='User', **extra
):
    return StalwartAccount(
        id=principal_id,
        name='orphan',
        email_address=email_address,
        roles={'@type': roles},
        permissions={'@type': permissions},
        encryption_at_rest={'@type': 'Disabled'},
        aliases={
            str(index): {'enabled': enabled, 'name': address.split('@')[0], 'domainId': 'd', 'fullAddress': address}
            for index, (address, enabled) in enumerate(aliases)
        },
        quotas={'maxDiskQuota': quota},
        **{'@type': 'User', **extra},
    )


class StalwartIdFormsTests(TestCase):
    def test_decodes_jmap_ids_to_legacy_numbers(self):
        self.assertEqual(stalwart_id_forms('a'), {'a', '0'})
        self.assertEqual(stalwart_id_forms('b'), {'b', '1'})
        self.assertEqual(stalwart_id_forms('fay'), {'fay', '5144'})
        self.assertEqual(stalwart_id_forms('72'), {'72', '860'})


@override_settings(
    PRIMARY_EMAIL_DOMAIN=PRIMARY, ALLOWED_EMAIL_DOMAINS=[PRIMARY, SECONDARY], STALWART_ADMIN_API_USE_JMAP=True
)
@patch(f'{LINK_COMMAND}.KeycloakClient')
@patch(f'{LINK_COMMAND}.MailClient')
class LinkOrphanedStalwartAccountCommandTests(TestCase):
    """Pins the preconditions, the dry run, the writes and re-runs of link_orphaned_stalwart_account."""

    def setUp(self):
        self.plan = Plan.objects.create(name='Test Plan', mail_storage_bytes=QUOTA)
        self.user = User.objects.create(username=USERNAME, oidc_id='oidc-orphan', plan=self.plan)
        Subscription.objects.create(user=self.user, status=Subscription.StatusValues.ACTIVE)

    def _configure(self, mail_cls, keycloak_cls, principals=None, roles=None, kc_user=None):
        mail = mail_cls.return_value
        if principals is None:
            principals = [stalwart_principal(), stalwart_principal(aliases=[(ALIAS, True)], quota=QUOTA)]
        mail.get_account.side_effect = list(principals)
        keycloak = keycloak_cls.return_value
        keycloak.get_user.return_value = Mock(
            json=Mock(return_value=kc_user or {'enabled': True, 'username': USERNAME})
        )
        keycloak.get_realm_role.return_value = ROLE_REPRESENTATION
        role_answers = iter(roles if roles is not None else [[], [{'name': ROLE}]])
        keycloak.request.side_effect = lambda *args, **kwargs: Mock(json=Mock(return_value=next(role_answers)))
        return mail, keycloak

    def _run(self, *args, target=None):
        out, err = StringIO(), StringIO()
        error = None
        try:
            call_command(
                'link_orphaned_stalwart_account',
                '--target',
                target or f'{self.user.uuid}:fay',
                *args,
                stdout=out,
                stderr=err,
            )
        except CommandError as ex:
            error = str(ex)
        return out.getvalue(), err.getvalue(), error

    def _assert_refused(self, mail, keycloak, reason, *args):
        out, err, error = self._run('--apply', *args)
        self.assertIn(f'refused, nothing written: {reason}', err)
        self.assertEqual(error, '1 target(s) not completed.')
        mail.save_email_addresses.assert_not_called()
        mail.update_quota.assert_not_called()
        keycloak.grant_realm_role.assert_not_called()
        return out, err

    def test_dry_run_reports_and_changes_nothing(self, mail_cls, keycloak_cls):
        mail, keycloak = self._configure(mail_cls, keycloak_cls)

        out, err, error = self._run()

        self.assertIsNone(error)
        self.assertEqual(err, '')
        self.assertIn('principal fay created None used None bytes; quota None -> 1234', out)
        self.assertIn(f'would add alias(es) on {SECONDARY} to the principal', out)
        self.assertIn('would create the Account row and 2 Email row(s)', out)
        self.assertIn('would set the Stalwart quota', out)
        self.assertIn(f'would grant {ROLE}', out)
        self.assertIn('dry run, nothing written; 4 change(s) pending', out)
        self.assertNotIn('orphan', out + err)
        self.assertNotIn('oidc-orphan', out + err)
        self.assertFalse(Account.objects.exists())
        self.assertFalse(Email.objects.exists())
        self.assertEqual([c[0] for c in mail.method_calls], ['get_account'])
        for request in keycloak.request.call_args_list:
            self.assertEqual(request.args[1].name, 'GET')
        keycloak.grant_realm_role.assert_not_called()

    def test_apply_links_the_principal_and_grants_the_role(self, mail_cls, keycloak_cls):
        created_at = datetime.datetime(2026, 9, 15, 14, 44, tzinfo=datetime.UTC)
        mail, keycloak = self._configure(
            mail_cls,
            keycloak_cls,
            principals=[
                stalwart_principal(created_at=created_at),
                stalwart_principal(aliases=[(ALIAS, True)], quota=QUOTA),
            ],
        )

        out, err, error = self._run('--apply')

        self.assertIsNone(error, err)
        account = Account.objects.get(user=self.user)
        self.assertEqual(
            (account.name, account.stalwart_id, account.quota, account.active, account.stalwart_created_at),
            (USERNAME, 'fay', QUOTA, True, created_at),
        )
        self.assertEqual(Email.objects.get(address=USERNAME).type, Email.EmailType.PRIMARY.value)
        self.assertEqual(Email.objects.get(address=ALIAS).type, Email.EmailType.ALIAS.value)
        self.assertEqual(Email.objects.filter(account=account).count(), 2)
        mail.save_email_addresses.assert_called_once_with(USERNAME, [ALIAS])
        mail.update_quota.assert_called_once_with(USERNAME, QUOTA)
        keycloak.grant_realm_role.assert_called_once_with('oidc-orphan', ROLE, role=ROLE_REPRESENTATION)
        self.assertIn('done', out)
        self.assertNotIn('orphan', out + err)

    @skipUnlessDBFeature('has_select_for_update')
    def test_row_lock_has_no_outer_join(self, mail_cls, keycloak_cls):
        self._configure(mail_cls, keycloak_cls)

        with CaptureQueriesContext(connection) as queries:
            _, err, error = self._run('--apply')

        self.assertIsNone(error, err)
        locks = [query['sql'] for query in queries if 'FOR UPDATE' in query['sql']]
        self.assertEqual(len(locks), 1)
        self.assertNotIn('JOIN', locks[0])

    def test_rerun_after_success_changes_nothing(self, mail_cls, keycloak_cls):
        self._configure(mail_cls, keycloak_cls)
        self._run('--apply')
        done = stalwart_principal(aliases=[(ALIAS, True)], quota=QUOTA)
        mail_cls.return_value.reset_mock()
        keycloak_cls.return_value.reset_mock()
        mail, keycloak = self._configure(mail_cls, keycloak_cls, principals=[done], roles=[[{'name': ROLE}]])

        out, _, error = self._run('--apply')

        self.assertIsNone(error)
        self.assertIn('nothing to change', out)
        self.assertEqual(Account.objects.count(), 1)
        self.assertEqual(Email.objects.count(), 2)
        mail.save_email_addresses.assert_not_called()
        mail.update_quota.assert_not_called()
        keycloak.grant_realm_role.assert_not_called()

    def test_rerun_after_a_failed_quota_write_finishes_the_job(self, mail_cls, keycloak_cls):
        mail, _ = self._configure(mail_cls, keycloak_cls)
        mail.update_quota.side_effect = AccountSetError('boom', 'invalidPatch', 'rejected', [])
        out, err, error = self._run('--apply')
        self.assertIn("failed at Stalwart quota: AccountSetError (boom); written: ['aliases', 'rows']", err)
        self.assertEqual(error, '1 target(s) not completed.')

        mail_cls.return_value.reset_mock(side_effect=True)
        keycloak_cls.return_value.reset_mock()
        mail, keycloak = self._configure(
            mail_cls,
            keycloak_cls,
            principals=[
                stalwart_principal(aliases=[(ALIAS, True)]),
                stalwart_principal(aliases=[(ALIAS, True)], quota=QUOTA),
            ],
        )

        out, _, error = self._run('--apply')

        self.assertIsNone(error)
        mail.save_email_addresses.assert_not_called()
        mail.update_quota.assert_called_once_with(USERNAME, QUOTA)
        keycloak.grant_realm_role.assert_called_once()
        self.assertEqual(Email.objects.count(), 2)
        self.assertIn('done', out)

    def test_existing_account_without_email_rows_gets_them(self, mail_cls, keycloak_cls):
        Account.objects.create(name=USERNAME, user=self.user, stalwart_id='fay', quota=QUOTA)
        self._configure(mail_cls, keycloak_cls)

        out, _, error = self._run('--apply')

        self.assertIsNone(error)
        self.assertIn('done', out)
        self.assertEqual(Email.objects.get(address=USERNAME).type, Email.EmailType.PRIMARY.value)
        self.assertEqual(Email.objects.get(address=ALIAS).type, Email.EmailType.ALIAS.value)

    def test_unverified_stalwart_write_is_reported_incomplete(self, mail_cls, keycloak_cls):
        self._configure(mail_cls, keycloak_cls, principals=[stalwart_principal(), stalwart_principal()])

        _, err, error = self._run('--apply')

        self.assertIn('incomplete: aliases are missing on the principal after the write', err)
        self.assertEqual(error, '1 target(s) not completed.')

    def test_role_still_missing_is_reported_incomplete(self, mail_cls, keycloak_cls):
        self._configure(mail_cls, keycloak_cls, roles=[[], []])

        _, err, _ = self._run('--apply')

        self.assertIn(f'incomplete: {ROLE} is missing after the grant', err)

    def test_unexpected_errors_name_the_step_without_personal_data(self, mail_cls, keycloak_cls):
        mail, _ = self._configure(mail_cls, keycloak_cls)
        mail.save_email_addresses.side_effect = RuntimeError(USERNAME)

        _, err, _ = self._run('--apply')

        self.assertIn('failed at add aliases: RuntimeError; written: nothing', err)
        self.assertNotIn('orphan', err)
        self.assertFalse(Account.objects.exists())

    def test_refuses_a_different_principal_id(self, mail_cls, keycloak_cls):
        mail, keycloak = self._configure(mail_cls, keycloak_cls, principals=[stalwart_principal(principal_id='faz')])
        self._assert_refused(mail, keycloak, 'Stalwart principal id differs from the expected id')

    def test_refuses_a_missing_principal(self, mail_cls, keycloak_cls):
        mail, keycloak = self._configure(mail_cls, keycloak_cls)
        mail.get_account.side_effect = AccountNotFoundError(USERNAME)
        self._assert_refused(mail, keycloak, 'no Stalwart principal for this username')

    def test_refuses_a_mismatched_principal_address(self, mail_cls, keycloak_cls):
        principal = stalwart_principal(email_address=f'someone@{PRIMARY}')
        mail, keycloak = self._configure(mail_cls, keycloak_cls, principals=[principal])
        self._assert_refused(mail, keycloak, 'Stalwart principal address does not match the username')

    def test_refuses_privileged_or_suspended_principals(self, mail_cls, keycloak_cls):
        for principal, reason in (
            (stalwart_principal(roles='Admin'), 'Stalwart principal is not a plain user'),
            (stalwart_principal(permissions='Merge'), 'Stalwart principal permissions are not Inherit'),
            (
                stalwart_principal(credentials={'0': {'@type': 'AppPassword', 'secret': '****'}}),
                'Stalwart principal has stored credentials',
            ),
            (
                stalwart_principal(aliases=[(f'other@{SECONDARY}', True)]),
                'Stalwart principal has 1 unexpected alias(es)',
            ),
            (stalwart_principal(aliases=[(ALIAS, False)]), 'Stalwart principal has a disabled alias'),
        ):
            with self.subTest(reason=reason):
                mail, keycloak = self._configure(mail_cls, keycloak_cls, principals=[principal])
                self._assert_refused(mail, keycloak, reason)

    def test_refuses_a_principal_linked_to_another_user(self, mail_cls, keycloak_cls):
        other = User.objects.create(username=f'other@{PRIMARY}', oidc_id='oidc-other')
        Account.objects.create(name=other.username, user=other, stalwart_id='5144')
        mail, keycloak = self._configure(mail_cls, keycloak_cls)
        self._assert_refused(mail, keycloak, 'principal is linked to another user')
        self.assertFalse(Account.objects.filter(user=self.user).exists())

    def test_refuses_an_address_owned_by_another_account(self, mail_cls, keycloak_cls):
        other = User.objects.create(username=f'other@{PRIMARY}', oidc_id='oidc-other')
        other_account = Account.objects.create(name=other.username, user=other, stalwart_id='b')
        Email.objects.create(address=ALIAS.upper(), account=other_account, type=Email.EmailType.ALIAS.value)
        mail, keycloak = self._configure(mail_cls, keycloak_cls)
        self._assert_refused(mail, keycloak, 'an address belongs to another Account')
        self.assertEqual(Email.objects.get(address=ALIAS.upper()).account, other_account)

    def test_refuses_an_own_account_linked_elsewhere(self, mail_cls, keycloak_cls):
        Account.objects.create(name=USERNAME, user=self.user, stalwart_id='5144')
        mail, keycloak = self._configure(mail_cls, keycloak_cls)
        self._assert_refused(mail, keycloak, 'user has an Account row not linked to this principal')

    def test_refuses_users_that_are_not_paying_or_well_formed(self, mail_cls, keycloak_cls):
        cases = (
            ({'is_active': False}, 'user is not active with an entitled subscription and a plan'),
            ({'plan': None}, 'user is not active with an entitled subscription and a plan'),
            ({'oidc_id': None}, 'user has no Keycloak id'),
            ({'username': f'Orphan@{PRIMARY}'}, 'username is not lowercase on the primary mail domain'),
            ({'username': f'orphan@{SECONDARY}'}, 'username is not lowercase on the primary mail domain'),
        )
        for changes, reason in cases:
            with self.subTest(changes=changes):
                User.objects.filter(pk=self.user.pk).update(
                    is_active=True, plan=self.plan, oidc_id='oidc-orphan', username=USERNAME
                )
                User.objects.filter(pk=self.user.pk).update(**changes)
                mail, keycloak = self._configure(mail_cls, keycloak_cls)
                self._assert_refused(mail, keycloak, reason)
                mail.get_account.assert_not_called()

    def test_refuses_without_an_entitled_subscription_or_quota(self, mail_cls, keycloak_cls):
        self.user.subscription_set.update(status=Subscription.StatusValues.CANCELED)
        mail, keycloak = self._configure(mail_cls, keycloak_cls)
        self._assert_refused(mail, keycloak, 'user is not active with an entitled subscription and a plan')

        self.user.subscription_set.update(status=Subscription.StatusValues.ACTIVE)
        Plan.objects.filter(pk=self.plan.pk).update(mail_storage_bytes=None)
        mail, keycloak = self._configure(mail_cls, keycloak_cls)
        self._assert_refused(mail, keycloak, 'plan has no mail storage quota')

    def test_refuses_mismatched_or_disabled_keycloak_users(self, mail_cls, keycloak_cls):
        for kc_user in ({'enabled': False, 'username': USERNAME}, {'enabled': True, 'username': 'someone'}):
            with self.subTest(kc_user=kc_user):
                mail, keycloak = self._configure(mail_cls, keycloak_cls, kc_user=kc_user)
                self._assert_refused(mail, keycloak, 'Keycloak user is disabled or its username does not match')

    def test_refuses_a_missing_realm_role(self, mail_cls, keycloak_cls):
        mail, keycloak = self._configure(mail_cls, keycloak_cls)
        keycloak.get_realm_role.side_effect = RoleMappingError(error='Error<404>', role_name=ROLE)
        self._assert_refused(mail, keycloak, f'realm role {ROLE} lookup failed')

    def test_account_created_concurrently_is_not_overwritten(self, mail_cls, keycloak_cls):
        mail, keycloak = self._configure(mail_cls, keycloak_cls)
        other = User.objects.create(username=f'other@{PRIMARY}', oidc_id='oidc-other')

        def race(*args):
            Account.objects.create(name=other.username, user=other, stalwart_id='fay')

        mail.save_email_addresses.side_effect = race

        _, err, error = self._run('--apply')

        self.assertIn("incomplete: principal is linked to another user; written: ['aliases']", err)
        self.assertFalse(Account.objects.filter(user=self.user).exists())
        self.assertFalse(Email.objects.exists())
        keycloak.grant_realm_role.assert_not_called()

    def test_target_format_is_validated(self, mail_cls, keycloak_cls):
        for target in (f'{self.user.uuid}', f'{self.user.uuid}:FAY', 'not-a-uuid:fay'):
            with self.subTest(target=target), self.assertRaises(CommandError):
                call_command('link_orphaned_stalwart_account', '--target', target, stdout=StringIO(), stderr=StringIO())
