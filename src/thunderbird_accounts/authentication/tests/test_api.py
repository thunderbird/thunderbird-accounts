from thunderbird_accounts.core.tests.utils import oidc_force_login
from django.contrib.auth.models import Permission
from thunderbird_accounts.authentication.api import CanISignUpResponses
from django.urls import reverse
from json import JSONDecodeError
from unittest.mock import MagicMock, call, patch
from waffle.models import Flag
from waffle.testutils import override_flag
import uuid

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import SuspiciousOperation
import jwt
import requests
from urllib.parse import parse_qs, quote, urlsplit
from django.test import Client as RequestClient, override_settings
from rest_framework.test import APITestCase, APIClient

from thunderbird_accounts.authentication.exceptions import ImportUserError
from thunderbird_accounts.authentication.middleware import ACCOUNT_LOCALE_SESSION_KEY, OIDC_ACCESS_TOKEN_KEY
from thunderbird_accounts.authentication.models import User
from thunderbird_accounts.mail.models import Account, Email
from thunderbird_accounts.authentication.models import AllowListEntry


@override_settings(LANGUAGES=[('en', 'English'), ('fr', 'Français'), ('ja', '日本語')])
@override_flag(settings.WAFFLE_FLAG_ACCOUNT_LANGUAGE, active=True)
class AccountLanguageTestCase(APITestCase):
    def setUp(self):
        self.client = RequestClient()
        self.url = reverse('api_set_account_language')
        self.user = User.objects.create_user(username='locale@example.com', oidc_id=str(uuid.uuid4()))

    def login(self, locale=None):
        oidc_force_login(self.client, self.user)
        claims = {'sub': self.user.oidc_id}
        if locale is not None:
            claims['locale'] = locale
        session = self.client.session
        session[OIDC_ACCESS_TOKEN_KEY] = jwt.encode(claims, 'test-key-at-least-thirty-two-bytes', algorithm='HS256')
        session.save()

    def test_signed_in_language_uses_the_keycloak_claim(self):
        self.login('ja')
        response = self.client.get(self.url, headers={'Accept-Language': 'fr-FR'})
        self.assertEqual(response.headers['Content-Language'], 'ja')
        self.assertEqual(response.wsgi_request.account_language, 'ja')

    def test_missing_keycloak_preference_follows_the_browser(self):
        self.login()
        for browser, expected in [('fr-FR', 'fr'), ('ja-JP', 'ja'), ('nl-NL', 'en')]:
            with self.subTest(browser=browser):
                response = self.client.get(self.url, headers={'Accept-Language': browser})
                self.assertEqual(response.headers['Content-Language'], expected)
                self.assertIsNone(getattr(response.wsgi_request, 'account_language', None))

    @override_settings(
        OIDC_RP_CLIENT_ID='accounts', OIDC_OP_AUTHORIZATION_ENDPOINT='https://keycloak.example.org/authorize'
    )
    @patch('thunderbird_accounts.authentication.api.KeycloakClient.set_user_locale')
    def test_saving_applies_immediately_and_clearing_uses_the_browser(self, set_user_locale):
        self.login('ja')
        for locale, expected_language in [('en', 'en'), (None, 'fr')]:
            with self.subTest(locale=locale):
                response = self.client.post(self.url, {'locale': locale}, content_type='application/json')
                self.assertEqual(response.status_code, 200)
                url = urlsplit(response.json()['locale_sync_url'])
                self.assertEqual(url._replace(query='').geturl(), settings.OIDC_OP_AUTHORIZATION_ENDPOINT)
                self.assertEqual(
                    parse_qs(url.query),
                    {
                        'client_id': ['accounts'],
                        'redirect_uri': ['http://testserver/oidc/callback/'],
                        'response_type': ['none'],
                        'response_mode': ['fragment'],
                        'scope': ['openid'],
                        'prompt': ['none'],
                    },
                )
                set_user_locale.assert_called_with(self.user.oidc_id, locale)
                self.assertEqual(self.client.session[ACCOUNT_LOCALE_SESSION_KEY], locale)

                response = self.client.get(self.url, headers={'Accept-Language': 'fr-FR'})
                self.assertEqual(response.headers['Content-Language'], expected_language)

    @patch('thunderbird_accounts.authentication.api.KeycloakClient.set_user_locale')
    def test_missing_and_unsupported_values_are_rejected(self, set_user_locale):
        self.login('ja')
        for body in ({}, {'locale': 'de'}, {'locale': ['ja']}, ['ja']):
            with self.subTest(body=body):
                self.assertEqual(self.client.post(self.url, body, content_type='application/json').status_code, 400)
        set_user_locale.assert_not_called()
        self.assertNotIn(ACCOUNT_LOCALE_SESSION_KEY, self.client.session)

    @patch('thunderbird_accounts.authentication.api.sentry_sdk.capture_exception')
    @patch('thunderbird_accounts.authentication.api.KeycloakClient.set_user_locale')
    def test_failed_write_does_not_change_the_session(self, set_user_locale, _capture):
        self.login('ja')
        set_user_locale.side_effect = requests.ConnectionError()
        response = self.client.post(self.url, {'locale': 'en'}, content_type='application/json')
        self.assertEqual(response.status_code, 502)
        self.assertNotIn(ACCOUNT_LOCALE_SESSION_KEY, self.client.session)

    @patch('thunderbird_accounts.authentication.api.KeycloakClient.set_user_locale')
    def test_endpoint_requires_authentication_and_the_feature_flag(self, set_user_locale):
        data = {'locale': 'en'}
        self.assertEqual(self.client.post(self.url, data, content_type='application/json').status_code, 403)
        self.login()
        with override_flag(settings.WAFFLE_FLAG_ACCOUNT_LANGUAGE, active=False):
            self.assertEqual(self.client.post(self.url, data, content_type='application/json').status_code, 404)
        set_user_locale.assert_not_called()

    @patch('thunderbird_accounts.authentication.api.KeycloakClient.set_user_locale')
    def test_endpoint_requires_csrf_token_for_a_signed_in_user(self, set_user_locale):
        self.client = RequestClient(enforce_csrf_checks=True)
        self.login()
        response = self.client.post(self.url, {'locale': 'en'}, content_type='application/json')
        self.assertEqual(response.status_code, 403)
        set_user_locale.assert_not_called()


