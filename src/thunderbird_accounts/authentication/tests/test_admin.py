from thunderbird_accounts.mail.exceptions import AccountNotFoundError
from unittest.mock import MagicMock, patch

import uuid

from django.conf import settings
from django.contrib.admin import AdminSite
from django.contrib.auth.models import Permission
from django.contrib.messages.storage.fallback import FallbackStorage
from django.http import HttpRequest, QueryDict
from django.test import TestCase, override_settings
from django.template.response import TemplateResponse
from django.urls import reverse

from requests import Response

from thunderbird_accounts.authentication.admin.actions import admin_reset_totp_credentials
from thunderbird_accounts.authentication.admin import CustomUserAdmin
from thunderbird_accounts.authentication.admin.actions import admin_backfill_recovery_email
from thunderbird_accounts.authentication.admin.forms import CustomUserChangeForm
from thunderbird_accounts.authentication.clients import RequestMethods
from thunderbird_accounts.authentication.models import User
from thunderbird_accounts.mail import tasks as mail_tasks
from thunderbird_accounts.mail.clients import MailClient
from thunderbird_accounts.mail.models import Account, Domain, Email
from thunderbird_accounts.core.tests.utils import build_keycloak_success_response, oidc_force_login

FAKE_OIDC_UUID = '39a7b5e8-7a64-45e3-acf1-ca7d314bfcec'


class AdminChangeUserLocaleTestCase(TestCase):
    @patch('thunderbird_accounts.authentication.admin.forms.KeycloakClient')
    def test_syncs_language_only_when_changed(self, mock_keycloak):
        user = User.objects.create_user(
            username=f'user@{settings.PRIMARY_EMAIL_DOMAIN}',
            recovery_email='user@example.org',
            oidc_id=FAKE_OIDC_UUID,
        )
        form_data = {
            'username': user.username,
            'recovery_email': user.recovery_email,
            'last_used_email': user.recovery_email,
            'oidc_id': user.oidc_id,
            'first_name': 'Updated name',
            'display_name': 'Updated name',
            'avatar_url': 'https://example.org/avatar.png',
            'timezone': user.timezone,
            'password': user.password,
            'date_joined': user.date_joined,
        }
        for language, expected_locale in [('en', None), ('de', 'de')]:
            with self.subTest(language=language):
                user.language = User.UserLanguageType.ENGLISH
                form = CustomUserChangeForm({**form_data, 'language': language}, instance=user)

                self.assertTrue(form.is_valid(), form.errors)
                self.assertEqual(mock_keycloak.return_value.update_user.call_args.kwargs['locale'], expected_locale)


