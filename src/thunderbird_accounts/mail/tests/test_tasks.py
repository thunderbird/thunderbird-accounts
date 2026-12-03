from unittest.mock import patch, Mock, call

import requests
from celery.exceptions import Retry
from django.conf import settings
from django.core import mail
from django.core.cache import cache
from django.test import TestCase, override_settings

from thunderbird_accounts.authentication.exceptions import RoleMappingError
from thunderbird_accounts.authentication.models import User
from thunderbird_accounts.celery.exceptions import RetryableExternalServiceError, TaskFailed
from thunderbird_accounts.mail import tasks
from thunderbird_accounts.mail.domain_verification import acquire_verification_lock
from thunderbird_accounts.mail.exceptions import AccountNotFoundError, HostedDkimDeleteRetry, HostedDkimPublishRetry
from thunderbird_accounts.mail.models import Account, Domain, Email
from thunderbird_accounts.core.tests.utils import build_mail_get_account, build_stalwart_account
from thunderbird_accounts.mail.types import stalwart


class TaskTestCase(TestCase):
    celery_task_always_eager_setting: bool = False

    def setUp(self):
        super().setUp()

        self.celery_task_always_eager_setting = settings.CELERY_TASK_ALWAYS_EAGER

        # Make sure tasks run in sync
        settings.CELERY_TASK_ALWAYS_EAGER = True

    def tearDown(self):
        super().tearDown()

        settings.CELERY_TASK_ALWAYS_EAGER = self.celery_task_always_eager_setting


class UpdateQuotaOnStalwartAccountTestCase(TaskTestCase):
    def test_success(self):
        with patch('thunderbird_accounts.mail.tasks.MailClient', Mock()) as mail_client_mock:
            instance_mock = Mock()
            mail_client_mock.return_value = instance_mock

            results = tasks.update_quota_on_stalwart_account.run(
                username=f'test_user@{settings.PRIMARY_EMAIL_DOMAIN}', quota=settings.ONE_GIGABYTE_IN_BYTES
            )

            mail_client_mock.assert_called_once()
            instance_mock.update_quota.assert_called_once()

            self.assertEqual(results['task_status'], 'success')

    def test_with_none(self):
        """Passing None (the db default for quota in our schema) should actually pass 0 to stalwart.
        This is the same as unlimited / no quota in stalwart."""
        with patch('thunderbird_accounts.mail.tasks.MailClient', Mock()) as mail_client_mock:
            instance_mock = Mock()
            mail_client_mock.return_value = instance_mock

            results = tasks.update_quota_on_stalwart_account.run(
                username=f'test_user@{settings.PRIMARY_EMAIL_DOMAIN}', quota=None
            )

            mail_client_mock.assert_called_once()
            instance_mock.update_quota.assert_called_once()

            self.assertEqual(results['task_status'], 'success')
            self.assertEqual(results['quota'], 0)

    @patch('thunderbird_accounts.mail.tasks.MailClient')
    def test_retries_connection_errors(self, mail_client_mock):
        mail_client_mock.return_value.update_quota.side_effect = requests.ConnectionError('stalwart unavailable')

        with patch.object(tasks.update_quota_on_stalwart_account, 'retry', side_effect=Retry()) as retry:
            with self.assertRaises(Retry):
                tasks.update_quota_on_stalwart_account.run(
                    username=f'test_user@{settings.PRIMARY_EMAIL_DOMAIN}',
                    quota=settings.ONE_GIGABYTE_IN_BYTES,
                )

        self.assertIsInstance(retry.call_args.kwargs['exc'], RetryableExternalServiceError)


