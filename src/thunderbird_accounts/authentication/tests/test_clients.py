from unittest.mock import Mock, call, patch

import requests
from django.test import SimpleTestCase, TestCase, override_settings

from thunderbird_accounts.authentication.clients import KeycloakAccountClient, KeycloakClient, RequestMethods
from thunderbird_accounts.authentication.exceptions import ImportUserError, LogoutUserError, RoleMappingError
from thunderbird_accounts.authentication.utils import KeycloakRequiredAction
from thunderbird_accounts.core.tests.utils import build_keycloak_success_response

OIDC_ID = 'd0e5c511-c78e-48be-a9ff-b7d3d8562ce4'
ROLE = {'id': 'role-uuid', 'name': 'thundermail-access'}


class KeycloakClientLocaleTestCase(SimpleTestCase):
    @patch.object(KeycloakClient, 'request')
    def test_updates_only_the_locale_attribute(self, request):
        profile = {'username': 'user@example.com', 'email': 'recovery@example.net', 'firstName': 'Thunderbird'}
        user = {**profile, 'attributes': {'zoneinfo': ['UTC'], 'locale': ['de']}, 'enabled': True}
        request.return_value = build_keycloak_success_response(user)

        for locale, attributes in [('fr', {'zoneinfo': ['UTC'], 'locale': ['fr']}), (None, {'zoneinfo': ['UTC']})]:
            with self.subTest(locale=locale):
                KeycloakClient().set_user_locale(OIDC_ID, locale)

                request.assert_called_with(
                    f'users/{OIDC_ID}', RequestMethods.PUT, json_data={**profile, 'attributes': attributes}
                )


def _http_error(status_code: int) -> requests.HTTPError:
    response = requests.Response()
    response.status_code = status_code
    response._content = b'{"error":"boom"}'
    return requests.HTTPError(response=response)


@patch('thunderbird_accounts.authentication.clients.sentry_sdk.capture_exception')
@patch.object(KeycloakClient, 'request')
class KeycloakClientRealmRoleTestCase(SimpleTestCase):
    def test_get_realm_role_reads_role_by_url_encoded_name(self, mock_request, mock_capture):
        mock_request.return_value = build_keycloak_success_response(ROLE)

        self.assertEqual(KeycloakClient().get_realm_role('thundermail access/2'), ROLE)
        mock_request.assert_called_once_with('roles/thundermail%20access%2F2', RequestMethods.GET)
        mock_capture.assert_not_called()

    def test_get_realm_role_wraps_missing_role(self, mock_request, mock_capture):
        error = _http_error(404)
        mock_request.side_effect = error

        with self.assertRaises(RoleMappingError) as ctx:
            KeycloakClient().get_realm_role('thundermail-access')

        self.assertIs(ctx.exception.__cause__, error)
        self.assertEqual(ctx.exception.role_name, 'thundermail-access')
        self.assertIn('Error<404>', str(ctx.exception))
        mock_capture.assert_called_once_with(error)

    def test_grant_realm_role_posts_mapping_after_resolving_role(self, mock_request, mock_capture):
        mock_request.side_effect = [build_keycloak_success_response(ROLE), build_keycloak_success_response()]

        KeycloakClient().grant_realm_role(OIDC_ID, 'thundermail-access')

        mock_request.assert_any_call('roles/thundermail-access', RequestMethods.GET)
        mock_request.assert_called_with(
            f'users/{OIDC_ID}/role-mappings/realm',
            RequestMethods.POST,
            json_data=[{'id': 'role-uuid', 'name': 'thundermail-access'}],
        )

    def test_grant_realm_role_wraps_failure_with_user_and_cause(self, mock_request, mock_capture):
        error = requests.ConnectionError('keycloak unavailable')
        mock_request.side_effect = [build_keycloak_success_response(ROLE), error]

        with self.assertRaises(RoleMappingError) as ctx:
            KeycloakClient().grant_realm_role(OIDC_ID, 'thundermail-access')

        self.assertIs(ctx.exception.__cause__, error)
        self.assertEqual(ctx.exception.oidc_id, OIDC_ID)
        self.assertIn('No response!', str(ctx.exception))
        mock_capture.assert_called_once_with(error)

    def test_get_realm_role_member_ids_pages_until_a_short_page(self, mock_request, mock_capture):
        mock_request.side_effect = [
            build_keycloak_success_response([{'id': 'a'}, {'id': 'b'}]),
            build_keycloak_success_response([{'id': 'c'}]),
        ]

        members = KeycloakClient().get_realm_role_member_ids('thundermail-access', page_size=2)

        self.assertEqual(members, {'a', 'b', 'c'})
        self.assertEqual([call.kwargs['params']['first'] for call in mock_request.call_args_list], [0, 2])
        mock_request.assert_called_with(
            'roles/thundermail-access/users',
            RequestMethods.GET,
            params={'first': 2, 'max': 2, 'briefRepresentation': 'true'},
        )

    def test_get_client_default_scope_names(self, mock_request, mock_capture):
        mock_request.side_effect = [
            build_keycloak_success_response([{'id': 'client-uuid', 'clientId': 'tb-accounts'}]),
            build_keycloak_success_response([{'name': 'profile'}, {'name': 'pre-provisioning-login'}]),
            build_keycloak_success_response([]),
        ]
        client = KeycloakClient()

        self.assertEqual(client.get_client_default_scope_names('tb-accounts'), ['profile', 'pre-provisioning-login'])
        mock_request.assert_any_call('clients/client-uuid/default-client-scopes', RequestMethods.GET)
        self.assertIsNone(client.get_client_default_scope_names('missing'))