@patch('thunderbird_accounts.authentication.clients.KeycloakClient.request')
class AdminCreateUserTestCase(TestCase):
    def setUp(self):
        self.subdomain = settings.PRIMARY_EMAIL_DOMAIN
        self.default_form_data = dict({k.name: None for k in User()._meta.fields})

    def _build_form(self, form_data):
        user_admin = CustomUserAdmin(User, AdminSite())
        fake_request = HttpRequest()
        return user_admin.get_form(fake_request)(form_data)

    def _build_success_response(self):
        fake_uuid = FAKE_OIDC_UUID
        fake_url = 'http://example.org/admin/realms/tbpro'

        fake_response = Response()
        fake_response.status_code = 201
        fake_response.headers.update({'Location': f'{fake_url}/users/{fake_uuid}'})
        return fake_response

    def test_failed_username_validation(self, mock_requests: MagicMock):
        # Bad username
        form_data = {
            'username': 'frog',
            'recovery_email': 'frog@example.com',
            'timezone': 'America/Toronto',
        }

        form = self._build_form(form_data)

        with self.assertRaises(ValueError):
            form.save(True)

        mock_requests.assert_not_called()

    def test_failed_username_validation_asterisk(self, mock_requests: MagicMock):
        form_data = {
            'username': f'aa*@{self.subdomain}',
            'recovery_email': 'frog@example.com',
            'timezone': 'America/Toronto',
        }

        form = self._build_form(form_data)

        self.assertFalse(form.is_valid())
        self.assertIn('username', form.errors)
        mock_requests.assert_not_called()

    def test_failed_username_validation_reserved(self, mock_requests: MagicMock):
        # Bad username
        form_data = {
            'username': 'support@thundermail.com',
            'recovery_email': 'frog@example.com',
            'timezone': 'America/Toronto',
        }

        form = self._build_form(form_data)

        with self.assertRaises(ValueError):
            form.save(True)

        mock_requests.assert_not_called()

    def test_failed_email_validation(self, mock_requests: MagicMock):
        # Bad email domain
        form_data = {
            'username': 'frog@badexample.com',
            'recovery_email': 'frog@badexample.com',
            'timezone': 'America/Toronto',
        }

        form = self._build_form(form_data)

        # ValueError: The User could not be created because the data didn't validate.
        with self.assertRaises(ValueError):
            form.save(True)

        # Check for invalid domain error
        self.assertTrue(len(form.errors) > 0)
        self.assertIn('Thundermail address must end with', str(form.errors))

        # No recovery email
        form_data = {
            'username': 'frog@example.com',
            'timezone': 'America/Toronto',
        }

        form = self._build_form(form_data)

        self.assertTrue(len(form.errors) > 0)
        self.assertIn('recovery_email', form.errors)

        mock_requests.assert_not_called()

    def test_failed_timezone_validation(self, mock_requests: MagicMock):
        # Bad username
        form_data = {
            'username': 'frog',
            'recovery_email': 'frog@example.com',
            'timezone': 'America/Victoria',
        }

        form = self._build_form(form_data)

        self.assertTrue(len(form.errors) > 0)
        self.assertIn('timezone', form.errors)

        mock_requests.assert_not_called()

    def test_success(self, mock_requests: MagicMock):
        form_data = {
            'username': f'frog@{self.subdomain}',
            'recovery_email': 'frog@example.com',
            'timezone': 'America/Toronto',
        }

        mock_requests.return_value = build_keycloak_success_response(
            return_headers={'Location': f'http://keycloak:8999/admin/realms/tbpro/users/{FAKE_OIDC_UUID}'}
        )

        form = self._build_form(form_data)

        user = form.save(True)
        # We should have a user, they should have a pk (saved to db), and our fake oidc id
        self.assertIsNotNone(user)
        self.assertIsNotNone(user.pk)
        self.assertEqual(user.oidc_id, FAKE_OIDC_UUID)

        # 1. Creating the user
        self.assertEqual(mock_requests.call_count, 1)

        # Ensure that our endpoint calls line up with our expectations above
        # ...yes it has that many tuples
        self.assertEqual(mock_requests.call_args_list[0][0][0], 'users')
        self.assertEqual(mock_requests.call_args_list[0][0][1], RequestMethods.POST)

    def test_success_with_reserved_username(self, mock_requests: MagicMock):
        form_data = {
            'username': f'admin@{self.subdomain}',
            'recovery_email': 'admin@example.com',
            'timezone': 'America/Toronto',
        }

        mock_requests.return_value = build_keycloak_success_response(
            return_headers={'Location': f'http://keycloak:8999/admin/realms/tbpro/users/{FAKE_OIDC_UUID}'}
        )

        form = self._build_form(form_data)

        user = form.save(True)
        # We should have a user, they should have a pk (saved to db), and our fake oidc id
        self.assertIsNotNone(user)
        self.assertIsNotNone(user.pk)
        self.assertEqual(user.oidc_id, FAKE_OIDC_UUID)

        # 1. Creating the user
        self.assertEqual(mock_requests.call_count, 1)

        # Ensure that our endpoint calls line up with our expectations above
        # ...yes it has that many tuples
        self.assertEqual(mock_requests.call_args_list[0][0][0], 'users')