@override_settings(USE_ALLOW_LIST=True)
@patch('thunderbird_accounts.authentication.clients.KeycloakClient.import_user')
class SignUpTestcase(APITestCase):
    def setUp(self):
        cache.clear()
        self.client = RequestClient()
        self.wait_list = ['hello@example.com', 'hello2@example.com']
        for entry in self.wait_list:
            AllowListEntry.objects.create(email=entry)

    def get_messages(self, response):
        """Little helper message to retrieve flash messages"""
        try:
            resp = response.json()
            return f'[{resp.get("type", "unk-type")}]: {resp.get("error", "unknown error.")}'
        except JSONDecodeError:
            return 'Non-standard error returned.'

    def make_sign_up_data(self, *args, **kwargs) -> dict:
        """Factory for sign up data. Pass in kwargs to override any data you need."""
        return {
            'email': 'hello@example.com',
            'zoneinfo': 'UTC',
            'locale': 'en',
            'partialUsername': 'hello',
            'password': '123',
            **kwargs,
        }

    def test_success(self, mock_import_user: MagicMock):
        """Test that an unauthenticated user can sign-up if they're in the allow list."""

        # Set a return value for oidc_id
        mock_import_user.return_value = 1

        response = self.client.post(
            '/api/v1/auth/sign-up/',
            self.make_sign_up_data(email=self.wait_list[0]),
        )
        assert_fail_msg = self.get_messages(response)

        self.assertEqual(response.status_code, 200, msg=assert_fail_msg)
        self.assertEqual(response.json(), {'success': True}, msg=assert_fail_msg)

    @override_settings(LANGUAGES=[('en', 'English'), ('fr', 'Français')])
    def test_verification_email_uses_the_request_language(self, mock_import_user):
        mock_import_user.return_value = str(uuid.uuid4())
        response = self.client.post(
            '/api/v1/auth/sign-up/',
            self.make_sign_up_data(lang='en', locale='de'),
            headers={'Accept-Language': 'fr-CA,fr;q=0.9,en;q=0.8'},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(mock_import_user.call_args.kwargs['email_language'], 'fr')
        self.assertFalse(mock_import_user.call_args.kwargs['verified_email'])
        self.assertNotIn('locale', mock_import_user.call_args.kwargs)

    def test_success_stores_display_name(self, mock_import_user: MagicMock):
        """The name entered during sign-up is stored on the local user and forwarded to Keycloak."""

        mock_import_user.return_value = 1

        response = self.client.post(
            '/api/v1/auth/sign-up/',
            self.make_sign_up_data(email=self.wait_list[0], name='Ada Lovelace'),
        )
        assert_fail_msg = self.get_messages(response)

        self.assertEqual(response.status_code, 200, msg=assert_fail_msg)

        user = User.objects.get(email=self.wait_list[0])
        self.assertEqual(user.display_name, 'Ada Lovelace')
        self.assertEqual(mock_import_user.call_args.kwargs['name'], 'Ada Lovelace')

    def test_success_without_name_falls_back_to_username(self, mock_import_user: MagicMock):
        """When no name is provided the display name falls back to the username and Keycloak gets no name."""

        mock_import_user.return_value = 1

        response = self.client.post(
            '/api/v1/auth/sign-up/',
            self.make_sign_up_data(email=self.wait_list[0]),
        )
        assert_fail_msg = self.get_messages(response)

        self.assertEqual(response.status_code, 200, msg=assert_fail_msg)

        user = User.objects.get(email=self.wait_list[0])
        self.assertEqual(user.display_name, user.username)
        self.assertIsNone(mock_import_user.call_args.kwargs['name'])

    def test_success_with_zoneinfo_null(self, mock_import_user: MagicMock):
        """Test that an unauthenticated user can sign-up if they're in the allow list."""

        # Set a return value for oidc_id
        mock_import_user.return_value = 1

        sign_up_data = self.make_sign_up_data(email=self.wait_list[0], zoneinfo='')

        response = self.client.post(
            '/api/v1/auth/sign-up/',
            sign_up_data,
        )
        assert_fail_msg = self.get_messages(response)

        # Make sure the default value overrides the one we used during signup
        self.assertNotEqual(mock_import_user.call_args.kwargs['timezone'], sign_up_data.get('zoneinfo'))
        self.assertEqual(mock_import_user.call_args.kwargs['timezone'], 'UTC')

        self.assertEqual(response.status_code, 200, msg=assert_fail_msg)
        self.assertEqual(response.json(), {'success': True}, msg=assert_fail_msg)

    def test_not_on_allowed_list(self, mock_import_user: MagicMock):
        """Test that a recovery email not on the allow list will ship them to the wait list"""

        # Set a return value for oidc_id
        mock_import_user.return_value = 1

        mock_user_email = 'hello3@example.com'

        # Redirect should include mock user's email in querystring
        waitlist_url = f'{settings.TB_PRO_WAIT_LIST_URL}?email={quote(mock_user_email)}'

        response = self.client.post(
            '/api/v1/auth/sign-up/',
            self.make_sign_up_data(email=mock_user_email),
        )
        assert_fail_msg = self.get_messages(response)

        self.assertEqual(response.status_code, 403, msg=assert_fail_msg)

        resp_data = response.json()
        self.assertEqual(resp_data.get('type'), 'go-to-wait-list', msg=assert_fail_msg)
        self.assertEqual(resp_data.get('href'), waitlist_url, msg=assert_fail_msg)

    def test_user_already_exists(self, mock_import_user: MagicMock):
        """Test that we check if a user exists before creating a user"""

        # Set a return value for oidc_id
        mock_import_user.return_value = 1

        User(email=self.wait_list[0], username='hello@example.org').save()

        response = self.client.post(
            '/api/v1/auth/sign-up/',
            self.make_sign_up_data(email=self.wait_list[0], partialUsername='hello'),
        )
        assert_fail_msg = self.get_messages(response)

        self.assertEqual(response.status_code, 400, msg=assert_fail_msg)

        resp_data = response.json()
        self.assertEqual(resp_data.get('type'), 'username-in-use', msg=assert_fail_msg)

    def test_user_alias_already_exists(self, mock_import_user: MagicMock):
        """When signing up make sure we're not using a username on a shared domain"""

        # Set a return value for oidc_id
        mock_import_user.return_value = 1

        username = f'hello@{settings.PRIMARY_EMAIL_DOMAIN}'
        user = User.objects.create(email=self.wait_list[0], username=username)
        account = Account.objects.create(name=user.username, user=user)
        Email.objects.create(address=f'hello2@{settings.ALLOWED_EMAIL_DOMAINS[1]}', account=account)

        response = self.client.post(
            '/api/v1/auth/sign-up/',
            self.make_sign_up_data(email=self.wait_list[0], partialUsername='hello2'),
        )
        assert_fail_msg = self.get_messages(response)

        self.assertEqual(response.status_code, 400, msg=assert_fail_msg)

        resp_data = response.json()
        self.assertEqual(resp_data.get('type'), 'username-in-use', msg=assert_fail_msg)

    def test_user_using_reserved_emails(self, _mock_import_user: MagicMock):
        """Test to ensure that a user does not use a reserved username"""
        User(email=self.wait_list[0], username='hello@example.org').save()

        # All examples from reserved.py
        for local_part in ['thunderbird_admin', 'admin', 'postmaster', 'root']:
            response = self.client.post(
                '/api/v1/auth/sign-up/',
                self.make_sign_up_data(email=self.wait_list[0], partialUsername=local_part),
            )
            assert_fail_msg = self.get_messages(response)

            self.assertEqual(response.status_code, 400, msg=assert_fail_msg)

            resp_data = response.json()
            self.assertEqual(resp_data.get('type'), 'username-in-use', msg=assert_fail_msg)

    def test_username_with_asterisk(self, mock_import_user: MagicMock):
        """A username containing * is rejected before the Keycloak user is created."""
        for local_part in ['aa*', '*aa', 'a*a', '***']:
            with self.subTest(local_part=local_part):
                response = self.client.post(
                    '/api/v1/auth/sign-up/',
                    self.make_sign_up_data(email=self.wait_list[0], partialUsername=local_part),
                )
                assert_fail_msg = self.get_messages(response)

                self.assertEqual(response.status_code, 400, msg=assert_fail_msg)
                self.assertEqual(response.json().get('type'), 'bad-email', msg=assert_fail_msg)

        mock_import_user.assert_not_called()
        self.assertFalse(User.objects.filter(username__contains='*').exists())

    def test_alias_already_exists(self, mock_import_user: MagicMock):
        """Test that we check if a alias exists before creating a user"""

        # Set a return value for oidc_id
        mock_import_user.return_value = 1

        alias = 'not_in_examples'

        user = User(email='not_in_examples@example.org', username=f'{alias}@example.org').save()
        account = Account(name='{alias}@example.org', user=user).save()
        Email(address=self.wait_list[0], type=Email.EmailType.ALIAS, account=account).save()

        response = self.client.post(
            '/api/v1/auth/sign-up/',
            self.make_sign_up_data(email=self.wait_list[0], partialUsername=alias),
        )
        assert_fail_msg = self.get_messages(response)

        self.assertEqual(response.status_code, 400, msg=assert_fail_msg)

        resp_data = response.json()
        self.assertEqual(resp_data.get('type'), 'username-in-use', msg=assert_fail_msg)

    def test_passwords_are_empty(self, mock_import_user: MagicMock):
        """Test that we check if passwords exist"""

        response = self.client.post(
            '/api/v1/auth/sign-up/',
            self.make_sign_up_data(email=self.wait_list[0], password=''),
        )
        assert_fail_msg = self.get_messages(response)

        self.assertEqual(response.status_code, 400, msg=assert_fail_msg)

        resp_data = response.json()
        self.assertEqual(resp_data.get('type'), 'password-is-empty', msg=assert_fail_msg)

    def test_import_errors_return_the_code_without_the_keycloak_description(self, mock_import_user: MagicMock):
        mock_test_error = 'This is a test error.'
        mock_test_type = 'TEST'
        mock_import_user.side_effect = ImportUserError(
            'Test Error', username='hello', error_code=mock_test_type, error_desc=mock_test_error
        )
        response = self.client.post(
            '/api/v1/auth/sign-up/',
            self.make_sign_up_data(email=self.wait_list[0]),
        )

        assert_fail_msg = self.get_messages(response)

        self.assertEqual(response.status_code, 400, msg=assert_fail_msg)

        resp_data = response.json()
        self.assertEqual(resp_data.get('type'), mock_test_type, msg=assert_fail_msg)
        self.assertEqual(resp_data.get('error'), 'There was an unknown error, please try again later.')

    def test_password_policy_error_keeps_the_code_for_the_password_step(self, mock_import_user):
        mock_import_user.side_effect = ImportUserError(
            'Password rejected',
            error_code='invalidPasswordMinLengthMessage',
            error_desc='Invalid password: minimum length 12.',
            status_code=400,
        )
        response = self.client.post('/api/v1/auth/sign-up/', self.make_sign_up_data())

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()['type'], 'invalidPasswordMinLengthMessage')
        self.assertNotIn('Invalid password', response.json()['error'])

    def test_import_already_exists_error_does_not_capture_sentry(self, mock_import_user: MagicMock):
        mock_import_user.side_effect = ImportUserError(
            'Error<409>: User exists with same username',
            username='hello',
            error_code='status-409',
            error_desc='User exists with same username',
            status_code=409,
        )

        with patch('thunderbird_accounts.authentication.api.sentry_sdk.capture_exception') as mock_capture_exception:
            response = self.client.post(
                '/api/v1/auth/sign-up/',
                self.make_sign_up_data(email=self.wait_list[0]),
            )

        assert_fail_msg = self.get_messages(response)
        self.assertEqual(response.status_code, 400, msg=assert_fail_msg)
        self.assertEqual(response.json()['type'], 'status-409', msg=assert_fail_msg)
        mock_capture_exception.assert_not_called()


