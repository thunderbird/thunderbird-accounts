import enum
import json
import datetime
import logging
from typing import Optional, TypedDict
from urllib.parse import quote, urljoin

import requests
import sentry_sdk
from django.urls import reverse
from requests import JSONDecodeError
from requests.exceptions import RequestException

from django.conf import settings
from thunderbird_accounts.authentication.exceptions import (
    InvalidDomainError,
    ImportUserError,
    MfaCredentialError,
    MfaSessionExpiredError,
    MfaStepUpRequiredError,
    RoleMappingError,
    SendExecuteActionsEmailError,
    UpdateUserError,
    DeleteUserError,
    LogoutUserError,
    UpdateUserPlanInfoError,
    GetUserError,
)
from thunderbird_accounts.authentication.mfa import (
    KEYCLOAK_OTP_CREDENTIAL_TYPE,
    KEYCLOAK_RECOVERY_CODES_CREDENTIAL_TYPE,
    MFA_REST_ERROR_STEP_UP_REQUIRED,
)
from thunderbird_accounts.authentication.models import User
from thunderbird_accounts.authentication.utils import KeycloakRequiredAction
from thunderbird_accounts.mail.utils import is_allowed_domain
from thunderbird_accounts.core.types import GeoIPSession
from thunderbird_accounts.core.utils import get_absolute_url


class RequestMethods(enum.StrEnum):
    GET = 'get'
    POST = 'post'
    HEAD = 'head'
    OPTIONS = 'options'
    PUT = 'put'
    PATCH = 'patch'
    DELETE = 'delete'


class TotpSetupResponse(TypedDict, total=False):
    secret: str
    encodedSecret: str
    otpAuthUri: str
    digits: int
    period: int
    algorithm: str


class RecoveryCodesResponse(TypedDict, total=False):
    codes: list[str]
    total: int
    remaining: int


class ActiveSessionResponse(GeoIPSession, total=False):
    id: str
    access_given: int
    last_access: int
    device_info: dict


class ConnectedAppResponse(GeoIPSession, total=False):
    client_id: str
    app_name: str
    access_given: int | None
    last_access: int | None