@patch('thunderbird_accounts.authentication.clients.requests.request')
@patch.object(KeycloakClient, '_get_access_token', side_effect=['token-1', 'token-2'])
class KeycloakClientTokenRefreshTestCase(SimpleTestCase):
    """An expired cached admin token is refreshed once and the request replayed."""

    def _response(self, status_code: int) -> requests.Response:
        response = requests.Response()
        response.status_code = status_code
        response._content = b'{}'
        return response

    def test_replays_once_after_401_on_a_cached_token(self, mock_get_token, mock_request):
        mock_request.side_effect = [self._response(200), self._response(401), self._response(200)]
        client = KeycloakClient()

        client.request('roles/x')
        client.request('roles/x')

        self.assertEqual(mock_get_token.call_count, 2)
        self.assertEqual(mock_request.call_count, 3)
        self.assertEqual(mock_request.call_args.kwargs['headers']['Authorization'], 'Bearer token-2')

    def test_does_not_replay_when_the_fresh_token_is_rejected(self, mock_get_token, mock_request):
        mock_request.side_effect = [self._response(401)]

        with self.assertRaises(requests.HTTPError):
            KeycloakClient().request('roles/x')

        self.assertEqual(mock_get_token.call_count, 1)
        self.assertEqual(mock_request.call_count, 1)


