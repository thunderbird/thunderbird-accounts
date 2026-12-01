"""Link an existing Stalwart principal to a paying user who has no local Account row, then grant mail access.

Each target is ``<user uuid>:<expected Stalwart principal id>``; nothing else is touched. Without ``--apply``
it changes nothing.

Usage:

.. code-block:: shell

    python manage.py link_orphaned_stalwart_account --target <uuid>:<stalwart-id>
    python manage.py link_orphaned_stalwart_account --target <uuid>:<stalwart-id> --apply
"""

import datetime
import logging
import uuid

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from thunderbird_accounts.authentication.clients import KeycloakClient, RequestMethods
from thunderbird_accounts.authentication.exceptions import GetUserError, RoleMappingError
from thunderbird_accounts.authentication.models import User
from thunderbird_accounts.mail.clients import MailClient
from thunderbird_accounts.mail.exceptions import AccountNotFoundError, JMapError
from thunderbird_accounts.mail.models import Account, Email

STALWART_ID_ALPHABET = 'abcdefghijklmnopqrstuvwxyz792013'


class Refused(Exception):
    pass


class Incomplete(Exception):
    pass


def stalwart_id_forms(stalwart_id: str) -> set[str]:
    """The stored forms of a Stalwart id: JMAP base32 and the legacy numeric id."""
    number = 0
    for ch in stalwart_id:
        number = number * 32 + STALWART_ID_ALPHABET.index(ch)
    return {stalwart_id, str(number)}


def parse_target(value: str) -> tuple[uuid.UUID, str]:
    user_id, sep, stalwart_id = value.partition(':')
    if not sep or not stalwart_id or len(stalwart_id) > 13 or any(ch not in STALWART_ID_ALPHABET for ch in stalwart_id):
        raise ValueError(value)
    return uuid.UUID(user_id), stalwart_id


def type_of(value) -> str | None:
    if isinstance(value, dict):
        return value.get('@type')
    return getattr(value, 'type', None)