@patch('thunderbird_accounts.mail.clients.MailClient._get_principal')
@patch('thunderbird_accounts.mail.clients.MailClient._update_principal')
@patch('thunderbird_accounts.authentication.clients.KeycloakClient.request')
class AdminUpdateUserTestcase(TestCase):
    """Tests the admin's user update form.
    We're mainly trying to make sure updates hit Keycloak as well."""

    def setUp(self):
        self.subdomain = settings.PRIMARY_EMAIL_DOMAIN
        # Create a test user so we can update it later
        self.user = User.objects.create(
            oidc_id=FAKE_OIDC_UUID, username=f'internaltest@{self.subdomain}', email='test@example.com', is_active=True
        )
        self.user.save()
        self.user.refresh_from_db()

    def _build_form(self, form_data: dict):
        user_admin = CustomUserAdmin(User, AdminSite())
        fake_request = HttpRequest()

        # Without defaults the form's cleaned_data returns defaults as None/False which is not good for is_active tests.
        # Technically this should be a QueryDict in for format of the data below, but it works as-is.
        """
        <QueryDict: {'csrfmiddlewaretoken': ['r08cDG9pwAfdLo7yShYfslnCQiLKs6IkgBWL32KX7ufvyxd4TKgw2AIvFHbBWvVB'], 
        'username': ['admin@example.org'], 
        'oidc_id': ['5f75218f-1cb0-49a5-bd1c-e38c3b32dbd2'], 
        'plan': ['4b4ae350-b9a3-46e6-a7d6-2d93685efbeb'], 
        'timezone': ['America/Vancouver'], 
        'first_name': ['Admin'], 
        'last_name': ['Example'], 
        'recovery_email': [''], 
        'last_login_0': ['2026-09-02'], 
        'last_login_1': ['16:37:45'], 
        'date_joined_0': ['2026-08-26'], 
        'date_joined_1': ['21:37:20'], 
        'initial-date_joined_0': ['2026-08-26'], 
        'initial-date_joined_1': ['21:37:20'], 
        'is_active': ['on'], 
        'is_staff': ['on'], 
        'is_superuser': ['on'], 
        '_save': ['Save']}>
        """
        form_data_with_defaults = {
            'csrfmiddlewaretoken': 'blah',
            'username': f'internaltest@{self.subdomain}',
            'oidc_id': 'abc123',
            'plan': None,
            'timezone': 'Etc/UTC',
            'first_name': 'My name',
            'last_name': None,
            'display_name': 'My name',
            'recovery_email': f'internaltest_recovery@{self.subdomain}',
            'is_active': True,
            'is_staff': False,
            'is_superuser': False,
            'date_joined_0': '2026-09-02',
            'date_joined_1': '00:00:00',
            'initial-date-joined_0': '2026-09-02',
            'initial-date_joined_1': '00:00:00',
            **form_data,
        }

        # Pass it an existing user and change=True for the update form
        # We also need ot pass it to the form as well (under instance)
        return user_admin.get_form(fake_request, self.user, change=True)(form_data_with_defaults, instance=self.user)

    def test_failed_invalid_timezone(
        self, mock_requests: MagicMock, mock_update_principal: MagicMock, mock_get_principal: MagicMock
    ):
        form_data = {
            'username': f'frog@{self.subdomain}',
            'recovery_email': 'frog@example.com',
            'timezone': 'America/Victoria',  # Bad timezone!
            'oidc_id': self.user.oidc_id,
            # This is dumb, the fields are split into 2 and are populated via existing data
            # But we need to provide it as form data otherwise it'll error out.
            'date_joined_0': self.user.date_joined.date(),
            'date_joined_1': self.user.date_joined.time(),
        }

        mock_requests.return_value = build_keycloak_success_response()
        form = self._build_form(form_data)

        with self.assertRaises(ValueError):
            form.save(True)

        self.assertTrue(len(form.errors) > 0)
        self.assertIn('timezone', form.errors)

        self.assertEqual(mock_update_principal.call_count, 0)

    def test_failed_empty_username(
        self, mock_requests: MagicMock, mock_update_principal: MagicMock, mock_get_principal: MagicMock
    ):
        form_data = {
            'username': '',
            'recovery_email': self.user.email,
            'timezone': self.user.timezone,
            'oidc_id': self.user.oidc_id,
            # This is dumb, the fields are split into 2 and are populated via existing data
            # But we need to provide it as form data otherwise it'll error out.
            'date_joined_0': self.user.date_joined.date(),
            'date_joined_1': self.user.date_joined.time(),
        }

        mock_requests.return_value = build_keycloak_success_response()
        form = self._build_form(form_data)

        with self.assertRaises(ValueError):
            form.save(True)

        self.assertTrue(len(form.errors) > 0)
        self.assertIn('username', form.errors)

        self.assertEqual(mock_update_principal.call_count, 0)

    def test_failed_empty_email(
        self, mock_requests: MagicMock, mock_update_principal: MagicMock, mock_get_principal: MagicMock
    ):
        form_data = {
            'username': self.user.username,
            'recovery_email': '',
            'timezone': self.user.timezone,
            'oidc_id': self.user.oidc_id,
            # This is dumb, the fields are split into 2 and are populated via existing data
            # But we need to provide it as form data otherwise it'll error out.
            'date_joined_0': self.user.date_joined.date(),
            'date_joined_1': self.user.date_joined.time(),
        }

        mock_requests.return_value = build_keycloak_success_response()
        form = self._build_form(form_data)

        with self.assertRaises(ValueError):
            form.save(True)

        self.assertTrue(len(form.errors) > 0)
        self.assertIn('recovery_email', form.errors)

        self.assertEqual(mock_update_principal.call_count, 0)

    def test_success(self, mock_requests: MagicMock, mock_update_principal: MagicMock, mock_get_principal: MagicMock):
        account = Account.objects.create(name='internaltest', user=self.user)
        Email.objects.create(
            address=self.user.username,
            type=Email.EmailType.PRIMARY,
            account=account,
        )

        old_username = self.user.username

        form_data = {
            'username': f'frog@{self.subdomain}',
            'recovery_email': 'frog@example.com',
            'timezone': 'America/Toronto',
            'oidc_id': self.user.oidc_id,
            # This is dumb, the fields are split into 2 and are populated via existing data
            # But we need to provide it as form data otherwise it'll error out.
            'date_joined_0': self.user.date_joined.date(),
            'date_joined_1': self.user.date_joined.time(),
        }

        mock_requests.return_value = build_keycloak_success_response()

        # Set the json output to an empty object
        mock_update_principal.return_value.json.return_value = {}
        mock_get_principal.return_value.json.return_value = {
            'data': {'username': form_data.get('username'), 'type': 'individual', 'secrets': ['$app$whatever$']}
        }

        form = self._build_form(form_data)
        user = form.save(True)

        # We should have a user, they should have a pk (saved to db), and our fake oidc id
        self.assertIsNotNone(user)
        self.assertIsNotNone(user.pk)
        self.assertEqual(user.oidc_id, FAKE_OIDC_UUID)

        # 1. Retrieving existing user data
        # 2. Updating the user
        self.assertEqual(mock_requests.call_count, 2)

        # Ensure that our endpoint calls line up with our expectations above
        # ...yes it has that many tuples
        self.assertEqual(mock_requests.call_args[0][0], f'users/{self.user.oidc_id}')
        self.assertEqual(mock_requests.call_args[0][1], RequestMethods.PUT)

        # 2. No get stalwart account
        self.assertEqual(mock_get_principal.call_count, 0)

        # 3. Updating stalwart
        self.assertEqual(mock_update_principal.call_count, 1)
        self.assertEqual(mock_update_principal.call_args[0][0], old_username)
        self.assertEqual(mock_update_principal.call_args[0][1][0].get('value'), form_data.get('username'))

    def test_success_without_stalwart_account(
        self, mock_requests: MagicMock, mock_update_principal: MagicMock, mock_get_principal: MagicMock
    ):
        form_data = {
            'username': f'frog@{self.subdomain}',
            'recovery_email': 'frog@example.com',
            'timezone': 'America/Toronto',
            'oidc_id': self.user.oidc_id,
            # This is dumb, the fields are split into 2 and are populated via existing data
            # But we need to provide it as form data otherwise it'll error out.
            'date_joined_0': self.user.date_joined.date(),
            'date_joined_1': self.user.date_joined.time(),
        }

        mock_requests.return_value = build_keycloak_success_response()

        # Set the json output to an empty object
        mock_update_principal.return_value.json.return_value = {}
        mock_get_principal.side_effect = AccountNotFoundError(form_data.get('username'))

        form = self._build_form(form_data)

        user = form.save(True)

        # We should have a user, they should have a pk (saved to db), and our fake oidc id
        self.assertIsNotNone(user)
        self.assertIsNotNone(user.pk)
        self.assertEqual(user.oidc_id, FAKE_OIDC_UUID)

        # 1. Retrieving existing user data
        # 2. Updating the user
        self.assertEqual(mock_requests.call_count, 2)

        # Ensure that our endpoint calls line up with our expectations above
        # ...yes it has that many tuples
        self.assertEqual(mock_requests.call_args[0][0], f'users/{self.user.oidc_id}')
        self.assertEqual(mock_requests.call_args[0][1], RequestMethods.PUT)

        # 2. No update to stalwart
        self.assertEqual(mock_update_principal.call_count, 0)

    def test_success_without_username_update(
        self, mock_requests: MagicMock, mock_update_principal: MagicMock, mock_get_principal: MagicMock
    ):
        account = Account.objects.create(name='internaltest', user=self.user)
        Email.objects.create(
            address=self.user.username,
            type=Email.EmailType.PRIMARY,
            account=account,
        )

        form_data = {
            'username': f'internaltest@{self.subdomain}',
            'recovery_email': 'frog@example.com',
            'timezone': 'America/Toronto',
            'oidc_id': self.user.oidc_id,
            # This is dumb, the fields are split into 2 and are populated via existing data
            # But we need to provide it as form data otherwise it'll error out.
            'date_joined_0': self.user.date_joined.date(),
            'date_joined_1': self.user.date_joined.time(),
        }

        mock_requests.return_value = build_keycloak_success_response()

        # Set the json output to an empty object
        mock_update_principal.return_value.json.return_value = {}
        mock_get_principal.return_value.json.return_value = {
            'data': {'username': form_data.get('username'), 'type': 'individual', 'secrets': ['$app$whatever$']}
        }

        form = self._build_form(form_data)

        user = form.save(True)

        # We should have a user, they should have a pk (saved to db), and our fake oidc id
        self.assertIsNotNone(user)
        self.assertIsNotNone(user.pk)
        self.assertEqual(user.oidc_id, FAKE_OIDC_UUID)

        # 1. Retrieving existing user data
        # 2. Updating the user
        self.assertEqual(mock_requests.call_count, 2)

        # Ensure that our endpoint calls line up with our expectations above
        # ...yes it has that many tuples
        self.assertEqual(mock_requests.call_args[0][0], f'users/{self.user.oidc_id}')
        self.assertEqual(mock_requests.call_args[0][1], RequestMethods.PUT)

        # 2. No get stalwart account
        self.assertEqual(mock_get_principal.call_count, 0)

        # 3. No update to stalwart
        self.assertEqual(mock_update_principal.call_count, 0)

    def test_first_and_last_name_reach_keycloak(
        self, mock_requests: MagicMock, mock_update_principal: MagicMock, mock_get_principal: MagicMock
    ):
        mock_requests.return_value = build_keycloak_success_response({'firstName': 'Old', 'lastName': 'Name'})

        form = self._build_form(self._form_data(first_name='Ada', last_name='Lovelace'))
        self.assertTrue(form.is_valid(), form.errors)

        payload = mock_requests.call_args.kwargs['json_data']
        self.assertEqual(payload['firstName'], 'Ada')
        self.assertEqual(payload['lastName'], 'Lovelace')

    def test_blank_last_name_is_cleared_in_keycloak(
        self, mock_requests: MagicMock, mock_update_principal: MagicMock, mock_get_principal: MagicMock
    ):
        mock_requests.return_value = build_keycloak_success_response({'firstName': 'Old', 'lastName': 'Name'})

        form = self._build_form(self._form_data(first_name='Ada', last_name=''))
        self.assertTrue(form.is_valid(), form.errors)

        payload = mock_requests.call_args.kwargs['json_data']
        self.assertEqual(payload['firstName'], 'Ada')
        self.assertEqual(payload['lastName'], '')

    def _form_data(self, **overrides) -> dict:
        return {
            'username': f'internaltest@{self.subdomain}',
            'recovery_email': 'frog@example.com',
            'timezone': 'America/Toronto',
            'oidc_id': self.user.oidc_id,
            # The split date fields are populated from existing data but must be posted or the form errors out.
            'date_joined_0': self.user.date_joined.date(),
            'date_joined_1': self.user.date_joined.time(),
            **overrides,
        }

    def _link_stalwart_account(self):
        account = Account.objects.create(name=f'internaltest@{self.subdomain}', user=self.user)
        Email.objects.create(address=self.user.username, type=Email.EmailType.PRIMARY, account=account)

    def _save_through_admin(self, form, request: HttpRequest | None = None) -> User:
        """Mimic ModelAdmin.changeform_view: validate, build the instance, then run save_model."""
        self.assertTrue(form.is_valid(), form.errors)
        obj = form.save(commit=False)
        CustomUserAdmin(User, AdminSite()).save_model(request or HttpRequest(), obj, form, change=True)
        return obj

    @patch('thunderbird_accounts.authentication.admin.models.set_user_active', return_value=[])
    def test_deactivation_goes_through_set_user_active(
        self,
        mock_set_user_active: MagicMock,
        mock_requests: MagicMock,
        mock_update_principal: MagicMock,
        mock_get_principal: MagicMock,
    ):
        self._link_stalwart_account()
        mock_requests.return_value = build_keycloak_success_response()

        user = self._save_through_admin(self._build_form(self._form_data(is_active=False)))

        mock_set_user_active.assert_called_once_with(user, False)
        self.assertFalse(User.objects.get(pk=user.pk).is_active)

        # The form itself no longer writes the active state to Keycloak, and never touches Stalwart for it.
        self.assertEqual(mock_requests.call_args[0][1], RequestMethods.PUT)
        self.assertNotIn('enabled', mock_requests.call_args.kwargs['json_data'])
        mock_get_principal.assert_not_called()
        mock_update_principal.assert_not_called()

    @patch('thunderbird_accounts.authentication.admin.models.set_user_active', return_value=[])
    def test_reactivation_goes_through_set_user_active(
        self,
        mock_set_user_active: MagicMock,
        mock_requests: MagicMock,
        mock_update_principal: MagicMock,
        mock_get_principal: MagicMock,
    ):
        self.user.is_active = False
        self.user.save()
        mock_requests.return_value = build_keycloak_success_response()

        user = self._save_through_admin(self._build_form(self._form_data(is_active=True)))

        mock_set_user_active.assert_called_once_with(user, True)
        self.assertTrue(User.objects.get(pk=user.pk).is_active)

    @patch('thunderbird_accounts.authentication.admin.models.set_user_active', return_value=[])
    def test_saving_an_inactive_user_without_a_transition_skips_set_user_active(
        self,
        mock_set_user_active: MagicMock,
        mock_requests: MagicMock,
        mock_update_principal: MagicMock,
        mock_get_principal: MagicMock,
    ):
        self.user.is_active = False
        self.user.save()
        mock_requests.return_value = build_keycloak_success_response()

        self._save_through_admin(self._build_form(self._form_data(is_active=False)))

        mock_set_user_active.assert_not_called()

    @patch('thunderbird_accounts.authentication.admin.models.set_user_active', return_value=['Stalwart: boom'])
    def test_set_user_active_errors_are_shown_as_admin_messages(
        self,
        mock_set_user_active: MagicMock,
        mock_requests: MagicMock,
        mock_update_principal: MagicMock,
        mock_get_principal: MagicMock,
    ):
        mock_requests.return_value = build_keycloak_success_response()
        request = HttpRequest()
        request.session = {}
        request._messages = FallbackStorage(request)

        self._save_through_admin(self._build_form(self._form_data(is_active=False)), request)

        shown = [str(message) for message in request._messages]
        self.assertEqual(len(shown), 1)
        self.assertIn('Stalwart: boom', shown[0])