class KeycloakAccountClientTestCase(TestCase):
    USER_TOKEN = 'user-access-token'

    def test_get_active_sessions_uses_online_sessions_with_device_details(self):
        client = KeycloakAccountClient()

        with patch.object(client, 'request') as mock_request:
            sessions_response = Mock()
            sessions_response.json.return_value = [
                {
                    'id': 'session-id',
                    'ipAddress': '203.0.113.11',
                    'started': 1710000000,
                    'lastAccess': 1710000100,
                    'browser': 'Firefox',
                    'current': True,
                    'clients': [{'clientId': 'thunderbird-desktop', 'clientName': 'Thunderbird'}],
                }
            ]
            devices_response = Mock()
            devices_response.json.return_value = [
                {
                    'id': 'device-id',
                    'ipAddress': '203.0.113.10',
                    'lastAccess': 1710000000,
                    'os': 'macOS',
                    'osVersion': '14.5',
                    'device': 'Mac',
                    'mobile': False,
                    'current': True,
                    'sessions': [
                        {
                            'id': 'session-id',
                            'ipAddress': '203.0.113.11',
                            'lastAccess': 1710000100,
                            'current': True,
                            'clients': {'thunderbird-desktop': 'Thunderbird'},
                        }
                    ],
                }
            ]
            mock_request.side_effect = [sessions_response, devices_response]
            result = client.get_active_sessions(self.USER_TOKEN)

        self.assertEqual(
            mock_request.call_args_list,
            [
                call('account/sessions', self.USER_TOKEN, RequestMethods.GET),
                call('account/sessions/devices', self.USER_TOKEN, RequestMethods.GET),
            ],
        )
        self.assertEqual(
            result,
            [
                {
                    'id': 'session-id',
                    'access_given': 1710000000000,
                    'last_access': 1710000100000,
                    'ip_address': '203.0.113.11',
                    'device_info': {
                        'device': 'Mac',
                        'os': 'macOS',
                        'os_version': '14.5',
                        'browser': 'Firefox',
                        'app': 'Thunderbird',
                        'is_mobile': False,
                    },
                    'is_current': True,
                }
            ],
        )

    def test_get_active_sessions_excludes_offline_sessions_and_duplicate_device_entries(self):
        client = KeycloakAccountClient()

        with patch.object(client, 'request') as mock_request:
            sessions_response = Mock()
            sessions_response.json.return_value = [
                {
                    'id': 'online-session-id',
                    'ipAddress': '203.0.113.10',
                    'lastAccess': 1710000200,
                    'browser': 'Firefox',
                    'clients': [{'clientId': 'tb-accounts', 'clientName': 'Thunderbird Accounts'}],
                }
            ]
            devices_response = Mock()
            devices_response.json.return_value = [
                {
                    'os': 'Linux',
                    'osVersion': '6.8',
                    'device': 'Other',
                    'mobile': False,
                    'sessions': [
                        {'id': 'online-session-id', 'lastAccess': 1710000100},
                        {'id': 'online-session-id', 'lastAccess': 1710000150},
                        {
                            'id': 'offline-session-id',
                            'lastAccess': 1710000300,
                            'clients': [{'clientId': 'thunderbird-desktop', 'clientName': 'Thunderbird'}],
                        },
                    ],
                }
            ]
            mock_request.side_effect = [sessions_response, devices_response]

            result = client.get_active_sessions(self.USER_TOKEN)

        self.assertEqual([session['id'] for session in result], ['online-session-id'])
        self.assertEqual(result[0]['last_access'], 1710000200000)
        self.assertEqual(result[0]['device_info']['app'], 'Thunderbird Accounts')

    def test_get_connected_apps_returns_one_entry_per_app_from_its_most_recent_session(self):
        client = KeycloakAccountClient()

        with patch.object(client, 'request') as mock_request:
            applications_response = Mock()
            applications_response.json.return_value = [
                {
                    'clientId': 'thunderbird-desktop',
                    'clientName': 'Mozilla Thunderbird',
                    'offlineAccess': True,
                    'consent': {'createdDate': 1700000000000},
                },
                {'clientId': 'tb-accounts', 'clientName': 'Thunderbird Accounts', 'offlineAccess': False},
            ]
            devices_response = Mock()
            devices_response.json.return_value = [
                {
                    'id': 'home-device',
                    'ipAddress': '203.0.113.10',
                    'lastAccess': 1710000000,
                    'sessions': [
                        {
                            'id': 'home-session',
                            'started': 1710000000,
                            'clients': {'thunderbird-desktop': 'Thunderbird'},
                        }
                    ],
                },
                {
                    'id': 'work-device',
                    'sessions': [
                        {
                            'id': 'work-session',
                            'ipAddress': '203.0.113.11',
                            'started': 1710000050,
                            'lastAccess': 1710000100,
                            'clients': [
                                {'clientId': 'thunderbird-desktop', 'clientName': 'Thunderbird'},
                                {'clientId': 'tb-accounts', 'clientName': 'Thunderbird Accounts'},
                            ],
                        }
                    ],
                },
            ]
            mock_request.side_effect = [applications_response, devices_response]

            result = client.get_connected_apps(self.USER_TOKEN)

        self.assertEqual(
            mock_request.call_args_list,
            [
                call('account/applications', self.USER_TOKEN, RequestMethods.GET),
                call('account/sessions/devices', self.USER_TOKEN, RequestMethods.GET),
            ],
        )
        self.assertEqual(
            result,
            [
                {
                    'client_id': 'thunderbird-desktop',
                    'app_name': 'Mozilla Thunderbird',
                    'access_given': 1710000050000,
                    'ip_address': '203.0.113.11',
                    'last_access': 1710000100000,
                },
            ],
        )

    def test_get_connected_apps_falls_back_to_consent_date_without_a_session_start(self):
        client = KeycloakAccountClient()

        with patch.object(client, 'request') as mock_request:
            applications_response = Mock()
            applications_response.json.return_value = [
                {
                    'clientId': 'desktop',
                    'clientName': 'Thunderbird',
                    'offlineAccess': True,
                    'consent': {'createdDate': 1700000000000},
                },
            ]
            devices_response = Mock()
            devices_response.json.return_value = [
                {
                    'id': 'device',
                    'sessions': [{'id': 'session', 'lastAccess': 1710000100, 'clients': {'desktop': 'Thunderbird'}}],
                },
            ]
            mock_request.side_effect = [applications_response, devices_response]

            result = client.get_connected_apps(self.USER_TOKEN)

        self.assertEqual(result[0]['access_given'], 1700000000000)
        self.assertEqual(result[0]['last_access'], 1710000100000)

    def test_get_connected_app_session_ids_lists_every_session_holding_the_client(self):
        client = KeycloakAccountClient()

        with patch.object(client, 'request') as mock_request:
            devices_response = Mock()
            devices_response.json.return_value = [
                {
                    'id': 'home-device',
                    'sessions': [{'id': 'home-session', 'clients': {'thunderbird-desktop': 'Thunderbird'}}],
                },
                {
                    'id': 'work-device',
                    'sessions': [
                        {
                            'id': 'work-session',
                            'clients': [
                                {'clientId': 'thunderbird-desktop', 'clientName': 'Thunderbird'},
                                {'clientId': 'tb-accounts', 'clientName': 'Thunderbird Accounts'},
                            ],
                        },
                        {'id': 'work-session', 'clients': {'thunderbird-desktop': 'Thunderbird'}},
                        {'id': 'browser-session', 'clients': {'tb-accounts': 'Thunderbird Accounts'}},
                    ],
                },
            ]
            mock_request.return_value = devices_response

            result = client.get_connected_app_session_ids(self.USER_TOKEN, 'thunderbird-desktop')

        mock_request.assert_called_once_with('account/sessions/devices', self.USER_TOKEN, RequestMethods.GET)
        self.assertEqual(result, ['home-session', 'work-session'])

    def test_get_connected_apps_keeps_offline_app_without_device_metadata(self):
        client = KeycloakAccountClient()

        with patch.object(client, 'request') as mock_request:
            applications_response = Mock()
            applications_response.json.return_value = [
                {'clientId': 'one-password', 'clientName': '1Password', 'offlineAccess': True}
            ]
            devices_response = Mock()
            devices_response.json.return_value = []
            mock_request.side_effect = [applications_response, devices_response]

            result = client.get_connected_apps(self.USER_TOKEN)

        self.assertEqual(
            result,
            [{'client_id': 'one-password', 'app_name': '1Password', 'access_given': None}],
        )

    def test_revoke_client_consent_deletes_client_consent(self):
        client = KeycloakAccountClient()

        with patch.object(client, 'request') as mock_request:
            result = client.revoke_client_consent(self.USER_TOKEN, 'desktop/client')

        endpoint, user_token, method = mock_request.call_args.args[:3]
        self.assertEqual(endpoint, 'account/applications/desktop%2Fclient/consent')
        self.assertEqual(user_token, self.USER_TOKEN)
        self.assertEqual(method, RequestMethods.DELETE)
        self.assertEqual(result, {'success': True})

    def test_sign_out_session_deletes_account_session(self):
        client = KeycloakAccountClient()

        with patch.object(client, 'request') as mock_request:
            result = client.sign_out_session(self.USER_TOKEN, 'session/id')

        endpoint, user_token, method = mock_request.call_args.args[:3]
        self.assertEqual(endpoint, 'account/sessions/session%2Fid')
        self.assertEqual(user_token, self.USER_TOKEN)
        self.assertEqual(method, RequestMethods.DELETE)
        self.assertEqual(result, {'success': True})