class PublishHostedDkimDNSRecordsTestCase(TaskTestCase):
    @override_settings(
        HOSTED_DKIM_CLOUDFLARE_ENABLED=False,
        HOSTED_DKIM_DOMAIN='dkim.example.net',
        HOSTED_DKIM_SELECTORS=['tm1', 'tm2', 'tm3'],
    )
    @patch('thunderbird_accounts.mail.tasks.CloudflareDNSClient')
    @patch('thunderbird_accounts.mail.tasks.MailClient')
    def test_logs_records_when_cloudflare_publication_disabled(self, mail_client_mock, cloudflare_client_mock):
        dkim_records = [
            {'type': 'TXT', 'name': 'tm1._domainkey.example.com.', 'content': 'v=DKIM1; p=rsa'},
            {'type': 'TXT', 'name': 'tm2._domainkey.example.com.', 'content': 'v=DKIM1; p=ed25519'},
        ]
        mail_client_mock.return_value.get_dkim_dns_records.return_value = dkim_records

        with self.assertLogs(level='INFO') as logs:
            results = tasks.publish_hosted_dkim_dns_records.run(domain_name='example.com')

        self.assertEqual(results['task_status'], 'success')
        self.assertTrue(results['skipped'])
        self.assertEqual(
            [
                {'type': 'TXT', 'name': 'tm1.example.com.dkim.example.net', 'content': 'v=DKIM1; p=rsa'},
                {'type': 'TXT', 'name': 'tm2.example.com.dkim.example.net', 'content': 'v=DKIM1; p=ed25519'},
            ],
            results['records'],
        )
        cloudflare_client_mock.assert_not_called()
        self.assertIn(
            'HOSTED_DKIM_CLOUDFLARE_ENABLED=false: skipping DNS update to set '
            '"TXT tm1.example.com.dkim.example.net v=DKIM1; p=rsa"',
            logs.output[0],
        )
        self.assertIn(
            'HOSTED_DKIM_CLOUDFLARE_ENABLED=false: skipping DNS update to set '
            '"TXT tm2.example.com.dkim.example.net v=DKIM1; p=ed25519"',
            logs.output[1],
        )

    @override_settings(
        HOSTED_DKIM_CLOUDFLARE_ENABLED=True,
        HOSTED_DKIM_CLOUDFLARE_ZONE_ID='zone-id',
        HOSTED_DKIM_CLOUDFLARE_API_TOKEN='secret',
        HOSTED_DKIM_DOMAIN='dkim.example.net',
        HOSTED_DKIM_SELECTORS=['tm1', 'tm2', 'tm3'],
    )
    @patch('thunderbird_accounts.mail.tasks.CloudflareDNSClient')
    @patch('thunderbird_accounts.mail.tasks.MailClient')
    def test_publishes_stalwart_dkim_records_to_hosted_domain(self, mail_client_mock, cloudflare_client_mock):
        dkim_records = [
            {'type': 'TXT', 'name': 'tm1._domainkey.example.com.', 'content': 'v=DKIM1; p=rsa'},
            {'type': 'TXT', 'name': 'tm2._domainkey.example.com.', 'content': 'v=DKIM1; p=ed25519'},
        ]
        hosted_records = [
            {'type': 'TXT', 'name': 'tm1.example.com.dkim.example.net', 'content': 'v=DKIM1; p=rsa'},
            {'type': 'TXT', 'name': 'tm2.example.com.dkim.example.net', 'content': 'v=DKIM1; p=ed25519'},
        ]
        mail_client_mock.return_value.get_dkim_dns_records.return_value = dkim_records

        results = tasks.publish_hosted_dkim_dns_records.run(domain_name='example.com')

        mail_client_mock.return_value.get_dkim_dns_records.assert_called_once_with('example.com')
        cloudflare_client_mock.return_value.upsert_txt_record.assert_has_calls(
            [
                call('tm1.example.com.dkim.example.net', 'v=DKIM1; p=rsa'),
                call('tm2.example.com.dkim.example.net', 'v=DKIM1; p=ed25519'),
            ]
        )
        published_names = [
            args[0] for args, _kwargs in cloudflare_client_mock.return_value.upsert_txt_record.call_args_list
        ]
        self.assertNotIn('tm1._domainkey.example.com.', published_names)
        self.assertFalse(any('._domainkey.' in name for name in published_names))
        self.assertEqual(results['task_status'], 'success')
        self.assertFalse(results['skipped'])
        self.assertEqual(hosted_records, results['records'])

    @override_settings(HOSTED_DKIM_CLOUDFLARE_ENABLED=False)
    @patch('thunderbird_accounts.mail.tasks.sentry_sdk.set_context')
    @patch('thunderbird_accounts.mail.tasks.MailClient')
    def test_retries_with_context_when_stalwart_fetch_fails(self, mail_client_mock, set_sentry_context_mock):
        mail_client_mock.return_value.get_dkim_dns_records.side_effect = RuntimeError('Stalwart unavailable')

        with self.assertRaises(HostedDkimPublishRetry) as cm:
            tasks.publish_hosted_dkim_dns_records.run(domain_name='example.com')

        self.assertEqual('example.com', cm.exception.domain)
        self.assertEqual('fetch_stalwart_dkim_dns_records', cm.exception.phase)
        self.assertEqual('Stalwart unavailable', cm.exception.reason)
        self.assertEqual('example.com', cm.exception.context['domain'])
        self.assertEqual('fetch_stalwart_dkim_dns_records', cm.exception.context['phase'])
        self.assertEqual('RuntimeError', cm.exception.context['error_type'])
        set_sentry_context_mock.assert_called_once_with('hosted_dkim_publish_retry', cm.exception.context)


class DeleteHostedDkimDNSRecordsTestCase(TaskTestCase):
    @override_settings(
        HOSTED_DKIM_CLOUDFLARE_ENABLED=False,
        HOSTED_DKIM_DOMAIN='dkim.example.net',
        HOSTED_DKIM_SELECTORS=['tm1', 'tm2', 'tm3'],
    )
    @patch('thunderbird_accounts.mail.tasks.CloudflareDNSClient')
    def test_logs_records_when_cloudflare_deletion_disabled(self, cloudflare_client_mock):
        with self.assertLogs(level='INFO') as logs:
            results = tasks.delete_hosted_dkim_dns_records.run(domain_name='example.com')

        self.assertEqual(results['task_status'], 'success')
        self.assertTrue(results['skipped'])
        self.assertEqual(
            [
                {'type': 'TXT', 'name': 'tm1.example.com.dkim.example.net'},
                {'type': 'TXT', 'name': 'tm2.example.com.dkim.example.net'},
                {'type': 'TXT', 'name': 'tm3.example.com.dkim.example.net'},
            ],
            results['records'],
        )
        cloudflare_client_mock.assert_not_called()
        self.assertIn(
            '[delete_hosted_dkim_dns_records] '
            'HOSTED_DKIM_CLOUDFLARE_ENABLED=false: skipping DNS delete for '
            '"TXT tm1.example.com.dkim.example.net"',
            logs.output[0],
        )
        self.assertIn(
            '[delete_hosted_dkim_dns_records] '
            'HOSTED_DKIM_CLOUDFLARE_ENABLED=false: skipping DNS delete for '
            '"TXT tm2.example.com.dkim.example.net"',
            logs.output[1],
        )
        self.assertIn(
            '[delete_hosted_dkim_dns_records] '
            'HOSTED_DKIM_CLOUDFLARE_ENABLED=false: skipping DNS delete for '
            '"TXT tm3.example.com.dkim.example.net"',
            logs.output[2],
        )

    @override_settings(
        HOSTED_DKIM_CLOUDFLARE_ENABLED=True,
        HOSTED_DKIM_CLOUDFLARE_ZONE_ID='zone-id',
        HOSTED_DKIM_CLOUDFLARE_API_TOKEN='secret',
        HOSTED_DKIM_DOMAIN='dkim.example.net',
        HOSTED_DKIM_SELECTORS=['tm1', 'tm2', 'tm3'],
    )
    @patch('thunderbird_accounts.mail.tasks.CloudflareDNSClient')
    def test_deletes_hosted_dkim_records_from_cloudflare(self, cloudflare_client_mock):
        cloudflare_client_mock.return_value.delete_txt_records.side_effect = [['record-1'], ['record-2'], []]

        results = tasks.delete_hosted_dkim_dns_records.run(domain_name='example.com')

        cloudflare_client_mock.return_value.delete_txt_records.assert_has_calls(
            [
                call('tm1.example.com.dkim.example.net'),
                call('tm2.example.com.dkim.example.net'),
                call('tm3.example.com.dkim.example.net'),
            ]
        )
        self.assertEqual(results['task_status'], 'success')
        self.assertFalse(results['skipped'])
        self.assertEqual(
            [
                {
                    'type': 'TXT',
                    'name': 'tm1.example.com.dkim.example.net',
                    'deleted_record_ids': ['record-1'],
                },
                {
                    'type': 'TXT',
                    'name': 'tm2.example.com.dkim.example.net',
                    'deleted_record_ids': ['record-2'],
                },
                {
                    'type': 'TXT',
                    'name': 'tm3.example.com.dkim.example.net',
                    'deleted_record_ids': [],
                },
            ],
            results['records'],
        )

    @override_settings(
        HOSTED_DKIM_CLOUDFLARE_ENABLED=True,
        HOSTED_DKIM_CLOUDFLARE_ZONE_ID='zone-id',
        HOSTED_DKIM_CLOUDFLARE_API_TOKEN='secret',
        HOSTED_DKIM_DOMAIN='dkim.example.net',
        HOSTED_DKIM_SELECTORS=['tm1'],
    )
    @patch('thunderbird_accounts.mail.tasks.sentry_sdk.set_context')
    @patch('thunderbird_accounts.mail.tasks.CloudflareDNSClient')
    def test_retries_with_context_when_cloudflare_delete_fails(self, cloudflare_client_mock, set_sentry_context_mock):
        cloudflare_client_mock.return_value.delete_txt_records.side_effect = RuntimeError('Cloudflare unavailable')

        with self.assertRaises(HostedDkimDeleteRetry) as cm:
            tasks.delete_hosted_dkim_dns_records.run(domain_name='example.com')

        self.assertEqual('example.com', cm.exception.domain)
        self.assertEqual('delete_cloudflare_txt_records', cm.exception.phase)
        self.assertEqual('Cloudflare unavailable', cm.exception.reason)
        self.assertEqual('example.com', cm.exception.context['domain'])
        self.assertEqual('delete_cloudflare_txt_records', cm.exception.context['phase'])
        self.assertEqual('RuntimeError', cm.exception.context['error_type'])
        set_sentry_context_mock.assert_called_once_with('hosted_dkim_delete_retry', cm.exception.context)