@override_settings(USE_ALLOW_LIST=True)
class CanISignUpTestcase(APITestCase):
    def setUp(self):
        self.client = RequestClient()

        self.wait_list = [
            '348b8787-ddf0-4ab9-931e-db388f8770c0@example.com',
            '153ff958-dabb-4afc-94ab-3b1b3b5ff051@example.com',
            '23fd4ed0-85d9-462f-b9cb+82a72f51c477@example.com',  # Subaddressing test
        ]
        self.existing_user = User.objects.create(
            recovery_email='e9fc8f36-8d9c-4e8c-9af2-2a7e2901b036@example.com',
            email='e9fc8f36-8d9c-4e8c-9af2-2a7e2901b036@example.org',
            username='e9fc8f36-8d9c-4e8c-9af2-2a7e2901b036@example.org',
        )
        for entry in self.wait_list:
            AllowListEntry.objects.create(email=entry)
        self.url = reverse('api_can_i_sign_up')

    def test_success(self):
        for email in self.wait_list:
            response = self.client.post(self.url, {'email': email})
            self.assertEqual(200, response.status_code)

            resp_data = response.json()
            self.assertEqual(
                CanISignUpResponses.SIGN_UP,
                resp_data.get('go_to'),
                f'{email} could not reach sign-up despite being on the wait list.',
            )

    def test_not_on_allowed_list(self):
        not_in_allowed_list = '45f46943-85ab-47fe-b5c0-56edd82e12fe@example.com'
        user_that_should_not_exist = User.objects.filter(recovery_email=not_in_allowed_list).first()
        self.assertIsNone(user_that_should_not_exist)

        response = self.client.post(self.url, {'email': not_in_allowed_list})

        self.assertEqual(200, response.status_code)

        resp_data = response.json()
        self.assertEqual(CanISignUpResponses.WAIT_LIST, resp_data.get('go_to'))

    def test_user_already_exists(self):
        self.assertIsNotNone(self.existing_user)

        response = self.client.post(self.url, {'email': self.existing_user.recovery_email})

        self.assertEqual(200, response.status_code)

        resp_data = response.json()
        self.assertEqual(CanISignUpResponses.LOGIN, resp_data.get('go_to'))

    def test_inactive_user_with_released_recovery_email_does_not_block_sign_up(self):
        """released@example.com can be re-used when there's a prior use that is inactive"""
        AllowListEntry.objects.create(email='released@example.com')
        User.objects.create(
            username='retired-user@example.org',
            email='released@example.com',
            recovery_email='released-at-example-com@deleted.example.org',
            is_active=False,
        )

        response = self.client.post(self.url, {'email': 'released@example.com'})
        self.assertEqual(200, response.status_code)
        self.assertEqual(CanISignUpResponses.SIGN_UP, response.json().get('go_to'))


