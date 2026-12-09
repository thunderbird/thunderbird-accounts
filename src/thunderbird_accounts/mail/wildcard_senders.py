"""Keeps Stalwart's wildcard senders lookup in step with the catch-all addresses on custom domains (#1517).

Stalwart's MtaStageAuth ``mustMatchSender`` expression skips the envelope sender check when the lookup holds
``<authenticated account>|<sender domain>`` and the sender is not an existing address, so an account can send
from any address on a domain whose catch-all delivers to it. A key that outlives its catch-all would keep that
right, so removals raise instead of being skipped.

Keys are built from Stalwart's own Domain objects, read by their Stalwart id: ``catchAllAddress`` and ``name``
are stored in the form the expression compares against.
"""

import logging

from django.conf import settings

from thunderbird_accounts.authentication.models import User
from thunderbird_accounts.mail.clients import MailClient
from thunderbird_accounts.mail.exceptions import LookupKeySetError
from thunderbird_accounts.mail.models import Domain, Email
from thunderbird_accounts.mail.types import stalwart

# Stalwart rejects a MemoryLookupKey key longer than this.
MAX_KEY_LENGTH = 255


def is_enabled() -> bool:
    """Lookup keys only exist in the Stalwart v0.16+ registry."""
    return settings.STALWART_ADMIN_API_USE_JMAP


def is_catch_all_address(address: str) -> bool:
    return address.startswith('@')


def build_key(catch_all_address: str, domain_name: str) -> str | None:
    """Returns None for a key Stalwart would not store."""
    key = f'{catch_all_address}|{domain_name}'.lower()
    if len(key) > MAX_KEY_LENGTH:
        logging.warning(f'[wildcard_senders] Key for {domain_name} is over {MAX_KEY_LENGTH} characters, skipping.')
        return None
    return key


def key_for(stalwart_domain: stalwart.Domain) -> str | None:
    """The key a Stalwart domain should have, or None when it has no catch-all."""
    if not stalwart_domain.catch_all_address:
        return None
    return build_key(stalwart_domain.catch_all_address, stalwart_domain.name)


def _current_key(client, domain: Domain) -> str | None:
    """The key for ``domain`` as Stalwart has it now. None when it is not in Stalwart or has no catch-all."""
    if not domain.stalwart_id:
        return None
    stalwart_domains = client.get_domains_by_id([domain.stalwart_id])
    return key_for(stalwart_domains[0]) if stalwart_domains else None


def may_have_key(domain: Domain) -> bool:
    """Verification is the proof of ownership, so only a verified domain's catch-all carries the right to send."""
    return domain.status == Domain.DomainStatus.VERIFIED


def _owner_addresses(user: User) -> set[str]:
    """The addresses Accounts sets as a catch-all for ``user``: accounts are single-mailbox."""
    return {address.lower() for address in (user.username, user.stalwart_primary_email) if address}


def delivers_to(stalwart_domain: stalwart.Domain, owner_addresses: set[str]) -> bool:
    """Whether the catch-all delivers to the domain's owner. Any other mailbox must not gain the right to send."""
    if (stalwart_domain.catch_all_address or '').lower() in owner_addresses:
        return True
    logging.warning(f'[wildcard_senders] The catch-all of {stalwart_domain.name} is not its owner, no key for it.')
    return False


def add_domain(domain: Domain, client=None) -> bool:
    """Create the key for ``domain`` once its catch-all is set in Stalwart. Returns whether there was one to
    create."""
    if not is_enabled() or not may_have_key(domain) or not domain.stalwart_id:
        return False

    client = client or MailClient()
    stalwart_domains = client.get_domains_by_id([domain.stalwart_id])
    key = key_for(stalwart_domains[0]) if stalwart_domains else None
    if not key or not delivers_to(stalwart_domains[0], _owner_addresses(domain.user)):
        return False

    client.create_lookup_key(settings.STALWART_WILDCARD_SENDERS_NAMESPACE, key)
    client.reload_lookup_stores()
    return True


