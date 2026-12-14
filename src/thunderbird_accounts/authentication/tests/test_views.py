from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import SESSION_KEY
from django.contrib.auth.models import Permission
from django.contrib.messages import get_messages
from django.test import Client as RequestClient, TestCase
from django.urls import reverse
from django.utils.crypto import get_random_string

from thunderbird_accounts.authentication.middleware import ACCOUNT_LOCALE_SESSION_KEY
from thunderbird_accounts.authentication.models import AllowListEntry, User
from thunderbird_accounts.core.tests.utils import oidc_force_login


class RecoverableOIDCAuthenticationCallbackViewTestCase(TestCase):
    @patch('mozilla_django_oidc.views.auth.authenticate')
    def test_language_sync_callback_keeps_the_session(self, authenticate_mock):
        user = User.objects.create(username='locale@example.com', oidc_id='user-oidc-id')
        oidc_force_login(self.client, user)
        session = self.client.session
        session[ACCOUNT_LOCALE_SESSION_KEY] = None
        session.save()

        # Both successful and failed cookie sync responses carry browser-only fragments.
        response = self.client.get(reverse('oidc_authentication_callback'))

        self.assertRedirects(response, '/', fetch_redirect_response=False)
        self.assertEqual(self.client.session[SESSION_KEY], str(user.pk))
        self.assertIsNone(self.client.session[ACCOUNT_LOCALE_SESSION_KEY])
        authenticate_mock.assert_not_called()

    @patch('mozilla_django_oidc.views.auth.authenticate')
    def test_success_replaces_callback_history_with_destination(self, authenticate_mock):
        user = User.objects.create(
            username='user@example.com',
            email='user@example.com',
            oidc_id='user-oidc-id',
        )
        oidc_force_login(self.client, user)
        authenticate_mock.return_value = user

        session = self.client.session
        session['oidc_states'] = {
            'expected-state': {
                'nonce': 'expected-nonce',
                'code_verifier': None,
                'added_on': 0,
            }
        }
        session['oidc_login_next'] = '/mail'
        session.save()

        response = self.client.get(
            reverse('oidc_authentication_callback'),
            {'code': 'unused-code', 'state': 'expected-state'},
        )

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'authentication/oidc_callback_success.html')
        self.assertEqual(response.context['redirect_url'], '/mail')
        self.assertContains(response, 'window.location.replace(redirectUrl)')
        self.assertIn('no-store', response.headers['Cache-Control'])
        self.assertEqual(response.headers['Referrer-Policy'], 'no-referrer')

    @patch('mozilla_django_oidc.views.auth.authenticate')
    def test_inactive_user_login_failure_shows_inactive_message(self, authenticate_mock):
        user = User.objects.create(
            username='inactive@example.com',
            email='inactive@example.com',
            oidc_id='inactive-oidc-id',
            is_active=False,
        )
        authenticate_mock.return_value = user

        session = self.client.session
        session['oidc_states'] = {
            'expected-state': {
                'nonce': 'expected-nonce',
                'code_verifier': None,
                'added_on': 0,
            }
        }
        session.save()

        response = self.client.get(
            reverse('oidc_authentication_callback'),
            {'code': 'unused-code', 'state': 'expected-state'},
        )

        self.assertRedirects(response, '/', fetch_redirect_response=False)
        messages = [str(m) for m in get_messages(response.wsgi_request)]
        self.assertIn(
            'Your account is currently inactive. If you have questions, would like to access your account, '
            'or would like to reactivate, please contact support.',
            messages,
        )

    def test_unknown_state_starts_a_fresh_login_flow(self):
        session = self.client.session
        session['oidc_states'] = {
            'expected-state': {
                'nonce': 'expected-nonce',
                'code_verifier': None,
                'added_on': 0,
            }
        }
        session.save()

        with self.assertLogs('thunderbird_accounts.authentication.views', level='WARNING') as logs:
            response = self.client.get(
                reverse('oidc_authentication_callback'),
                {'code': 'unused-code', 'state': 'unknown-state'},
            )

        self.assertRedirects(response, reverse(settings.LOGIN_URL), fetch_redirect_response=False)
        self.assertIn('starting a fresh login flow', logs.output[0])
        self.assertNotIn('unknown-state', logs.output[0])
        self.assertEqual(list(get_messages(response.wsgi_request)), [])


class BulkImportAllowListTestCase(TestCase):
    _DISCOUNT_ID_CHARS = 'abcdefghijklmnopqrstuvwxyz0123456789'

    def setUp(self):
        self.client = RequestClient()
        self.user = User.objects.create(
            username='admin@example.com',
            email='admin@example.com',
            oidc_id='admin-oidc-id',
            is_staff=True,
        )
        permission = Permission.objects.get(codename='add_allowlistentry')
        self.user.user_permissions.add(permission)
        oidc_force_login(self.client, self.user)

    def _make_discount_id(self):
        return f'dsc_{get_random_string(26, allowed_chars=self._DISCOUNT_ID_CHARS)}'

    def test_bulk_import_sets_row_discount_ids_for_new_entries(self):
        discount_id = self._make_discount_id()
        discount_id_2 = self._make_discount_id()

        response = self.client.post(
            reverse('allow_list_entry_import_submit'),
            {
                'bulk-entry': f'hello@example.com,{discount_id}\nhello2@example.com,{discount_id_2}',
            },
            follow=False,
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(AllowListEntry.objects.count(), 2)
        self.assertEqual(
            AllowListEntry.objects.get(email='hello@example.com').discount_id,
            discount_id,
        )
        self.assertEqual(
            AllowListEntry.objects.get(email='hello2@example.com').discount_id,
            discount_id_2,
        )

    def test_bulk_import_allows_rows_without_discount_ids(self):
        response = self.client.post(
            reverse('allow_list_entry_import_submit'),
            {
                'bulk-entry': 'hello@example.com\nhello2@example.com,',
            },
            follow=False,
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(AllowListEntry.objects.count(), 2)
        self.assertIsNone(AllowListEntry.objects.get(email='hello@example.com').discount_id)
        self.assertIsNone(AllowListEntry.objects.get(email='hello2@example.com').discount_id)

    def test_bulk_import_rejects_discount_ids_without_dsc_prefix(self):
        response = self.client.post(
            reverse('allow_list_entry_import_submit'),
            {
                'bulk-entry': 'hello@example.com,coupon_123',
            },
            follow=False,
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(AllowListEntry.objects.count(), 0)
        messages = [str(message) for message in get_messages(response.wsgi_request)]
        self.assertTrue(
            any(
                message.startswith('coupon_123 is not a valid discount id. Use the full Paddle id')
                for message in messages
            )
        )

    def test_bulk_import_rejects_short_dsc_discount_ids(self):
        response = self.client.post(
            reverse('allow_list_entry_import_submit'),
            {
                'bulk-entry': 'hello@example.com,dsc_123',
            },
            follow=False,
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(AllowListEntry.objects.count(), 0)
        messages = [str(message) for message in get_messages(response.wsgi_request)]
        self.assertTrue(
            any(
                message.startswith('dsc_123 is not a valid discount id. Use the full Paddle id') for message in messages
            )
        )