@override_settings(
    KEYCLOAK_API_ENDPOINT='https://auth.example.org/admin/realms/test/',
    ALLOWED_EMAIL_DOMAINS=['example.org'],
    PUBLIC_BASE_URL='https://accounts.example.org/',
    OIDC_RP_CLIENT_ID='accounts',
)
@patch('thunderbird_accounts.authentication.clients.requests.request')
class KeycloakEmailTestCase(SimpleTestCase):
    def test_only_verification_email_uses_the_signup_language(self, request):
        client = KeycloakClient()
        client.access_token = 'token'
        request.return_value = build_keycloak_success_response(return_headers={'Location': f'/users/{OIDC_ID}'})
        client.import_user(
            'user@example.org',
            'backup@example.com',
            timezone='UTC',
            verified_email=False,
            send_action_email=KeycloakRequiredAction.VERIFY_EMAIL,
            email_language='ja',
        )

        create, verify = request.call_args_list
        self.assertEqual(create.kwargs['json']['attributes'], {'zoneinfo': 'UTC'})
        self.assertNotIn('Accept-Language', create.kwargs['headers'])
        self.assertEqual(verify.kwargs['method'], 'put')
        self.assertTrue(verify.kwargs['url'].endswith(f'/users/{OIDC_ID}/send-verify-email'))
        self.assertEqual(verify.kwargs['headers']['Accept-Language'], 'ja')
        self.assertIsNone(verify.kwargs['data'])
        self.assertEqual(
            verify.kwargs['params'],
            {
                'lifespan': 259200,
                'client_id': 'accounts',
                'redirect_uri': 'https://accounts.example.org/login/',
            },
        )

    def test_password_reset_still_uses_execute_actions(self, request):
        client = KeycloakClient()
        client.access_token = 'token'
        request.return_value = build_keycloak_success_response(return_headers={'Location': f'/users/{OIDC_ID}'})
        client.import_user(
            'user@example.org',
            'backup@example.com',
            timezone='UTC',
            send_action_email=KeycloakRequiredAction.UPDATE_PASSWORD,
        )

        reset = request.call_args.kwargs
        self.assertTrue(reset['url'].endswith(f'/users/{OIDC_ID}/execute-actions-email'))
        self.assertEqual(reset['data'], '["UPDATE_PASSWORD"]')
        self.assertNotIn('Accept-Language', reset['headers'])