def remove_domain(domain: Domain, client=None) -> bool:
    """Remove the key for ``domain`` ahead of its catch-all, or the domain itself, being removed from Stalwart.
    Returns whether there was one to remove."""
    if not is_enabled():
        return False

    client = client or MailClient()
    key = _current_key(client, domain)
    if not key:
        return False

    client.remove_lookup_key(settings.STALWART_WILDCARD_SENDERS_NAMESPACE, key)
    client.reload_lookup_stores()
    return True


def move_user_catch_alls(user: User, old_primary_email: str, new_primary_email: str, client=None) -> int:
    """Point the catch-alls delivering to ``old_primary_email`` at ``new_primary_email``, with their keys.
    Stalwart stores a catch-all as an address, so it does not follow an account that is renamed. Returns how
    many catch-alls moved."""
    if not is_enabled():
        return 0

    client = client or MailClient()
    domains = {domain.stalwart_id: domain for domain in user.domains.all() if domain.stalwart_id}
    namespace = settings.STALWART_WILDCARD_SENDERS_NAMESPACE
    moved = 0
    for stalwart_domain in client.get_domains_by_id(list(domains)):
        if (stalwart_domain.catch_all_address or '').lower() != old_primary_email.lower():
            continue

        old_key = key_for(stalwart_domain)
        if old_key:
            client.remove_lookup_key(namespace, old_key)
        client.update_domain(stalwart_domain.name, stalwart.DomainUpdate(catch_all_address=new_primary_email))
        new_key = build_key(new_primary_email, stalwart_domain.name)
        if new_key and may_have_key(domains[stalwart_domain.id]):
            client.create_lookup_key(namespace, new_key)
        moved += 1

    if moved:
        client.reload_lookup_stores()
    return moved


def _expected_keys(client) -> set[str]:
    """Every key that should exist, from the catch-alls on the verified custom domains Stalwart holds."""
    domains = list(
        Domain.objects.filter(status=Domain.DomainStatus.VERIFIED)
        .exclude(stalwart_id__isnull=True)
        .exclude(stalwart_id='')
        .values_list('stalwart_id', 'user_id', 'user__username')
    )
    owner_addresses = {stalwart_id: {username.lower()} for stalwart_id, _, username in domains}
    primary_emails = dict(
        Email.objects.filter(
            type=Email.EmailType.PRIMARY, account__user_id__in={user_id for _, user_id, _ in domains}
        ).values_list('account__user_id', 'address')
    )
    for stalwart_id, user_id, _ in domains:
        if user_id in primary_emails:
            owner_addresses[stalwart_id].add(primary_emails[user_id].lower())

    keys = set()
    for stalwart_domain in client.get_domains_by_id(list(owner_addresses)):
        key = key_for(stalwart_domain)
        if key and delivers_to(stalwart_domain, owner_addresses[stalwart_domain.id]):
            keys.add(key)
    return keys


def reconcile(client=None, dry_run: bool = False) -> dict[str, list[str]]:
    """Make the whole lookup namespace match the catch-alls on custom domains: remove keys no catch-all accounts
    for, add missing keys, and reload. Returns the keys ``created`` and ``removed``, and those that ``failed``
    to be created."""
    client = client or MailClient()
    namespace = settings.STALWART_WILDCARD_SENDERS_NAMESPACE
    existing = client.list_lookup_keys(namespace)
    expected = _expected_keys(client)

    created = sorted(expected - existing.keys())
    removed = sorted(existing.keys() - expected)
    if created or removed:
        # A catch-all can change between the two reads above, so drift is only acted on if a second read agrees.
        confirmed = _expected_keys(client)
        created = [key for key in created if key in confirmed]
        removed = [key for key in removed if key not in confirmed]

    if dry_run:
        return {'created': created, 'removed': removed, 'failed': []}

    # Removals go first so that a key Stalwart rejects cannot keep an unaccounted one alive.
    client.delete_lookup_key([existing[key] for key in removed])

    failed = []
    try:
        for key in created:
            try:
                client.create_lookup_key(namespace, key)
            except LookupKeySetError as ex:
                logging.warning(f'[wildcard_senders] Stalwart rejected the key {key}: {ex}')
                failed.append(key)
    finally:
        # Unconditional: an earlier reload may have failed after its keys were stored.
        client.reload_lookup_stores()

    return {'created': [key for key in created if key not in failed], 'removed': removed, 'failed': failed}