@override_settings(USE_MAILCHIMP=False)
class GrantMailAccessRoleTestCase(TaskTestCase):
    """Pins the Keycloak role grant that opens the gated browser flow for a provisioned user."""

    def _role_mapping_error(self, cause: requests.RequestException) -> RoleMappingError:
        error = RoleMappingError(error='boom', role_name=settings.KEYCLOAK_MAIL_ACCESS_ROLE, oidc_id='1234')
        error.__cause__ = cause
        return error

    @patch('thunderbird_accounts.authentication.clients.KeycloakClient')
    def test_grants_configured_role(self, keycloak_client_mock):
        results = tasks.grant_mail_access_role.run(oidc_id='1234')

        keycloak_client_mock.return_value.grant_realm_role.assert_called_once_with(
            '1234', settings.KEYCLOAK_MAIL_ACCESS_ROLE
        )
        self.assertEqual(results['task_status'], 'success')

    @patch('thunderbird_accounts.authentication.clients.KeycloakClient')
    def test_fails_on_permanent_keycloak_error(self, keycloak_client_mock):
        response = requests.Response()
        response.status_code = 404
        keycloak_client_mock.return_value.grant_realm_role.side_effect = self._role_mapping_error(
            requests.HTTPError(response=response)
        )

        with self.assertRaises(TaskFailed) as ex:
            tasks.grant_mail_access_role.run(oidc_id='1234')

        self.assertEqual(ex.exception.other['oidc_id'], '1234')
        self.assertEqual(ex.exception.other['role_name'], settings.KEYCLOAK_MAIL_ACCESS_ROLE)

    @patch('thunderbird_accounts.authentication.clients.KeycloakClient')
    def test_retries_transient_keycloak_error(self, keycloak_client_mock):
        keycloak_client_mock.return_value.grant_realm_role.side_effect = self._role_mapping_error(
            requests.ConnectionError('keycloak unavailable')
        )

        with patch.object(tasks.grant_mail_access_role, 'retry', side_effect=Retry()) as retry:
            with self.assertRaises(Retry):
                tasks.grant_mail_access_role.run(oidc_id='1234')

        self.assertIsInstance(retry.call_args.kwargs['exc'], RetryableExternalServiceError)