class CreateTestAllowListEntryTestCase(APITestCase):
    def setUp(self):
        self.client = APIClient()
        self.url = reverse('api_create_test_allow_list_entry')
        self.user = User.objects.create(
            recovery_email=f'{uuid.uuid4()}@example.com', username=f'{uuid.uuid4()}@example.org'
        )
        self.permission_codename = 'create_test_entry_via_api'
        self.permission = Permission.objects.filter(codename=self.permission_codename).first()
        oidc_force_login(self.client, self.user)

    def _add_permission(self):
        # Required to access the route
        self.user.user_permissions.add(self.permission)
        self.user.refresh_from_db()
        self.assertTrue(self.user.has_perm(f'authentication.{self.permission_codename}'))

    def test_success(self):
        self._add_permission()

        email = f'test-{uuid.uuid4()}@example.com'

        response = self.client.post(self.url, {'email': email})
        self.assertEqual(200, response.status_code, response.content)

        resp_data = response.json()
        self.assertTrue(resp_data.get('success'))

        test_entry = AllowListEntry.objects.filter(email=email).first()
        self.assertIsNotNone(test_entry)
        self.assertTrue(test_entry.is_test_entry)  # ty:ignore[unresolved-attribute]

    def test_does_not_have_permission(self):
        self.assertFalse(self.user.has_perm(f'authentication.{self.permission_codename}'))

        email = f'test-{uuid.uuid4()}@example.com'

        response = self.client.post(self.url, {'email': email})
        self.assertEqual(403, response.status_code)

        test_entry = AllowListEntry.objects.filter(email=email).first()
        self.assertIsNone(test_entry)

    def test_invalid_emails_dont_get_added(self):
        self._add_permission()

        bad_emails = [
            f'@-{uuid.uuid4()}@example.com',  # An @ symbol isn't allowed in the local part
            {uuid.uuid4()},  # Needs to be a full email
            'a@example.com',  # Needs to be at least 3 characters
            'admin@example.org',  # Reserved name
            self.user.username,  # Already in use
        ]

        for email in bad_emails:
            response = self.client.post(self.url, {'email': email})
            self.assertEqual(400, response.status_code, f'Invalid email {email} returned {response.content}')

            resp_data = response.json()

            # Ensure we got the bad-email error and that our allow list entry was not created
            self.assertEqual('bad-email', resp_data.get('type'))
            test_entry = AllowListEntry.objects.filter(email=email).first()
            self.assertIsNone(test_entry)

    def test_missing_emails_just_error_out(self):
        self._add_permission()

        email = ''

        response = self.client.post(self.url, {'email': email})
        self.assertEqual(400, response.status_code, response.content)

        resp_data = response.json()

        # Ensure we got the bad-email error and that our allow list entry was not created
        self.assertEqual('no-email', resp_data.get('type'))
        test_entry = AllowListEntry.objects.filter(email=email).first()
        self.assertIsNone(test_entry)


