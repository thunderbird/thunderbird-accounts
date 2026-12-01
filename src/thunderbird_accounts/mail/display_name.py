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


def has_prohibited_characters(display_name: str) -> bool:
    return bool(_PROHIBITED_CHARACTER.search(display_name))


def set_display_name(user: User, display_name: str) -> None:
    """Set the user's display name in Keycloak, Stalwart and Django.

    Keycloak builds its `name` claim from firstName and lastName, so the display name is stored as
    firstName with an empty lastName.

    :raises KeycloakError: If Keycloak rejects the update. Nothing else is written in that case.
    :raises MAIL_CLIENT_ERRORS: If Stalwart rejects the update."""
    # update_user resets the locale attribute unless it is passed.
    KeycloakClient().update_user(user.oidc_id, first_name=display_name, last_name='', locale=user.language)

    MailClient().update_individual(user.stalwart_primary_email, full_name=display_name)

    user.display_name = display_name
    user.first_name = display_name
    user.last_name = ''
    user.save(update_fields=['display_name', 'first_name', 'last_name'])