class KeycloakClient:
    access_token: Optional[str] = None

    def __init__(self):
        self.client_id = settings.KEYCLOAK_ADMIN_CLIENT_ID
        self.client_secret = settings.KEYCLOAK_ADMIN_CLIENT_SECRET
        self.access_token = None

    def _get_access_token(self):
        response = requests.post(
            settings.KEYCLOAK_ADMIN_TOKEN_ENDPOINT,
            data={
                'client_id': self.client_id,
                'client_secret': self.client_secret,
                'grant_type': 'client_credentials',
            },
        )
        response.raise_for_status()
        data = response.json()
        return data['access_token']

    def request(
        self,
        endpoint: str,
        method: RequestMethods = RequestMethods.GET,
        json_data: Optional[dict] = None,
        data: Optional[dict | list | str] = None,
        params: Optional[dict] = None,
        content_type: str = 'application/json',
        accept_language: str | None = None,
    ) -> requests.Response:
        """Handles authenticated requests to the keycloak api
        Endpoint should not have a leading slash to prevent urljoin from trimming the admin API base URL.
        :raises RequestException: On non-200 responses. You can access the response object from the exception."""
        token_was_cached = bool(self.access_token)
        if not token_was_cached:
            self.access_token = self._get_access_token()

        # TODO: Consider raising a value error instead of fixing
        if endpoint[0] == '/':
            endpoint = endpoint[1:]

        url = urljoin(settings.KEYCLOAK_API_ENDPOINT, endpoint)

        def send():
            headers = {
                'Accept': 'application/json',
                'Content-Type': content_type,
                'Authorization': f'Bearer {self.access_token}',
            }
            if accept_language:
                headers['Accept-Language'] = accept_language
            return requests.request(
                method=method.value,
                url=url,
                params=params,
                json=json_data,
                data=data,
                headers=headers,
            )

        response = send()

        # The service-account token is cached for the client's lifetime and outlives its
        # expiry during long-running commands; re-authenticate once and replay the request.
        if response.status_code == 401 and token_was_cached:
            self.access_token = self._get_access_token()
            response = send()

        response.raise_for_status()
        return response

    def get_security_credentials(self, oidc_id):
        endpoint = f'users/{oidc_id}/credentials'
        response = self.request(endpoint, RequestMethods.GET)
        return response.json()

    def get_totp_credentials(self, oidc_id: str) -> list[dict]:
        return [
            credential
            for credential in self.get_security_credentials(oidc_id)
            if credential.get('type') == KEYCLOAK_OTP_CREDENTIAL_TYPE
        ]

    def delete_credential(self, oidc_id: str, credential_id: str) -> bool:
        self.request(f'users/{oidc_id}/credentials/{credential_id}', RequestMethods.DELETE)
        return True

    def get_recovery_codes_credentials(self, oidc_id: str) -> list[dict]:
        return [
            credential
            for credential in self.get_security_credentials(oidc_id)
            if credential.get('type') == KEYCLOAK_RECOVERY_CODES_CREDENTIAL_TYPE
        ]

    def _shared_clean(self, username):
        if '@' not in username:
            raise ValueError('Username needs to be the Stalwart/Keycloak login email.')
        if not is_allowed_domain(username):
            raise InvalidDomainError(username)

    def get_user(self, oidc_id: str):
        try:
            response = self.request(
                f'users/{oidc_id}',
                RequestMethods.GET,
            )
            response.raise_for_status()
        except RequestException as exc:
            sentry_sdk.capture_exception(exc)
            if exc.response is not None:
                raise GetUserError(
                    oidc_id=oidc_id, error=f'Error<{exc.response.status_code}>: {exc.response.content.decode()}'
                )

            raise GetUserError(oidc_id=oidc_id, error=f'Error<{exc}>: No response!')
        return response

    def delete_user(self, oidc_id: str):
        """Updates a user on keycloak with the give attributes.

        :raises DeleteUserError: If there was an error during the keycloak user delete api request"""
        try:
            self.request(f'users/{oidc_id}', RequestMethods.DELETE)
        except RequestException as exc:
            sentry_sdk.capture_exception(exc)
            raise DeleteUserError(
                oidc_id=oidc_id, error=f'Error<{exc.response.status_code}>: {exc.response.content.decode()}'
            )

        return True

    def logout_user(self, oidc_id: str):
        """Sign the user out of every Keycloak session; also sets the user's not-before so tokens issued earlier
        (including offline tokens) stop validating.

        :raises LogoutUserError: If there was an error during the keycloak logout api request"""
        try:
            self.request(f'users/{oidc_id}/logout', RequestMethods.POST)
        except RequestException as exc:
            sentry_sdk.capture_exception(exc)
            if exc.response is not None:
                raise LogoutUserError(
                    oidc_id=oidc_id, error=f'Error<{exc.response.status_code}>: {exc.response.content.decode()}'
                )
            raise LogoutUserError(oidc_id=oidc_id, error=f'Error<{exc}>: No response!')

        return True

    def _role_request(
        self,
        endpoint: str,
        method: RequestMethods,
        role_name: str,
        oidc_id: Optional[str] = None,
        **kwargs,
    ) -> requests.Response:
        """Admin API request whose failure is reported as a RoleMappingError (cause preserved).

        :raises RoleMappingError: If the request fails."""
        try:
            return self.request(endpoint, method, **kwargs)
        except RequestException as exc:
            sentry_sdk.capture_exception(exc)
            if exc.response is not None:
                error = f'Error<{exc.response.status_code}>: {exc.response.content.decode()}'
            else:
                error = f'Error<{exc}>: No response!'
            logging.warning(f'[KeycloakClient] {method.value.upper()} {endpoint} for role {role_name} failed: {error}')
            raise RoleMappingError(error=error, role_name=role_name, oidc_id=oidc_id) from exc

    def get_realm_role(self, role_name: str) -> dict:
        """Return the realm role representation; 404 raises RoleMappingError."""
        return self._role_request(f'roles/{quote(role_name, safe="")}', RequestMethods.GET, role_name).json()

    def get_realm_role_member_ids(self, role_name: str, page_size: int = 100) -> set[str]:
        """Return the ids of every user the realm role is mapped onto directly."""
        member_ids: set[str] = set()
        first = 0
        while True:
            page = self._role_request(
                f'roles/{quote(role_name, safe="")}/users',
                RequestMethods.GET,
                role_name,
                params={'first': first, 'max': page_size, 'briefRepresentation': 'true'},
            ).json()
            member_ids.update(user['id'] for user in page)
            if len(page) < page_size:
                return member_ids
            first += page_size

    def grant_realm_role(self, oidc_id: str, role_name: str, role: Optional[dict] = None) -> None:
        """Map the realm role onto the user; repeating an existing mapping is a no-op in Keycloak.
        ``role`` (from get_realm_role) skips the lookup when granting in bulk."""
        role = role or self.get_realm_role(role_name)
        self._role_request(
            f'users/{oidc_id}/role-mappings/realm',
            RequestMethods.POST,
            role_name,
            oidc_id,
            json_data=[{'id': role['id'], 'name': role['name']}],
        )

    def get_client_default_scope_names(self, client_id: str) -> Optional[list[str]]:
        """Return the default client scope names of the client with this ``clientId``, or None
        when no such client exists.

        :raises RequestException: If a lookup fails."""
        clients = self.request('clients', RequestMethods.GET, params={'clientId': client_id}).json()
        if not clients:
            return None
        scopes = self.request(f'clients/{clients[0]["id"]}/default-client-scopes', RequestMethods.GET).json()
        return [scope['name'] for scope in scopes]

    def update_user_plan_info(
        self,
        oidc_id: str,
        is_subscribed: bool,
        mail_address_count: Optional[int] = None,
        mail_domain_count: Optional[int] = None,
        mail_storage_bytes: Optional[int] = None,
        send_storage_bytes: Optional[int] = None,
    ):
        """Updates a user on keycloak with the give attributes.

        :raises User.DoesNotExist: If the oidc_id is not connected to a user
        :raises User.MultipleObjectsReturned: If multiple users have the same oidc_id (this is bad for many reasons!)
        :raises GetUserError: If there was an error during the keycloak user get api request
        :raises UpdateUserPlanInfoError: If there was an error during the keycloak user update api request"""
        User.objects.get(oidc_id=oidc_id)
        user_data = self.get_user(oidc_id=oidc_id)

        update_data = user_data.json()
        update_data['attributes'] = {
            **update_data.get('attributes', {}),
            **dict(
                filter(
                    lambda x: x[1] is not None,
                    {
                        'is_subscribed': 'yes' if is_subscribed else 'no',
                        'mail_address_count': mail_address_count,
                        'mail_domain_count': mail_domain_count,
                        'mail_storage_bytes': mail_storage_bytes,
                        'send_storage_bytes': send_storage_bytes,
                    }.items(),
                )
            ),
        }

        try:
            self.request(
                f'users/{oidc_id}',
                RequestMethods.PUT,
                json_data=update_data,
            )
        except RequestException as exc:
            sentry_sdk.capture_exception(exc)
            if exc.response is not None:
                raise UpdateUserPlanInfoError(
                    oidc_id=oidc_id, error=f'Error<{exc.response.status_code}>: {exc.response.content.decode()}'
                )

            raise UpdateUserPlanInfoError(oidc_id=oidc_id, error=f'Error<{exc}>: No response!')

        return True

    def set_user_locale(self, oidc_id: str, locale: str | None) -> None:
        user = self.get_user(oidc_id).json()
        attributes = dict(user.get('attributes') or {})
        if locale is None:
            attributes.pop('locale', None)
        else:
            attributes['locale'] = [locale]

        # Keycloak replaces profile fields omitted from an attributes update.
        profile = {key: user[key] for key in ('username', 'email', 'firstName', 'lastName') if key in user}
        profile['attributes'] = attributes
        self.request(f'users/{oidc_id}', RequestMethods.PUT, json_data=profile)

    def update_user(
        self,
        oidc_id: str,
        username: Optional[str] = None,
        email: Optional[str] = None,
        email_verified: Optional[bool] = None,
        enabled: Optional[bool] = None,
        timezone: Optional[str] = None,
        locale: Optional[str] = None,
        first_name: Optional[str] = None,
        last_name: Optional[str] = None,
    ):
        """Updates a user on keycloak with the give attributes.

        :raises ValueError: If the username is not an email.
        :raises InvalidDomainError: If the username contains an email address that isn't part of the allowed domains.
        :raises UpdateUserError: If there was an error during the keycloak user update api request"""
        if username:
            self._shared_clean(username)

        user_data = self.get_user(oidc_id=oidc_id).json()

        update_data = dict(
            filter(
                lambda x: x[1] is not None,
                {
                    'username': username,
                    'email': email,
                    'emailVerified': email_verified,
                    'firstName': first_name,
                    'lastName': last_name,
                    'enabled': enabled,
                }.items(),
            )
        )

        update_attribute_data = dict(
            filter(
                lambda x: x[1] is not None,
                {
                    'zoneinfo': timezone,
                    'locale': locale or None,
                }.items(),
            )
        )

        if update_attribute_data:
            update_data['attributes'] = {
                **(user_data.get('attributes') or {}),
                **update_attribute_data,
            }

        # Merge the two dicts together, update data taking precedence over existing data
        update_data = {
            **user_data,
            **update_data,
        }

        try:
            self.request(f'users/{oidc_id}', RequestMethods.PUT, json_data=update_data)
        except RequestException as exc:
            sentry_sdk.capture_exception(exc)
            if exc.response is not None:
                raise UpdateUserError(
                    username=username, error=f'Error<{exc.response.status_code}>: {exc.response.content.decode()}'
                )

            raise UpdateUserError(username=username, error=f'Error<{exc}>: No response!')

        return True

    def import_user(
        self,
        username,
        backup_email,
        *,
        timezone,
        name: Optional[str] = None,
        password: Optional[str] = None,
        send_action_email: Optional[KeycloakRequiredAction] = None,
        verified_email: bool = True,
        email_language: str | None = None,
    ) -> str:
        """Creates a user and optionally sends a verification or password reset email.

        :raises ValueError: If the username is not an email.
        :raises InvalidDomainError: If the username contains an email address that isn't part of the allowed domains.
        :raises ImportUserError: If there was an error during the keycloak user creation api request
        :raises SendExecuteActionsEmailError: If the user was successfully created but the reset password email
        request failed"""
        self._shared_clean(username)

        credentials = []
        if password:
            credentials = [{'type': 'password', 'value': password, 'temporary': False}]

        try:
            response = self.request(
                'users',
                RequestMethods.POST,
                json_data={
                    'username': username,
                    'email': backup_email,
                    'emailVerified': verified_email,
                    'firstName': name,
                    'attributes': {'zoneinfo': timezone},
                    'credentials': credentials,
                    'enabled': True,
                },
            )
        except RequestException as exc:
            # Note: status_code == 409 means the user already exists on keycloak which we should have caught before this
            # function call.
            error = ImportUserError.from_request_exception(exc, username=username)

            if not error.is_already_exists and not error.is_password_policy_error and not error.is_validation_error:
                sentry_sdk.capture_exception(exc)

            raise error

        # Request returns an empty body on a 201 success, so retrieve pkid from location.
        # ex/ {'Location': 'http://keycloak:8999/admin/realms/tbpro/users/39a7b5e8-7a64-45e3-acf1-ca7d314bfcec', ... }
        response_location = response.headers.get('Location')
        pkid = response_location.split('/')[-1]

        if send_action_email:
            action = send_action_email.value
            params = {
                # Keycloak requires the lifespan in whole seconds.
                'lifespan': int(datetime.timedelta(days=3).total_seconds()),
                'client_id': settings.OIDC_RP_CLIENT_ID,
                'redirect_uri': get_absolute_url(reverse('login')),
            }
            try:
                # Keycloak ignores Accept-Language on execute-actions-email.
                if send_action_email == KeycloakRequiredAction.VERIFY_EMAIL:
                    self.request(
                        f'users/{pkid}/send-verify-email',
                        RequestMethods.PUT,
                        params=params,
                        accept_language=email_language,
                    )
                else:
                    self.request(
                        f'users/{pkid}/execute-actions-email',
                        RequestMethods.PUT,
                        data=json.dumps([action]),
                        params=params,
                    )
            except RequestException as exc:
                sentry_sdk.capture_exception(exc)
                raise SendExecuteActionsEmailError(
                    action=action,
                    oidc_id=pkid,  # If we encounter this error we want to make sure we pass this value back !
                    error=(
                        f'Error<{exc.response.status_code}>: Cannot send email due to: {exc.response.content.decode()}'
                    ),
                )

        return pkid