@patch.object(KeycloakClient, 'request')
@override_settings(ALLOWED_EMAIL_DOMAINS=['example.org'])
class KeycloakClientImportUserTestCase(SimpleTestCase):
    def test_import_does_not_set_a_locale(self, mock_request):
        mock_request.return_value = build_keycloak_success_response(return_headers={'Location': f'/users/{OIDC_ID}'})

        oidc_id = KeycloakClient().import_user('user@example.org', 'backup@example.com', timezone='UTC')

        self.assertEqual(oidc_id, OIDC_ID)
        self.assertEqual(mock_request.call_args.kwargs['json_data']['attributes'], {'zoneinfo': 'UTC'})

    def test_password_policy_rejection_is_parsed(self, mock_request):
        response = requests.Response()
        response.status_code = 400
        response._content = (
            b'{"error":"invalidPasswordMinLengthMessage","error_description":"Invalid password: minimum length 12."}'
        )
        mock_request.side_effect = requests.HTTPError(response=response)

        with self.assertRaises(ImportUserError) as ctx:
            KeycloakClient().import_user('user@example.org', 'backup@example.com', password='short', timezone='UTC')

        self.assertTrue(ctx.exception.is_password_policy_error)
        self.assertEqual(ctx.exception.error_code, 'invalidPasswordMinLengthMessage')
        self.assertEqual(ctx.exception.error_desc, 'Invalid password: minimum length 12.')


@patch.object(KeycloakClient, 'request')
class KeycloakClientUpdateUserTestCase(SimpleTestCase):
    def test_unrelated_update_preserves_the_locale_attribute(self, mock_request):
        for attributes in ({}, {'locale': ['de']}):
            with self.subTest(attributes=attributes):
                mock_request.return_value = build_keycloak_success_response({'attributes': attributes})

                KeycloakClient().update_user(OIDC_ID, enabled=False, timezone='UTC')

                self.assertEqual(
                    mock_request.call_args.kwargs['json_data']['attributes'], {**attributes, 'zoneinfo': 'UTC'}
                )

    def test_explicit_english_locale_updates_the_preference(self, mock_request):
        mock_request.return_value = build_keycloak_success_response({'attributes': {'locale': ['de']}})

        KeycloakClient().update_user(OIDC_ID, locale='en')

        self.assertEqual(mock_request.call_args.kwargs['json_data']['attributes'], {'locale': 'en'})


@patch('thunderbird_accounts.authentication.clients.sentry_sdk.capture_exception')
@patch.object(KeycloakClient, 'request')
class KeycloakClientLogoutUserTestCase(SimpleTestCase):
    def test_logout_user_posts_to_the_admin_logout_endpoint(self, mock_request, mock_capture):
        mock_request.return_value = build_keycloak_success_response()

        self.assertTrue(KeycloakClient().logout_user(OIDC_ID))
        mock_request.assert_called_once_with(f'users/{OIDC_ID}/logout', RequestMethods.POST)
        mock_capture.assert_not_called()

    def test_logout_user_wraps_failures(self, mock_request, mock_capture):
        error = _http_error(404)
        mock_request.side_effect = error

        with self.assertRaises(LogoutUserError) as ctx:
            KeycloakClient().logout_user(OIDC_ID)

        self.assertEqual(ctx.exception.oidc_id, OIDC_ID)
        self.assertIn('Error<404>', str(ctx.exception))
        mock_capture.assert_called_once_with(error)
