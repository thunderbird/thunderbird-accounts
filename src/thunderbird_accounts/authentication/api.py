from django.db import IntegrityError
from thunderbird_accounts.authentication.models import AllowListEntry
from thunderbird_accounts.mail.utils import validate_email
from thunderbird_accounts.mail.exceptions import EmailNotValidError
from thunderbird_accounts.authentication.permissions import CanCreateTestAllowListEntries
from enum import StrEnum
from urllib.parse import quote, urlencode
import logging

import requests
from django.conf import settings
from django.urls import reverse
from thunderbird_accounts.authentication.rest_authentication import ActiveUserOIDCAuthentication
from rest_framework.authentication import SessionAuthentication
from rest_framework.throttling import UserRateThrottle
from rest_framework.permissions import AllowAny, IsAuthenticated
import sentry_sdk
from waffle.views import waffle_json

from thunderbird_accounts.authentication.exceptions import (
    GetUserError,
    InvalidDomainError,
    ImportUserError,
)
from thunderbird_accounts.authentication.middleware import ACCOUNT_LOCALE_SESSION_KEY
from thunderbird_accounts.authentication.mfa_management import (
    MfaManagementError,
    MfaManagementService,
    get_user_access_token,
    mfa_management_error_response,
)
from thunderbird_accounts.authentication.sessions import (
    mark_current_session,
    revoke_connected_app_access,
    sign_out_keycloak_session,
)
from thunderbird_accounts.authentication.utils import (
    is_email_in_allow_list,
    KeycloakRequiredAction,
    is_email_reserved,
    can_register_with_username,
    get_user_by_contact_email,
)
from rest_framework.decorators import api_view, authentication_classes, permission_classes, throttle_classes
from rest_framework.exceptions import NotAuthenticated, NotFound, ValidationError
from rest_framework.request import Request
from rest_framework.response import Response
from django.utils.translation import gettext_lazy as _

from thunderbird_accounts.authentication.serializers import UserProfileSerializer
from thunderbird_accounts.authentication.clients import KeycloakAccountClient, KeycloakClient
from thunderbird_accounts.core.geoip import enrich_sessions_with_geoip


class SignUpThrottle(UserRateThrottle):
    scope = 'sign_up'


class CanISignUpThrottle(UserRateThrottle):
    scope = 'can_i_sign_up'


class CanISignUpResponses(StrEnum):
    WAIT_LIST = 'wait-list'
    LOGIN = 'login'
    SIGN_UP = 'sign-up'


class TotpConfirmThrottle(UserRateThrottle):
    scope = 'totp_confirm'


class RecoveryCodesRegenerateThrottle(UserRateThrottle):
    scope = 'recovery_codes_regenerate'


@api_view(['POST'])
def get_user_profile(request: Request):
    if not request.user:
        raise NotAuthenticated()
    return Response(UserProfileSerializer(request.user).data)


@api_view(['POST'])
@authentication_classes([SessionAuthentication])
@permission_classes([IsAuthenticated])
def set_account_language(request: Request):
    languages = getattr(request, 'account_language_choices', {})
    if not languages:
        raise NotFound()

    if not isinstance(request.data, dict) or 'locale' not in request.data:
        raise ValidationError({'locale': _('This field is required.')})
    locale = request.data['locale']
    if locale is not None and (not isinstance(locale, str) or locale not in languages):
        raise ValidationError({'locale': _('Select an available language.')})

    try:
        KeycloakClient().set_user_locale(request.user.oidc_id, locale)
    except (GetUserError, requests.exceptions.RequestException) as exc:
        sentry_sdk.capture_exception(exc)
        return Response({'error': _('Could not save your language preference.')}, status=502)

    request.session[ACCOUNT_LOCALE_SESSION_KEY] = locale
    params = urlencode(
        {
            'client_id': settings.OIDC_RP_CLIENT_ID,
            'redirect_uri': request.build_absolute_uri(reverse('oidc_authentication_callback')),
            'response_type': 'none',
            # Keep cookie sync errors out of the login callback's query.
            'response_mode': 'fragment',
            'scope': 'openid',
            'prompt': 'none',
        }
    )
    return Response({'locale_sync_url': f'{settings.OIDC_OP_AUTHORIZATION_ENDPOINT}?{params}'})


@api_view(['GET'])
@authentication_classes([SessionAuthentication])
@permission_classes([IsAuthenticated])
def get_active_sessions(request: Request):
    user_access_token = get_user_access_token(request)
    if not user_access_token:
        raise NotAuthenticated(_('OIDC session has expired'))

    keycloak_client = KeycloakAccountClient()
    sessions = keycloak_client.get_active_sessions(user_access_token)
    sessions = mark_current_session(request, sessions)
    return Response(enrich_sessions_with_geoip(sessions))


@api_view(['GET'])
@authentication_classes([SessionAuthentication])
@permission_classes([IsAuthenticated])
def get_connected_apps(request: Request):
    user_access_token = get_user_access_token(request)
    if not user_access_token:
        raise NotAuthenticated(_('OIDC session has expired'))

    keycloak_client = KeycloakAccountClient()
    connected_apps = keycloak_client.get_connected_apps(user_access_token)
    return Response(enrich_sessions_with_geoip(connected_apps))


