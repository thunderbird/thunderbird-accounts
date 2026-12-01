"""Keeps Stalwart's wildcard senders lookup in step with the catch-all addresses on custom domains (#1517).

Stalwart's MtaStageAuth ``mustMatchSender`` expression skips the envelope sender check when the lookup holds
``<authenticated account>|<sender domain>`` and the sender is not an existing address, so an account can send
from any address on a domain whose catch-all delivers to it. A key that outlives its catch-all would keep that
right, so removals raise instead of being skipped.
"""

import logging

from django.conf import settings

from thunderbird_accounts.authentication.models import User
from thunderbird_accounts.mail.clients import MailClient
from thunderbird_accounts.mail.models import Domain, Email

# Stalwart rejects a MemoryLookupKey key longer than this.
MAX_KEY_LENGTH = 255


def is_enabled() -> bool:
    """Lookup keys only exist in the Stalwart v0.16+ registry."""
    return settings.STALWART_ADMIN_API_USE_JMAP


def catch_all_address(domain_name: str) -> str:
    """The alias address that stands for a catch-all on ``domain_name``."""
    return f'@{domain_name}'.lower()


def is_catch_all_address(address: str) -> bool:
    return address.startswith('@')


def build_key(primary_email: str, domain_name: str) -> str | None:
    """Stalwart compares against the lowercased account name and envelope sender domain. Returns None for a
    key Stalwart would not store."""
    key = f'{primary_email}|{domain_name}'.lower()
    if len(key) > MAX_KEY_LENGTH:
        logging.warning(f'[wildcard_senders] Key for {domain_name} is over {MAX_KEY_LENGTH} characters, skipping.')
        return None
    return key


def has_catch_all(domain: Domain) -> bool:
    return Email.objects.filter(
        address__iexact=catch_all_address(domain.name),
        type=Email.EmailType.ALIAS,
        account__user=domain.user,
    ).exists()


def expected_key(domain: Domain, primary_email: str | None = None) -> str | None:
    """The key ``domain`` should have, or None when its owner has no catch-all on it."""
    primary_email = primary_email or domain.user.stalwart_primary_email
    if not primary_email or not has_catch_all(domain):
        return None
    return build_key(primary_email, domain.name)


def _apply(client, domain: Domain, key: str | None) -> bool:
    """Move ``domain`` to ``key`` in Stalwart and record it. Returns whether Stalwart was changed."""
    if domain.wildcard_sender_key == key:
        return False

    fields = ['wildcard_sender_key', 'wildcard_sender_stalwart_id']
    if domain.wildcard_sender_stalwart_id:
        client.delete_lookup_key(domain.wildcard_sender_stalwart_id)
        domain.wildcard_sender_key = None
        domain.wildcard_sender_stalwart_id = None
        domain.save(update_fields=fields)

    if key:
        domain.wildcard_sender_stalwart_id = client.create_lookup_key(settings.STALWART_WILDCARD_SENDERS_NAMESPACE, key)
        domain.wildcard_sender_key = key
        domain.save(update_fields=fields)

    return True


def add_domain(domain: Domain, client=None, primary_email: str | None = None) -> bool:
    """Record that a catch-all on ``domain`` now delivers to its owner. Returns whether Stalwart was changed."""
    if not is_enabled():
        return False

    primary_email = primary_email or domain.user.stalwart_primary_email
    key = build_key(primary_email, domain.name) if primary_email else None
    if not key:
        return False

    client = client or MailClient()
    changed = _apply(client, domain, key)
    if changed:
        client.reload_lookup_stores()
    return changed


def sync_user_domains(user: User, client=None, primary_email: str | None = None) -> int:
    """Sync every domain ``user`` owns, for example after their primary address changes. ``primary_email``
    overrides the stored primary address. Returns how many domains changed."""
    if not is_enabled():
        return 0

    client = client or MailClient()
    changed = sum(_apply(client, domain, expected_key(domain, primary_email)) for domain in user.domains.all())
    if changed:
        client.reload_lookup_stores()
    return changed


def remove_domain(domain: Domain, client=None) -> bool:
    """Remove ``domain``'s key ahead of its catch-all, or the domain itself, being removed."""
    if not is_enabled():
        return False

    client = client or MailClient()
    changed = _apply(client, domain, None)
    if changed:
        client.reload_lookup_stores()
    return changed


def _expected_domains() -> dict[str, Domain]:
    """Every key that should exist, mapped to its domain. Reads the catch-all rows, not every domain, so the
    cost follows the number of catch-alls."""
    catch_alls = list(
        Email.objects.filter(type=Email.EmailType.ALIAS, address__startswith='@', account__user__isnull=False)
        .values_list('address', 'account_id', 'account__user_id')
        .iterator()
    )
    primary_emails = dict(
        Email.objects.filter(
            type=Email.EmailType.PRIMARY, account_id__in={account_id for _, account_id, _ in catch_alls}
        ).values_list('account_id', 'address')
    )
    domains = {
        (domain.name.lower(), domain.user_id): domain
        for domain in Domain.objects.filter(name__in={address[1:].lower() for address, _, _ in catch_alls})
    }

    expected = {}
    for address, account_id, user_id in catch_alls:
        domain = domains.get((address[1:].lower(), user_id))
        primary_email = primary_emails.get(account_id)
        key = build_key(primary_email, domain.name) if domain and primary_email else None
        if key:
            expected[key] = domain
    return expected


def reconcile(client=None, dry_run: bool = False) -> dict[str, list[str]]:
    """Make the whole lookup namespace match the catch-alls on custom domains: add missing keys, re-link keys whose
    id was lost, and remove keys no catch-all accounts for. Returns the keys ``created`` and ``removed``."""
    client = client or MailClient()
    namespace = settings.STALWART_WILDCARD_SENDERS_NAMESPACE
    existing = client.list_lookup_keys(namespace)
    expected = _expected_domains()

    created = sorted(key for key in expected if key not in existing)
    removed = sorted(key for key in existing if key not in expected)
    if created or removed:
        # A catch-all can change between the two reads above, so drift is only acted on if a second read agrees.
        confirmed = _expected_domains()
        created = [key for key in created if key in confirmed]
        removed = [key for key in removed if key not in confirmed]
        expected = {key: domain for key, domain in expected.items() if key in confirmed}

    if dry_run:
        return {'created': created, 'removed': removed}

    fields = ['wildcard_sender_key', 'wildcard_sender_stalwart_id']
    for key, domain in expected.items():
        pkid = existing.get(key) or client.create_lookup_key(namespace, key)
        if (domain.wildcard_sender_key, domain.wildcard_sender_stalwart_id) != (key, pkid):
            domain.wildcard_sender_key = key
            domain.wildcard_sender_stalwart_id = pkid
            domain.save(update_fields=fields)

    client.delete_lookup_key([existing[key] for key in removed])
    Domain.objects.filter(wildcard_sender_stalwart_id__in=[existing[key] for key in removed]).update(
        wildcard_sender_key=None, wildcard_sender_stalwart_id=None
    )
    if created or removed:
        client.reload_lookup_stores()

    return {'created': created, 'removed': removed}