@patch('thunderbird_accounts.mail.clients.MailClient._delete_principal')
@patch('thunderbird_accounts.authentication.clients.KeycloakClient.request')
class AdminDeleteUserTestCase(TestCase):
    """Tests the admin user delete action.
    This is just a function/unit test as there's no form involved here."""

    def setUp(self):
        self.subdomain = settings.PRIMARY_EMAIL_DOMAIN

        self.user = User.objects.create(
            oidc_id=FAKE_OIDC_UUID, username=f'test@{self.subdomain}', email='test@example.com'
        )
        self.user.save()
        self.user.refresh_from_db()

    def _build_admin_model(self):
        return CustomUserAdmin(User, AdminSite())

    def _build_fake_request(self):
        return HttpRequest()

    def _main_test(self):
        self.assertIsNotNone(self.user)

        user_admin = self._build_admin_model()
        user_admin.delete_model(self._build_fake_request(), self.user)

        with self.assertRaises(User.DoesNotExist):
            self.user.refresh_from_db()

    # Pins the legacy path: direct delete_dkim is only called when the user is not migrated.
    @override_settings(STALWART_ADMIN_API_USE_JMAP=False)
    @patch.object(mail_tasks.delete_hosted_dkim_dns_records, 'delay')
    @patch.object(MailClient, 'delete_dkim')
    @patch.object(MailClient, 'delete_domain')
    def test_success(
        self,
        mock_delete_domain: MagicMock,
        mock_delete_dkim: MagicMock,
        mock_delete_hosted_dkim_dns_records: MagicMock,
        mock_requests: MagicMock,
        mock_delete_principal: MagicMock,
    ):
        """Tests the full deletion flow:
        1. Delete the User model.
        2. Send a delete request to Keycloak to remove their login.
        3. Send a delete request to Stalwart to remove their email/inbox.
        4. Clean up their custom domain in Stalwart and Cloudflare."""
        account = Account.objects.create(name='test', user=self.user)
        email = Email.objects.create(
            address=self.user.username,
            type=Email.EmailType.PRIMARY,
            account=account,
        )
        domain = Domain.objects.create(name='customdomain.com', user=self.user)

        self._main_test()

        mock_requests.assert_called_once()

        endpoint, method = mock_requests.call_args[0]
        self.assertEqual(endpoint, f'users/{FAKE_OIDC_UUID}')
        self.assertEqual(method, RequestMethods.DELETE)

        mock_delete_principal.assert_called_once()

        mock_delete_domain.assert_called_once_with(domain.name)
        mock_delete_dkim.assert_called_once_with(domain.name)
        mock_delete_hosted_dkim_dns_records.assert_called_once_with(domain.name)

        with self.assertRaises(Account.DoesNotExist):
            account.refresh_from_db()
        with self.assertRaises(Email.DoesNotExist):
            email.refresh_from_db()

    def test_success_without_stalwart_account(self, mock_requests: MagicMock, mock_delete_principal: MagicMock):
        """Tests a partial deletion flow since the user does not have a Stalwart email/inbox setup.
        1. Delete the User model.
        2. Send a delete request to Keycloak to remove their login.
        3. Make sure we didn't send anything to Stalwart
        """
        self._main_test()

        mock_requests.assert_called_once()

        endpoint, method = mock_requests.call_args[0]
        self.assertEqual(endpoint, f'users/{FAKE_OIDC_UUID}')
        self.assertEqual(method, RequestMethods.DELETE)

        mock_delete_principal.assert_not_called()