@patch.object(tasks.grant_mail_access_role, 'delay')
class CreateStalwartAccountTestCase(TaskTestCase):
    def _aliases(self, *addresses):
        return {
            str(i): stalwart.EmailAlias(enabled=True, name=a.split('@')[0], domain_id='d', full_address=a)
            for i, a in enumerate(addresses)
        }

    def test_success(self, grant_role_mock):
        with patch('thunderbird_accounts.mail.tasks.MailClient', Mock()) as mail_client_mock:
            mock_stalwart_pkid = 1

            # Username is the app password login, and email is the primary email address
            username_and_email = f'test_user@{settings.PRIMARY_EMAIL_DOMAIN}'
            email_alias = f'test_user@{settings.ALLOWED_EMAIL_DOMAINS[1]}'
            oidc_id = '1234'
            quota = settings.ONE_GIGABYTE_IN_BYTES * 100

            instance_mock = Mock()
            instance_mock.create_account.return_value = mock_stalwart_pkid
            instance_mock.get_account.side_effect = AccountNotFoundError(username_and_email)
            mail_client_mock.return_value = instance_mock

            user = User.objects.create(oidc_id=oidc_id, username=username_and_email, email=username_and_email)

            def assert_mailbox_linked(*args, **kwargs):
                """The role unlocks mail clients, so the Stalwart link must exist before it is queued."""
                account = Account.objects.get(name=username_and_email)
                self.assertEqual(str(mock_stalwart_pkid), account.stalwart_id)
                self.assertTrue(Email.objects.filter(address=username_and_email, account=account).exists())

            grant_role_mock.side_effect = assert_mailbox_linked

            # Run sync so can look at the task results
            task_results = tasks.create_stalwart_account.run(
                oidc_id=oidc_id, username=username_and_email, email=username_and_email, quota=quota
            )

            self.assertEqual(
                'success', task_results.get('task_status'), msg=f'Failed due to {task_results.get("reason")}'
            )

            mail_client_mock.assert_called_once()

            instance_mock.get_account.assert_called_with(username_and_email)
            instance_mock.save_email_addresses.assert_not_called()
            instance_mock.delete_email_addresses.assert_not_called()

            instance_mock.create_account.assert_called_once_with(
                [username_and_email, email_alias], username_and_email, None, None, quota
            )

            self.assertEqual(user.uuid, task_results.get('user_uuid'))
            self.assertEqual(oidc_id, task_results.get('oidc_id'))
            self.assertEqual(mock_stalwart_pkid, task_results.get('stalwart_pkid'))

            grant_role_mock.assert_called_once_with(oidc_id)

    def test_no_grant_when_stalwart_creation_fails(self, grant_role_mock):
        with patch('thunderbird_accounts.mail.tasks.MailClient', Mock()) as mail_client_mock:
            username_and_email = f'test_user@{settings.PRIMARY_EMAIL_DOMAIN}'
            oidc_id = '1234'

            instance_mock = Mock()
            instance_mock.get_account.side_effect = AccountNotFoundError(username_and_email)
            instance_mock.create_account.side_effect = RuntimeError('stalwart rejected the principal')
            mail_client_mock.return_value = instance_mock
            User.objects.create(oidc_id=oidc_id, username=username_and_email, email=username_and_email)

            with self.assertRaises(RuntimeError):
                tasks.create_stalwart_account.run(
                    oidc_id=oidc_id, username=username_and_email, email=username_and_email
                )

            grant_role_mock.assert_not_called()
            self.assertFalse(Account.objects.filter(name=username_and_email).exists())

    def test_success_with_existing_account_and_email(self, grant_role_mock):
        """
        In case they have the reference to the stalwart account, but no actual data on stalwart's end,
        we need to make sure the stalwart account was created correctly,
        and the account and emails weren't modified outside of expectations.
        """
        with patch('thunderbird_accounts.mail.tasks.MailClient', Mock()) as mail_client_mock:
            mock_stalwart_pkid = 1

            # Username is the app password login, and email is the primary email address
            username_and_email = f'test_user@{settings.PRIMARY_EMAIL_DOMAIN}'
            email_alias = f'test_user@{settings.ALLOWED_EMAIL_DOMAINS[1]}'
            oidc_id = '1234'
            quota = settings.ONE_GIGABYTE_IN_BYTES * 100

            instance_mock = Mock()
            instance_mock.create_account.return_value = mock_stalwart_pkid
            instance_mock.get_account.side_effect = AccountNotFoundError(username_and_email)
            mail_client_mock.return_value = instance_mock

            user = User.objects.create(oidc_id=oidc_id, username=username_and_email, email=username_and_email)
            account = Account.objects.create(name=user.username, active=True, quota=0, user=user, stalwart_id=None)
            email = Email.objects.create(address=user.username, type=Email.EmailType.PRIMARY.value, account=account)
            alias = Email.objects.create(address=email_alias, type=Email.EmailType.ALIAS.value, account=account)

            self.assertEqual(None, account.stalwart_id)
            self.assertEqual(None, account.stalwart_updated_at)
            self.assertEqual(None, account.stalwart_created_at)

            # Run sync so can look at the task results
            task_results = tasks.create_stalwart_account.run(
                oidc_id=oidc_id, username=username_and_email, email=username_and_email, quota=quota
            )

            self.assertEqual(
                'success', task_results.get('task_status'), msg=f'Failed due to {task_results.get("reason")}'
            )

            mail_client_mock.assert_called()

            instance_mock.get_account.assert_called_with(username_and_email)
            instance_mock.save_email_addresses.assert_not_called()
            instance_mock.delete_email_addresses.assert_not_called()

            instance_mock.create_account.assert_called_once_with(
                [username_and_email, email_alias], username_and_email, None, None, quota
            )

            self.assertEqual(user.uuid, task_results.get('user_uuid'))
            self.assertEqual(oidc_id, task_results.get('oidc_id'))
            self.assertEqual(mock_stalwart_pkid, task_results.get('stalwart_pkid'))

            account.refresh_from_db()
            email.refresh_from_db()
            alias.refresh_from_db()

            # Account.stalwart_id is a string, in case stalwart gets weird with their ids later
            self.assertEqual(str(mock_stalwart_pkid), account.stalwart_id)
            self.assertIsNotNone(account.stalwart_updated_at)
            self.assertIsNotNone(account.stalwart_created_at)

            self.assertEqual(Email.EmailType.PRIMARY.value, email.type)
            self.assertEqual(Email.EmailType.ALIAS.value, alias.type)

            grant_role_mock.assert_called_once_with(oidc_id)

    def test_fail_if_account_already_exists_on_stalwart(self, grant_role_mock):
        with patch('thunderbird_accounts.mail.tasks.MailClient', Mock()) as mail_client_mock:
            mock_stalwart_pkid = 1

            # Username is the app password login, and email is the primary email address
            username_and_email = f'test_user@{settings.PRIMARY_EMAIL_DOMAIN}'
            oidc_id = '1234'
            quota = settings.ONE_GIGABYTE_IN_BYTES * 100

            instance_mock = Mock()
            instance_mock.get_account.return_value = build_mail_get_account().json().get('data')
            instance_mock.create_account.return_value = mock_stalwart_pkid
            instance_mock.create_account.side_effect = AccountNotFoundError(username_and_email)
            mail_client_mock.return_value = instance_mock

            user = User.objects.create(oidc_id=oidc_id, username=username_and_email, email=username_and_email)

            # Run sync so can look at the task results
            with self.assertRaises(TaskFailed) as ex:
                tasks.create_stalwart_account.run(
                    oidc_id=oidc_id, username=username_and_email, email=username_and_email, quota=quota
                )
            task_results = ex.exception.other

            mail_client_mock.assert_called_once()
            instance_mock.get_account.assert_called_with(username_and_email)
            instance_mock.save_email_addresses.assert_not_called()
            instance_mock.delete_email_addresses.assert_not_called()

            self.assertEqual(user.uuid, task_results.get('user_uuid'))
            self.assertEqual(oidc_id, task_results.get('oidc_id'))
            self.assertEqual(mock_stalwart_pkid, task_results.get('stalwart_pkid'))

            grant_role_mock.assert_not_called()

    @override_settings(USE_MAILCHIMP=True)
    @patch('thunderbird_accounts.subscription.tasks.add_subscriber_to_mailchimp_list.delay')
    def test_second_run_for_same_user_is_a_no_op(self, mailchimp_mock, grant_role_mock):
        with patch('thunderbird_accounts.mail.tasks.MailClient', Mock()) as mail_client_mock:
            mock_stalwart_pkid = 'ipy'
            username_and_email = f'test_user@{settings.PRIMARY_EMAIL_DOMAIN}'
            oidc_id = '1234'

            instance_mock = Mock()
            instance_mock.create_account.return_value = mock_stalwart_pkid
            instance_mock.get_account.side_effect = [
                AccountNotFoundError(username_and_email),
                build_stalwart_account(account_id=mock_stalwart_pkid, email_address=username_and_email),
            ]
            mail_client_mock.return_value = instance_mock
            user = User.objects.create(oidc_id=oidc_id, username=username_and_email, email=username_and_email)

            first = tasks.create_stalwart_account.run(
                oidc_id=oidc_id, username=username_and_email, email=username_and_email
            )
            account = Account.objects.get(user=user)
            stalwart_updated_at = account.stalwart_updated_at
            email_count = Email.objects.filter(account=account).count()

            second = tasks.create_stalwart_account.run(
                oidc_id=oidc_id, username=username_and_email, email=username_and_email
            )

            self.assertEqual('success', first['task_status'])
            self.assertFalse(first['skipped'])
            self.assertEqual('success', second['task_status'])
            self.assertTrue(second['skipped'])
            self.assertFalse(second['repaired'])
            self.assertEqual(mock_stalwart_pkid, second['stalwart_pkid'])
            self.assertEqual(user.uuid, second['user_uuid'])
            self.assertEqual(oidc_id, second['oidc_id'])

            instance_mock.create_account.assert_called_once()
            self.assertEqual([call(oidc_id), call(oidc_id)], grant_role_mock.call_args_list)
            mailchimp_mock.assert_called_once_with(str(user.uuid))
            self.assertEqual(1, Account.objects.filter(user=user).count())
            self.assertEqual(email_count, Email.objects.filter(account=account).count())
            account.refresh_from_db()
            self.assertEqual(mock_stalwart_pkid, account.stalwart_id)
            self.assertEqual(stalwart_updated_at, account.stalwart_updated_at)

    @override_settings(USE_MAILCHIMP=True)
    @patch('thunderbird_accounts.subscription.tasks.add_subscriber_to_mailchimp_list.delay')
    def test_skipped_run_repairs_a_partial_run(self, mailchimp_mock, grant_role_mock):
        with patch('thunderbird_accounts.mail.tasks.MailClient', Mock()) as mail_client_mock:
            username = f'test_user@{settings.PRIMARY_EMAIL_DOMAIN}'
            email_alias = f'test_user@{settings.ALLOWED_EMAIL_DOMAINS[1]}'
            oidc_id = '1234'
            instance_mock = Mock()
            instance_mock.get_account.return_value = build_stalwart_account(
                account_id='linked-id', email_address=username, aliases=self._aliases(email_alias)
            )
            mail_client_mock.return_value = instance_mock
            user = User.objects.create(oidc_id=oidc_id, username=username, email=username)
            account = Account.objects.create(name=username, active=True, quota=0, user=user, stalwart_id='linked-id')

            results = tasks.create_stalwart_account.run(oidc_id=oidc_id, username=username, email=username)

            self.assertTrue(results['skipped'])
            self.assertTrue(results['repaired'])
            instance_mock.create_account.assert_not_called()
            grant_role_mock.assert_called_once_with(oidc_id)
            mailchimp_mock.assert_called_once_with(str(user.uuid))
            self.assertEqual(Email.EmailType.PRIMARY.value, Email.objects.get(address=username, account=account).type)
            self.assertEqual(Email.EmailType.ALIAS.value, Email.objects.get(address=email_alias, account=account).type)

    def test_skipped_run_does_not_restore_an_alias_the_principal_lacks(self, grant_role_mock):
        with patch('thunderbird_accounts.mail.tasks.MailClient', Mock()) as mail_client_mock:
            username = f'test_user@{settings.PRIMARY_EMAIL_DOMAIN}'
            email_alias = f'test_user@{settings.ALLOWED_EMAIL_DOMAINS[1]}'
            oidc_id = '1234'
            instance_mock = Mock()
            instance_mock.get_account.return_value = build_stalwart_account(
                account_id='linked-id', email_address=username
            )
            mail_client_mock.return_value = instance_mock
            user = User.objects.create(oidc_id=oidc_id, username=username, email=username)
            account = Account.objects.create(name=username, active=True, quota=0, user=user, stalwart_id='linked-id')
            Email.objects.create(address=username, type=Email.EmailType.PRIMARY.value, account=account)

            results = tasks.create_stalwart_account.run(oidc_id=oidc_id, username=username, email=username)

            self.assertTrue(results['skipped'])
            self.assertFalse(results['repaired'])
            self.assertFalse(Email.objects.filter(address=email_alias).exists())

    def test_skipped_run_leaves_email_rows_owned_by_another_account(self, grant_role_mock):
        with patch('thunderbird_accounts.mail.tasks.MailClient', Mock()) as mail_client_mock:
            username = f'test_user@{settings.PRIMARY_EMAIL_DOMAIN}'
            email_alias = f'test_user@{settings.ALLOWED_EMAIL_DOMAINS[1]}'
            oidc_id = '1234'
            instance_mock = Mock()
            instance_mock.get_account.return_value = build_stalwart_account(
                account_id='linked-id', email_address=username, aliases=self._aliases(email_alias)
            )
            mail_client_mock.return_value = instance_mock
            user = User.objects.create(oidc_id=oidc_id, username=username, email=username)
            Account.objects.create(name=username, active=True, quota=0, user=user, stalwart_id='linked-id')
            other_user = User.objects.create(
                oidc_id='5678', username=f'other@{settings.PRIMARY_EMAIL_DOMAIN}', email='other@example.org'
            )
            other_account = Account.objects.create(
                name=other_user.username, active=True, quota=0, user=other_user, stalwart_id='other-id'
            )
            other_rows = [
                Email.objects.create(address=address, type=Email.EmailType.ALIAS.value, account=other_account)
                for address in (username, email_alias)
            ]

            results = tasks.create_stalwart_account.run(oidc_id=oidc_id, username=username, email=username)

            self.assertTrue(results['skipped'])
            for row in other_rows:
                row.refresh_from_db()
                self.assertEqual(other_account.uuid, row.account_id)
                self.assertEqual(Email.EmailType.ALIAS.value, row.type)

    def test_skips_when_legacy_client_returns_an_int_id(self, grant_role_mock):
        with patch('thunderbird_accounts.mail.tasks.MailClient', Mock()) as mail_client_mock:
            username = f'test_user@{settings.PRIMARY_EMAIL_DOMAIN}'
            email_alias = f'test_user@{settings.ALLOWED_EMAIL_DOMAINS[1]}'
            oidc_id = '1234'
            instance_mock = Mock()
            instance_mock.get_account.return_value = {'id': 42, 'name': username, 'emails': [username, email_alias]}
            mail_client_mock.return_value = instance_mock
            user = User.objects.create(oidc_id=oidc_id, username=username, email=username)
            account = Account.objects.create(name=username, active=True, quota=0, user=user, stalwart_id='42')

            results = tasks.create_stalwart_account.run(oidc_id=oidc_id, username=username, email=username)

            self.assertTrue(results['skipped'])
            self.assertEqual(42, results['stalwart_pkid'])
            self.assertTrue(Email.objects.filter(address=email_alias, account=account).exists())
            instance_mock.create_account.assert_not_called()

    def test_fail_if_task_username_is_stale(self, grant_role_mock):
        with patch('thunderbird_accounts.mail.tasks.MailClient', Mock()) as mail_client_mock:
            old_username = f'old_name@{settings.PRIMARY_EMAIL_DOMAIN}'
            username = f'test_user@{settings.PRIMARY_EMAIL_DOMAIN}'
            oidc_id = '1234'
            instance_mock = Mock()
            instance_mock.get_account.return_value = build_stalwart_account(
                account_id='linked-id', email_address=old_username
            )
            mail_client_mock.return_value = instance_mock
            user = User.objects.create(oidc_id=oidc_id, username=username, email=username)
            Account.objects.create(name=username, active=True, quota=0, user=user, stalwart_id='linked-id')

            with self.assertRaises(TaskFailed):
                tasks.create_stalwart_account.run(oidc_id=oidc_id, username=old_username, email=old_username)

            grant_role_mock.assert_not_called()

    def test_retries_while_another_run_holds_the_lock(self, grant_role_mock):
        with patch('thunderbird_accounts.mail.tasks.MailClient', Mock()) as mail_client_mock:
            username = f'test_user@{settings.PRIMARY_EMAIL_DOMAIN}'
            oidc_id = '1234'
            instance_mock = Mock()
            mail_client_mock.return_value = instance_mock
            user = User.objects.create(oidc_id=oidc_id, username=username, email=username)
            lock_key = f'create-stalwart-account-lock:{user.uuid}'
            cache.add(lock_key, 1)

            with patch.object(tasks.create_stalwart_account, 'retry', side_effect=Retry()) as retry:
                with self.assertRaises(Retry):
                    tasks.create_stalwart_account.run(oidc_id=oidc_id, username=username, email=username)

            retry.assert_called_once_with(countdown=settings.CREATE_STALWART_ACCOUNT_LOCK_RETRY_SECONDS)
            instance_mock.get_account.assert_not_called()
            self.assertIsNotNone(cache.get(lock_key))
            cache.delete(lock_key)

    def test_releases_the_lock_when_the_run_fails(self, grant_role_mock):
        with patch('thunderbird_accounts.mail.tasks.MailClient', Mock()) as mail_client_mock:
            username = f'test_user@{settings.PRIMARY_EMAIL_DOMAIN}'
            oidc_id = '1234'
            instance_mock = Mock()
            instance_mock.get_account.side_effect = RuntimeError('stalwart is on fire')
            mail_client_mock.return_value = instance_mock
            user = User.objects.create(oidc_id=oidc_id, username=username, email=username)

            with self.assertRaises(TaskFailed):
                tasks.create_stalwart_account.run(oidc_id=oidc_id, username=username, email=username)

            self.assertIsNone(cache.get(f'create-stalwart-account-lock:{user.uuid}'))

    def test_fail_if_existing_principal_is_not_the_linked_one(self, grant_role_mock):
        with patch('thunderbird_accounts.mail.tasks.MailClient', Mock()) as mail_client_mock:
            username = f'test_user@{settings.PRIMARY_EMAIL_DOMAIN}'
            oidc_id = '1234'
            instance_mock = Mock()
            instance_mock.get_account.return_value = build_stalwart_account(
                account_id='orphan-id', email_address=username
            )
            mail_client_mock.return_value = instance_mock
            user = User.objects.create(oidc_id=oidc_id, username=username, email=username)
            Account.objects.create(name=username, active=True, quota=0, user=user, stalwart_id='other-id')

            with self.assertRaises(TaskFailed) as ex:
                tasks.create_stalwart_account.run(oidc_id=oidc_id, username=username, email=username)

            self.assertEqual('orphan-id', ex.exception.other['stalwart_pkid'])
            instance_mock.create_account.assert_not_called()
            grant_role_mock.assert_not_called()

    def test_fail_if_linked_account_has_a_different_name(self, grant_role_mock):
        with patch('thunderbird_accounts.mail.tasks.MailClient', Mock()) as mail_client_mock:
            username = f'test_user@{settings.PRIMARY_EMAIL_DOMAIN}'
            oidc_id = '1234'
            instance_mock = Mock()
            instance_mock.get_account.return_value = build_stalwart_account(
                account_id='linked-id', email_address=username
            )
            mail_client_mock.return_value = instance_mock
            user = User.objects.create(oidc_id=oidc_id, username=username, email=username)
            Account.objects.create(
                name=f'old_name@{settings.PRIMARY_EMAIL_DOMAIN}',
                active=True,
                quota=0,
                user=user,
                stalwart_id='linked-id',
            )

            with self.assertRaises(TaskFailed):
                tasks.create_stalwart_account.run(oidc_id=oidc_id, username=username, email=username)

            instance_mock.create_account.assert_not_called()
            grant_role_mock.assert_not_called()

    def test_fail_if_existing_principal_has_no_id(self, grant_role_mock):
        with patch('thunderbird_accounts.mail.tasks.MailClient', Mock()) as mail_client_mock:
            username = f'test_user@{settings.PRIMARY_EMAIL_DOMAIN}'
            oidc_id = '1234'
            instance_mock = Mock()
            instance_mock.get_account.return_value = {'name': username, 'emails': [username]}
            mail_client_mock.return_value = instance_mock
            user = User.objects.create(oidc_id=oidc_id, username=username, email=username)
            Account.objects.create(name=username, active=True, quota=0, user=user, stalwart_id=None)

            with self.assertRaises(TaskFailed):
                tasks.create_stalwart_account.run(oidc_id=oidc_id, username=username, email=username)

            instance_mock.create_account.assert_not_called()
            grant_role_mock.assert_not_called()

    def test_fail_if_existing_principal_is_linked_to_another_user(self, grant_role_mock):
        with patch('thunderbird_accounts.mail.tasks.MailClient', Mock()) as mail_client_mock:
            username = f'test_user@{settings.PRIMARY_EMAIL_DOMAIN}'
            oidc_id = '1234'
            instance_mock = Mock()
            instance_mock.get_account.return_value = build_stalwart_account(
                account_id='shared-id', email_address=username
            )
            mail_client_mock.return_value = instance_mock
            user = User.objects.create(oidc_id=oidc_id, username=username, email=username)
            other_user = User.objects.create(
                oidc_id='5678', username=f'other@{settings.PRIMARY_EMAIL_DOMAIN}', email='other@example.org'
            )
            other_account = Account.objects.create(
                name=username, active=True, quota=0, user=other_user, stalwart_id='shared-id'
            )

            with self.assertRaises(TaskFailed) as ex:
                tasks.create_stalwart_account.run(oidc_id=oidc_id, username=username, email=username)

            self.assertEqual('shared-id', ex.exception.other['stalwart_pkid'])
            instance_mock.create_account.assert_not_called()
            grant_role_mock.assert_not_called()
            self.assertFalse(Account.objects.filter(user=user).exists())
            other_account.refresh_from_db()
            self.assertEqual(other_user.uuid, other_account.user_id)
            self.assertEqual('shared-id', other_account.stalwart_id)
            self.assertFalse(Email.objects.filter(account=other_account).exists())

    def test_fail_if_account_lookup_raises_unexpected_error(self, grant_role_mock):
        """If get_account blows up with something other than AccountNotFoundError we should fail the
        task rather than continuing on and risk creating a duplicate account."""
        with patch('thunderbird_accounts.mail.tasks.MailClient', Mock()) as mail_client_mock:
            username_and_email = f'test_user@{settings.PRIMARY_EMAIL_DOMAIN}'
            oidc_id = '1234'
            quota = settings.ONE_GIGABYTE_IN_BYTES * 100

            instance_mock = Mock()
            instance_mock.get_account.side_effect = RuntimeError('stalwart is on fire')
            mail_client_mock.return_value = instance_mock

            user = User.objects.create(oidc_id=oidc_id, username=username_and_email, email=username_and_email)

            with self.assertRaises(TaskFailed) as ex:
                tasks.create_stalwart_account.run(
                    oidc_id=oidc_id, username=username_and_email, email=username_and_email, quota=quota
                )
            task_results = ex.exception.other

            instance_mock.get_account.assert_called_with(username_and_email)
            instance_mock.create_account.assert_not_called()

            self.assertEqual(user.uuid, task_results.get('user_uuid'))
            self.assertEqual(oidc_id, task_results.get('oidc_id'))

    def test_fail_if_typed_account_already_exists(self, grant_role_mock):
        with patch('thunderbird_accounts.mail.tasks.MailClient', Mock()) as mail_client_mock:
            username = f'typed_user@{settings.PRIMARY_EMAIL_DOMAIN}'
            oidc_id = 'typed-account'
            instance_mock = Mock()
            instance_mock.get_account.return_value = build_stalwart_account(
                account_id='typed-stalwart-id',
                email_address=username,
            )
            mail_client_mock.return_value = instance_mock
            User.objects.create(oidc_id=oidc_id, username=username, email=username)

            with self.assertRaises(TaskFailed) as ex:
                tasks.create_stalwart_account.run(oidc_id=oidc_id, username=username, email=username)

            instance_mock.create_account.assert_not_called()
            instance_mock.save_email_addresses.assert_not_called()
            instance_mock.delete_email_addresses.assert_not_called()
            self.assertEqual(ex.exception.other['stalwart_pkid'], 'typed-stalwart-id')
            grant_role_mock.assert_not_called()

    def test_creating_with_not_primary_domain(self, grant_role_mock):
        with patch('thunderbird_accounts.mail.tasks.MailClient', Mock()) as mail_client_mock:
            # Username is the app password login, and email is the primary email address
            domain = settings.ALLOWED_EMAIL_DOMAINS[1]
            username_and_email = f'test_user@{domain}'
            oidc_id = '1234'
            quota = settings.ONE_GIGABYTE_IN_BYTES * 100

            user = User.objects.create(oidc_id=oidc_id, username=username_and_email, email=username_and_email)

            instance_mock = Mock()
            mail_client_mock.return_value = instance_mock

            # Run sync so can look at the task results
            with self.assertRaises(TaskFailed) as ex:
                tasks.create_stalwart_account.run(
                    oidc_id=oidc_id, username=username_and_email, email=username_and_email, quota=quota
                )
            task_results = ex.exception.other

            self.assertEqual(
                f'Cannot create Stalwart account with non-primary email domain: {domain}', ex.exception.reason
            )

            mail_client_mock.assert_called_once()

            instance_mock.get_account.assert_not_called()
            instance_mock.save_email_addresses.assert_not_called()
            instance_mock.delete_email_addresses.assert_not_called()

            self.assertEqual(user.uuid, task_results.get('user_uuid'))
            self.assertEqual(oidc_id, task_results.get('oidc_id'))