@api_view(['GET'])
@authentication_classes([ActiveUserOIDCAuthentication])
@permission_classes([IsAuthenticated])
def get_waffle_flags(request: Request):
    """Return the caller's active waffle flags, switches, and samples.

    Callers authenticate with `Authorization: Bearer <keycloak-access-token>`
    and we resolve that to the matching local user via OIDCAuthentication.
    This is just waffle's own `waffle_json` view wrapped with our token auth.
    """
    return waffle_json(request)


@api_view(['GET'])
@authentication_classes([SessionAuthentication])
def get_mfa_methods(request: Request):
    try:
        methods = MfaManagementService(request).get_methods()
    except MfaManagementError as exc:
        return mfa_management_error_response(request, exc)

    return Response(
        {
            'success': True,
            'methods': methods.as_response_data(),
        }
    )


@api_view(['POST'])
@authentication_classes([SessionAuthentication])
def start_totp_setup(request: Request):
    try:
        setup = MfaManagementService(request).start_totp_setup()
    except MfaManagementError as exc:
        return mfa_management_error_response(request, exc)

    return Response({'success': True, **setup})


@api_view(['POST'])
@authentication_classes([SessionAuthentication])
@throttle_classes([TotpConfirmThrottle])
def confirm_totp_setup(request: Request):
    code = request.data.get('code', '')
    user_label = request.data.get('label') or _('Authenticator app')
    try:
        result = MfaManagementService(request).confirm_totp_setup(
            code=code,
            user_label=str(user_label),
            logout_other_sessions=bool(request.data.get('logoutOtherSessions')),
        )
    except MfaManagementError as exc:
        return mfa_management_error_response(request, exc)

    return Response({'success': True, **result})


@api_view(['DELETE'])
@authentication_classes([SessionAuthentication])
def remove_totp_credential(request: Request, credential_id: str):
    try:
        result = MfaManagementService(request).remove_totp_credential(credential_id)
    except MfaManagementError as exc:
        return mfa_management_error_response(request, exc)

    return Response({'success': True, **result})


@api_view(['POST'])
@authentication_classes([SessionAuthentication])
@throttle_classes([RecoveryCodesRegenerateThrottle])
def regenerate_recovery_codes(request: Request):
    user_label = request.data.get('label') or _('Recovery codes')
    try:
        result = MfaManagementService(request).regenerate_recovery_codes(str(user_label))
    except MfaManagementError as exc:
        return mfa_management_error_response(request, exc)

    return Response({'success': True, **result})


@api_view(['DELETE'])
@authentication_classes([SessionAuthentication])
def remove_recovery_codes_credential(request: Request, credential_id: str):
    try:
        MfaManagementService(request).remove_recovery_codes_credential(credential_id)
    except MfaManagementError as exc:
        return mfa_management_error_response(request, exc)

    return Response({'success': True})


@api_view(['POST'])
@authentication_classes([SessionAuthentication])
@permission_classes([CanCreateTestAllowListEntries])
def create_test_allow_list_entry(request: Request):
    """If the user has the permission's defined in ``CanCreateTestAllowListEntries``
    they can programmatically add an allow list entry that's marked as a ``is_test_entry=True``"""

    email = request.data.get('email')
    generic_email_error = _('This email is not available.')

    if not email:
        return Response({'error': generic_email_error, 'type': 'no-email'}, status=400)

    try:
        validate_email(email, generic_email_error)

        # Also shove in the "can I register with this / is reserved?"
        if not can_register_with_username(email.split('@')[0]) or is_email_reserved(email):
            raise EmailNotValidError(email, generic_email_error)

    except EmailNotValidError:
        return Response({'error': generic_email_error, 'type': 'bad-email'}, status=400)

    try:
        AllowListEntry.objects.create(email=email, is_test_entry=True)
    except IntegrityError:
        return Response({'error': _('Could not create allow list entry.'), 'type': 'failed-to-create'}, status=400)

    return Response({'success': True})


@api_view(['POST'])
@permission_classes([AllowAny])
@throttle_classes([CanISignUpThrottle])
def can_i_sign_up(request: Request):
    """This is a temporary fix until we switch off Mailchimp automated emails..."""
    email = request.data.get('email')

    go_to = CanISignUpResponses.WAIT_LIST
    if email and not request.user.is_authenticated:
        has_an_account = get_user_by_contact_email(email)
        is_in_allow_list = is_email_in_allow_list(email)

        # Decide where the user should be sent
        if has_an_account:
            go_to = CanISignUpResponses.LOGIN
        elif is_in_allow_list:
            go_to = CanISignUpResponses.SIGN_UP

    return Response({'go_to': go_to})