class WaffleFlagsTestcase(APITestCase):
    def setUp(self):
        self.client = APIClient()
        self.url = reverse('api_waffle_flags')
        self.user = User.objects.create(
            oidc_id=str(uuid.uuid4()),
            recovery_email=f'{uuid.uuid4()}@example.com',
            username=f'{uuid.uuid4()}@example.org',
        )

        Flag.objects.create(name='flag-on-for-everyone', everyone=True)
        Flag.objects.create(name='flag-off-for-everyone', everyone=False)
        Flag.objects.create(name='flag-on-for-authenticated', authenticated=True)

        # Due to the endpoint being gated by OIDCAuthentication
        patcher = patch(
            'thunderbird_accounts.authentication.middleware.AccountsOIDCBackend.get_userinfo',
            side_effect=self._fake_userinfo,
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def _fake_userinfo(access_token, id_token, payload):
        # Mimic a real OIDC provider, which would reject unrecognized/invalid
        # access tokens rather than happily returning userinfo for anything.
        if not User.objects.filter(oidc_id=access_token).exists():
            raise SuspiciousOperation('invalid access token')

        return {
            'sub': access_token,
            'email': f'{access_token}@example.org',
            'email_verified': True,
            'preferred_username': f'{access_token}@example.org',
        }

    def test_returns_active_flags_for_authenticated_user(self):
        response = self.client.get(self.url, headers={'authorization': f'Bearer {self.user.oidc_id}'})
        self.assertEqual(200, response.status_code, response.content)

        flags = response.json().get('flags')
        self.assertEqual(
            {
                'flag-on-for-everyone',
                'flag-off-for-everyone',
                'flag-on-for-authenticated',
            },
            flags.keys(),
        )
        self.assertTrue(flags['flag-on-for-everyone']['is_active'])
        self.assertFalse(flags['flag-off-for-everyone']['is_active'])
        self.assertTrue(flags['flag-on-for-authenticated']['is_active'])

    def test_returns_active_flag_for_specific_user_only(self):
        other_user = User.objects.create(
            oidc_id=str(uuid.uuid4()),
            recovery_email=f'{uuid.uuid4()}@example.com',
            username=f'{uuid.uuid4()}@example.org',
        )

        flag = Flag.objects.create(name='flag-on-for-specific-user')
        flag.users.add(self.user)

        # Authenticate as the user created in the setup step and check that the flag is active
        response = self.client.get(self.url, headers={'authorization': f'Bearer {self.user.oidc_id}'})
        self.assertEqual(200, response.status_code, response.content)
        self.assertTrue(response.json()['flags']['flag-on-for-specific-user']['is_active'])

        # Authenticate as the other user and check that the flag is not active
        response = self.client.get(self.url, headers={'authorization': f'Bearer {other_user.oidc_id}'})
        self.assertEqual(200, response.status_code, response.content)
        self.assertFalse(response.json()['flags']['flag-on-for-specific-user']['is_active'])

    def test_requires_authentication(self):
        response = self.client.get(self.url)
        self.assertEqual(401, response.status_code)

    def test_returns_401_for_invalid_token(self):
        response = self.client.get(self.url, headers={'authorization': 'Bearer invalid-token'})
        self.assertEqual(401, response.status_code)

    def test_returns_401_for_inactive_user(self):
        # The backend re-checks the allow list for inactive users before our is_active check runs.
        AllowListEntry.objects.create(email=f'{self.user.oidc_id}@example.org')
        self.user.is_active = False
        self.user.save()

        response = self.client.get(self.url, headers={'authorization': f'Bearer {self.user.oidc_id}'})

        self.assertEqual(401, response.status_code, response.content)


class ActiveSessionsTestcase(APITestCase):
    def setUp(self):
        self.client = APIClient()
        self.user = User.objects.create(
            oidc_id=str(uuid.uuid4()),
            recovery_email=f'{uuid.uuid4()}@example.com',
            username=f'{uuid.uuid4()}@example.org',
        )
        self.client.force_authenticate(self.user)
        session = self.client.session
        session['oidc_access_token'] = 'test-user-access-token'
        session.save()

    @patch('thunderbird_accounts.authentication.api._', return_value='Translated session error')
    def test_missing_session_id_returns_translated_validation_error(self, translate):
        response = self.client.post(reverse('api_sign_out_session'), data={}, format='json')

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json(), ['Translated session error'])
        translate.assert_called_once_with('session_id is required')

    @patch('thunderbird_accounts.authentication.api.KeycloakAccountClient')
    @patch('thunderbird_accounts.authentication.api.enrich_sessions_with_geoip')
    def test_get_active_sessions_uses_user_access_token(
        self,
        mock_enrich_sessions_with_geoip,
        mock_account_client: MagicMock,
    ):
        mock_account_client.return_value.get_active_sessions.return_value = [
            {
                'id': 'session-id',
                'last_access': 1710000000000,
                'ip_address': '203.0.113.10',
                'device_info': {'os': 'macOS', 'browser': 'Firefox'},
            }
        ]
        mock_enrich_sessions_with_geoip.return_value = [
            {
                'id': 'session-id',
                'last_access': 1710000000000,
                'ip_address': '203.0.113.10',
                'device_info': {'os': 'macOS', 'browser': 'Firefox'},
                'location': {'city': 'Mountain View', 'state': 'California', 'country_code': 'US'},
            }
        ]

        response = self.client.get(reverse('api_get_active_sessions'))

        self.assertEqual(response.status_code, 200)
        mock_account_client.return_value.get_active_sessions.assert_called_once_with('test-user-access-token')
        mock_enrich_sessions_with_geoip.assert_called_once_with(
            mock_account_client.return_value.get_active_sessions.return_value
        )
        self.assertEqual(response.json()[0]['id'], 'session-id')
        self.assertEqual(response.json()[0]['location']['city'], 'Mountain View')

    @patch('thunderbird_accounts.authentication.api.KeycloakAccountClient')
    @patch('thunderbird_accounts.authentication.api.enrich_sessions_with_geoip')
    def test_get_active_sessions_uses_access_token_session_id_instead_of_id_token(
        self,
        mock_enrich_sessions_with_geoip,
        mock_account_client: MagicMock,
    ):
        session = self.client.session
        session['oidc_id_token'] = 'test-id-token'
        session['oidc_access_token'] = jwt.encode({'sid': 'chrome-session-id'}, key='', algorithm='none')
        session.save()
        mock_account_client.return_value.get_active_sessions.return_value = [
            {
                'id': 'firefox-session-id',
                'last_access': 1710000000000,
                'ip_address': '203.0.113.10',
                'device_info': {'os': 'macOS', 'browser': 'Firefox'},
                'is_current': True,
            },
            {
                'id': 'chrome-session-id',
                'last_access': 1710000000100,
                'ip_address': '203.0.113.10',
                'device_info': {'os': 'macOS', 'browser': 'Chrome'},
                'is_current': True,
            },
        ]
        mock_enrich_sessions_with_geoip.side_effect = lambda sessions: sessions

        response = self.client.get(reverse('api_get_active_sessions'))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            {session['id']: session['is_current'] for session in response.json()},
            {
                'firefox-session-id': False,
                'chrome-session-id': True,
            },
        )

    @patch('thunderbird_accounts.authentication.api.KeycloakAccountClient')
    @patch('thunderbird_accounts.authentication.api.enrich_sessions_with_geoip')
    def test_get_active_sessions_marks_only_current_access_token_session(
        self,
        mock_enrich_sessions_with_geoip,
        mock_account_client: MagicMock,
    ):
        session = self.client.session
        session['oidc_access_token'] = jwt.encode({'sid': 'firefox-session-id'}, key='', algorithm='none')
        session.save()
        mock_account_client.return_value.get_active_sessions.return_value = [
            {
                'id': 'firefox-session-id',
                'last_access': 1710000000000,
                'ip_address': '203.0.113.10',
                'device_info': {'os': 'macOS', 'browser': 'Firefox'},
                'is_current': True,
            },
            {
                'id': 'chrome-session-id',
                'last_access': 1710000000100,
                'ip_address': '203.0.113.10',
                'device_info': {'os': 'macOS', 'browser': 'Chrome'},
                'is_current': True,
            },
        ]
        mock_enrich_sessions_with_geoip.side_effect = lambda sessions: sessions

        response = self.client.get(reverse('api_get_active_sessions'))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            {session['id']: session['is_current'] for session in response.json()},
            {
                'firefox-session-id': True,
                'chrome-session-id': False,
            },
        )

    @patch('thunderbird_accounts.authentication.api.KeycloakAccountClient')
    @patch('thunderbird_accounts.authentication.api.enrich_sessions_with_geoip')
    def test_get_active_sessions_clears_current_flags_without_session_id(
        self,
        mock_enrich_sessions_with_geoip,
        mock_account_client: MagicMock,
    ):
        mock_account_client.return_value.get_active_sessions.return_value = [
            {
                'id': 'firefox-session-id',
                'last_access': 1710000000000,
                'ip_address': '203.0.113.10',
                'device_info': {'os': 'macOS', 'browser': 'Firefox'},
                'is_current': True,
            },
            {
                'id': 'chrome-session-id',
                'last_access': 1710000000100,
                'ip_address': '203.0.113.10',
                'device_info': {'os': 'macOS', 'browser': 'Chrome'},
                'is_current': True,
            },
        ]
        mock_enrich_sessions_with_geoip.side_effect = lambda sessions: sessions

        response = self.client.get(reverse('api_get_active_sessions'))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            {session['id']: session['is_current'] for session in response.json()},
            {
                'firefox-session-id': False,
                'chrome-session-id': False,
            },
        )

    @patch('thunderbird_accounts.authentication.api.KeycloakAccountClient')
    def test_sign_out_session_keeps_django_session_when_signing_out_other_session(self, mock_account_client: MagicMock):
        access_token = jwt.encode({'sid': '1b3e5d7f-9c2e-4f4a-8b6c-0d2e4f6a8b9c'}, key='', algorithm='none')
        session = self.client.session
        session['oidc_access_token'] = access_token
        session.save()

        response = self.client.post(
            reverse('api_sign_out_session'),
            data={'session_id': '0a2f4c6e-8b1d-4e3f-9a5b-7c9d1e3f5a7b'},
            format='json',
        )

        self.assertEqual(response.status_code, 200)
        mock_account_client.return_value.sign_out_session.assert_called_once_with(
            access_token,
            '0a2f4c6e-8b1d-4e3f-9a5b-7c9d1e3f5a7b',
        )
        self.assertEqual(self.client.session['oidc_access_token'], access_token)

    @patch('thunderbird_accounts.authentication.api.KeycloakAccountClient')
    def test_sign_out_session_flushes_django_session_when_signing_out_current_session(
        self, mock_account_client: MagicMock
    ):
        access_token = jwt.encode({'sid': '0a2f4c6e-8b1d-4e3f-9a5b-7c9d1e3f5a7b'}, key='', algorithm='none')
        session = self.client.session
        session['oidc_access_token'] = access_token
        session.save()

        response = self.client.post(
            reverse('api_sign_out_session'),
            data={'session_id': '0a2f4c6e-8b1d-4e3f-9a5b-7c9d1e3f5a7b'},
            format='json',
        )

        self.assertEqual(response.status_code, 200)
        mock_account_client.return_value.sign_out_session.assert_called_once_with(
            access_token,
            '0a2f4c6e-8b1d-4e3f-9a5b-7c9d1e3f5a7b',
        )
        self.assertNotIn('oidc_access_token', self.client.session)

    @patch('thunderbird_accounts.authentication.api.KeycloakAccountClient')
    def test_sign_out_session_returns_generic_server_error(self, mock_account_client: MagicMock):
        error = RuntimeError('keycloak delete failed')
        mock_account_client.return_value.sign_out_session.side_effect = error

        response = self.client.post(
            reverse('api_sign_out_session'),
            data={'session_id': '0a2f4c6e-8b1d-4e3f-9a5b-7c9d1e3f5a7b'},
            format='json',
        )

        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.json(), {'detail': 'Internal server error'})