class Command(BaseCommand):
    help = 'Link an existing Stalwart principal to a paying user without a local Account, then grant mail access.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--target',
            action='append',
            required=True,
            type=parse_target,
            dest='targets',
            help='<user uuid>:<stalwart id>',
        )
        parser.add_argument('--apply', action='store_true', help='Write changes. Without it nothing is changed.')

    def handle(self, *args, **options):
        if not settings.STALWART_ADMIN_API_USE_JMAP:
            raise CommandError('requires STALWART_ADMIN_API_USE_JMAP')
        self.domains = [domain.strip().lower() for domain in settings.ALLOWED_EMAIL_DOMAINS if domain.strip()]
        if not self.domains or self.domains[0] != settings.PRIMARY_EMAIL_DOMAIN.lower():
            raise CommandError('ALLOWED_EMAIL_DOMAINS must start with PRIMARY_EMAIL_DOMAIN')
        self.role_name = settings.KEYCLOAK_MAIL_ACCESS_ROLE
        targets = dict(options['targets'])
        if len(targets) != len(options['targets']):
            raise CommandError('each user id may be given once')

        logging.disable(logging.CRITICAL)
        try:
            try:
                self.stalwart = MailClient()
                self.keycloak = KeycloakClient()
            except Exception as ex:
                raise CommandError(f'could not set up clients: {type(ex).__name__}')
            failed = sum(
                not self._run(user_id, stalwart_id, options['apply']) for user_id, stalwart_id in targets.items()
            )
        finally:
            logging.disable(logging.NOTSET)

        if failed:
            raise CommandError(f'{failed} target(s) not completed.')

    def _run(self, user_id, stalwart_id, apply) -> bool:
        self.step = 'checks'
        self.wrote = []
        try:
            self._link(user_id, stalwart_id, apply)
            return True
        except Refused as ex:
            if not self.wrote:
                self._out(user_id, f'refused, nothing written: {ex}', err=True)
            else:
                self._out(user_id, f'incomplete: {ex}; written: {self.wrote}; re-running is safe', err=True)
        except Incomplete as ex:
            self._out(user_id, f'incomplete: {ex}; written: {self.wrote or "nothing"}; re-running is safe', err=True)
        except Exception as ex:
            detail = (
                ex.type if isinstance(ex, JMapError) else getattr(getattr(ex, 'response', None), 'status_code', None)
            )
            self._out(
                user_id,
                f'failed at {self.step}: {type(ex).__name__}{f" ({detail})" if detail else ""}; '
                f'written: {self.wrote or "nothing"}; re-running is safe',
                err=True,
            )
        return False

    def _out(self, user_id, text, err=False):
        stream = self.stderr if err else self.stdout
        stream.write(f'{user_id}: {text}')
        stream.flush()

    def _check_user(self, user):
        if not user.is_active or not user.has_active_subscription or user.plan_id is None:
            raise Refused('user is not active with an entitled subscription and a plan')
        if not user.oidc_id:
            raise Refused('user has no Keycloak id')
        if user.username != user.username.lower() or not user.username.endswith(f'@{self.domains[0]}'):
            raise Refused('username is not lowercase on the primary mail domain')
        quota = user.plan.mail_storage_bytes
        if not quota or quota <= 0:
            raise Refused('plan has no mail storage quota')
        return quota

    def _check_rows(self, user, principal_id, addresses):
        own_accounts = list(Account.objects.filter(user=user))
        if len(own_accounts) > 1:
            raise Refused('user has more than one Account row')
        if own_accounts and own_accounts[0].stalwart_id != principal_id:
            raise Refused('user has an Account row not linked to this principal')
        if Account.objects.filter(stalwart_id__in=stalwart_id_forms(principal_id)).exclude(user=user).exists():
            raise Refused('principal is linked to another user')
        if Account.objects.filter(name__iexact=user.username).exclude(user=user).exists():
            raise Refused('an Account row with this name belongs to another user')
        for address in addresses:
            for email in Email.objects.filter(address__iexact=address).select_related('account'):
                if email.account is None or email.account.user_id != user.pk:
                    raise Refused('an address belongs to another Account')
        return own_accounts[0] if own_accounts else None

    def _link(self, user_id, stalwart_id, apply):
        user = User.objects.select_related('plan').filter(uuid=user_id).first()
        if user is None:
            raise Refused('user not found')
        quota = self._check_user(user)
        local_part = user.username.split('@')[0]
        addresses = [f'{local_part}@{domain}' for domain in self.domains]

        try:
            principal = self.stalwart.get_account(user.username)
        except AccountNotFoundError:
            raise Refused('no Stalwart principal for this username')
        if principal.id != stalwart_id:
            raise Refused('Stalwart principal id differs from the expected id')
        if (principal.email_address or '').lower() != user.username:
            raise Refused('Stalwart principal address does not match the username')
        if type_of(principal) != 'User' or type_of(principal.roles) != 'User':
            raise Refused('Stalwart principal is not a plain user')
        if type_of(principal.permissions) != 'Inherit':
            raise Refused('Stalwart principal permissions are not Inherit')
        if principal.credentials:
            raise Refused('Stalwart principal has stored credentials')
        aliases = {}
        for alias in (principal.aliases or {}).values():
            aliases[(alias.full_address or '').lower()] = alias.enabled
        if set(aliases) - set(addresses):
            raise Refused(f'Stalwart principal has {len(set(aliases) - set(addresses))} unexpected alias(es)')
        if not all(aliases.values()):
            raise Refused('Stalwart principal has a disabled alias')
        missing_aliases = [address for address in addresses[1:] if address not in aliases]

        account = self._check_rows(user, principal.id, addresses)
        missing_rows = [address for address in addresses if not Email.objects.filter(address__iexact=address).exists()]

        try:
            keycloak_user = self.keycloak.get_user(user.oidc_id).json()
        except GetUserError:
            raise Refused('Keycloak user lookup failed')
        if not keycloak_user.get('enabled') or (keycloak_user.get('username') or '').lower() != user.username:
            raise Refused('Keycloak user is disabled or its username does not match')
        try:
            role = self.keycloak.get_realm_role(self.role_name)
        except RoleMappingError:
            raise Refused(f'realm role {self.role_name} lookup failed')
        has_role = self._has_role(user)

        current_quota = principal.quotas.max_disk_quota if principal.quotas else None
        self._out(
            user_id,
            f'principal {principal.id} created {principal.created_at} used {principal.used_disk_quota} bytes; '
            f'quota {current_quota} -> {quota}',
        )
        plan = []
        if missing_aliases:
            plan.append(f'add alias(es) on {", ".join(a.split("@")[1] for a in missing_aliases)} to the principal')
        if account is None:
            plan.append(f'create the Account row and {len(missing_rows)} Email row(s)')
        elif missing_rows:
            plan.append(f'create {len(missing_rows)} missing Email row(s)')
        if account is not None and account.quota != quota:
            plan.append('set the Account row quota')
        if current_quota != quota:
            plan.append('set the Stalwart quota')
        if not has_role:
            plan.append(f'grant {self.role_name}')
        if not plan:
            self._out(user_id, 'nothing to change')
            return
        if not apply:
            for step in plan:
                self._out(user_id, f'would {step}')
            self._out(user_id, f'dry run, nothing written; {len(plan)} change(s) pending')
            return

        if missing_aliases:
            self.step = 'add aliases'
            self.stalwart.save_email_addresses(user.username, missing_aliases)
            self.wrote.append('aliases')

        self.step = 'local rows'
        if self._write_rows(user_id, principal, quota, addresses):
            self.wrote.append('rows')

        if current_quota != quota:
            self.step = 'Stalwart quota'
            self.stalwart.update_quota(user.username, quota)
            self.wrote.append('quota')

        if not has_role:
            self.step = 'role grant'
            self.keycloak.grant_realm_role(user.oidc_id, self.role_name, role=role)
            self.wrote.append('role')

        self.step = 'verification'
        check = self.stalwart.get_account(user.username)
        check_aliases = {(alias.full_address or '').lower() for alias in (check.aliases or {}).values()}
        if check.id != principal.id:
            raise Incomplete('principal changed during the run')
        if not set(addresses[1:]) <= check_aliases:
            raise Incomplete('aliases are missing on the principal after the write')
        if (check.quotas.max_disk_quota if check.quotas else None) != quota:
            raise Incomplete('Stalwart quota does not match after the write')
        if user.account_set.get().email_set.filter(type=Email.EmailType.PRIMARY).count() != 1:
            raise Incomplete('primary Email row is missing')
        if not self._has_role(user):
            raise Incomplete(f'{self.role_name} is missing after the grant')
        self._out(user_id, 'done')

    def _has_role(self, user) -> bool:
        roles = self.keycloak.request(f'users/{user.oidc_id}/role-mappings/realm/composite', RequestMethods.GET)
        return any(role.get('name') == self.role_name for role in roles.json())

    def _write_rows(self, user_id, principal, quota, addresses) -> bool:
        now = datetime.datetime.now(datetime.UTC)
        wrote = False
        with transaction.atomic():
            locked = User.objects.select_for_update().select_related('plan').get(pk=user_id)
            if self._check_user(locked) != quota:
                raise Refused('plan changed during the run')
            account = self._check_rows(locked, principal.id, addresses)
            if account is None:
                account = Account.objects.create(
                    name=locked.username,
                    user=locked,
                    active=True,
                    quota=quota,
                    stalwart_id=principal.id,
                    stalwart_created_at=principal.created_at or now,
                    stalwart_updated_at=now,
                )
                wrote = True
            elif account.quota != quota:
                Account.objects.filter(pk=account.pk).update(quota=quota)
                wrote = True
            for index, address in enumerate(addresses):
                email_type = (Email.EmailType.PRIMARY if index == 0 else Email.EmailType.ALIAS).value
                existing = Email.objects.filter(address__iexact=address).first()
                if existing is None:
                    Email.objects.create(address=address, account=account, type=email_type)
                    wrote = True
                elif existing.type != email_type:
                    raise Refused('an existing Email row has the wrong type')
        return wrote