class VerifyCustomDomainAndNotifyTestCase(TaskTestCase):
    def setUp(self):
        super().setUp()
        self.user = User.objects.create(
            username=f'test@{settings.PRIMARY_EMAIL_DOMAIN}', oidc_id='1234', email='owner@example.com'
        )
        self.domain = Domain.objects.create(name='example.com', user=self.user)

    @override_settings(PUBLIC_BASE_URL='https://accounts.example.com')
    @patch('thunderbird_accounts.mail.tasks.verify_domain')
    def test_sends_verified_email_with_settings_link(self, mock_verify_domain):
        def mark_verified(domain):
            domain.status = Domain.DomainStatus.VERIFIED
            domain.save()

        mock_verify_domain.side_effect = mark_verified

        results = tasks.verify_custom_domain_and_notify.run(str(self.domain.uuid))

        self.assertEqual(results['status'], Domain.DomainStatus.VERIFIED)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ['owner@example.com'])
        self.assertIn('example.com', mail.outbox[0].subject)
        self.assertIn('has been verified', mail.outbox[0].body)
        self.assertIn('https://accounts.example.com/settings', mail.outbox[0].body)

    @override_settings(PUBLIC_BASE_URL='https://accounts.example.com')
    @patch('thunderbird_accounts.mail.tasks.verify_domain')
    def test_sends_failed_email_when_dns_check_fails(self, mock_verify_domain):
        def mark_failed(domain):
            domain.status = Domain.DomainStatus.FAILED
            domain.save()

        mock_verify_domain.side_effect = mark_failed

        tasks.verify_custom_domain_and_notify.run(str(self.domain.uuid))

        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('failed', mail.outbox[0].subject)
        self.assertIn('https://accounts.example.com/settings', mail.outbox[0].body)

    @patch('thunderbird_accounts.mail.tasks.verify_domain', side_effect=ValueError('boom'))
    def test_unexpected_error_marks_domain_failed_and_notifies(self, mock_verify_domain):
        tasks.verify_custom_domain_and_notify.run(str(self.domain.uuid))

        self.domain.refresh_from_db()
        self.assertEqual(self.domain.status, Domain.DomainStatus.FAILED)
        self.assertIsNotNone(self.domain.last_verification_attempt)
        self.assertEqual(len(mail.outbox), 1)

    @patch('thunderbird_accounts.mail.tasks.verify_domain', side_effect=requests.ConnectionError('down'))
    def test_transient_backend_error_is_retried_without_email(self, mock_verify_domain):
        with self.assertRaises(RetryableExternalServiceError):
            tasks.verify_custom_domain_and_notify.run(str(self.domain.uuid))

        self.domain.refresh_from_db()
        self.assertEqual(self.domain.status, Domain.DomainStatus.PENDING)
        self.assertEqual(len(mail.outbox), 0)

    def test_missing_domain_is_skipped(self):
        tasks.verify_custom_domain_and_notify.run('00000000-0000-0000-0000-000000000000')

        self.assertEqual(len(mail.outbox), 0)

    @patch('thunderbird_accounts.mail.tasks.verify_domain')
    def test_does_not_change_status_before_verifying_and_releases_lock(self, mock_verify_domain):
        self.domain.status = Domain.DomainStatus.VERIFIED
        self.domain.save()
        seen = []
        mock_verify_domain.side_effect = lambda domain: seen.append(domain.status)
        cache.clear()
        acquire_verification_lock(self.domain.uuid)

        tasks.verify_custom_domain_and_notify.run(str(self.domain.uuid))

        self.assertEqual(seen, [Domain.DomainStatus.VERIFIED])
        self.assertTrue(acquire_verification_lock(self.domain.uuid))
        cache.clear()

    @patch('thunderbird_accounts.mail.notifications._', side_effect=lambda message: message)
    @patch('thunderbird_accounts.mail.tasks.verify_domain')
    def test_email_is_built_in_the_users_language(self, mock_verify_domain, mock_gettext):
        from django.utils import translation

        languages = []
        mock_gettext.side_effect = lambda message: languages.append(translation.get_language()) or message
        self.user.language = User.UserLanguageType.GERMAN
        self.user.save()

        tasks.verify_custom_domain_and_notify.run(str(self.domain.uuid))

        self.assertTrue(languages)
        self.assertEqual(set(languages), {'de'})
        self.assertEqual(len(mail.outbox), 1)