@patch.object(CustomUserAdmin, 'message_user')
@patch('thunderbird_accounts.authentication.admin.actions.KeycloakClient')
class AdminBackfillRecoveryEmailActionTest(TestCase):
    def setUp(self):
        self.subdomain = settings.PRIMARY_EMAIL_DOMAIN
        self.user_admin = CustomUserAdmin(User, AdminSite())
        self.request = HttpRequest()

    def test_backfills_selected_users_missing_recovery_email(self, mock_keycloak_cls, mock_message_user):
        user = User.objects.create(
            username=f'missing-recovery@{self.subdomain}',
            email=f'missing-recovery@{self.subdomain}',
            oidc_id='oidc-missing-recovery',
        )
        mock_keycloak = mock_keycloak_cls.return_value
        mock_keycloak.get_user.return_value = MagicMock(json=lambda: {'email': 'recovery@example.com'})

        admin_backfill_recovery_email(self.user_admin, self.request, User.objects.filter(pk=user.pk))

        user.refresh_from_db()
        self.assertEqual(user.recovery_email, 'recovery@example.com')

    def test_skips_users_with_existing_recovery_email(self, mock_keycloak_cls, mock_message_user):
        user = User.objects.create(
            username=f'has-recovery@{self.subdomain}',
            email=f'has-recovery@{self.subdomain}',
            recovery_email='existing@example.com',
            oidc_id='oidc-has-recovery',
        )

        admin_backfill_recovery_email(self.user_admin, self.request, User.objects.filter(pk=user.pk))

        mock_keycloak_cls.return_value.get_user.assert_not_called()
        user.refresh_from_db()
        self.assertEqual(user.recovery_email, 'existing@example.com')

    def test_backfills_only_eligible_users_when_multiple_selected(self, mock_keycloak_cls, mock_message_user):
        missing_recovery = User.objects.create(
            username=f'missing-recovery@{self.subdomain}',
            email=f'missing-recovery@{self.subdomain}',
            oidc_id='oidc-missing-recovery',
        )
        has_recovery = User.objects.create(
            username=f'has-recovery@{self.subdomain}',
            email=f'has-recovery@{self.subdomain}',
            recovery_email='existing@example.com',
            oidc_id='oidc-has-recovery',
        )
        missing_oidc = User.objects.create(
            username=f'missing-oidc@{self.subdomain}',
            email=f'missing-oidc@{self.subdomain}',
        )

        mock_keycloak = mock_keycloak_cls.return_value
        mock_keycloak.get_user.return_value = MagicMock(json=lambda: {'email': 'recovery@example.com'})

        admin_backfill_recovery_email(
            self.user_admin,
            self.request,
            User.objects.filter(pk__in=[missing_recovery.pk, has_recovery.pk, missing_oidc.pk]),
        )

        missing_recovery.refresh_from_db()
        has_recovery.refresh_from_db()
        missing_oidc.refresh_from_db()

        self.assertEqual(missing_recovery.recovery_email, 'recovery@example.com')
        self.assertEqual(has_recovery.recovery_email, 'existing@example.com')
        self.assertIsNone(missing_oidc.recovery_email)
        mock_keycloak.get_user.assert_called_once_with('oidc-missing-recovery')