class KeycloakSelfServiceClient:
    """Base client for realm-scoped Keycloak calls made as the end user.

    These use the end user's forwarded OIDC access token and operate on the token subject:
    Keycloak's built-in Account REST API and our self-service provider APIs. Keep this
    separate from the admin API client so the two trust boundaries cannot accidentally
    share auth or endpoint routing.
    """

    base_url_setting: str | None = None

    def get_base_url(self) -> str:
        if not self.base_url_setting:
            raise ValueError('Keycloak self-service client needs a base URL.')
        base_url = getattr(settings, self.base_url_setting)
        if not base_url:
            raise ValueError(f'{self.base_url_setting} is not configured.')
        return base_url

    def request(
        self,
        endpoint: str,
        user_access_token: str,
        method: RequestMethods = RequestMethods.GET,
        json_data: Optional[dict] = None,
    ) -> requests.Response:
        if endpoint[0] == '/':
            endpoint = endpoint[1:]

        response = requests.request(
            method=method.value,
            url=urljoin(self.get_base_url(), endpoint),
            json=json_data,
            headers={
                'Accept': 'application/json',
                'Content-Type': 'application/json',
                'Authorization': f'Bearer {user_access_token}',
            },
        )
        response.raise_for_status()
        return response


class KeycloakAccountClient(KeycloakSelfServiceClient):
    """Client for Keycloak's built-in Account REST API."""

    base_url_setting = 'KEYCLOAK_REALM_ENDPOINT'

    def get_active_sessions(self, user_access_token: str) -> list[ActiveSessionResponse]:
        # Keycloak 26.5+ includes offline sessions in the devices response. Use the
        # online-only sessions endpoint as the source of truth for Logged-in Sessions.
        sessions_response = self.request('account/sessions', user_access_token, RequestMethods.GET)
        devices_response = self.request('account/sessions/devices', user_access_token, RequestMethods.GET)
        return self._normalize_session_devices(sessions_response.json(), devices_response.json())

    def sign_out_session(self, user_access_token: str, session_id: str) -> dict:
        encoded_session_id = quote(session_id, safe='')
        self.request(f'account/sessions/{encoded_session_id}', user_access_token, RequestMethods.DELETE)
        return {'success': True}

    def get_connected_apps(self, user_access_token: str) -> list[ConnectedAppResponse]:
        applications_response = self.request('account/applications', user_access_token, RequestMethods.GET)
        devices_response = self.request('account/sessions/devices', user_access_token, RequestMethods.GET)
        return self._normalize_connected_apps(applications_response.json(), devices_response.json())

    def get_connected_app_session_ids(self, user_access_token: str, client_id: str) -> list[str]:
        """Ids of every Keycloak session, online or offline, that holds a client session for the app."""
        devices_response = self.request('account/sessions/devices', user_access_token, RequestMethods.GET)
        session_ids = []
        for device in devices_response.json():
            for session in device.get('sessions') or []:
                session_id = session.get('id')
                if not session_id or session_id in session_ids:
                    continue
                if any(session_client_id == client_id for session_client_id, _ in self._session_clients(session)):
                    session_ids.append(session_id)
        return session_ids

    def revoke_client_consent(self, user_access_token: str, client_id: str) -> dict:
        """Revoke the user's consent for a client, which drops every offline token issued to it."""
        encoded_client_id = quote(client_id, safe='')
        self.request(
            f'account/applications/{encoded_client_id}/consent',
            user_access_token,
            RequestMethods.DELETE,
        )
        return {'success': True}

    def logout_other_sessions(self, user_access_token: str) -> bool:
        """Sign the user out of all sessions except the one this token belongs to.

        Keycloak's Account API preserves the calling session unlike the admin user-logout,
        which is logout-all and would evict it too (#1005).
        """
        self.request('account/sessions', user_access_token, RequestMethods.DELETE)
        return True

    def _normalize_session_devices(
        self, online_sessions: list[dict], devices: list[dict]
    ) -> list[ActiveSessionResponse]:
        devices_by_session_id = {}
        for device in devices:
            for session in device.get('sessions') or []:
                session_id = session.get('id')
                if session_id:
                    devices_by_session_id.setdefault(session_id, (device, session))

        active_sessions = []
        for session in online_sessions:
            device, device_session = devices_by_session_id.get(session.get('id'), ({}, {}))
            normalized_session = {
                **device,
                **device_session,
                **session,
                'ipAddress': session.get('ipAddress') or device_session.get('ipAddress') or device.get('ipAddress'),
                'lastAccess': session.get('lastAccess') or device_session.get('lastAccess') or device.get('lastAccess'),
                'current': session.get('current', device_session.get('current', device.get('current'))),
            }
            active_sessions.append(
                self._active_session_response(
                    normalized_session,
                    self._device_info(device, session),
                )
            )

        return active_sessions

    def _active_session_response(self, session: dict, device_info: dict) -> ActiveSessionResponse:
        # Keycloak session timestamps are seconds; our API returns milliseconds.
        last_access = session.get('lastAccess')
        response: ActiveSessionResponse = {
            'id': session['id'],
            'last_access': last_access * 1000 if last_access is not None else None,
            'ip_address': session.get('ipAddress'),
            'device_info': device_info,
            'is_current': bool(session.get('current')),
        }
        if session.get('started') is not None:
            # Keycloak's session timestamps are seconds since the epoch; the
            # frontend consumes timestamps in milliseconds.
            response['access_given'] = session['started'] * 1000
        return response

    def _normalize_connected_apps(self, applications: list[dict], devices: list[dict]) -> list[ConnectedAppResponse]:
        """One entry per app with offline access, described by its most recently used session.

        Keycloak's devices listing mixes online and offline sessions and an app that signed in
        more than once holds several of them; the Connected apps view is about the app, so the
        extra sessions only inform which one is shown.
        """
        offline_apps = {
            app['clientId']: {
                'name': app.get('clientName'),
                'access_given': (app.get('consent') or {}).get('createdDate'),
            }
            for app in applications
            if app.get('offlineAccess') and app.get('clientId')
        }
        latest_sessions: dict[str, dict] = {}

        for device in devices:
            for session in device.get('sessions') or []:
                ip_address = session.get('ipAddress') or device.get('ipAddress')
                last_access = session.get('lastAccess') or device.get('lastAccess')
                started = session.get('started')

                for client_id, session_client_name in self._session_clients(session):
                    if client_id not in offline_apps:
                        continue

                    candidate = {
                        'name': session_client_name,
                        'ip_address': ip_address,
                        'last_access': last_access,
                        'started': started,
                    }
                    current = latest_sessions.get(client_id)
                    if current is None or self._session_recency(candidate) > self._session_recency(current):
                        latest_sessions[client_id] = candidate

        connected_apps = []
        for client_id, app in offline_apps.items():
            latest = latest_sessions.get(client_id)
            if latest is None:
                # offlineAccess is the authoritative signal. Keep the app visible even if
                # Keycloak does not return usable device metadata for its offline session.
                connected_apps.append(
                    {
                        'client_id': client_id,
                        'app_name': app['name'] or client_id,
                        'access_given': app['access_given'],
                    }
                )
                continue

            started = latest['started']
            last_access = latest['last_access']
            connected_apps.append(
                {
                    'client_id': client_id,
                    'app_name': app['name'] or latest['name'] or client_id,
                    'access_given': started * 1000 if started is not None else app['access_given'],
                    'ip_address': latest['ip_address'],
                    'last_access': last_access * 1000 if last_access is not None else None,
                }
            )

        return connected_apps

    @staticmethod
    def _session_recency(session: dict) -> tuple[int, int]:
        return (session.get('last_access') or 0, session.get('started') or 0)

    def _session_clients(self, session: dict) -> list[tuple[str, str | None]]:
        clients = session.get('clients') or []
        normalized_clients = []

        if isinstance(clients, dict):
            for client_id, client in clients.items():
                if isinstance(client, str):
                    normalized_clients.append((client_id, client))
                elif isinstance(client, dict):
                    normalized_clients.append(
                        (
                            client.get('clientId') or client_id,
                            client.get('clientName') or client.get('name'),
                        )
                    )
        elif isinstance(clients, list):
            for client in clients:
                if isinstance(client, str):
                    normalized_clients.append((client, client))
                elif isinstance(client, dict) and client.get('clientId'):
                    normalized_clients.append(
                        (
                            client['clientId'],
                            client.get('clientName') or client.get('name'),
                        )
                    )

        return normalized_clients

    def _device_info(self, device: dict, session: dict | None = None) -> dict:
        app = self._app_name(device, session)
        return {
            'device': device.get('device'),
            'os': device.get('os'),
            'os_version': device.get('osVersion'),
            'browser': (session or {}).get('browser') or device.get('browser'),
            'app': app,
            'is_mobile': device.get('mobile'),
        }

    def _app_name(self, device: dict, session: dict | None = None) -> str | None:
        clients = (session or {}).get('clients') or device.get('clients') or {}
        if isinstance(clients, dict):
            first_client = next(iter(clients.values()), None)
            if isinstance(first_client, str):
                return first_client
            if isinstance(first_client, dict):
                return first_client.get('clientName') or first_client.get('name') or first_client.get('clientId')
        if isinstance(clients, list):
            first_client = next(iter(clients), None)
            if isinstance(first_client, str):
                return first_client
            if isinstance(first_client, dict):
                return first_client.get('clientName') or first_client.get('name') or first_client.get('clientId')
        return device.get('browser')


