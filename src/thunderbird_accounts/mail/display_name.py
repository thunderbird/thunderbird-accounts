"""Display name changes, written to every store that holds a copy of the name."""

import re

from thunderbird_accounts.authentication.clients import KeycloakClient
from thunderbird_accounts.authentication.models import User
from thunderbird_accounts.mail.clients import MailClient

# Keycloak's firstName carries the whole display name, and Django's first_name mirrors it.
DISPLAY_NAME_MAX_LENGTH = User._meta.get_field('first_name').max_length

DISPLAY_NAME_PROHIBITED_CHARACTERS = '< > & " $ % ! # ? § ; * ~ / \\ | ^ = [ ] { } ( )'

# Mirrors Keycloak's person-name-prohibited-characters validator, which the realm applies to firstName.
_PROHIBITED_CHARACTER = re.compile(r'[<>&"$%!#?§;*~/\\|^=\[\]{}()\x00-\x1f\x7f\x85\u2028\u2029]')


# Stalwart rejects identity names of this many bytes or more.
IDENTITY_NAME_MAX_BYTES = 255


def is_too_long(display_name: str) -> bool:
    return len(display_name) > DISPLAY_NAME_MAX_LENGTH or len(display_name.encode()) >= IDENTITY_NAME_MAX_BYTES


def has_prohibited_characters(display_name: str) -> bool:
    return bool(_PROHIBITED_CHARACTER.search(display_name))


def _stalwart_display_name(account) -> str | None:
    """The account description, from either mail client's get_account() result."""
    return account.get('description') if isinstance(account, dict) else account.description


def set_display_name(user: User, display_name: str) -> None:
    """Set the user's display name in Keycloak, Stalwart and Django. The JMAP identities that still carry the
    old name are renamed before the Stalwart description changes, so a failed rename can be retried.

    Keycloak builds its `name` claim from firstName and lastName, so the display name is stored as
    firstName with an empty lastName.

    :raises KeycloakError: If Keycloak rejects the update. Nothing else is written in that case.
    :raises MAIL_CLIENT_ERRORS: If Stalwart rejects the identity rename or the account update."""
    primary_email = user.stalwart_primary_email
    mail_client = MailClient()

    # Stalwart names an identity after the account description, or the account's address when it has none.
    old_name = _stalwart_display_name(mail_client.get_account(primary_email)) or primary_email

    # update_user resets the locale attribute unless it is passed.
    KeycloakClient().update_user(user.oidc_id, first_name=display_name, last_name='', locale=user.language)

    mail_client.rename_identities(primary_email, old_name, display_name)

    mail_client.update_individual(primary_email, full_name=display_name)

    user.display_name = display_name
    user.first_name = display_name
    user.last_name = ''
    user.save(update_fields=['display_name', 'first_name', 'last_name'])