class ConnectedAppsTestcase(APITestCase):
    def setUp(self):
        self.client = APIClient()
        self.user = User.objects.create(
            oidc_id=str(uuid.uuid4()),
            recovery_email=f'{uuid.uuid4()}@example.com',
            username=f'{uuid.uuid4()}@example.org',
        )
        self.client.force_authenticate(self.user)
        session = self.client.session
        session['oidc_access_token'] = 'test-user-access-token'
        session.save()

    @patch('thunderbird_accounts.authentication.api.KeycloakAccountClient')
    @patch('thunderbird_accounts.authentication.api.enrich_sessions_with_geoip')
    def test_get_connected_apps_uses_user_access_token(
        self,
        mock_enrich_sessions_with_geoip,
        mock_account_client: MagicMock,
    ):
        connected_apps = [
            {
                'client_id': 'thunderbird-desktop',
                'app_name': 'Mozilla Thunderbird',
                'last_access': 1710000000000,
                'ip_address': '203.0.113.10',
            }
        ]
        mock_account_client.return_value.get_connected_apps.return_value = connected_apps
        mock_enrich_sessions_with_geoip.return_value = [
            {**connected_apps[0], 'location': {'city': 'Toronto', 'country_code': 'CA'}}
        ]

        response = self.client.get(reverse('api_get_connected_apps'))

        self.assertEqual(response.status_code, 200)
        mock_account_client.return_value.get_connected_apps.assert_called_once_with('test-user-access-token')
        mock_enrich_sessions_with_geoip.assert_called_once_with(connected_apps)
        self.assertEqual(response.json()[0]['app_name'], 'Mozilla Thunderbird')
        self.assertEqual(response.json()[0]['location']['city'], 'Toronto')

    @patch('thunderbird_accounts.authentication.api.KeycloakAccountClient')
    def test_revoke_connected_app_revokes_consent_and_signs_out_every_session_of_the_app(
        self, mock_account_client: MagicMock
    ):
        access_token = jwt.encode({'sid': '1b3e5d7f-9c2e-4f4a-8b6c-0d2e4f6a8b9c'}, key='', algorithm='none')
        session = self.client.session
        session['oidc_access_token'] = access_token
        session.save()
        keycloak = mock_account_client.return_value
        keycloak.get_connected_app_session_ids.return_value = ['d3PMV-Ad8LL-nbJui2sIBk0f', 'XzVNF7xptpVG9t0sM1BAP4wL']

        response = self.client.post(
            reverse('api_revoke_connected_app'),
            data={'client_id': 'thunderbird-desktop'},
            format='json',
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'success': True, 'signed_out_current_session': False})
        keycloak.get_connected_app_session_ids.assert_called_once_with(access_token, 'thunderbird-desktop')
        keycloak.revoke_client_consent.assert_called_once_with(access_token, 'thunderbird-desktop')
        self.assertEqual(
            keycloak.sign_out_session.call_args_list,
            [call(access_token, 'd3PMV-Ad8LL-nbJui2sIBk0f'), call(access_token, 'XzVNF7xptpVG9t0sM1BAP4wL')],
        )
        self.assertEqual(self.client.session['oidc_access_token'], access_token)

    @patch('thunderbird_accounts.authentication.api.KeycloakAccountClient')
    def test_revoke_connected_app_flushes_django_session_when_the_app_shares_the_current_session(
        self, mock_account_client: MagicMock
    ):
        access_token = jwt.encode({'sid': '0a2f4c6e-8b1d-4e3f-9a5b-7c9d1e3f5a7b'}, key='', algorithm='none')
        session = self.client.session
        session['oidc_access_token'] = access_token
        session.save()
        keycloak = mock_account_client.return_value
        keycloak.get_connected_app_session_ids.return_value = [
            '0a2f4c6e-8b1d-4e3f-9a5b-7c9d1e3f5a7b',
            'd3PMV-Ad8LL-nbJui2sIBk0f',
        ]

        response = self.client.post(
            reverse('api_revoke_connected_app'),
            data={'client_id': 'thunderbird-desktop'},
            format='json',
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'success': True, 'signed_out_current_session': True})
        # The current session is signed out last so the access token still works for the other calls.
        self.assertEqual(
            keycloak.sign_out_session.call_args_list,
            [
                call(access_token, 'd3PMV-Ad8LL-nbJui2sIBk0f'),
                call(access_token, '0a2f4c6e-8b1d-4e3f-9a5b-7c9d1e3f5a7b'),
            ],
        )
        self.assertNotIn('oidc_access_token', self.client.session)

    @patch('thunderbird_accounts.authentication.api.KeycloakAccountClient')
    def test_revoke_connected_app_skips_session_ids_outside_keycloak_alphabet(self, mock_account_client: MagicMock):
        keycloak = mock_account_client.return_value
        keycloak.get_connected_app_session_ids.return_value = [
            '../applications/other/consent',
            'd3PMV-Ad8LL-nbJui2sIBk0f',
        ]

        response = self.client.post(
            reverse('api_revoke_connected_app'),
            data={'client_id': 'thunderbird-desktop'},
            format='json',
        )

        self.assertEqual(response.status_code, 200)
        keycloak.sign_out_session.assert_called_once_with('test-user-access-token', 'd3PMV-Ad8LL-nbJui2sIBk0f')

    @patch('thunderbird_accounts.authentication.api.KeycloakAccountClient')
    def test_revoke_connected_app_returns_generic_server_error(self, mock_account_client: MagicMock):
        keycloak = mock_account_client.return_value
        keycloak.get_connected_app_session_ids.return_value = []
        keycloak.revoke_client_consent.side_effect = RuntimeError('keycloak revoke failed')

        response = self.client.post(
            reverse('api_revoke_connected_app'),
            data={'client_id': 'thunderbird-desktop'},
            format='json',
        )

        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.json(), {'detail': 'Internal server error'})

    @patch('thunderbird_accounts.authentication.api.KeycloakAccountClient')
    def test_revoke_connected_app_returns_not_found_when_keycloak_has_no_client(self, mock_account_client: MagicMock):
        error_response = requests.Response()
        error_response.status_code = 404
        keycloak = mock_account_client.return_value
        keycloak.get_connected_app_session_ids.return_value = []
        keycloak.revoke_client_consent.side_effect = requests.HTTPError(response=error_response)

        response = self.client.post(
            reverse('api_revoke_connected_app'),
            data={'client_id': 'thunderbird-desktop'},
            format='json',
        )

        self.assertEqual(response.status_code, 404)
        keycloak.sign_out_session.assert_not_called()