class KeycloakMfaClient(KeycloakSelfServiceClient):
    """Client for the keycloak-mfa-rest provider."""

    base_url_setting = 'KEYCLOAK_MFA_API_ENDPOINT'

    def _provider_request(
        self,
        endpoint: str,
        user_access_token: str,
        method: RequestMethods = RequestMethods.GET,
        json_data: Optional[dict] = None,
    ) -> dict:
        """Call the self-service provider and translate its MFA-specific failures."""
        try:
            response = self.request(endpoint, user_access_token, method, json_data=json_data)
        except RequestException as exc:
            http_response = exc.response
            if http_response is not None:
                try:
                    error_code = http_response.json().get('error')
                except (ValueError, JSONDecodeError):
                    error_code = None
                if http_response.status_code == 401:
                    if error_code == MFA_REST_ERROR_STEP_UP_REQUIRED:
                        raise MfaStepUpRequiredError() from exc
                    raise MfaSessionExpiredError() from exc
                if http_response.status_code in (400, 409):
                    raise MfaCredentialError(error_code or 'invalid_request') from exc
            raise
        return response.json()

    def start_totp_setup(self, user_access_token: str) -> TotpSetupResponse:
        """Generate a TOTP secret + otpauth URI for the calling user without writing it."""
        return self._provider_request('totp/setup', user_access_token, RequestMethods.GET)

    def register_totp_credential(
        self,
        user_access_token: str,
        secret: str,
        code: str,
        user_label: str,
    ) -> dict:
        """Verify ``code`` against ``secret`` and register an enrollment-only TOTP credential."""
        return self._provider_request(
            'totp/register',
            user_access_token,
            RequestMethods.POST,
            json_data={
                'secret': secret,
                'code': code,
                'deviceName': user_label,
            },
        )

    def regenerate_recovery_codes(
        self,
        user_access_token: str,
        user_label: Optional[str] = None,
    ) -> RecoveryCodesResponse:
        """Replace recovery codes for the calling user and return the plaintext codes once."""
        json_data = {'deviceName': user_label} if user_label else None
        return self._provider_request(
            'recovery-codes/regenerate',
            user_access_token,
            RequestMethods.POST,
            json_data=json_data,
        )