@api_view(['POST'])
@permission_classes([AllowAny])
@throttle_classes([SignUpThrottle])
def sign_up(request: Request):
    """The api endpoint for signing up a new user.

    We create the Keycloak user and attach its uuid to the local Account's user object.
    We only create the local Accounts user object if the Keycloak user object was successfully created.
    """
    # This file is loaded before models are ready, so we import locally here...for now.
    from thunderbird_accounts.authentication.models import AllowListEntry, User

    data = request.data

    # This email is the recovery / verification email address at this point
    email = data.get('email')

    timezone = data.get('zoneinfo') or 'UTC'
    locale = data.get('locale') or 'en'

    # Display name is optional
    display_name = (data.get('name') or '').strip()

    partial_username = data.get('partialUsername')
    username = f'{partial_username}@{settings.PRIMARY_EMAIL_DOMAIN}'

    generic_email_error = _('You cannot sign-up with that email address.')

    if not email:
        return Response({'error': generic_email_error, 'type': 'no-email'}, status=400)

    if not is_email_in_allow_list(email):
        # Redirect the user to the tbpro waitlist
        return Response(
            {
                'error': _('You are not on the allow list.'),
                'type': 'go-to-wait-list',
                'href': f'{settings.TB_PRO_WAIT_LIST_URL}?email={quote(email)}',
            },
            status=403,
        )

    try:
        validate_email(username, generic_email_error)
    except EmailNotValidError:
        return Response({'error': generic_email_error, 'type': 'bad-email'}, status=400)

    # Make sure there's no email alias with this address
    if not can_register_with_username(partial_username) or is_email_reserved(username):
        return Response({'error': generic_email_error, 'type': 'username-in-use'}, status=400)

    if not data.get('password'):
        return Response(
            {'error': _('You need to enter a password to sign-up.'), 'type': 'password-is-empty'},
            status=400,
        )

    # Email gets updated in the middleware's update_user function
    # So we also save it to the recovery_email field here
    # src/thunderbird_accounts/authentication/middleware.py#L126
    user = User(
        username=username,
        email=email,
        recovery_email=email,
        display_name=display_name or username,
        language=locale,
        timezone=timezone,
    )

    # Create the user on keycloak's end
    keycloak = KeycloakClient()
    try:
        keycloak_pkid = keycloak.import_user(
            username,
            email,
            timezone=timezone,
            name=display_name or None,
            password=data.get('password'),
            send_action_email=KeycloakRequiredAction.VERIFY_EMAIL,
            email_language=request.LANGUAGE_CODE,
            verified_email=False,
        )

        # Save the oidc id so it matches on login
        user.oidc_id = keycloak_pkid
        user.save()

        # Tie the allow list entry with our new user
        if settings.USE_ALLOW_LIST:
            allow_list_entry = AllowListEntry.objects.get(email=email)
            allow_list_entry.user = user
            allow_list_entry.save()
    except (ValueError, InvalidDomainError, AllowListEntry.DoesNotExist):
        # Only username errors raise ValueErrors right now
        return Response(
            {
                'error': generic_email_error,
                'type': 'invalid-domain',
            },
            status=400,
        )
    except ImportUserError as ex:
        message = _('There was an unknown error, please try again later.')
        if ex.is_already_exists or ex.is_validation_error:
            message = generic_email_error
            logging.info(
                f'Sign up rejected by Keycloak (status={ex.status_code or "none"}, error={ex.error_desc or "unknown"})',
            )
        elif ex.is_password_policy_error:
            logging.info(f'Sign up password rejected by Keycloak password policy (error={ex.error_code})')
        else:
            sentry_sdk.capture_exception(ex)
        return Response(
            {
                'error': message,
                'type': ex.error_code if ex.error_code else 'unknown-error',
            },
            status=400 if ex.error_code else 500,
        )

    return Response({'success': True})


@api_view(['POST'])
@authentication_classes([SessionAuthentication])
@permission_classes([IsAuthenticated])
def sign_out_session(request: Request):
    session_id = request.data.get('session_id')

    if not session_id:
        raise ValidationError(_('session_id is required'))

    user_access_token = get_user_access_token(request)
    if not user_access_token:
        raise NotAuthenticated(_('OIDC session has expired'))

    keycloak_client = KeycloakAccountClient()
    sign_out_keycloak_session(request, keycloak_client, user_access_token, session_id)

    return Response({'success': True})


@api_view(['POST'])
@authentication_classes([SessionAuthentication])
@permission_classes([IsAuthenticated])
def revoke_connected_app(request: Request):
    client_id = request.data.get('client_id')
    if not client_id:
        raise ValidationError(_('client_id is required'))

    user_access_token = get_user_access_token(request)
    if not user_access_token:
        raise NotAuthenticated(_('OIDC session has expired'))

    keycloak_client = KeycloakAccountClient()
    try:
        signed_out_current_session = revoke_connected_app_access(request, keycloak_client, user_access_token, client_id)
    except requests.HTTPError as ex:
        if ex.response is not None and ex.response.status_code == 404:
            logging.info(f'[revoke_connected_app] Keycloak has no client {client_id!r}; nothing to revoke')
            raise NotFound(_('Connected app not found'))
        raise
    return Response({'success': True, 'signed_out_current_session': signed_out_current_session})
