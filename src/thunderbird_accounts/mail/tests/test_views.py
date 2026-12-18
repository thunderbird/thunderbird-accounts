import datetime
from thunderbird_accounts.mail.exceptions import AccountSetError, DomainNotFoundError, IdentitySetError
from django.utils.crypto import get_random_string
from thunderbird_accounts.subscription.models import Plan, Subscription
import json
import requests
from unittest.mock import patch, Mock

from django.conf import settings
from django.core.cache import cache
from django.db import IntegrityError
from django.test import TestCase, Client as RequestClient, override_settings, RequestFactory
from django.urls import reverse
from waffle.testutils import override_flag, override_switch
from django.utils.translation import gettext_lazy as _

from thunderbird_accounts.authentication.exceptions import UpdateUserError
from thunderbird_accounts.authentication.models import User
from thunderbird_accounts.core.tests.utils import build_stalwart_account, oidc_force_login
from thunderbird_accounts.mail.clients import DomainVerificationErrors, StaleDNSRecordCode
from thunderbird_accounts.mail.domain_verification import acquire_verification_lock, release_verification_lock
from thunderbird_accounts.mail.models import Account, Domain, Email
from thunderbird_accounts.mail.views import (
    AdminStalwartList,
    _is_transient_backend_error,
    create_custom_domain,
    get_custom_domain_verification_result,
    get_dns_records,
    list_custom_domains,
    remove_custom_domain,
    verify_custom_domain,
)


class AdminStalwartListTestCase(TestCase):
    def setUp(self):
        self.client = RequestClient()
        self.user = User.objects.create(
            username=f'admin@{settings.PRIMARY_EMAIL_DOMAIN}',
            oidc_id='admin-oidc-id',
            is_staff=True,
            is_superuser=True,
        )
        self.client.force_login(self.user)

    @override_settings(STALWART_ADMIN_API_USE_JMAP=True)
    @patch('thunderbird_accounts.mail.views.MailClient')
    def test_uses_public_principal_list_with_jmap_client(self, mock_mail_client_cls):
        mail_client = Mock(spec=['list_principals'])
        mail_client.list_principals.return_value = [
            {
                'id': 'account-id',
                'name': 'person',
                'type': 'User',
            }
        ]
        mock_mail_client_cls.return_value = mail_client

        request = RequestFactory().get(reverse('admin_stalwart_list'))
        request.user = self.user
        view = AdminStalwartList()
        view.setup(request)

        context = view.get_context_data()

        self.assertEqual(context['items'][0]['name'], 'person')
        mail_client.list_principals.assert_called_once_with()