class VerifyCustomDomainLockLifecycleTestCase(TaskTestCase):
    def setUp(self):
        super().setUp()
        user = User.objects.create(username=f'test@{settings.PRIMARY_EMAIL_DOMAIN}', oidc_id='1234')
        self.domain = Domain.objects.create(name='example.com', user=user)
        cache.clear()
        acquire_verification_lock(self.domain.uuid)

    def tearDown(self):
        cache.clear()
        super().tearDown()

    @override_settings(CELERY_PATIENT_TASK_RETRY_BACKOFF_MAX=3600, CUSTOM_DOMAIN_VERIFICATION_LOCK_SECONDS=300)
    @patch('thunderbird_accounts.mail.tasks.extend_verification_lock')
    def test_on_retry_extends_lock_past_the_longest_backoff(self, mock_extend):
        uuid = str(self.domain.uuid)

        tasks.verify_custom_domain_and_notify.on_retry(RetryableExternalServiceError('down'), 'id', [uuid], {}, None)

        mock_extend.assert_called_once_with(uuid, 3900)

    @override_settings(CUSTOM_DOMAIN_VERIFICATION_LOCK_SECONDS=1)
    def test_on_retry_keeps_lock_held_after_original_timeout(self):
        from thunderbird_accounts.mail.domain_verification import extend_verification_lock

        extend_verification_lock(self.domain.uuid, 3600)

        self.assertFalse(acquire_verification_lock(self.domain.uuid))

    def test_on_failure_releases_lock(self):
        tasks.verify_custom_domain_and_notify.on_failure(
            RetryableExternalServiceError('down'), 'id', [str(self.domain.uuid)], {}, None
        )

        self.assertTrue(acquire_verification_lock(self.domain.uuid))

    def test_on_failure_marks_a_pending_domain_failed(self):
        tasks.verify_custom_domain_and_notify.on_failure(
            RetryableExternalServiceError('down'), 'id', [str(self.domain.uuid)], {}, None
        )

        self.domain.refresh_from_db()
        self.assertEqual(Domain.DomainStatus.FAILED, self.domain.status)
        self.assertIsNotNone(self.domain.last_verification_attempt)

    def test_on_failure_leaves_a_verified_domain_alone(self):
        self.domain.status = Domain.DomainStatus.VERIFIED
        self.domain.save()

        tasks.verify_custom_domain_and_notify.on_failure(
            RetryableExternalServiceError('down'), 'id', [str(self.domain.uuid)], {}, None
        )

        self.domain.refresh_from_db()
        self.assertEqual(Domain.DomainStatus.VERIFIED, self.domain.status)

    @patch('thunderbird_accounts.mail.tasks.verify_domain', side_effect=requests.ConnectionError('down'))
    def test_lock_stays_held_while_task_is_retrying(self, mock_verify_domain):
        with self.assertRaises(RetryableExternalServiceError):
            tasks.verify_custom_domain_and_notify.run(str(self.domain.uuid))

        self.assertFalse(acquire_verification_lock(self.domain.uuid))
