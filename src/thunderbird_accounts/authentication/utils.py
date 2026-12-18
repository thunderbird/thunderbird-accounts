import enum
import logging
from urllib.parse import quote, urljoin

import sentry_sdk
from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.urls import reverse

from thunderbird_accounts.core.utils import get_absolute_url
from thunderbird_accounts.authentication.reserved import is_reserved


class KeycloakRequiredAction(enum.StrEnum):
    """Required actions, they're defined in the server's provider info.

    Yes these are case sensitive...
    CONFIGURE_TOTP
    webauthn-register-passwordless
    UPDATE_PASSWORD
    TERMS_AND_CONDITIONS
    update_user_locale
    idp_link
    VERIFY_EMAIL
    delete_account
    webauthn-register
    VERIFY_PROFILE
    delete_credential
    CONFIGURE_RECOVERY_AUTHN_CODES
    UPDATE_PROFILE
    """

    CONFIGURE_TOTP = 'CONFIGURE_TOTP'
    CONFIGURE_RECOVERY_AUTHN_CODES = 'CONFIGURE_RECOVERY_AUTHN_CODES'
    DELETE_ACCOUNT = 'delete_account'
    DELETE_CREDENTIAL = 'delete_credential'
    IDP_LINK = 'idp_link'
    TERMS_AND_CONDITIONS = 'TERMS_AND_CONDITIONS'
    UPDATE_PASSWORD = 'UPDATE_PASSWORD'
    UPDATE_PROFILE = 'UPDATE_PROFILE'
    UPDATE_USER_LOCALE = 'update_user_locale'
    VERIFY_EMAIL = 'VERIFY_EMAIL'
    VERIFY_PROFILE = 'VERIFY_PROFILE'
    WEBAUTHN_REGISTER = 'webauthn-register'
    WEBAUTHN_REGISTER_PASSWORDLESS = 'webauthn-register-passwordless'


def is_email_in_allow_list(email: str) -> bool:
    """If USE_ALLOW_LIST is enabled check the email for an existing User or an AllowListEntry."""
    from thunderbird_accounts.authentication.models import AllowListEntry, User

    # If we're not using the allow list we don't check it.
    if not settings.USE_ALLOW_LIST:
        return True

    # Are they an existing active user?
    # Matching by email which is the thundermail address or the recovery email
    user = User.objects.filter(
        Q(email=email) | Q(recovery_email=email),
        is_active=True,
    ).first()

    if not user:
        try:
            # Make sure they're on the allow list
            AllowListEntry.objects.get(email=email)
        except AllowListEntry.DoesNotExist:
            return False

    return True


def is_email_reserved(email: str):
    # Retrieve just the local part if we passed an entire email
    if '@' in email:
        email = email.split('@')[0]
    return is_reserved(email)


def get_user_by_contact_email(email: str):
    """Return an active user whose recovery email or account email matches the given address."""
    from thunderbird_accounts.authentication.models import User

    return User.objects.filter(Q(email__iexact=email) | Q(recovery_email__iexact=email), is_active=True).first()


def can_register_with_username(username: str, check_remote: bool = True):
    """Can a user register with this username.
    This checks primary username and any mirrored aliases for our allowed domains

    This does not check is_email_reserved, as we generally use a different error for that check.

    ``check_remote`` is passed through to ``is_address_taken`` - set it to False for hot paths like the
    debounced username-availability check to skip the remote Stalwart lookup."""
    from thunderbird_accounts.mail.utils import is_address_taken

    username_checks = (
        [
            is_address_taken(f'{username}@{alt_domain}', check_remote=check_remote)
            for alt_domain in settings.ALLOWED_EMAIL_DOMAINS
        ]
        if len(settings.ALLOWED_EMAIL_DOMAINS) > 0
        else []
    )

    return not any(username_checks)


def create_aia_url(action: KeycloakRequiredAction):
    """Create a url for a user to start a keycloak flow.
    These flows are defined as actions in KeycloakRequiredAction."""
    redirect_uri = quote(get_absolute_url(reverse('login')))
    return urljoin(
        settings.KEYCLOAK_AIA_ENDPOINT,
        f'?response_type=code'
        f'&client_id={settings.OIDC_RP_CLIENT_ID}'
        f'&kc_action={action.value}'
        f'&redirect_uri={redirect_uri}',
    )


def create_login_hint_url(login_hint: str):
    """Create an authorization URL that prefills the username on Keycloak's login page."""
    redirect_uri = quote(get_absolute_url(reverse('login')))
    return urljoin(
        settings.KEYCLOAK_AIA_ENDPOINT,
        f'?response_type=code'
        f'&client_id={settings.OIDC_RP_CLIENT_ID}'
        f'&login_hint={quote(login_hint)}'
        f'&redirect_uri={redirect_uri}',
    )


def delete_user_data(user) -> list[str]:
    """Delete a user from Keycloak, Stalwart, and the local DB, and queue Mailchimp cleanup.

    Returns a list of error messages (empty on full success).
    Errors from external services are captured but do not prevent
    the local DB deletion from proceeding.
    """

    from thunderbird_accounts.authentication.clients import KeycloakClient
    from thunderbird_accounts.authentication.exceptions import DeleteUserError
    from thunderbird_accounts.mail import tasks as mail_tasks
    from thunderbird_accounts.mail import wildcard_senders
    from thunderbird_accounts.mail.clients import MailClient
    from thunderbird_accounts.mail.exceptions import DomainNotFoundError
    from thunderbird_accounts.subscription.mailchimp import MailchimpClient
    from thunderbird_accounts.subscription.tasks import archive_mailchimp_member

    errors = []

    if user.oidc_id:
        try:
            KeycloakClient().delete_user(user.oidc_id)
        except DeleteUserError as ex:
            sentry_sdk.capture_exception(ex)
            errors.append(f'Keycloak: {ex}')

    primary_email = user.stalwart_primary_email
    if primary_email:
        try:
            MailClient().delete_account(primary_email)
        except Exception as ex:
            sentry_sdk.capture_exception(ex)
            errors.append(f'Stalwart: {ex}')

    for domain in user.domains.all():
        try:
            wildcard_senders.remove_domain(domain)
        except Exception as ex:
            sentry_sdk.capture_exception(ex)
            errors.append(f'Stalwart wildcard sender {domain.name}: {ex}')

        try:
            MailClient().delete_domain(domain.name)
        except DomainNotFoundError:
            pass
        except Exception as ex:
            sentry_sdk.capture_exception(ex)
            errors.append(f'Stalwart domain {domain.name}: {ex}')

        if not user.is_migrated:
            try:
                MailClient().delete_dkim(domain.name)
            except Exception as ex:
                sentry_sdk.capture_exception(ex)
                errors.append(f'Stalwart DKIM {domain.name}: {ex}')

        try:
            mail_tasks.delete_hosted_dkim_dns_records.delay(domain.name)
        except Exception as ex:
            sentry_sdk.capture_exception(ex)
            errors.append(f'Cloudflare {domain.name}: {ex}')

    if errors:
        logging.error(f'Errors during user data deletion for {user.username}: {errors}')

    user.delete()
    if settings.USE_MAILCHIMP and primary_email:
        subscriber_hash = MailchimpClient.hash_email(primary_email)
        transaction.on_commit(lambda: archive_mailchimp_member.delay(subscriber_hash), robust=True)
    return errors