class AppPasswordApiTestCase(TestCase):
    def setUp(self):
        self.client = RequestClient()
        self.user = User.objects.create(username=f'test@{settings.PRIMARY_EMAIL_DOMAIN}', oidc_id='1234')
        self.primary_email = f'test@{settings.PRIMARY_EMAIL_DOMAIN}'
        self.account = Account.objects.create(name=self.primary_email, user=self.user)
        Email.objects.create(address=self.primary_email, type=Email.EmailType.PRIMARY, account=self.account)
        self.subscription = Subscription.objects.create(user=self.user, status=Subscription.StatusValues.ACTIVE)
        self.client.force_login(self.user)
        self.url = reverse('api_app_password_set')

    @patch('thunderbird_accounts.mail.views.utils.save_app_password')
    @patch('thunderbird_accounts.mail.views.MailClient')
    def test_success(self, mock_mail_client_cls, mock_save_app_password):
        existing_app_password = f'$app${self.primary_email}$hashed-password'
        new_hash = f'$app${self.primary_email}$new-hashed-password'

        mock_instance = Mock()
        mock_instance.get_account.return_value = {'secrets': [existing_app_password]}
        mock_mail_client_cls.return_value = mock_instance
        mock_save_app_password.return_value = new_hash

        response = self.client.post(
            self.url,
            data=json.dumps({'name': self.primary_email, 'password': 'new-password'}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(json.loads(response.content.decode())['success'])
        mock_instance.get_account.assert_called_once_with(self.primary_email)
        mock_instance.delete_app_password.assert_called_once_with(self.primary_email, existing_app_password)
        mock_save_app_password.assert_called_once_with(self.primary_email, 'new-password')
        mock_instance.save_app_password.assert_called_once_with(self.primary_email, new_hash)

    @override_settings(STALWART_ADMIN_API_USE_JMAP=True)
    @patch('thunderbird_accounts.mail.views.MailClientUserJMAP', create=True)
    @patch('thunderbird_accounts.mail.views.MailClient')
    def test_jmap_success_returns_user_scoped_server_generated_password(self, mock_mail_client_cls, mock_user_jmap_cls):
        self.account.verified_archive_folder = True
        self.account.save()
        session = self.client.session
        session['oidc_access_token'] = 'user-access-token'
        session.save()

        mock_user_jmap = Mock()
        mock_user_jmap.replace_app_password.return_value = Mock(id='new-id', secret='server-generated-password')
        mock_user_jmap_cls.return_value = mock_user_jmap

        response = self.client.post(
            self.url,
            data=json.dumps({'name': 'untrusted-label', 'password': 'client-chosen-password'}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(
            json.loads(response.content.decode()),
            {
                'success': True,
                'message': 'Password set successfully',
                'app_password': 'server-generated-password',
            },
        )
        mock_user_jmap_cls.assert_called_once_with(self.primary_email, 'user-access-token')
        mock_user_jmap.replace_app_password.assert_called_once_with(self.primary_email)
        mock_mail_client_cls.assert_not_called()

    @override_settings(STALWART_ADMIN_API_USE_JMAP=True)
    @patch('thunderbird_accounts.mail.views.MailClientUserJMAP', create=True)
    def test_jmap_does_not_require_a_password(self, mock_user_jmap_cls):
        self.account.verified_archive_folder = True
        self.account.save()
        session = self.client.session
        session['oidc_access_token'] = 'user-access-token'
        session.save()
        mock_user_jmap_cls.return_value.replace_app_password.return_value = Mock(id='new-id', secret='generated')

        response = self.client.post(
            self.url,
            data=json.dumps({'name': self.primary_email}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(json.loads(response.content.decode())['app_password'], 'generated')

    @override_settings(STALWART_ADMIN_API_USE_JMAP=True)
    @patch('thunderbird_accounts.mail.views.MailClientUserJMAP', create=True)
    def test_returns_conflict_when_the_mail_account_does_not_exist_yet(self, mock_user_jmap_cls):
        self.account.delete()
        session = self.client.session
        session['oidc_access_token'] = 'user-access-token'
        session.save()

        response = self.client.post(
            self.url,
            data=json.dumps({'name': self.primary_email}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 409, response.content)
        self.assertEqual(json.loads(response.content.decode())['code'], 'mail_account_not_ready')
        mock_user_jmap_cls.assert_not_called()

    @override_settings(STALWART_ADMIN_API_USE_JMAP=False)
    def test_name_and_password_are_required(self):
        response = self.client.post(
            self.url,
            data=json.dumps({'name': self.primary_email}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 400)
        self.assertFalse(json.loads(response.content.decode())['success'])

    @patch('thunderbird_accounts.mail.views.utils.save_app_password')
    @patch('thunderbird_accounts.mail.views.MailClient')
    def test_requires_active_subscription(self, mock_mail_client_cls, mock_save_app_password):
        self.subscription.status = Subscription.StatusValues.CANCELED
        self.subscription.save()

        response = self.client.post(
            self.url,
            data=json.dumps({'name': self.primary_email, 'password': 'new-password'}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 403)
        self.assertFalse(json.loads(response.content.decode())['success'])
        mock_mail_client_cls.assert_not_called()
        mock_save_app_password.assert_not_called()


class DisplayNameApiTestCase(TestCase):
    def setUp(self):
        self.client = RequestClient()
        self.user = User.objects.create(username=f'test@{settings.PRIMARY_EMAIL_DOMAIN}', oidc_id='1234')
        Subscription.objects.create(user=self.user, status=Subscription.StatusValues.ACTIVE)
        self.primary_email = f'test@{settings.PRIMARY_EMAIL_DOMAIN}'
        self.account = Account.objects.create(name=self.primary_email, user=self.user)
        Email.objects.create(address=self.primary_email, type=Email.EmailType.PRIMARY, account=self.account)
        self.client.force_login(self.user)
        self.url = reverse('api_display_name_set')

    def _post(self, display_name):
        return self.client.post(
            self.url,
            data=json.dumps({'display-name': display_name}),
            content_type='application/json',
        )

    @patch('thunderbird_accounts.mail.display_name.KeycloakClient')
    @patch('thunderbird_accounts.mail.display_name.MailClient')
    def test_success_writes_stalwart_keycloak_and_django(self, mock_mail_client_cls, mock_keycloak_cls):
        self.user.first_name = 'Old'
        self.user.last_name = 'Name'
        self.user.display_name = 'Old Name'
        self.user.save()

        response = self._post('New Name')

        self.assertEqual(response.status_code, 200)
        self.assertTrue(json.loads(response.content.decode())['success'])
        mock_mail_client_cls.return_value.update_individual.assert_called_once_with(
            self.primary_email, full_name='New Name'
        )
        mock_keycloak_cls.return_value.update_user.assert_called_once_with('1234', first_name='New Name', last_name='')
        self.user.refresh_from_db()
        self.assertEqual(self.user.display_name, 'New Name')
        self.assertEqual(self.user.first_name, 'New Name')
        self.assertEqual(self.user.last_name, '')

    @patch('thunderbird_accounts.mail.display_name.KeycloakClient')
    @patch('thunderbird_accounts.mail.display_name.MailClient')
    def test_identities_named_after_the_old_stalwart_name_are_renamed(self, mock_mail_client_cls, mock_keycloak_cls):
        self.user.display_name = 'Keycloak Name'
        self.user.save()
        mail_client = mock_mail_client_cls.return_value
        mail_client.get_account.return_value = build_stalwart_account()
        mail_client.get_account.return_value.description = 'Stalwart Name'

        response = self._post('New Name')

        self.assertEqual(response.status_code, 200)
        mail_client.rename_identities.assert_called_once_with(self.primary_email, 'Stalwart Name', 'New Name')

    @patch('thunderbird_accounts.mail.display_name.KeycloakClient')
    @patch('thunderbird_accounts.mail.display_name.MailClient')
    def test_identities_named_after_the_address_are_renamed_when_the_account_had_no_name(
        self, mock_mail_client_cls, mock_keycloak_cls
    ):
        mail_client = mock_mail_client_cls.return_value
        mail_client.get_account.return_value = {'description': None}

        response = self._post('New Name')

        self.assertEqual(response.status_code, 200)
        mail_client.rename_identities.assert_called_once_with(self.primary_email, self.primary_email, 'New Name')

    @patch('thunderbird_accounts.mail.display_name.KeycloakClient')
    @patch('thunderbird_accounts.mail.display_name.MailClient')
    def test_a_failed_identity_rename_fails_the_save_and_writes_nothing_else(
        self, mock_mail_client_cls, mock_keycloak_cls
    ):
        mock_mail_client_cls.return_value.rename_identities.side_effect = IdentitySetError('forbidden', None, None)

        response = self._post('New Name')

        self.assertEqual(response.status_code, 500)
        self.assertFalse(json.loads(response.content.decode())['success'])
        mock_mail_client_cls.return_value.update_individual.assert_not_called()
        self.user.refresh_from_db()
        self.assertNotEqual(self.user.display_name, 'New Name')

    @patch('thunderbird_accounts.mail.display_name.KeycloakClient')
    @patch('thunderbird_accounts.mail.display_name.MailClient')
    def test_surrounding_whitespace_is_stripped(self, mock_mail_client_cls, mock_keycloak_cls):
        response = self._post('  New Name ')

        self.assertEqual(response.status_code, 200)
        mock_mail_client_cls.return_value.update_individual.assert_called_once_with(
            self.primary_email, full_name='New Name'
        )

    @patch('thunderbird_accounts.mail.display_name.KeycloakClient')
    @patch('thunderbird_accounts.mail.display_name.MailClient')
    def test_reports_failure_when_stalwart_rejects_the_update(self, mock_mail_client_cls, mock_keycloak_cls):
        mock_mail_client_cls.return_value.update_individual.side_effect = AccountSetError(
            'invalidPatch', 'Invalid value for property.', ['name']
        )

        response = self._post('New Name')

        self.assertEqual(response.status_code, 500)
        self.assertFalse(json.loads(response.content.decode())['success'])
        self.user.refresh_from_db()
        self.assertNotEqual(self.user.display_name, 'New Name')

    @patch('thunderbird_accounts.mail.display_name.KeycloakClient')
    @patch('thunderbird_accounts.mail.display_name.MailClient')
    def test_keycloak_failure_leaves_stalwart_and_django_unchanged(self, mock_mail_client_cls, mock_keycloak_cls):
        mock_keycloak_cls.return_value.update_user.side_effect = UpdateUserError(error='boom', username=None)

        response = self._post('New Name')

        self.assertEqual(response.status_code, 500)
        self.assertFalse(json.loads(response.content.decode())['success'])
        mock_mail_client_cls.return_value.update_individual.assert_not_called()
        self.user.refresh_from_db()
        self.assertNotEqual(self.user.display_name, 'New Name')

    def test_display_name_is_required(self):
        for value in ('', '   ', None):
            with self.subTest(value=value):
                response = self._post(value)

                self.assertEqual(response.status_code, 400)
                self.assertFalse(json.loads(response.content.decode())['success'])

    @patch('thunderbird_accounts.mail.display_name.KeycloakClient')
    @patch('thunderbird_accounts.mail.display_name.MailClient')
    def test_display_name_over_the_maximum_length_is_rejected(self, mock_mail_client_cls, mock_keycloak_cls):
        response = self._post('a' * 151)

        self.assertEqual(response.status_code, 400)
        mock_keycloak_cls.return_value.update_user.assert_not_called()
        mock_mail_client_cls.return_value.update_individual.assert_not_called()

    @patch('thunderbird_accounts.mail.display_name.KeycloakClient')
    @patch('thunderbird_accounts.mail.display_name.MailClient')
    def test_display_name_of_255_bytes_or_more_is_rejected(self, mock_mail_client_cls, mock_keycloak_cls):
        response = self._post('あ' * 100)

        self.assertEqual(response.status_code, 400)
        mock_keycloak_cls.return_value.update_user.assert_not_called()
        mock_mail_client_cls.return_value.update_individual.assert_not_called()

    @patch('thunderbird_accounts.mail.display_name.KeycloakClient')
    @patch('thunderbird_accounts.mail.display_name.MailClient')
    def test_characters_keycloak_prohibits_in_names_are_rejected(self, mock_mail_client_cls, mock_keycloak_cls):
        for value in ('Mark (work)', 'A & B', 'tab\there', 'a/b'):
            with self.subTest(value=value):
                response = self._post(value)

                self.assertEqual(response.status_code, 400)

        mock_keycloak_cls.return_value.update_user.assert_not_called()
        mock_mail_client_cls.return_value.update_individual.assert_not_called()

    @patch('thunderbird_accounts.mail.display_name.KeycloakClient')
    @patch('thunderbird_accounts.mail.display_name.MailClient')
    def test_punctuation_and_non_ascii_letters_are_accepted(self, mock_mail_client_cls, mock_keycloak_cls):
        response = self._post("Zoë O'Brien-Smith, Jr.")

        self.assertEqual(response.status_code, 200)


class ActiveSubscriptionRequiredMailViewsTestCase(TestCase):
    def setUp(self):
        self.client = RequestClient()
        self.user = User.objects.create(username=f'test@{settings.PRIMARY_EMAIL_DOMAIN}', oidc_id='1234')
        oidc_force_login(self.client, self.user)

    def test_mail_management_views_require_active_subscription(self):
        cases = [
            ('api_display_name_set', 'post', {'display-name': 'New Name'}),
            ('add_custom_domain', 'post', {'domain-name': 'example.com'}),
            ('get_dns_records', 'get', {'domain-name': 'example.com'}),
            ('verify_custom_domain', 'post', {'domain-name': 'example.com'}),
            ('remove_custom_domain', 'delete', {'domain-name': 'example.com'}),
            ('add_email_alias', 'post', {'email-alias': 'buddy', 'domain': settings.PRIMARY_EMAIL_DOMAIN}),
            ('remove_email_alias', 'delete', {'email-alias': f'buddy@{settings.PRIMARY_EMAIL_DOMAIN}'}),
        ]
        if settings.AUTH_SCHEME == 'oidc':
            cases.append(('jmap-test', 'get', {}))

        for url_name, method, data in cases:
            with self.subTest(url_name=url_name):
                url = reverse(url_name)
                if method == 'get':
                    response = self.client.get(url, data=data, HTTP_ACCEPT='application/json')
                else:
                    response = getattr(self.client, method)(
                        url,
                        data=json.dumps(data),
                        content_type='application/json',
                        HTTP_ACCEPT='application/json',
                    )

                self.assertEqual(response.status_code, 403)
                self.assertEqual(
                    response.json(),
                    {'success': False, 'error': 'An active subscription is required.'},
                )


class CreateCustomDomainTestCase(TestCase):
    def setUp(self):
        self.request_factory = RequestFactory()
        self.plan = Plan.objects.create(name='Test Plan', mail_domain_count=10)
        self.user = User.objects.create(
            username=f'test@{settings.PRIMARY_EMAIL_DOMAIN}',
            oidc_id='1234',
            plan=self.plan,
        )
        Subscription.objects.create(user=self.user, status=Subscription.StatusValues.ACTIVE)
        self.url = reverse('add_custom_domain')

    def create_request(self, domain_name: str):
        request = self.request_factory.post(
            self.url,
            data=json.dumps({'domain-name': domain_name}),
            content_type='application/json',
        )
        request.user = self.user
        return request

    @patch('thunderbird_accounts.mail.views.mail_tasks.publish_hosted_dkim_dns_records.delay')
    @patch('thunderbird_accounts.mail.views.MailClient')
    def test_rejects_invalid_domain_before_remote_calls(self, mock_mail_client_cls, mock_publish_hosted_dkim):
        response = create_custom_domain(self.create_request('user@example.com'))

        self.assertEqual(response.status_code, 400)
        data = json.loads(response.content.decode())
        self.assertFalse(data['success'])
        self.assertEqual('Enter a valid domain name.', data['error'])
        mock_mail_client_cls.assert_not_called()
        mock_publish_hosted_dkim.assert_not_called()
        self.assertFalse(Domain.objects.exists())

    @patch('thunderbird_accounts.mail.views.mail_tasks.publish_hosted_dkim_dns_records.delay')
    @patch('thunderbird_accounts.mail.views.MailClient')
    def test_normalizes_domain_before_creating_it(self, mock_mail_client_cls, mock_publish_hosted_dkim):
        mock_instance = Mock()
        mock_instance.get_domain.side_effect = DomainNotFoundError('example.com')
        mock_mail_client_cls.return_value = mock_instance

        with self.captureOnCommitCallbacks(execute=True):
            response = create_custom_domain(self.create_request(' Example.COM '))

        self.assertEqual(response.status_code, 200)
        data = json.loads(response.content.decode())
        self.assertTrue(data['success'])
        self.assertEqual(data['domain_name'], 'example.com')
        self.assertTrue(Domain.objects.filter(name='example.com', user=self.user).exists())
        mock_instance.get_domain.assert_called_once_with('example.com')
        mock_instance.create_dkim.assert_called_once_with('example.com')
        mock_publish_hosted_dkim.assert_called_once_with('example.com')

    @override_settings(STALWART_ADMIN_API_USE_JMAP=True)
    @patch('thunderbird_accounts.mail.views.mail_tasks.publish_hosted_dkim_dns_records.delay')
    @patch('thunderbird_accounts.mail.views.MailClient')
    def test_migrated_add_creates_nothing_in_stalwart(
        self,
        mock_mail_client_cls,
        mock_publish_hosted_dkim,
    ):
        mock_instance = Mock()
        mock_instance.get_domain.side_effect = DomainNotFoundError('example.com')
        mock_mail_client_cls.return_value = mock_instance

        with self.captureOnCommitCallbacks(execute=True):
            response = create_custom_domain(self.create_request('example.com'))

        self.assertEqual(response.status_code, 200)
        domain = Domain.objects.get(name='example.com', user=self.user)
        self.assertEqual(domain.status, Domain.DomainStatus.PENDING)
        self.assertIsNone(domain.stalwart_id)
        # The Stalwart domain and its dkim signatures are created at verification.
        mock_instance.create_domain.assert_not_called()
        mock_instance.create_dkim.assert_not_called()
        mock_publish_hosted_dkim.assert_not_called()

    @override_settings(STALWART_ADMIN_API_USE_JMAP=True)
    @patch('thunderbird_accounts.mail.views.MailClient')
    def test_migrated_add_rejects_a_domain_stalwart_already_has(self, mock_mail_client_cls):
        mock_instance = Mock()
        mock_instance.get_domain.return_value = Mock()
        mock_mail_client_cls.return_value = mock_instance

        response = create_custom_domain(self.create_request('example.com'))

        self.assertEqual(response.status_code, 400)
        self.assertEqual(json.loads(response.content.decode())['code'], 'domain_already_configured')
        mock_instance.create_domain.assert_not_called()
        mock_instance.delete_domain.assert_not_called()
        self.assertFalse(Domain.objects.exists())

    @override_settings(STALWART_ADMIN_API_USE_JMAP=True)
    @patch('thunderbird_accounts.mail.views.Domain.objects.create', side_effect=IntegrityError)
    @patch('thunderbird_accounts.mail.views.mail_tasks.publish_hosted_dkim_dns_records.delay')
    @patch('thunderbird_accounts.mail.views.MailClient')
    def test_migrated_add_local_persistence_failure_touches_nothing_remote(
        self,
        mock_mail_client_cls,
        mock_publish_hosted_dkim,
        _mock_domain_create,
    ):
        mock_instance = Mock()
        mock_instance.get_domain.side_effect = DomainNotFoundError('example.com')
        mock_mail_client_cls.return_value = mock_instance

        with self.captureOnCommitCallbacks(execute=True):
            response = create_custom_domain(self.create_request('example.com'))

        self.assertEqual(response.status_code, 400)
        mock_instance.create_domain.assert_not_called()
        mock_instance.delete_domain.assert_not_called()
        mock_publish_hosted_dkim.assert_not_called()
        self.assertFalse(Domain.objects.exists())


class ListCustomDomainsTestCase(TestCase):
    def setUp(self):
        self.request_factory = RequestFactory()
        self.user = User.objects.create(username=f'test@{settings.PRIMARY_EMAIL_DOMAIN}', oidc_id='1234')
        Subscription.objects.create(user=self.user, status=Subscription.StatusValues.ACTIVE)
        self.url = reverse('list_custom_domains')

    def test_returns_only_the_users_domains(self):
        other_user = User.objects.create(username=f'other@{settings.PRIMARY_EMAIL_DOMAIN}', oidc_id='5678')
        Domain.objects.create(name='example.com', user=self.user)
        Domain.objects.create(name='other.com', user=other_user)

        request = self.request_factory.get(self.url)
        request.user = self.user

        response = list_custom_domains(request)

        self.assertEqual(response.status_code, 200)
        data = json.loads(response.content.decode())
        self.assertTrue(data['success'])
        self.assertEqual(
            [{'name': 'example.com', 'status': Domain.DomainStatus.PENDING, 'setupIncomplete': True}],
            data['domains'],
        )

    def test_marks_only_domains_left_before_verification_as_setup_incomplete(self):
        now = datetime.datetime.now(datetime.UTC)
        Domain.objects.create(name='added.com', user=self.user)
        Domain.objects.create(name='queued.com', user=self.user, dns_provider='godaddy')
        Domain.objects.create(name='legacy-attempt.com', user=self.user, last_verification_attempt=now)
        Domain.objects.create(
            name='verified.com', user=self.user, status=Domain.DomainStatus.VERIFIED, last_verification_attempt=now
        )
        Domain.objects.create(name='failed.com', user=self.user, status=Domain.DomainStatus.FAILED)

        request = self.request_factory.get(self.url)
        request.user = self.user

        data = json.loads(list_custom_domains(request).content.decode())

        self.assertEqual(
            {
                'added.com': True,
                'queued.com': False,
                'legacy-attempt.com': False,
                'verified.com': False,
                'failed.com': False,
            },
            {domain['name']: domain['setupIncomplete'] for domain in data['domains']},
        )


class CustomDomainVerificationResultTestCase(TestCase):
    def setUp(self):
        self.request_factory = RequestFactory()
        self.user = User.objects.create(username=f'test@{settings.PRIMARY_EMAIL_DOMAIN}', oidc_id='1234')
        Subscription.objects.create(user=self.user, status=Subscription.StatusValues.ACTIVE)
        self.url = reverse('custom_domain_verification_result')

    def _get(self, domain_name):
        request = self.request_factory.get(self.url, {'domain-name': domain_name})
        request.user = self.user
        return get_custom_domain_verification_result(request)

    def test_returns_the_stored_result(self):
        result = {
            'critical_errors': ['mxLookupError'],
            'warnings': [],
            'dns_records': [{'type': 'MX', 'name': '@', 'content': 'mail.example.net', 'status': 'missing'}],
            'stale_dns_records': [],
        }
        Domain.objects.create(
            name='example.com',
            user=self.user,
            status=Domain.DomainStatus.FAILED,
            dns_provider='godaddy',
            last_verification_result=result,
            last_verification_attempt=datetime.datetime(2026, 12, 17, 15, 30, tzinfo=datetime.UTC),
        )

        response = self._get('Example.com')

        self.assertEqual(response.status_code, 200)
        data = json.loads(response.content.decode())
        self.assertTrue(data['success'])
        self.assertEqual('failed', data['status'])
        self.assertEqual('godaddy', data['dns_provider'])
        self.assertEqual(result['dns_records'], data['dns_records'])
        self.assertEqual(result['critical_errors'], data['critical_errors'])
        self.assertEqual('2026-12-17T15:30:00Z', data['last_verification_attempt'])

    def test_returns_no_records_when_never_verified(self):
        Domain.objects.create(name='example.com', user=self.user)

        data = json.loads(self._get('example.com').content.decode())

        self.assertTrue(data['success'])
        self.assertNotIn('dns_records', data)
        self.assertIsNone(data['last_verification_attempt'])

    def test_other_users_domain_is_not_found(self):
        other_user = User.objects.create(username=f'other@{settings.PRIMARY_EMAIL_DOMAIN}', oidc_id='5678')
        Domain.objects.create(name='other.com', user=other_user)

        self.assertEqual(self._get('other.com').status_code, 404)


@override_settings(HOSTED_DKIM_DOMAIN='dkim.example.net', HOSTED_DKIM_SELECTORS=['tm1', 'tm2', 'tm3'])
class CustomDomainDNSRecordsTestCase(TestCase):
    def setUp(self):
        self.request_factory = RequestFactory()
        self.user = User.objects.create(username=f'test@{settings.PRIMARY_EMAIL_DOMAIN}', oidc_id='1234')
        Subscription.objects.create(user=self.user, status=Subscription.StatusValues.ACTIVE)
        self.domain = Domain.objects.create(name='example.com', user=self.user)
        self.url = reverse('get_dns_records')

    @patch('thunderbird_accounts.mail.views.mail_tasks.publish_hosted_dkim_dns_records.delay')
    @patch('thunderbird_accounts.mail.domain_verification.check_stale_dns_records')
    @patch('thunderbird_accounts.mail.views.MailClient')
    def test_returns_expected_dns_records_without_verification(
        self,
        mock_mail_client_cls,
        mock_check_stale_dns_records,
        mock_publish_hosted_dkim_dns_records,
    ):
        dkim_records = [
            {
                'type': 'CNAME',
                'name': 'tm1._domainkey.example.com.',
                'content': 'tm1.example.com.dkim.example.net.',
                'priority': '-',
            },
            {
                'type': 'CNAME',
                'name': 'tm2._domainkey.example.com.',
                'content': 'tm2.example.com.dkim.example.net.',
                'priority': '-',
            },
            {
                'type': 'CNAME',
                'name': 'tm3._domainkey.example.com.',
                'content': 'tm3.example.com.dkim.example.net.',
                'priority': '-',
            },
        ]
        mock_instance = Mock()
        dns_records = [
            {'type': 'MX', 'name': '@', 'content': 'mail.example.net', 'priority': '10'},
            *dkim_records,
        ]
        mock_instance.build_expected_dns_records.return_value = dns_records
        mock_mail_client_cls.return_value = mock_instance

        request = self.request_factory.get(self.url, {'domain-name': self.domain.name})
        request.user = self.user

        response = get_dns_records(request)

        self.assertEqual(response.status_code, 200)
        data = json.loads(response.content.decode())
        self.assertTrue(data['success'])
        self.assertEqual(dns_records, data['dns_records'])
        self.assertEqual(dkim_records, data['dkim_cname_records'])
        self.assertEqual([], data['critical_errors'])
        self.assertEqual([], data['warnings'])
        self.assertEqual([], data['stale_dns_records'])
        mock_instance.build_expected_dns_records.assert_called_once_with(self.domain.name)
        mock_instance.ensure_dkim.assert_not_called()
        mock_instance.check_domain_dns.assert_not_called()
        mock_instance.create_dkim.assert_not_called()
        mock_check_stale_dns_records.assert_not_called()
        mock_publish_hosted_dkim_dns_records.assert_not_called()


class VerifyCustomDomainTestCase(TestCase):
    def setUp(self):
        self.client = RequestClient()
        self.user = User.objects.create(username=f'test@{settings.PRIMARY_EMAIL_DOMAIN}', oidc_id='1234')
        Subscription.objects.create(user=self.user, status=Subscription.StatusValues.ACTIVE)
        self.domain = Domain.objects.create(name='example.com', user=self.user)
        self.client.force_login(self.user)
        self.url = reverse('verify_custom_domain')

    def _verified_dns_check(self):
        return {'is_verified': True, 'critical_errors': [], 'warnings': [], 'dns_records': []}

    @override_settings(CUSTOM_DOMAINS_DO_VERIFY=True, STALWART_ADMIN_API_USE_JMAP=True)
    @patch('thunderbird_accounts.mail.views.mail_tasks.publish_hosted_dkim_dns_records.delay')
    @patch('thunderbird_accounts.mail.domain_verification.check_stale_dns_records')
    @patch('thunderbird_accounts.mail.domain_verification.MailClient')
    def test_migrated_pending_domain_is_created_in_stalwart_at_verification(
        self,
        mock_mail_client_cls,
        mock_check_stale_dns_records,
        mock_publish_hosted_dkim,
    ):
        mock_instance = Mock()
        mock_instance.check_domain_dns.return_value = self._verified_dns_check()
        # Nothing was created in Stalwart when the domain was added.
        mock_instance.get_domain.side_effect = DomainNotFoundError(self.domain.name)
        mock_instance.create_domain.return_value = 'domain-id'
        mock_instance.get_domains_by_id.return_value = []
        mock_check_stale_dns_records.return_value = []
        mock_mail_client_cls.return_value = mock_instance
        self.assertIsNone(self.domain.stalwart_id)

        response = self.client.post(
            self.url,
            data=json.dumps({'domain-name': self.domain.name}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(json.loads(response.content.decode())['success'])
        # Created enabled: no is_enabled=False.
        mock_instance.create_domain.assert_called_once_with(self.domain.name)
        mock_instance.update_domain.assert_not_called()
        mock_instance.ensure_dkim.assert_called_once_with(self.domain.name)
        mock_publish_hosted_dkim.assert_called_once_with(self.domain.name)

        self.domain.refresh_from_db()
        self.assertEqual(Domain.DomainStatus.VERIFIED, self.domain.status)
        self.assertEqual('domain-id', self.domain.stalwart_id)

    @override_settings(CUSTOM_DOMAINS_DO_VERIFY=True)
    @patch('thunderbird_accounts.mail.views.mail_tasks.publish_hosted_dkim_dns_records.delay')
    @patch('thunderbird_accounts.mail.domain_verification.check_stale_dns_records')
    @patch('thunderbird_accounts.mail.domain_verification.MailClient')
    def test_success_does_not_activate_pending_dkim_by_default(
        self,
        mock_mail_client_cls,
        mock_check_stale_dns_records,
        mock_publish_hosted_dkim,
    ):
        mock_instance = Mock()
        mock_instance.check_domain_dns.return_value = {
            'is_verified': True,
            'critical_errors': [],
            'warnings': [],
            'dns_records': [],
        }
        mock_instance.create_domain.return_value = 'domain-id'
        mock_instance.get_domain.side_effect = DomainNotFoundError(
            self.domain.name
        )  # Make sure we don't actually have a domain here
        mock_check_stale_dns_records.return_value = []
        mock_mail_client_cls.return_value = mock_instance

        response = self.client.post(
            self.url,
            data=json.dumps({'domain-name': self.domain.name}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200)
        data = json.loads(response.content.decode())
        self.assertTrue(data['success'])
        mock_instance.check_domain_dns.assert_called_once_with(self.domain.name)
        mock_check_stale_dns_records.assert_called_once_with(self.domain.name)
        mock_instance.create_domain.assert_called_once_with(self.domain.name)
        mock_instance.get_domain.assert_called_once_with(self.domain.name)
        mock_instance.ensure_dkim.assert_called_once_with(self.domain.name)
        mock_instance.create_dkim.assert_not_called()
        mock_publish_hosted_dkim.assert_called_once_with(self.domain.name)
        mock_instance.activate_pending_dkim_signatures.assert_not_called()

        self.domain.refresh_from_db()
        self.assertEqual(Domain.DomainStatus.VERIFIED, self.domain.status)
        self.assertEqual('domain-id', self.domain.stalwart_id)

    @override_settings(CUSTOM_DOMAINS_DO_VERIFY=True)
    @patch('thunderbird_accounts.mail.views.mail_tasks.publish_hosted_dkim_dns_records.delay')
    @patch('thunderbird_accounts.mail.domain_verification.check_stale_dns_records')
    @patch('thunderbird_accounts.mail.domain_verification.MailClient')
    def test_reverification_of_ok_domain_is_success(
        self,
        mock_mail_client_cls,
        mock_check_stale_dns_records,
        mock_publish_hosted_dkim,
    ):
        stalwart_id = self.domain.stalwart_id
        self.domain.stalwart_id = stalwart_id
        self.domain.status = Domain.DomainStatus.VERIFIED
        self.domain.stalwart_created_at = datetime.datetime.now(datetime.UTC)
        self.domain.save()

        mock_instance = Mock()
        mock_instance.check_domain_dns.return_value = {
            'is_verified': True,
            'critical_errors': [],
            'warnings': [],
            'dns_records': [],
        }
        mock_instance.create_domain.return_value = None
        mock_instance.get_domain.side_effect = {'id': stalwart_id}
        mock_check_stale_dns_records.return_value = []
        mock_mail_client_cls.return_value = mock_instance

        response = self.client.post(
            self.url,
            data=json.dumps({'domain-name': self.domain.name}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200, response.content)
        data = json.loads(response.content.decode())
        self.assertTrue(data['success'])
        mock_instance.check_domain_dns.assert_called_once_with(self.domain.name)
        mock_check_stale_dns_records.assert_called_once_with(self.domain.name)
        mock_instance.create_domain.assert_not_called()
        mock_instance.get_domain.assert_called_once_with(self.domain.name)

        mock_instance.ensure_dkim.assert_not_called()
        mock_instance.create_dkim.assert_not_called()
        mock_publish_hosted_dkim.assert_not_called()
        mock_instance.activate_pending_dkim_signatures.assert_not_called()

        self.domain.refresh_from_db()
        self.assertEqual(Domain.DomainStatus.VERIFIED, self.domain.status)
        self.assertEqual(stalwart_id, self.domain.stalwart_id)

    @override_settings(CUSTOM_DOMAINS_DO_VERIFY=True)
    @patch('thunderbird_accounts.mail.views.mail_tasks.publish_hosted_dkim_dns_records.delay')
    @patch('thunderbird_accounts.mail.domain_verification.check_stale_dns_records')
    @patch('thunderbird_accounts.mail.domain_verification.MailClient')
    def test_reverification_of_pending_provisioned_domain_does_not_reprovision(
        self,
        mock_mail_client_cls,
        mock_check_stale_dns_records,
        mock_publish_hosted_dkim,
    ):
        """A re-verification is queued as PENDING, so provisioning is decided by stalwart_created_at"""
        created_at = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        verified_at = datetime.datetime(2026, 1, 2, tzinfo=datetime.UTC)
        self.domain.stalwart_id = 'domain-id'
        self.domain.status = Domain.DomainStatus.PENDING
        self.domain.stalwart_created_at = created_at
        self.domain.verified_at = verified_at
        self.domain.save()

        mock_instance = Mock()
        mock_instance.check_domain_dns.return_value = {
            'is_verified': True,
            'critical_errors': [],
            'warnings': [],
            'dns_records': [],
        }
        mock_instance.get_domain.return_value = {'id': 'domain-id'}
        mock_check_stale_dns_records.return_value = []
        mock_mail_client_cls.return_value = mock_instance

        response = self.client.post(
            self.url,
            data=json.dumps({'domain-name': self.domain.name}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200, response.content)
        mock_instance.create_domain.assert_not_called()
        mock_instance.ensure_dkim.assert_not_called()
        mock_instance.activate_pending_dkim_signatures.assert_not_called()
        mock_publish_hosted_dkim.assert_not_called()

        self.domain.refresh_from_db()
        self.assertEqual(Domain.DomainStatus.VERIFIED, self.domain.status)
        self.assertEqual(created_at, self.domain.stalwart_created_at)
        self.assertEqual(verified_at, self.domain.verified_at)

    @override_settings(CUSTOM_DOMAINS_DO_VERIFY=True)
    @patch('thunderbird_accounts.mail.views.mail_tasks.publish_hosted_dkim_dns_records.delay')
    @patch('thunderbird_accounts.mail.domain_verification.check_stale_dns_records')
    @patch('thunderbird_accounts.mail.domain_verification.MailClient')
    def test_reverification_of_bad_domain_is_success(
        self,
        mock_mail_client_cls,
        mock_check_stale_dns_records,
        mock_publish_hosted_dkim,
    ):
        """This test-case is a reverification of a VERIFIED domain that does not have a Stalwart entry"""
        stalwart_id = self.domain.stalwart_id
        self.domain.stalwart_id = stalwart_id
        self.domain.status = Domain.DomainStatus.VERIFIED
        self.domain.stalwart_created_at = datetime.datetime.now(datetime.UTC)
        self.domain.save()

        mock_instance = Mock()
        mock_instance.check_domain_dns.return_value = {
            'is_verified': True,
            'critical_errors': [],
            'warnings': [],
            'dns_records': [],
        }
        mock_instance.create_domain.return_value = stalwart_id
        mock_instance.get_domain.side_effect = DomainNotFoundError(self.domain.name)
        mock_check_stale_dns_records.return_value = []
        mock_mail_client_cls.return_value = mock_instance

        response = self.client.post(
            self.url,
            data=json.dumps({'domain-name': self.domain.name}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200, response.content)
        data = json.loads(response.content.decode())
        self.assertTrue(data['success'])
        mock_instance.check_domain_dns.assert_called_once_with(self.domain.name)
        mock_check_stale_dns_records.assert_called_once_with(self.domain.name)
        mock_instance.create_domain.assert_called_once_with(self.domain.name)
        mock_instance.get_domain.assert_called_once_with(self.domain.name)

        mock_instance.ensure_dkim.assert_called_once_with(self.domain.name)
        mock_instance.create_dkim.assert_not_called()
        mock_publish_hosted_dkim.assert_called_once_with(self.domain.name)
        mock_instance.activate_pending_dkim_signatures.assert_not_called()

        self.domain.refresh_from_db()
        self.assertEqual(Domain.DomainStatus.VERIFIED, self.domain.status)
        self.assertEqual(stalwart_id, self.domain.stalwart_id)

    @override_settings(CUSTOM_DOMAINS_DO_VERIFY=True)
    @patch('thunderbird_accounts.mail.views.mail_tasks.publish_hosted_dkim_dns_records.delay')
    @patch('thunderbird_accounts.mail.domain_verification.check_stale_dns_records')
    @patch('thunderbird_accounts.mail.domain_verification.MailClient')
    def test_reverification_of_unverified_domain_is_success(
        self,
        mock_mail_client_cls,
        mock_check_stale_dns_records,
        mock_publish_hosted_dkim,
    ):
        """This test-case is a reverification of a VERIFIED domain that does not have a Stalwart entry"""
        stalwart_id = self.domain.stalwart_id
        self.domain.stalwart_id = stalwart_id
        self.domain.status = Domain.DomainStatus.FAILED
        self.domain.stalwart_created_at = datetime.datetime.now(datetime.UTC)
        self.domain.save()

        mock_instance = Mock()
        mock_instance.check_domain_dns.return_value = {
            'is_verified': True,
            'critical_errors': [],
            'warnings': [],
            'dns_records': [],
        }
        mock_instance.create_domain.return_value = None
        mock_instance.get_domain.return_value = {'id': stalwart_id}
        mock_check_stale_dns_records.return_value = []
        mock_mail_client_cls.return_value = mock_instance

        response = self.client.post(
            self.url,
            data=json.dumps({'domain-name': self.domain.name}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200, response.content)
        data = json.loads(response.content.decode())
        self.assertTrue(data['success'])
        mock_instance.check_domain_dns.assert_called_once_with(self.domain.name)
        mock_check_stale_dns_records.assert_called_once_with(self.domain.name)
        mock_instance.create_domain.assert_not_called()
        mock_instance.get_domain.assert_called_once_with(self.domain.name)

        mock_instance.ensure_dkim.assert_called_once_with(self.domain.name)
        mock_instance.create_dkim.assert_not_called()
        mock_publish_hosted_dkim.assert_called_once_with(self.domain.name)
        mock_instance.activate_pending_dkim_signatures.assert_not_called()

        self.domain.refresh_from_db()
        self.assertEqual(Domain.DomainStatus.VERIFIED, self.domain.status)
        self.assertEqual(stalwart_id, self.domain.stalwart_id)

    @override_settings(CUSTOM_DOMAINS_DO_VERIFY=True)
    @patch('thunderbird_accounts.mail.views.mail_tasks.publish_hosted_dkim_dns_records.delay')
    @patch('thunderbird_accounts.mail.domain_verification.check_stale_dns_records')
    @patch('thunderbird_accounts.mail.domain_verification.MailClient')
    def test_autodiscover_record_is_critical_error(
        self,
        mock_mail_client_cls,
        mock_check_stale_dns_records,
        mock_publish_hosted_dkim,
    ):
        mock_instance = Mock()
        mock_instance.check_domain_dns.return_value = {
            'is_verified': True,
            'critical_errors': [],
            'warnings': [],
            'dns_records': [],
        }
        mock_mail_client_cls.return_value = mock_instance
        mock_check_stale_dns_records.return_value = [
            {
                'code': StaleDNSRecordCode.AUTODISCOVER_CNAME_UNEXPECTED.value,
                'type': 'A',
                'name': f'autodiscover.{self.domain.name}',
                'existing_values': ['203.0.113.10'],
            }
        ]

        response = self.client.post(
            self.url,
            data=json.dumps({'domain-name': self.domain.name}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200)
        data = json.loads(response.content.decode())
        self.assertFalse(data['success'])
        self.assertIn(DomainVerificationErrors.AUTODISCOVER_RECORD_FOUND.value, data['critical_errors'])
        self.assertEqual(mock_check_stale_dns_records.return_value, data['stale_dns_records'])
        mock_instance.create_domain.assert_not_called()
        mock_instance.ensure_dkim.assert_not_called()
        mock_publish_hosted_dkim.assert_not_called()

        self.domain.refresh_from_db()
        self.assertEqual(Domain.DomainStatus.FAILED, self.domain.status)

    @override_settings(CUSTOM_DOMAINS_DO_VERIFY=True)
    @patch('thunderbird_accounts.mail.views.mail_tasks.publish_hosted_dkim_dns_records.delay')
    @patch('thunderbird_accounts.mail.domain_verification.check_stale_dns_records')
    @patch('thunderbird_accounts.mail.domain_verification.MailClient')
    def test_autodiscover_srv_record_is_critical_error(
        self,
        mock_mail_client_cls,
        mock_check_stale_dns_records,
        mock_publish_hosted_dkim,
    ):
        mock_instance = Mock()
        mock_instance.check_domain_dns.return_value = {
            'is_verified': True,
            'critical_errors': [],
            'warnings': [],
            'dns_records': [],
        }
        mock_mail_client_cls.return_value = mock_instance
        mock_check_stale_dns_records.return_value = [
            {
                'code': StaleDNSRecordCode.AUTODISCOVER_SRV_UNEXPECTED.value,
                'type': 'SRV',
                'name': f'_autodiscover._tcp.{self.domain.name}',
                'existing_values': ['0 0 443 cpanelemaildiscovery.cpanel.net'],
            }
        ]

        response = self.client.post(
            self.url,
            data=json.dumps({'domain-name': self.domain.name}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200)
        data = json.loads(response.content.decode())
        self.assertFalse(data['success'])
        self.assertIn(DomainVerificationErrors.AUTODISCOVER_SRV_RECORD_FOUND.value, data['critical_errors'])
        self.assertEqual(mock_check_stale_dns_records.return_value, data['stale_dns_records'])
        mock_instance.create_domain.assert_not_called()
        mock_instance.ensure_dkim.assert_not_called()
        mock_publish_hosted_dkim.assert_not_called()

        self.domain.refresh_from_db()
        self.assertEqual(Domain.DomainStatus.FAILED, self.domain.status)

    def _mock_client_verified_then_create_raises(self, mock_mail_client_cls, side_effect):
        """MailClient mock whose DNS check passes (so create_domain() is reached),
        with create_domain() raising the given side effect."""
        mock_instance = Mock()
        mock_instance.check_domain_dns.return_value = {
            'is_verified': True,
            'critical_errors': [],
            'warnings': [],
            'dns_records': [],
        }
        mock_instance.get_domain.side_effect = DomainNotFoundError(self.domain.name)
        mock_instance.create_domain.side_effect = side_effect
        mock_mail_client_cls.return_value = mock_instance
        return mock_instance

    @staticmethod
    def _http_error(status_code: int) -> requests.exceptions.HTTPError:
        response = requests.Response()
        response.status_code = status_code
        return requests.exceptions.HTTPError(f'{status_code} Server Error', response=response)

    def test_backend_error_transience_is_explicit(self):
        transient_errors = [self._http_error(status_code) for status_code in (500, 502, 503, 504)] + [
            requests.ConnectionError('Connection refused'),
            requests.Timeout('Request timed out'),
        ]
        non_transient_errors = [self._http_error(status_code) for status_code in (400, 501, 505)] + [
            requests.RequestException('Unclassified request failure')
        ]

        for error in transient_errors:
            with self.subTest(error=error):
                self.assertTrue(_is_transient_backend_error(error))

        for error in non_transient_errors:
            with self.subTest(error=error):
                self.assertFalse(_is_transient_backend_error(error))

    @override_settings(CUSTOM_DOMAINS_DO_VERIFY=True)
    @patch('thunderbird_accounts.mail.domain_verification.check_stale_dns_records')
    @patch('thunderbird_accounts.mail.domain_verification.MailClient')
    def test_backend_500_during_create_domain_returns_503(self, mock_mail_client_cls, mock_check_stale_dns_records):
        """DNS verification succeeds, then the Stalwart backend returns 500 on
        create_domain() (/api/principal/deploy). That transient outage returns 503
        with the stable `mail_backend_unavailable` code, and leaves the domain
        PENDING rather than flipping it to FAILED."""
        mock_check_stale_dns_records.return_value = []
        self._mock_client_verified_then_create_raises(mock_mail_client_cls, self._http_error(500))

        response = self.client.post(
            self.url,
            data=json.dumps({'domain-name': self.domain.name}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 503, response.content)
        body = json.loads(response.content.decode())
        self.assertFalse(body['success'])
        self.assertEqual('mail_backend_unavailable', body['code'])

        self.domain.refresh_from_db()
        self.assertEqual(Domain.DomainStatus.PENDING, self.domain.status)

    @override_settings(CUSTOM_DOMAINS_DO_VERIFY=True)
    @patch('thunderbird_accounts.mail.domain_verification.check_stale_dns_records')
    @patch('thunderbird_accounts.mail.domain_verification.MailClient')
    def test_backend_4xx_is_not_transient_returns_500(self, mock_mail_client_cls, mock_check_stale_dns_records):
        """A non-transient backend response (4xx) is a genuine failure, not a
        retryable outage, so it keeps the original 500 + FAILED behaviour."""
        mock_check_stale_dns_records.return_value = []
        self._mock_client_verified_then_create_raises(mock_mail_client_cls, self._http_error(400))

        response = self.client.post(
            self.url,
            data=json.dumps({'domain-name': self.domain.name}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 500, response.content)
        self.assertFalse(json.loads(response.content.decode())['success'])

        self.domain.refresh_from_db()
        self.assertEqual(Domain.DomainStatus.FAILED, self.domain.status)

    @override_settings(CUSTOM_DOMAINS_DO_VERIFY=True)
    @patch('thunderbird_accounts.mail.domain_verification.MailClient')
    def test_unexpected_error_still_returns_500(self, mock_mail_client_cls):
        """A genuine, unexpected (non-requests) error keeps the original 500 +
        FAILED behaviour — only transient backend outages are downgraded to 503."""
        mock_instance = Mock()
        mock_instance.check_domain_dns.side_effect = ValueError('unexpected internal error')
        mock_mail_client_cls.return_value = mock_instance

        response = self.client.post(
            self.url,
            data=json.dumps({'domain-name': self.domain.name}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 500, response.content)
        self.assertFalse(json.loads(response.content.decode())['success'])

        self.domain.refresh_from_db()
        self.assertEqual(Domain.DomainStatus.FAILED, self.domain.status)

    @override_settings(CUSTOM_DOMAINS_DO_VERIFY=True)
    @patch('thunderbird_accounts.mail.domain_verification.MailClient')
    def test_verification_is_refused_while_another_is_running(self, mock_mail_client_cls):
        cache.clear()
        self.assertTrue(acquire_verification_lock(self.domain.uuid))

        response = self.client.post(
            self.url,
            data=json.dumps({'domain-name': self.domain.name}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 409, response.content)
        self.assertEqual({'success': False, 'code': 'verification_in_progress'}, json.loads(response.content.decode()))
        mock_mail_client_cls.assert_not_called()
        self.domain.refresh_from_db()
        self.assertEqual(Domain.DomainStatus.PENDING, self.domain.status)
        # The refused request must not release the lock the running verification holds.
        self.assertFalse(acquire_verification_lock(self.domain.uuid))
        cache.clear()

    @override_settings(CUSTOM_DOMAINS_DO_VERIFY=True)
    @patch('thunderbird_accounts.mail.views.mail_tasks.publish_hosted_dkim_dns_records.delay')
    @patch('thunderbird_accounts.mail.domain_verification.check_stale_dns_records')
    @patch('thunderbird_accounts.mail.domain_verification.MailClient')
    def test_verification_lock_is_released_after_success_and_after_an_error(
        self,
        mock_mail_client_cls,
        mock_check_stale_dns_records,
        mock_publish_hosted_dkim,
    ):
        cache.clear()
        mock_instance = Mock()
        mock_instance.check_domain_dns.return_value = self._verified_dns_check()
        mock_instance.get_domain.side_effect = DomainNotFoundError(self.domain.name)
        mock_instance.create_domain.return_value = 'domain-id'
        mock_check_stale_dns_records.return_value = []
        mock_mail_client_cls.return_value = mock_instance

        response = self.client.post(
            self.url,
            data=json.dumps({'domain-name': self.domain.name}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(acquire_verification_lock(self.domain.uuid))
        release_verification_lock(self.domain.uuid)

        mock_instance.check_domain_dns.side_effect = RuntimeError('boom')
        response = self.client.post(
            self.url,
            data=json.dumps({'domain-name': self.domain.name}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 500, response.content)
        self.assertTrue(acquire_verification_lock(self.domain.uuid))
        cache.clear()

    @override_settings(CUSTOM_DOMAINS_DO_VERIFY=True)
    @override_flag(settings.WAFFLE_FLAG_CUSTOM_DOMAINS_REVAMP, active=True)
    @patch('thunderbird_accounts.mail.views.mail_tasks.verify_custom_domain_and_notify.delay')
    @patch('thunderbird_accounts.mail.domain_verification.MailClient')
    def test_revamp_flag_queues_verification_task(self, mock_mail_client_cls, mock_delay):
        self.domain.status = Domain.DomainStatus.FAILED
        self.domain.save()
        cache.clear()

        response = self.client.post(
            self.url,
            data=json.dumps({'domain-name': self.domain.name}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 202, response.content)
        self.assertEqual({'success': True, 'queued': True}, json.loads(response.content.decode()))
        mock_delay.assert_called_once_with(str(self.domain.uuid))
        mock_mail_client_cls.assert_not_called()

        self.domain.refresh_from_db()
        self.assertEqual(Domain.DomainStatus.FAILED, self.domain.status)
        cache.clear()

    def _post_directly(self, body):
        # Calls the view without the session middleware, which needs the cache backend
        request = RequestFactory().post(self.url, data=json.dumps(body), content_type='application/json')
        request.user = self.user
        return verify_custom_domain(request)

    @override_flag(settings.WAFFLE_FLAG_CUSTOM_DOMAINS_REVAMP, active=True)
    @patch('thunderbird_accounts.mail.views.release_verification_lock')
    @patch('thunderbird_accounts.mail.views.acquire_verification_lock', return_value=True)
    @patch('thunderbird_accounts.mail.views.mail_tasks.verify_custom_domain_and_notify.delay')
    def test_saves_the_dns_provider_when_one_is_sent(self, mock_delay, mock_acquire, mock_release):
        response = self._post_directly({'domain-name': self.domain.name, 'dns-provider': 'metanet-plesk'})

        self.assertEqual(response.status_code, 202, response.content)
        self.domain.refresh_from_db()
        self.assertEqual('metanet-plesk', self.domain.dns_provider)

    @override_flag(settings.WAFFLE_FLAG_CUSTOM_DOMAINS_REVAMP, active=True)
    @patch('thunderbird_accounts.mail.views.release_verification_lock')
    @patch('thunderbird_accounts.mail.views.acquire_verification_lock', return_value=True)
    @patch('thunderbird_accounts.mail.views.mail_tasks.verify_custom_domain_and_notify.delay')
    def test_keeps_the_dns_provider_when_none_is_sent(self, mock_delay, mock_acquire, mock_release):
        self.domain.dns_provider = 'godaddy'
        self.domain.save()

        response = self._post_directly({'domain-name': self.domain.name})

        self.assertEqual(response.status_code, 202, response.content)
        self.domain.refresh_from_db()
        self.assertEqual('godaddy', self.domain.dns_provider)

    def test_rejects_an_invalid_dns_provider(self):
        for invalid in ['Go Daddy', '', 'a' * 51, 5]:
            response = self._post_directly({'domain-name': self.domain.name, 'dns-provider': invalid})

            self.assertEqual(response.status_code, 400, invalid)

        self.domain.refresh_from_db()
        self.assertEqual('', self.domain.dns_provider)

    @override_flag(settings.WAFFLE_FLAG_CUSTOM_DOMAINS_REVAMP, active=True)
    @patch('thunderbird_accounts.mail.views.mail_tasks.verify_custom_domain_and_notify.delay')
    def test_revamp_flag_resets_a_verified_domain_to_pending_when_queueing(self, mock_delay):
        self.domain.status = Domain.DomainStatus.VERIFIED
        self.domain.save()
        cache.clear()

        response = self.client.post(
            self.url,
            data=json.dumps({'domain-name': self.domain.name}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 202, response.content)
        mock_delay.assert_called_once_with(str(self.domain.uuid))
        self.domain.refresh_from_db()
        self.assertEqual(Domain.DomainStatus.PENDING, self.domain.status)
        cache.clear()

    @override_flag(settings.WAFFLE_FLAG_CUSTOM_DOMAINS_REVAMP, active=True)
    @patch('thunderbird_accounts.mail.views.mail_tasks.verify_custom_domain_and_notify.delay')
    def test_revamp_flag_restores_status_when_queueing_fails(self, mock_delay):
        self.domain.status = Domain.DomainStatus.VERIFIED
        self.domain.save()
        cache.clear()
        mock_delay.side_effect = ConnectionError('broker down')
        self.client.raise_request_exception = False

        response = self.client.post(
            self.url,
            data=json.dumps({'domain-name': self.domain.name}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 500)
        self.domain.refresh_from_db()
        self.assertEqual(Domain.DomainStatus.VERIFIED, self.domain.status)
        cache.clear()

    @override_flag(settings.WAFFLE_FLAG_CUSTOM_DOMAINS_REVAMP, active=True)
    @patch('thunderbird_accounts.mail.views.mail_tasks.verify_custom_domain_and_notify.delay')
    def test_revamp_flag_does_not_queue_a_second_task_while_one_is_pending(self, mock_delay):
        cache.clear()
        for attempt in range(2):
            response = self.client.post(
                self.url,
                data=json.dumps({'domain-name': self.domain.name}),
                content_type='application/json',
            )
            self.assertEqual(response.status_code, 202, response.content)

        mock_delay.assert_called_once_with(str(self.domain.uuid))
        cache.clear()

    @override_flag(settings.WAFFLE_FLAG_CUSTOM_DOMAINS_REVAMP, active=True)
    @patch('thunderbird_accounts.mail.views.mail_tasks.verify_custom_domain_and_notify.delay')
    def test_revamp_flag_releases_lock_when_queueing_fails(self, mock_delay):
        cache.clear()
        mock_delay.side_effect = [ConnectionError('broker down'), None]
        self.client.raise_request_exception = False

        response = self.client.post(
            self.url,
            data=json.dumps({'domain-name': self.domain.name}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 500)

        response = self.client.post(
            self.url,
            data=json.dumps({'domain-name': self.domain.name}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 202)
        self.assertEqual(mock_delay.call_count, 2)
        cache.clear()


class RemoveCustomDomainTestCase(TestCase):
    def setUp(self):
        self.request_factory = RequestFactory()
        self.user = User.objects.create(username=f'test@{settings.PRIMARY_EMAIL_DOMAIN}', oidc_id='1234')
        Subscription.objects.create(user=self.user, status=Subscription.StatusValues.ACTIVE)
        self.account = Account.objects.create(name=f'test@{settings.PRIMARY_EMAIL_DOMAIN}', user=self.user)
        self.domain = Domain.objects.create(
            name='example.com',
            user=self.user,
            stalwart_id='domain-id',
            status=Domain.DomainStatus.VERIFIED,
        )
        self.url = reverse('remove_custom_domain')

    def _delete_domain(self):
        request = self.request_factory.delete(
            self.url,
            data=json.dumps({'domain-name': self.domain.name}),
            content_type='application/json',
        )
        request.user = self.user
        return remove_custom_domain(request)

    @patch('thunderbird_accounts.mail.views.mail_tasks.delete_hosted_dkim_dns_records.delay')
    @patch('thunderbird_accounts.mail.views.MailClient')
    def test_success_deletes_stalwart_dkim_cloudflare_records_and_local_domain(
        self,
        mock_mail_client_cls,
        mock_delete_hosted_dkim_dns_records,
    ):
        mock_instance = Mock()
        mock_mail_client_cls.return_value = mock_instance

        response = self._delete_domain()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.content.decode()), {'success': True})
        mock_instance.delete_domain.assert_called_once_with(self.domain.name)
        mock_instance.delete_dkim.assert_called_once_with(self.domain.name)
        mock_delete_hosted_dkim_dns_records.assert_called_once_with(self.domain.name)
        self.assertFalse(Domain.objects.filter(name=self.domain.name).exists())

    @patch('thunderbird_accounts.mail.views.mail_tasks.delete_hosted_dkim_dns_records.delay')
    @patch('thunderbird_accounts.mail.views.MailClient')
    def test_deleting_an_already_removed_domain_is_successful(
        self,
        mock_mail_client_cls,
        mock_delete_hosted_dkim_dns_records,
    ):
        mock_instance = Mock()
        mock_mail_client_cls.return_value = mock_instance

        self.assertEqual(self._delete_domain().status_code, 200)
        response = self._delete_domain()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.content.decode()), {'success': True})
        mock_instance.delete_domain.assert_called_once_with(self.domain.name)
        mock_instance.delete_dkim.assert_called_once_with(self.domain.name)
        mock_delete_hosted_dkim_dns_records.assert_called_once_with(self.domain.name)

    @patch('thunderbird_accounts.mail.views.mail_tasks.delete_hosted_dkim_dns_records.delay')
    @patch('thunderbird_accounts.mail.views.MailClient')
    def test_pending_domain_still_deletes_dkim_and_cloudflare_records(
        self,
        mock_mail_client_cls,
        mock_delete_hosted_dkim_dns_records,
    ):
        self.domain.stalwart_id = None
        self.domain.status = Domain.DomainStatus.PENDING
        self.domain.save()
        mock_instance = Mock()
        mock_mail_client_cls.return_value = mock_instance

        response = self._delete_domain()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.content.decode()), {'success': True})
        mock_instance.delete_domain.assert_not_called()
        mock_instance.delete_dkim.assert_called_once_with(self.domain.name)
        mock_delete_hosted_dkim_dns_records.assert_called_once_with(self.domain.name)
        self.assertFalse(Domain.objects.filter(name=self.domain.name).exists())

    @override_settings(STALWART_ADMIN_API_USE_JMAP=True)
    @patch('thunderbird_accounts.mail.views.mail_tasks.delete_hosted_dkim_dns_records.delay')
    @patch('thunderbird_accounts.mail.views.MailClient')
    def test_migrated_pending_domain_without_stalwart_id_deletes_remote_domain(
        self,
        mock_mail_client_cls,
        mock_delete_hosted_dkim_dns_records,
    ):
        self.domain.stalwart_id = None
        self.domain.status = Domain.DomainStatus.PENDING
        self.domain.save()
        mock_instance = Mock()
        mock_mail_client_cls.return_value = mock_instance

        response = self._delete_domain()

        self.assertEqual(response.status_code, 200)
        mock_instance.delete_domain.assert_called_once_with(self.domain.name)
        mock_instance.delete_dkim.assert_not_called()
        mock_delete_hosted_dkim_dns_records.assert_called_once_with(self.domain.name)
        self.assertFalse(Domain.objects.filter(name=self.domain.name).exists())

    @override_settings(STALWART_ADMIN_API_USE_JMAP=True)
    @patch('thunderbird_accounts.mail.views._capture_domain_exception')
    @patch('thunderbird_accounts.mail.views.mail_tasks.delete_hosted_dkim_dns_records.delay')
    @patch('thunderbird_accounts.mail.views.MailClient')
    def test_migrated_pending_domain_missing_from_stalwart_is_removed_quietly(
        self,
        mock_mail_client_cls,
        mock_delete_hosted_dkim_dns_records,
        mock_capture_domain_exception,
    ):
        self.domain.stalwart_id = None
        self.domain.status = Domain.DomainStatus.PENDING
        self.domain.save()
        mock_instance = Mock()
        mock_instance.delete_domain.side_effect = DomainNotFoundError(self.domain.name)
        mock_mail_client_cls.return_value = mock_instance

        response = self._delete_domain()

        self.assertEqual(response.status_code, 200)
        # No stalwart_id means it was never created in Stalwart, so this is expected and not reported.
        mock_capture_domain_exception.assert_not_called()
        mock_delete_hosted_dkim_dns_records.assert_called_once_with(self.domain.name)
        self.assertFalse(Domain.objects.filter(name=self.domain.name).exists())

    @override_settings(STALWART_ADMIN_API_USE_JMAP=True)
    @patch('thunderbird_accounts.mail.views._capture_domain_exception')
    @patch('thunderbird_accounts.mail.views.mail_tasks.delete_hosted_dkim_dns_records.delay')
    @patch('thunderbird_accounts.mail.views.MailClient')
    def test_migrated_domain_with_stalwart_id_missing_from_stalwart_is_reported(
        self,
        mock_mail_client_cls,
        mock_delete_hosted_dkim_dns_records,
        mock_capture_domain_exception,
    ):
        # Verified once, then failed a later re-verification: still expected to be in Stalwart.
        self.domain.status = Domain.DomainStatus.FAILED
        self.domain.save()
        mock_instance = Mock()
        mock_instance.get_domains_by_id.return_value = []
        mock_instance.delete_domain.side_effect = DomainNotFoundError(self.domain.name)
        mock_mail_client_cls.return_value = mock_instance

        response = self._delete_domain()

        self.assertEqual(response.status_code, 200)
        mock_capture_domain_exception.assert_called_once()
        self.assertFalse(Domain.objects.filter(name=self.domain.name).exists())

    @patch('thunderbird_accounts.mail.views.mail_tasks.delete_hosted_dkim_dns_records.delay')
    @patch('thunderbird_accounts.mail.views.MailClient')
    def test_domain_with_aliases_removes_aliases_and_domain(
        self,
        mock_mail_client_cls,
        mock_delete_hosted_dkim_dns_records,
    ):
        mock_instance = Mock()
        mock_mail_client_cls.return_value = mock_instance
        Email.objects.create(address=f'alias@{self.domain.name}', type=Email.EmailType.ALIAS, account=self.account)
        Email.objects.create(address=f'@{self.domain.name}', type=Email.EmailType.ALIAS, account=self.account)
        other = Email.objects.create(
            address=f'alias@{settings.PRIMARY_EMAIL_DOMAIN}', type=Email.EmailType.ALIAS, account=self.account
        )

        response = self._delete_domain()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.content.decode()), {'success': True})
        mock_instance.delete_email_addresses.assert_called_once()
        removed = mock_instance.delete_email_addresses.call_args.args[1]
        self.assertCountEqual(removed, [f'alias@{self.domain.name}', f'@{self.domain.name}'])
        mock_instance.delete_domain.assert_called_once_with(self.domain.name)
        self.assertFalse(Domain.objects.filter(name=self.domain.name).exists())
        self.assertEqual(list(Email.objects.filter(account=self.account)), [other])

    @patch('thunderbird_accounts.mail.views.mail_tasks.delete_hosted_dkim_dns_records.delay')
    @patch('thunderbird_accounts.mail.views.MailClient')
    def test_alias_removal_failure_keeps_domain(
        self,
        mock_mail_client_cls,
        mock_delete_hosted_dkim_dns_records,
    ):
        mock_instance = Mock()
        mock_instance.delete_email_addresses.side_effect = RuntimeError('boom')
        mock_mail_client_cls.return_value = mock_instance
        Email.objects.create(address=f'alias@{self.domain.name}', type=Email.EmailType.ALIAS, account=self.account)

        response = self._delete_domain()

        self.assertEqual(response.status_code, 500)
        mock_instance.delete_domain.assert_not_called()
        mock_delete_hosted_dkim_dns_records.assert_not_called()
        self.assertTrue(Domain.objects.filter(name=self.domain.name).exists())
        self.assertTrue(Email.objects.filter(address=f'alias@{self.domain.name}').exists())


class AddEmailAliasTestCase(TestCase):
    def setUp(self):
        self.client = RequestClient()
        self.plan = Plan.objects.create(name='Test Plan', mail_address_count=5)
        self.user = User.objects.create(
            username=f'test@{settings.PRIMARY_EMAIL_DOMAIN}', oidc_id='1234', plan=self.plan
        )
        Subscription.objects.create(user=self.user, status=Subscription.StatusValues.ACTIVE)
        self.account = Account.objects.create(name=f'test@{settings.PRIMARY_EMAIL_DOMAIN}', user=self.user)
        self.client.force_login(self.user)

    def test_success(self):
        email_alias_url = reverse('add_email_alias')

        with patch('thunderbird_accounts.mail.views.MailClient', Mock()) as mock:
            instance = Mock()
            mock.save_email_addresses = instance
            response = self.client.post(
                email_alias_url,
                data={'email-alias': 'buddy', 'domain': settings.PRIMARY_EMAIL_DOMAIN},
                content_type='application/json',
            )
            self.assertEqual(response.status_code, 200)
            self.assertTrue(json.loads(response.content.decode())['success'])

    def test_returns_the_stored_lowercase_address(self):
        with patch('thunderbird_accounts.mail.views.MailClient', Mock()):
            response = self.client.post(
                reverse('add_email_alias'),
                data={'email-alias': 'Buddy', 'domain': settings.PRIMARY_EMAIL_DOMAIN},
                content_type='application/json',
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.content.decode())['email_alias'], f'buddy@{settings.PRIMARY_EMAIL_DOMAIN}')
        self.assertTrue(Email.objects.filter(address=f'buddy@{settings.PRIMARY_EMAIL_DOMAIN}').exists())

    def test_returns_catch_all_as_bare_domain(self):
        domain = Domain.objects.create(name='customdomain.com', user=self.user, status=Domain.DomainStatus.VERIFIED)

        with patch('thunderbird_accounts.mail.views.MailClient', Mock()):
            response = self.client.post(
                reverse('add_email_alias'),
                data={'email-alias': '*', 'domain': domain.name},
                content_type='application/json',
            )

        self.assertEqual(json.loads(response.content.decode())['email_alias'], '@customdomain.com')

    def test_rejects_alias_on_unverified_custom_domain(self):
        for status in [Domain.DomainStatus.PENDING, Domain.DomainStatus.FAILED]:
            domain = Domain.objects.create(name=f'{status}.com', user=self.user, status=status)

            for alias in ['buddy', '*', '']:
                with self.subTest(status=status, alias=alias):
                    with patch('thunderbird_accounts.mail.views.MailClient', Mock()) as mail_client:
                        response = self.client.post(
                            reverse('add_email_alias'),
                            data={'email-alias': alias, 'domain': domain.name},
                            content_type='application/json',
                        )

                    self.assertIn(response.status_code, [400, 404])
                    self.assertFalse(json.loads(response.content.decode())['success'])
                    mail_client.return_value.save_email_addresses.assert_not_called()
                    self.assertFalse(Email.objects.filter(address__endswith=f'@{domain.name}').exists())

    def test_rejects_alias_on_unverified_custom_domain_as_not_found(self):
        domain = Domain.objects.create(name='pending.com', user=self.user, status=Domain.DomainStatus.PENDING)

        response = self.client.post(
            reverse('add_email_alias'),
            data={'email-alias': 'buddy', 'domain': domain.name},
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 404)
        self.assertEqual(json.loads(response.content.decode()), {'success': False, 'error': _('Domain not found.')})

    def test_domain_not_found_precedes_address_checks(self):
        Domain.objects.create(name='pending.com', user=self.user, status=Domain.DomainStatus.PENDING)
        Email.objects.create(address='taken@elsewhere.com', type=Email.EmailType.ALIAS, account=self.account)

        for alias, domain in [('admin', 'pending.com'), ('taken', 'elsewhere.com')]:
            with self.subTest(alias=alias, domain=domain):
                with patch('thunderbird_accounts.mail.views.is_address_taken') as is_address_taken:
                    response = self.client.post(
                        reverse('add_email_alias'),
                        data={'email-alias': alias, 'domain': domain},
                        content_type='application/json',
                    )

                self.assertEqual(response.status_code, 404)
                is_address_taken.assert_not_called()

    def test_rejects_alias_with_plus_symbol(self):
        email_alias_url = reverse('add_email_alias')

        response = self.client.post(
            email_alias_url,
            data={'email-alias': 'buddy+tag', 'domain': settings.PRIMARY_EMAIL_DOMAIN},
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            json.loads(response.content.decode()),
            {'success': False, 'error': _('The + symbol is not allowed.')},
        )

    def test_rejects_alias_with_asterisk(self):
        domain = Domain.objects.create(name='customdomain.com', user=self.user, status=Domain.DomainStatus.VERIFIED)
        cases = [
            ('aa*', settings.PRIMARY_EMAIL_DOMAIN),
            ('aa*', domain.name),
            ('*aa', domain.name),
            ('**', domain.name),
        ]

        for alias, alias_domain in cases:
            with self.subTest(alias=alias, domain=alias_domain):
                with patch('thunderbird_accounts.mail.views.MailClient', Mock()) as mock:
                    response = self.client.post(
                        reverse('add_email_alias'),
                        data={'email-alias': alias, 'domain': alias_domain},
                        content_type='application/json',
                    )

                self.assertEqual(response.status_code, 400)
                self.assertEqual(
                    json.loads(response.content.decode()),
                    {'success': False, 'error': _('The * symbol is not allowed as part of an alias name.')},
                )
                mock.assert_not_called()
                self.assertFalse(Email.objects.filter(address__contains='*').exists())

    def test_success_catch_all(self):
        email_alias_url = reverse('add_email_alias')
        domain = Domain.objects.create(
            name='customdomain.com',
            user=self.user,
            status=Domain.DomainStatus.VERIFIED,
        )

        for alias in ['', '*']:
            with patch('thunderbird_accounts.mail.views.MailClient', Mock()) as mock:
                instance = Mock()
                mock.save_email_addresses = instance
                response = self.client.post(
                    email_alias_url,
                    data={'email-alias': alias, 'domain': domain.name},
                    content_type='application/json',
                )
                self.assertEqual(response.status_code, 200)
                self.assertTrue(json.loads(response.content.decode())['success'])

            # Remove all emails so we can try the next alias
            Email.objects.all().delete()

    def test_failed_catch_all_in_use(self):
        email_alias_url = reverse('add_email_alias')
        domain = Domain.objects.create(
            name='customdomain.com',
            user=self.user,
            status=Domain.DomainStatus.VERIFIED,
        )

        with patch('thunderbird_accounts.mail.views.MailClient', Mock()) as mock:
            instance = Mock()
            mock.save_email_addresses = instance
            response = self.client.post(
                email_alias_url,
                data={'email-alias': '*', 'domain': domain.name},
                content_type='application/json',
            )
            self.assertEqual(response.status_code, 200)
            self.assertTrue(json.loads(response.content.decode())['success'])

            response = self.client.post(
                email_alias_url,
                data={'email-alias': '*', 'domain': domain.name},
                content_type='application/json',
            )
            self.assertEqual(response.status_code, 403)
            self.assertEqual(
                json.loads(response.content.decode()),
                {'success': False, 'error': _('You cannot use this email address.')},
            )

    def test_failed_catch_all_with_shared_domain(self):
        email_alias_url = reverse('add_email_alias')

        for alias in ['', '*']:
            with patch('thunderbird_accounts.mail.views.MailClient', Mock()) as mock:
                instance = Mock()
                mock.save_email_addresses = instance
                response = self.client.post(
                    email_alias_url,
                    data={'email-alias': '*', 'domain': settings.PRIMARY_EMAIL_DOMAIN},
                    content_type='application/json',
                )
                self.assertEqual(response.status_code, 400)
                self.assertEqual(
                    json.loads(response.content.decode()),
                    {'error': 'Email alias must be at least 3 characters long.', 'success': False},
                )

            # Remove all emails so we can try the next alias
            Email.objects.all().delete()

    @override_switch(settings.WAFFLE_FLAG_IS_ADDRESS_TAKEN_LOOKUP_STALWART, True)
    def test_custom_domain_alias_skips_stalwart_address_lookup(self):
        domain = Domain.objects.create(name='customdomain.com', user=self.user, status=Domain.DomainStatus.VERIFIED)

        with (
            patch('thunderbird_accounts.mail.views.MailClient', Mock()),
            patch('thunderbird_accounts.mail.utils.MailClient', Mock()) as lookup_client,
        ):
            response = self.client.post(
                reverse('add_email_alias'),
                data={'email-alias': 'buddy', 'domain': domain.name},
                content_type='application/json',
            )

        self.assertEqual(response.status_code, 200)
        lookup_client.return_value.get_account.assert_not_called()

    @override_switch(settings.WAFFLE_FLAG_IS_ADDRESS_TAKEN_LOOKUP_STALWART, True)
    def test_shared_domain_alias_checks_stalwart_address_lookup(self):
        with (
            patch('thunderbird_accounts.mail.views.MailClient', Mock()),
            patch('thunderbird_accounts.mail.utils.MailClient', Mock()) as lookup_client,
        ):
            response = self.client.post(
                reverse('add_email_alias'),
                data={'email-alias': 'buddy', 'domain': settings.PRIMARY_EMAIL_DOMAIN},
                content_type='application/json',
            )

        self.assertEqual(response.status_code, 403)
        lookup_client.return_value.get_account.assert_called_once_with(f'buddy@{settings.PRIMARY_EMAIL_DOMAIN}')

    def test_unowned_domain_returns_not_found_for_taken_address(self):
        other_user = User.objects.create(username=f'other@{settings.PRIMARY_EMAIL_DOMAIN}', oidc_id='5678')
        other_account = Account.objects.create(name=other_user.username, user=other_user)
        domain = Domain.objects.create(name='otherdomain.com', user=other_user, status=Domain.DomainStatus.VERIFIED)
        Email.objects.create(address=f'buddy@{domain.name}', type=Email.EmailType.ALIAS, account=other_account)

        # A taken address and a free one must be indistinguishable.
        for alias in ['buddy', 'nobody']:
            response = self.client.post(
                reverse('add_email_alias'),
                data={'email-alias': alias, 'domain': domain.name},
                content_type='application/json',
            )

            self.assertEqual(response.status_code, 404)
            self.assertEqual(
                json.loads(response.content.decode()),
                {'success': False, 'error': _('Domain not found.')},
            )

    def test_too_many_aliases(self):
        email_alias_url = reverse('add_email_alias')

        # Decrease the limit to 1 alias for shared domains
        self.plan.mail_address_count = 1
        self.plan.save()

        with patch('thunderbird_accounts.mail.views.MailClient', Mock()) as mock:
            instance = Mock()
            mock.save_email_addresses = instance
            response = self.client.post(
                email_alias_url,
                data={'email-alias': 'buddy', 'domain': settings.PRIMARY_EMAIL_DOMAIN},
                content_type='application/json',
            )
            self.assertEqual(response.status_code, 200)
            self.assertTrue(json.loads(response.content.decode())['success'])

        with patch('thunderbird_accounts.mail.views.MailClient', Mock()) as mock:
            instance = Mock()
            mock.save_email_addresses = instance
            response = self.client.post(
                email_alias_url,
                data={'email-alias': 'buddy2', 'domain': settings.PRIMARY_EMAIL_DOMAIN},
                content_type='application/json',
            )
            self.assertEqual(response.status_code, 400)
            self.assertEqual(
                json.loads(response.content.decode()), {'error': 'You cannot create anymore aliases.', 'success': False}
            )

    def test_custom_domains_dont_affect_limit(self):
        email_alias_url = reverse('add_email_alias')

        domain = Domain.objects.create(
            name='customdomain.com',
            user=self.user,
            status=Domain.DomainStatus.VERIFIED,
        )

        # Decrease the limit to 1 alias for shared domains
        self.plan.mail_address_count = 1
        self.plan.save()

        # Test the following new aliases:
        # 1. buddy@customdomain.com (no limit)
        # 2. buddy@example.com (hits the limit)
        # 3. buddy2@customdomain.com (no limit, would error out if custom domains counted)
        with patch('thunderbird_accounts.mail.views.MailClient', Mock()) as mock:
            instance = Mock()
            mock.save_email_addresses = instance
            response = self.client.post(
                email_alias_url,
                data={'email-alias': 'buddy', 'domain': domain.name},
                content_type='application/json',
            )
            self.assertEqual(response.status_code, 200)
            self.assertTrue(json.loads(response.content.decode())['success'])

        with patch('thunderbird_accounts.mail.views.MailClient', Mock()) as mock:
            instance = Mock()
            mock.save_email_addresses = instance
            response = self.client.post(
                email_alias_url,
                data={'email-alias': 'buddy', 'domain': settings.PRIMARY_EMAIL_DOMAIN},
                content_type='application/json',
            )
            self.assertEqual(response.status_code, 200)
            self.assertTrue(json.loads(response.content.decode())['success'])

        with patch('thunderbird_accounts.mail.views.MailClient', Mock()) as mock:
            instance = Mock()
            mock.save_email_addresses = instance
            response = self.client.post(
                email_alias_url,
                data={'email-alias': 'buddy2', 'domain': domain.name},
                content_type='application/json',
            )
            self.assertEqual(response.status_code, 200)
            self.assertTrue(json.loads(response.content.decode())['success'])

    def test_reserved(self):
        email_alias_url = reverse('add_email_alias')

        with patch('thunderbird_accounts.mail.views.MailClient', Mock()) as mock:
            instance = Mock()
            mock.save_email_addresses = instance
            response = self.client.post(
                email_alias_url,
                data={'email-alias': 'admin', 'domain': settings.PRIMARY_EMAIL_DOMAIN},
                content_type='application/json',
            )
            self.assertEqual(response.status_code, 403)
            self.assertEqual(
                json.loads(response.content.decode()),
                {'success': False, 'error': _('You cannot use this email address.')},
            )

    def test_reserved_with_custom_domain(self):
        """Ensure that creating an email alias with a reserved word for a custom domain is ok."""
        email_alias_url = reverse('add_email_alias')
        domain = Domain.objects.create(
            name='customdomain.com',
            user=self.user,
            status=Domain.DomainStatus.VERIFIED,
        )

        with patch('thunderbird_accounts.mail.views.MailClient', Mock()) as mock:
            instance = Mock()
            mock.save_email_addresses = instance
            response = self.client.post(
                email_alias_url,
                data={'email-alias': 'admin', 'domain': domain.name},
                content_type='application/json',
            )
            self.assertEqual(response.status_code, 200)
            self.assertTrue(json.loads(response.content.decode())['success'])

    def test_already_used_alias(self):
        """Ensure that creating an email alias that is already in-use will error out."""
        email_alias_url = reverse('add_email_alias')

        Email(address=f'cool_dude_99@{settings.PRIMARY_EMAIL_DOMAIN}').save()

        with patch('thunderbird_accounts.mail.views.MailClient', Mock()) as mock:
            instance = Mock()
            mock.save_email_addresses = instance
            response = self.client.post(
                email_alias_url,
                data={'email-alias': 'cool_dude_99', 'domain': settings.PRIMARY_EMAIL_DOMAIN},
                content_type='application/json',
            )
            self.assertEqual(response.status_code, 403)
            self.assertEqual(
                json.loads(response.content.decode()),
                {'success': False, 'error': _('You cannot use this email address.')},
            )

    def test_already_used_alias_case_sensitive(self):
        """Ensure that creating an email alias with differing case that is already in-use will error out."""
        email_alias_url = reverse('add_email_alias')

        Email(address=f'cool_dude_00@{settings.PRIMARY_EMAIL_DOMAIN}').save()

        with patch('thunderbird_accounts.mail.views.MailClient', Mock()) as mock:
            instance = Mock()
            mock.save_email_addresses = instance
            response = self.client.post(
                email_alias_url,
                data={'email-alias': 'COOL_dude_00', 'domain': settings.PRIMARY_EMAIL_DOMAIN},
                content_type='application/json',
            )
            self.assertEqual(response.status_code, 403)
            self.assertEqual(
                json.loads(response.content.decode()),
                {'success': False, 'error': _('You cannot use this email address.')},
            )

    @override_settings(ALLOWED_EMAIL_DOMAINS=['example.org', 'example.com'])
    @override_settings(MIN_CUSTOM_DOMAIN_ALIAS_LENGTH=3)
    def test_allowed_domain_alias_too_short(self):
        """Test that email aliases shorter than 3 characters are rejected for ALLOWED_EMAIL_DOMAINS."""
        email_alias_url = reverse('add_email_alias')

        # Test with 1 character
        response = self.client.post(
            email_alias_url,
            data={'email-alias': 'a', 'domain': 'example.org'},
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            json.loads(response.content.decode()),
            {'success': False, 'error': _('Email alias must be at least 3 characters long.')},
        )

        # Test with 2 characters
        response = self.client.post(
            email_alias_url,
            data={'email-alias': 'ab', 'domain': 'example.org'},
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            json.loads(response.content.decode()),
            {'success': False, 'error': _('Email alias must be at least 3 characters long.')},
        )

    @override_settings(ALLOWED_EMAIL_DOMAINS=['example.org', 'example.com'])
    def test_allowed_domains_alias_too_long(self):
        """Test that email aliases longer than 150 characters are rejected for ALLOWED_EMAIL_DOMAINS."""
        email_alias_url = reverse('add_email_alias')

        random_string = get_random_string(User.USERNAME_MAX_LENGTH + 1)

        response = self.client.post(
            email_alias_url,
            data={'email-alias': random_string, 'domain': 'example.org'},
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 400, msg=response.content.decode())
        self.assertEqual(
            json.loads(response.content.decode()),
            {'success': False, 'error': _('This email is not valid. Try another one.')},
        )

        response = self.client.post(
            email_alias_url,
            data={'email-alias': random_string, 'domain': 'example.org'},
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 400, msg=response.content.decode())
        self.assertEqual(
            json.loads(response.content.decode()),
            {'success': False, 'error': _('This email is not valid. Try another one.')},
        )

    @override_settings(ALLOWED_EMAIL_DOMAINS=['example.org', 'example.com'])
    @override_settings(MIN_CUSTOM_DOMAIN_ALIAS_LENGTH=3)
    def test_allowed_domain_alias_minimum_length(self):
        """Test that email aliases of exactly 3 characters are accepted for ALLOWED_EMAIL_DOMAINS."""
        email_alias_url = reverse('add_email_alias')

        with patch('thunderbird_accounts.mail.views.MailClient', Mock()) as mock:
            instance = Mock()
            mock.save_email_addresses = instance
            response = self.client.post(
                email_alias_url,
                data={'email-alias': 'abc', 'domain': 'example.org'},
                content_type='application/json',
            )
            self.assertEqual(response.status_code, 200)
            self.assertTrue(json.loads(response.content.decode())['success'])

    @override_settings(ALLOWED_EMAIL_DOMAINS=['example.org', 'example.com'])
    @override_settings(MIN_CUSTOM_DOMAIN_ALIAS_LENGTH=3)
    def test_custom_domain_alias_short_allowed(self):
        """Test that short email aliases (< 3 chars) are allowed for custom domains (not in ALLOWED_EMAIL_DOMAINS)."""
        email_alias_url = reverse('add_email_alias')
        Domain.objects.create(
            name='customdomain.com',
            user=self.user,
            status=Domain.DomainStatus.VERIFIED,
        )

        with patch('thunderbird_accounts.mail.views.MailClient', Mock()) as mock:
            instance = Mock()
            mock.save_email_addresses = instance
            # Test with 1 character - should succeed for custom domain
            response = self.client.post(
                email_alias_url,
                data={'email-alias': 'a', 'domain': 'customdomain.com'},
                content_type='application/json',
            )
            self.assertEqual(response.status_code, 200)
            self.assertTrue(json.loads(response.content.decode())['success'])

            # Test with 2 characters - should succeed for custom domain
            response = self.client.post(
                email_alias_url,
                data={'email-alias': 'ab', 'domain': 'customdomain.com'},
                content_type='application/json',
            )
            self.assertEqual(response.status_code, 200)
            self.assertTrue(json.loads(response.content.decode())['success'])

    @override_settings(ALLOWED_EMAIL_DOMAINS=['example.org', 'example.com'])
    @override_settings(MIN_CUSTOM_DOMAIN_ALIAS_LENGTH=2)
    def test_custom_domain_alias_length_minimum_2(self):
        """Test that MIN_CUSTOM_DOMAIN_ALIAS_LENGTH=2 works correctly for both allowed and custom domains."""
        email_alias_url = reverse('add_email_alias')
        Domain.objects.create(
            name='customdomain.com',
            user=self.user,
            status=Domain.DomainStatus.VERIFIED,
        )

        with patch('thunderbird_accounts.mail.views.MailClient', Mock()) as mock:
            instance = Mock()
            mock.save_email_addresses = instance

            # Test ALLOWED_EMAIL_DOMAINS: 1 character should be rejected
            response = self.client.post(
                email_alias_url,
                data={'email-alias': 'a', 'domain': 'example.org'},
                content_type='application/json',
            )
            self.assertEqual(response.status_code, 400)
            self.assertEqual(
                json.loads(response.content.decode()),
                {'success': False, 'error': _('Email alias must be at least 3 characters long.')},
            )

            # Test ALLOWED_EMAIL_DOMAINS: 2 characters should be accepted
            response = self.client.post(
                email_alias_url,
                data={'email-alias': 'ab', 'domain': 'example.org'},
                content_type='application/json',
            )
            self.assertEqual(response.status_code, 200)
            self.assertTrue(json.loads(response.content.decode())['success'])

            # Test custom domain: 1 character should be allowed
            response = self.client.post(
                email_alias_url,
                data={'email-alias': 'a', 'domain': 'customdomain.com'},
                content_type='application/json',
            )
            self.assertEqual(response.status_code, 200)
            self.assertTrue(json.loads(response.content.decode())['success'])

            # Test custom domain: 2 characters should be allowed
            response = self.client.post(
                email_alias_url,
                data={'email-alias': 'ab', 'domain': 'customdomain.com'},
                content_type='application/json',
            )
            self.assertEqual(response.status_code, 200)
            self.assertTrue(json.loads(response.content.decode())['success'])


class AppointmentCalDAVSetupTestCase(TestCase):
    def setUp(self):
        self.client = RequestClient()
        self.user = User.objects.create(
            username=f'test@{settings.PRIMARY_EMAIL_DOMAIN}',
            oidc_id='1234',
        )
        self.account = Account.objects.create(name=f'test@{settings.PRIMARY_EMAIL_DOMAIN}', user=self.user)

        # Create primary email so stalwart_primary_email property works
        Email.objects.create(
            address=f'test@{settings.PRIMARY_EMAIL_DOMAIN}',
            type=Email.EmailType.PRIMARY,
            account=self.account,
        )

        self.user.has_active_subscription = True

        self.url = reverse('appointment_caldav_setup')
        self.access_token = 'test-access-token-123'

    @override_settings(APPOINTMENT_CALDAV_SECRET='test-secret-123')
    def test_missing_appointment_secret(self):
        """Test that missing appointment-secret returns 400 error."""
        response = self.client.post(
            self.url,
            data=json.dumps({'oidc-access-token': self.access_token}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 400)
        payload = json.loads(response.content.decode())
        self.assertFalse(payload['success'])
        self.assertEqual(payload['error'], _('An error has occurred while setting up the Appointment CalDAV.'))

    @override_settings(APPOINTMENT_CALDAV_SECRET='test-secret-123')
    def test_invalid_appointment_secret(self):
        """Test that invalid appointment-secret returns 400 error."""
        response = self.client.post(
            self.url,
            data=json.dumps({'appointment-secret': 'wrong-secret', 'oidc-access-token': self.access_token}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 400)
        payload = json.loads(response.content.decode())
        self.assertFalse(payload['success'])
        self.assertEqual(payload['error'], _('An error has occurred while setting up the Appointment CalDAV.'))

    @override_settings(APPOINTMENT_CALDAV_SECRET='test-secret-123')
    def test_missing_oidc_access_token(self):
        """Test that missing oidc-access-token returns 400 error."""
        response = self.client.post(
            self.url,
            data=json.dumps({'appointment-secret': 'test-secret-123'}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 400)
        payload = json.loads(response.content.decode())
        self.assertFalse(payload['success'])
        self.assertEqual(payload['error'], _('An error has occurred while setting up the Appointment CalDAV.'))

    @override_settings(APPOINTMENT_CALDAV_SECRET='')
    def test_appointment_caldav_secret_not_set(self):
        """Test that 500 is returned when APPOINTMENT_CALDAV_SECRET is not set."""
        response = self.client.post(
            self.url,
            data=json.dumps({'appointment-secret': 'test-secret-123', 'oidc-access-token': self.access_token}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 500)
        payload = json.loads(response.content.decode())
        self.assertFalse(payload['success'])
        self.assertEqual(payload['error'], _('An error has occurred while setting up the Appointment CalDAV.'))

    @override_settings(APPOINTMENT_CALDAV_SECRET='test-secret-123')
    @patch('thunderbird_accounts.mail.views.AccountsOIDCBackend')
    def test_oidc_validation_failure(self, mock_backend_cls):
        """Test that 401 is returned when OIDC token validation fails."""
        mock_backend = Mock()
        mock_backend.get_user_from_access_token.side_effect = Exception('Token validation failed')
        mock_backend_cls.return_value = mock_backend

        response = self.client.post(
            self.url,
            data=json.dumps({'appointment-secret': 'test-secret-123', 'oidc-access-token': self.access_token}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 401)
        payload = json.loads(response.content.decode())
        self.assertFalse(payload['success'])
        self.assertEqual(payload['error'], _('An error has occurred while setting up the Appointment CalDAV.'))

    @override_settings(APPOINTMENT_CALDAV_SECRET='test-secret-123')
    @patch('thunderbird_accounts.mail.views.AccountsOIDCBackend')
    def test_inactive_user_is_refused(self, mock_backend_cls):
        self.user.is_active = False
        self.user.save()
        mock_backend = Mock()
        mock_backend.get_user_from_access_token.return_value = self.user
        mock_backend_cls.return_value = mock_backend

        response = self.client.post(
            self.url,
            data=json.dumps({'appointment-secret': 'test-secret-123', 'oidc-access-token': self.access_token}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 403)
        self.assertFalse(json.loads(response.content.decode())['success'])

    @override_settings(APPOINTMENT_CALDAV_SECRET='test-secret-123')
    @patch('thunderbird_accounts.mail.views.AccountsOIDCBackend')
    def test_user_not_found(self, mock_backend_cls):
        """Test that 404 is returned when user is not found."""
        mock_backend = Mock()
        mock_backend.get_user_from_access_token.return_value = None
        mock_backend_cls.return_value = mock_backend

        response = self.client.post(
            self.url,
            data=json.dumps({'appointment-secret': 'test-secret-123', 'oidc-access-token': self.access_token}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 404)
        payload = json.loads(response.content.decode())
        self.assertFalse(payload['success'])
        self.assertEqual(payload['error'], _('An error has occurred while setting up the Appointment CalDAV.'))

    @override_settings(APPOINTMENT_CALDAV_SECRET='test-secret-123')
    @patch('thunderbird_accounts.mail.views.AccountsOIDCBackend')
    def test_user_without_active_subscription(self, mock_backend_cls):
        """Test that 400 is returned when user does not have an active subscription."""
        self.user.has_active_subscription = False

        mock_backend = Mock()
        mock_backend.get_user_from_access_token.return_value = self.user
        mock_backend_cls.return_value = mock_backend

        response = self.client.post(
            self.url,
            data=json.dumps({'appointment-secret': 'test-secret-123', 'oidc-access-token': self.access_token}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 400)
        payload = json.loads(response.content.decode())
        self.assertFalse(payload['success'])
        self.assertEqual(payload['error'], _('An error has occurred while setting up the Appointment CalDAV.'))

    @override_settings(APPOINTMENT_CALDAV_SECRET='test-secret-123')
    @patch('thunderbird_accounts.mail.views.AccountsOIDCBackend')
    @patch('thunderbird_accounts.mail.views.MailClient')
    def test_mail_account_not_ready(self, mock_mail_client_cls, mock_backend_cls):
        Email.objects.filter(type=Email.EmailType.PRIMARY, account=self.account).delete()
        mock_backend = Mock()
        mock_backend.get_user_from_access_token.return_value = self.user
        mock_backend_cls.return_value = mock_backend

        response = self.client.post(
            self.url,
            data=json.dumps({'appointment-secret': 'test-secret-123', 'oidc-access-token': self.access_token}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(json.loads(response.content.decode())['code'], 'mail_account_not_ready')
        mock_mail_client_cls.assert_not_called()

    @override_settings(APPOINTMENT_CALDAV_SECRET='test-secret-123')
    @patch('thunderbird_accounts.mail.views.secrets.token_urlsafe')
    @patch('thunderbird_accounts.mail.views.AccountsOIDCBackend')
    @patch('thunderbird_accounts.mail.views.utils.save_app_password')
    @patch('thunderbird_accounts.mail.views.MailClient')
    def test_success_existing_app_password_replaced(
        self, mock_mail_client_cls, mock_save_app_password, mock_backend_cls, mock_token_urlsafe
    ):
        """Test that an existing app password is deleted and replaced with a new one."""
        label = f'{settings.APPOINTMENT_APP_PASSWORD_PREFIX}{self.user.stalwart_primary_email}'
        existing_app_password = f'$app${label}$hashed-password'
        new_hash = f'$app${label}$new-hashed-password'

        mock_token_urlsafe.return_value = 'random-base64-password'
        mock_save_app_password.return_value = new_hash

        mock_backend = Mock()
        mock_backend.get_user_from_access_token.return_value = self.user
        mock_backend_cls.return_value = mock_backend

        mock_instance = Mock()
        mock_instance.get_account.return_value = {
            'secrets': [existing_app_password, '$app$other-label$other-hash'],
        }
        mock_mail_client_cls.return_value = mock_instance

        response = self.client.post(
            self.url,
            data=json.dumps({'appointment-secret': 'test-secret-123', 'oidc-access-token': self.access_token}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)
        payload = json.loads(response.content.decode())
        self.assertTrue(payload['success'])
        self.assertEqual(payload['app_password'], 'random-base64-password')

        mock_instance.get_account.assert_called_once_with(self.user.stalwart_primary_email)
        mock_instance.delete_app_password.assert_called_once_with(
            self.user.stalwart_primary_email, existing_app_password
        )
        mock_save_app_password.assert_called_once_with(label, 'random-base64-password')
        mock_instance.save_app_password.assert_called_once_with(self.user.stalwart_primary_email, new_hash)

    @override_settings(APPOINTMENT_CALDAV_SECRET='test-secret-123')
    @patch('thunderbird_accounts.mail.views.secrets.token_urlsafe')
    @patch('thunderbird_accounts.mail.views.AccountsOIDCBackend')
    @patch('thunderbird_accounts.mail.views.utils.save_app_password')
    @patch('thunderbird_accounts.mail.views.MailClient')
    def test_success_new_app_password_created(
        self, mock_mail_client_cls, mock_save_app_password, mock_backend_cls, mock_token_urlsafe
    ):
        """Test successful creation of new app password when no matching one exists."""
        label = f'{settings.APPOINTMENT_APP_PASSWORD_PREFIX}{self.user.stalwart_primary_email}'
        new_hash = f'$app${label}$new-hashed-password'

        mock_token_urlsafe.return_value = 'random-base64-password'
        mock_save_app_password.return_value = new_hash

        mock_backend = Mock()
        mock_backend.get_user_from_access_token.return_value = self.user
        mock_backend_cls.return_value = mock_backend

        mock_instance = Mock()
        mock_instance.get_account.return_value = {
            'secrets': ['$app$other-label$other-hash'],
        }
        mock_mail_client_cls.return_value = mock_instance

        response = self.client.post(
            self.url,
            data=json.dumps({'appointment-secret': 'test-secret-123', 'oidc-access-token': self.access_token}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)
        payload = json.loads(response.content.decode())
        self.assertTrue(payload['success'])
        self.assertEqual(payload['app_password'], 'random-base64-password')

        mock_instance.get_account.assert_called_once_with(self.user.stalwart_primary_email)
        mock_instance.delete_app_password.assert_not_called()
        mock_save_app_password.assert_called_once_with(label, 'random-base64-password')
        mock_instance.save_app_password.assert_called_once_with(self.user.stalwart_primary_email, new_hash)

    @override_settings(APPOINTMENT_CALDAV_SECRET='test-secret-123')
    @patch('thunderbird_accounts.mail.views.secrets.token_urlsafe')
    @patch('thunderbird_accounts.mail.views.AccountsOIDCBackend')
    @patch('thunderbird_accounts.mail.views.utils.save_app_password')
    @patch('thunderbird_accounts.mail.views.MailClient')
    def test_success_no_existing_secrets(
        self, mock_mail_client_cls, mock_save_app_password, mock_backend_cls, mock_token_urlsafe
    ):
        """Test successful creation when user has no existing secrets."""
        label = f'{settings.APPOINTMENT_APP_PASSWORD_PREFIX}{self.user.stalwart_primary_email}'
        new_hash = f'$app${label}$new-hashed-password'

        mock_token_urlsafe.return_value = 'random-base64-password'
        mock_save_app_password.return_value = new_hash

        mock_backend = Mock()
        mock_backend.get_user_from_access_token.return_value = self.user
        mock_backend_cls.return_value = mock_backend

        mock_instance = Mock()
        mock_instance.get_account.return_value = {
            'secrets': [],
        }
        mock_mail_client_cls.return_value = mock_instance

        response = self.client.post(
            self.url,
            data=json.dumps({'appointment-secret': 'test-secret-123', 'oidc-access-token': self.access_token}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)
        payload = json.loads(response.content.decode())
        self.assertTrue(payload['success'])
        self.assertEqual(payload['app_password'], 'random-base64-password')

        mock_instance.delete_app_password.assert_not_called()
        mock_save_app_password.assert_called_once_with(label, 'random-base64-password')
        mock_instance.save_app_password.assert_called_once_with(self.user.stalwart_primary_email, new_hash)

    @override_settings(APPOINTMENT_CALDAV_SECRET='test-secret-123', STALWART_ADMIN_API_USE_JMAP=True)
    @patch('thunderbird_accounts.mail.views.MailClientUserJMAP', create=True)
    @patch('thunderbird_accounts.mail.views.MailClient')
    @patch('thunderbird_accounts.mail.views.AccountsOIDCBackend')
    def test_jmap_success_returns_user_scoped_server_generated_password(
        self, mock_backend_cls, mock_mail_client_cls, mock_user_jmap_cls
    ):
        mock_backend = Mock()
        mock_backend.get_user_from_access_token.return_value = self.user
        mock_backend_cls.return_value = mock_backend

        mock_user_jmap = Mock()
        mock_user_jmap.replace_app_password.return_value = Mock(id='new-id', secret='server-generated-password')
        mock_user_jmap_cls.return_value = mock_user_jmap

        response = self.client.post(
            self.url,
            data=json.dumps({'appointment-secret': 'test-secret-123', 'oidc-access-token': self.access_token}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(
            json.loads(response.content.decode()),
            {'success': True, 'app_password': 'server-generated-password'},
        )
        mock_user_jmap_cls.assert_called_once_with(self.user.stalwart_primary_email, self.access_token)
        mock_user_jmap.replace_app_password.assert_called_once_with(
            f'{settings.APPOINTMENT_APP_PASSWORD_PREFIX}{self.user.stalwart_primary_email}'
        )
        mock_mail_client_cls.assert_not_called()

    @override_settings(APPOINTMENT_CALDAV_SECRET='test-secret-123')
    @patch('thunderbird_accounts.mail.views.AccountsOIDCBackend')
    @patch('thunderbird_accounts.mail.views.sentry_sdk.capture_exception')
    @patch('thunderbird_accounts.mail.views.MailClient')
    def test_exception_handling(self, mock_mail_client_cls, mock_capture_exception, mock_backend_cls):
        """Test that exceptions are caught and return 500 error."""
        mock_backend = Mock()
        mock_backend.get_user_from_access_token.return_value = self.user
        mock_backend_cls.return_value = mock_backend

        mock_instance = Mock()
        mock_instance.get_account.side_effect = Exception('Test exception')
        mock_mail_client_cls.return_value = mock_instance

        response = self.client.post(
            self.url,
            data=json.dumps({'appointment-secret': 'test-secret-123', 'oidc-access-token': self.access_token}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 500)
        payload = json.loads(response.content.decode())
        self.assertFalse(payload['success'])
        self.assertEqual(payload['error'], _('An error has occurred while setting up the Appointment CalDAV.'))
        mock_capture_exception.assert_called_once()

    @override_settings(APPOINTMENT_CALDAV_SECRET='test-secret-123')
    def test_invalid_json_body(self):
        """Test that invalid JSON body returns 400 error."""
        response = self.client.post(
            self.url,
            data='invalid json',
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 400)
        payload = json.loads(response.content.decode())
        self.assertFalse(payload['success'])
        self.assertEqual(payload['error'], _('An error has occurred while setting up the Appointment CalDAV.'))