class AdminResetTotpCredentialsTestCase(TestCase):
    def setUp(self):
        self.user = User.objects.create(
            oidc_id=FAKE_OIDC_UUID,
            username='test@example.com',
            email='test@example.com',
        )
        self.unlinked_user = User.objects.create(
            username='unlinked@example.com',
            email='unlinked@example.com',
        )

    def _build_request(self, apply: bool = True):
        request = HttpRequest()
        request.method = 'POST'
        request.POST = QueryDict('apply=1' if apply else '')
        return request

    def _build_modeladmin(self):
        modeladmin = MagicMock()
        modeladmin.model = User
        modeladmin.admin_site.each_context.return_value = {}
        return modeladmin

    @patch('thunderbird_accounts.authentication.admin.actions.KeycloakClient')
    def test_reset_totp_credentials_deletes_keycloak_otp_credentials(self, mock_keycloak_client: MagicMock):
        keycloak = mock_keycloak_client.return_value
        keycloak.get_totp_credentials.return_value = [
            {'id': 'credential-1', 'type': 'otp'},
            {'id': 'credential-2', 'type': 'otp'},
        ]
        keycloak.get_recovery_codes_credentials.return_value = []
        modeladmin = self._build_modeladmin()
        request = self._build_request()

        admin_reset_totp_credentials(
            modeladmin,
            request,
            User.objects.filter(pk=self.user.pk),
        )

        keycloak.get_totp_credentials.assert_called_once_with(FAKE_OIDC_UUID)
        self.assertEqual(keycloak.delete_credential.call_count, 2)
        keycloak.delete_credential.assert_any_call(FAKE_OIDC_UUID, 'credential-1')
        keycloak.delete_credential.assert_any_call(FAKE_OIDC_UUID, 'credential-2')
        modeladmin.message_user.assert_any_call(
            request,
            'Reset TOTP credentials for 1 user.',
            25,
        )

    @patch('thunderbird_accounts.authentication.admin.actions.KeycloakClient')
    def test_reset_totp_credentials_cascades_recovery_codes(self, mock_keycloak_client: MagicMock):
        keycloak = mock_keycloak_client.return_value
        keycloak.get_totp_credentials.return_value = [{'id': 'credential-1', 'type': 'otp'}]
        keycloak.get_recovery_codes_credentials.return_value = [
            {'id': 'recovery-1', 'type': 'recovery-authn-codes'},
        ]
        modeladmin = self._build_modeladmin()
        request = self._build_request()

        admin_reset_totp_credentials(
            modeladmin,
            request,
            User.objects.filter(pk=self.user.pk),
        )

        keycloak.get_recovery_codes_credentials.assert_called_once_with(FAKE_OIDC_UUID)
        keycloak.delete_credential.assert_any_call(FAKE_OIDC_UUID, 'credential-1')
        keycloak.delete_credential.assert_any_call(FAKE_OIDC_UUID, 'recovery-1')
        modeladmin.message_user.assert_any_call(
            request,
            'Deleted 1 Keycloak recovery-codes credential.',
            25,
        )

    @patch('thunderbird_accounts.authentication.admin.actions.KeycloakClient')
    def test_reset_totp_credentials_skips_users_without_keycloak_account(self, mock_keycloak_client: MagicMock):
        modeladmin = self._build_modeladmin()
        request = self._build_request()

        admin_reset_totp_credentials(
            modeladmin,
            request,
            User.objects.filter(pk=self.unlinked_user.pk),
        )

        mock_keycloak_client.return_value.get_totp_credentials.assert_not_called()
        modeladmin.message_user.assert_called_once_with(
            request,
            'Skipped 1 user without a linked Keycloak account.',
            30,
        )

    def test_reset_totp_credentials_requires_confirmation(self):
        modeladmin = self._build_modeladmin()

        response = admin_reset_totp_credentials(
            modeladmin,
            self._build_request(apply=False),
            User.objects.filter(pk=self.user.pk),
        )

        self.assertIsInstance(response, TemplateResponse)
        self.assertEqual(response.template_name, 'admin/authentication/user/reset_totp_confirmation.html')
        response.render()
        self.assertIn('Yes, reset TOTP credentials', response.content.decode())


class AdminUserChangelistLookupTestCase(TestCase):
    """Pins which query string lookups the user changelist accepts from view-only staff."""

    def setUp(self):
        staff = User.objects.create_user(
            username=f'staff@{settings.PRIMARY_EMAIL_DOMAIN}',
            oidc_id=FAKE_OIDC_UUID,
            is_staff=True,
        )
        staff.user_permissions.add(Permission.objects.get(codename='view_user'))
        oidc_force_login(self.client, staff)
        self.url = reverse('admin:authentication_user_changelist')

    def test_accepts_list_filter_lookup(self):
        response = self.client.get(self.url, {'is_staff__exact': '1'})

        self.assertEqual(response.status_code, 200)

    def test_rejects_reverse_relation_lookup(self):
        response = self.client.get(self.url, {'subscription__gt': str(uuid.uuid4())})

        self.assertEqual(response.status_code, 400)
