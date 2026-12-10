"""JMap Stalwart client

This file contains 3 classes:
    - ``BaseJMAP``: which hosts some common classes, as well as some class level variables.
    - ``MailClientUserJMAP``: which is derived from BaseJMAP, and hosts the app password functionality. This requires
a user jwt since the interface for creating stalwart credentials aren't available from the admin api.
    - ``MailClientAdminJMAP``: also derived from BaseJMAP. This hosts basically everything else, and is almost a
clone of mail_client_interface/legacy. The main difference is some return types are pydantic'd, and some functions
were marked with a starting ``_`` to indicate they're not used outside of this class.

"""

import logging
import uuid
from abc import ABC
from typing import Optional, Type

import requests
import sentry_sdk
from cryptography.hazmat.primitives import _serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from django.conf import settings
from dns import rdatatype, zone
from pydantic import BaseModel, ValidationError
from redis import Redis

from thunderbird_accounts.mail.clients.jmap_client import JMAPClient
from thunderbird_accounts.mail.clients.mail_client_interface import (
    DkimSignatureStage,
    MailClientInterface,
    DNSRecordStatus,
    DomainVerificationErrors,
)
from thunderbird_accounts.mail.dkim import dkim_signatures_to_dns_records
from thunderbird_accounts.mail.dns import enrich_dns_records_with_status
from thunderbird_accounts.mail.exceptions import (
    AccountNotFoundError,
    AccountSetError,
    AppPasswordSetError,
    DomainAlreadyExistsError,
    DomainGetError,
    DomainNotFoundError,
    DomainSetError,
    FailedToCreateDKIM,
    IdentitySetError,
    InvalidJMapResponseError,
    JMapError,
    LookupKeySetError,
)
from thunderbird_accounts.mail.types import jmap, stalwart
from thunderbird_accounts.mail.types.jmap import Invocation, JMapRequest
from thunderbird_accounts.mail.types.stalwart import AppPassword, StalwartMethods, StalwartType


class BaseJMAP(ABC):
    client: JMAPClient
    account_id: Optional[str] = None
    primary_domain_id: Optional[str] = None

    def _get_user_client(
        self, username, user_token, auth_type: JMAPClient.AUTH_TYPES = JMAPClient.AUTH_TYPES.BEARER
    ) -> JMAPClient:
        client = JMAPClient(
            settings.STALWART_JMAP_API_URL,
            username,
            user_token,
            auth_type,
            verify_ssl=settings.VERIFY_PRIVATE_LINK_SSL,
        )
        # Make sure we retrieve the session
        client.get_session()
        return client

    def _get_session(self):
        session = self.client.get_session()

        # Retrieve our account from the primary account for jmap calls
        self.account_id = session.primary_accounts.get('urn:stalwart:jmap')
        if not self.account_id:
            self.account_id = list(session.accounts.keys())[0]

    def _get_primary_domain_id(self):
        """We cache the primary domain id at the moment to avoid having to retrieve it many times over.
        This runs during preflight check so we don't need to call it in here."""
        response = self.client.request(
            JMapRequest(
                using=[
                    'urn:ietf:params:jmap:core',
                    'urn:stalwart:jmap',
                ],
                method_calls=[
                    Invocation(
                        name=StalwartMethods.query(StalwartMethods.DOMAIN),
                        arguments={
                            'accountId': self.account_id,
                            'filter': {'name': settings.PRIMARY_EMAIL_DOMAIN},
                            'limit': 1,
                            'position': 0,
                            'calculateTotal': False,
                        },
                        method_call_id='0',
                    ),
                ],
            )
        )

        id_list = response.method_responses[0].arguments.get('ids', [])

        if len(id_list) == 0:
            return

        self.primary_domain_id = id_list[0]

    def _handle_jmap_error(self, error_obj: dict, error: Type[JMapError]) -> JMapError:
        """Pass it the error object, and it will set and return your exception"""
        error_type = error_obj.get('type')
        error_reason = error_obj.get('description')
        error_fields = error_obj.get('properties')
        return error(error_type, error_reason, error_fields)

    def preflight_check(self):
        if not self.account_id:
            self._get_session()
        if not self.primary_domain_id:
            self._get_primary_domain_id()

    def _debug_dump(self, name: str, data: dict):
        pass
        # with open(f'd_{name}.json', 'w') as fh:
        #    fh.write(json.dumps(data, indent=2))

    def _query_account_by_principal_id(self, principal_id: str, method_call_id: str = '0') -> Invocation:
        """Helper to return an Invocation object that will query the account by local part / primary domain id
        Optionally you can provide a custom method_call_id to reference in future Invocations.

        If method_call_id is left to the default value you can reference the id with:

        .. code-block:: python

        {'resultOf': '0', 'name': 'x:Account/query', 'path': '/ids'}

        """
        account_name = principal_id.split('@')[0]
        return Invocation(
            name=StalwartMethods.query(StalwartMethods.ACCOUNT),
            arguments={
                'accountId': self.account_id,
                'filter': {'name': account_name, 'domainId': self.primary_domain_id},
                'limit': 5,
                'position': 0,
                'calculateTotal': True,
            },
            method_call_id=method_call_id,
        )


class MailClientUserJMAP(BaseJMAP):
    """Some api endpoints are only accessible via the user's own token.
    We've split this out to a separate object to avoid conflating admin scoped functions with user scoped functions"""

    class SaveAppPasswordReturn(BaseModel):
        id: str
        secret: str

    def __init__(self, username, user_jwt: str):
        self.client = self._get_user_client(username, user_jwt, JMAPClient.AUTH_TYPES.BEARER)
        self.account_id = None
        self.primary_domain_id = None

    def get_identity(self) -> list[jmap.Identity]:
        """Retrieves and returns a list of jmap identities (display name, email, signature)"""
        self.preflight_check()
        response = self.client.request(
            JMapRequest(
                using=['urn:ietf:params:jmap:core', 'urn:ietf:params:jmap:submission'],
                method_calls=[
                    Invocation(
                        name='Identity/get',
                        arguments={
                            'accountId': self.account_id,
                        },
                        method_call_id='0',
                    ),
                ],
            )
        )
        self._debug_dump('get_identity', response.method_responses[0].arguments)

        if not response.method_responses or response.method_responses[0].arguments.get('total') == 0:
            raise RuntimeError('No identities found')

        identities = response.method_responses[0].arguments.get('list', [])

        try:
            return [jmap.Identity(**identity) for identity in identities]
        except ValidationError as ex:
            logging.warning('[MailClientUserJMAP.get_identity]: Failed pydantic validation!')
            sentry_sdk.capture_exception(ex)
            raise InvalidJMapResponseError(ex) from ex

    def get_app_passwords(self) -> list[AppPassword]:
        """Return the app passwords owned by the authenticated user."""
        self.preflight_check()
        response = self.client.request(
            JMapRequest(
                using=[
                    'urn:ietf:params:jmap:core',
                    'urn:stalwart:jmap',
                ],
                method_calls=[
                    Invocation(
                        name=StalwartMethods.get(StalwartMethods.APP_PASSWORD),
                        arguments={'accountId': self.account_id},
                        method_call_id='0',
                    ),
                ],
            )
        )

        if not response.method_responses:
            raise RuntimeError('Stalwart JMAP response did not include x:AppPassword/get')

        method_response = response.method_responses[0]
        if method_response.name == 'error':
            raise self._handle_jmap_error(method_response.arguments, AppPasswordSetError)

        try:
            return [AppPassword(**credential) for credential in method_response.arguments.get('list', [])]
        except ValidationError as ex:
            logging.warning('[MailClientUserJMAP.get_app_passwords]: Failed pydantic validation!')
            sentry_sdk.capture_exception(ex)
            raise InvalidJMapResponseError(ex) from ex

    def save_app_password(self, label: str) -> SaveAppPasswordReturn:
        """Create an app password with a given label and return the pkid and secret the server generates."""
        self.preflight_check()

        credentials = AppPassword(
            description=label,
            permissions=StalwartType(type='Inherit'),
            allowed_ips={},
        )

        temp_id = str(uuid.uuid4())
        response = self.client.request(
            JMapRequest(
                using=[
                    'urn:ietf:params:jmap:core',
                    'urn:stalwart:jmap',
                ],
                method_calls=[
                    Invocation(
                        name=StalwartMethods.set(StalwartMethods.APP_PASSWORD),
                        arguments={
                            'accountId': self.account_id,
                            'create': {
                                temp_id: {
                                    **credentials.model_dump(exclude_unset=True),
                                }
                            },
                        },
                        method_call_id='0',
                    ),
                ],
            )
        )

        self._debug_dump('set_app_password', response.method_responses[0].arguments)

        method_response = response.method_responses[0]
        error = method_response.arguments.get('notCreated')
        if error:
            raise self._handle_jmap_error(error.get(temp_id, {}), AppPasswordSetError)

        data = method_response.arguments.get('created', {}).get(temp_id, {})

        return self.SaveAppPasswordReturn(id=data.get('id'), secret=data.get('secret'))

    def delete_app_password(self, app_password_pkid: str | list[str]):
        """Remove one or more app passwords by their Stalwart ids."""
        self.preflight_check()
        app_password_pkids = [app_password_pkid] if isinstance(app_password_pkid, str) else app_password_pkid

        response = self.client.request(
            JMapRequest(
                using=[
                    'urn:ietf:params:jmap:core',
                    'urn:stalwart:jmap',
                ],
                method_calls=[
                    Invocation(
                        name=StalwartMethods.destroy(StalwartMethods.APP_PASSWORD),
                        arguments={'accountId': self.account_id, 'destroy': app_password_pkids},
                        method_call_id='0',
                    ),
                ],
            )
        )

        self._debug_dump('delete_app_password', response.method_responses[0].arguments)

        # Error during deletion
        data = response.method_responses[0].arguments.get('destroyed', [])
        error = response.method_responses[0].arguments.get('notDestroyed')
        if error:
            error_obj = list(error.values())[0]
            raise self._handle_jmap_error(error_obj, AppPasswordSetError)
        if set(data) != set(app_password_pkids):
            raise ValueError('Response does not include every requested app password id')

        return True

    def replace_app_password(self, label: str) -> SaveAppPasswordReturn:
        """Create a replacement and remove existing app passwords with the exact label."""
        existing_ids = [
            credential.id
            for credential in self.get_app_passwords()
            if credential.id and credential.description == label
        ]
        try:
            created = self.save_app_password(label)
        except AppPasswordSetError as ex:
            if ex.type != 'overQuota' or not existing_ids:
                raise
            # At maxAppPasswords the old credential has to go before its replacement can exist; a failed
            # re-create then leaves the user one password short, never locked out of rotating.
            self.delete_app_password(existing_ids)
            return self.save_app_password(label)

        if not existing_ids:
            return created

        try:
            self.delete_app_password(existing_ids)
        except Exception:
            try:
                self.delete_app_password(created.id)
            except Exception as cleanup_error:
                sentry_sdk.capture_exception(cleanup_error)
            raise

        return created


class MailClientAdminJMAP(MailClientInterface, BaseJMAP):
    """The JMap client for communication with Stalwart's Admin api.

    This class is nearly identical to ``mail_client_legacy`` which hosts the old pre-v0.16 api client. Some functions
    are return typed with pydantic types, and some functions are prefixed with ``_`` if they're not used outside of
    this class.

    Ideally this class will:
        - Return pydantic types for ``Get`` functions.
        - Return pkid (or list of pkids) for ``Create`` functions.
        - Return nothing for ``Update`` or ``Delete`` functions.

    Any errors should raise an appropriate custom exception type so they can be clearly caught.

    For easier navigation some sections have been marked such as ``# Section Name``.

    These sections are:
        - Domain
        - Account
        - Alias / Email Address
        - Lookup
        - DKIM
        - DNS
    """

    def __init__(self):
        # FIXME: Setup correct admin login
        self.client = self._get_user_client(
            settings.STALWART_JMAP_API_AUTH_USER,
            settings.STALWART_JMAP_API_AUTH_SECRET,
            JMAPClient.AUTH_TYPES.BASIC
            if settings.STALWART_JMAP_API_AUTH_METHOD == 'basic'
            else JMAPClient.AUTH_TYPES.BEARER,
        )
        self.account_id = None
        self.primary_domain_id = None

    def get_telemetry(self):
        """Return the session fetched while establishing the admin connection."""
        return self.client.get_session()

    def _alias_update_lock(self, principal_id: str):
        redis_client = Redis.from_url(settings.CACHES['default']['LOCATION'])
        return redis_client.lock(
            f'stalwart:alias-update:{principal_id.lower()}',
            timeout=settings.STALWART_ALIAS_UPDATE_LOCK_TIMEOUT,
            blocking_timeout=settings.STALWART_ALIAS_UPDATE_LOCK_BLOCKING_TIMEOUT,
        )

    def _get_domain_ids_by_name(self, emails: list[str]) -> dict[str, str]:
        """Return a dictionary keyed by domain name pointing to their domain id."""
        # Sort aliases by domain
        alias_domains = {}
        for email in emails:
            if '@' not in email:
                continue

            _, alias_domain = email.split('@')
            if not alias_domains.get(alias_domain):
                alias_domains[alias_domain] = [email]
                continue

            alias_domains[alias_domain].append(email)

        # Build our domain id query list
        domain_names = []
        if len(alias_domains):
            domain_names += [alias_domain for alias_domain in alias_domains.keys()]

        response = self.client.request(
            JMapRequest(
                using=[
                    'urn:ietf:params:jmap:core',
                    'urn:stalwart:jmap',
                ],
                method_calls=[
                    # x:Domain/query does not support OR filter,
                    # so we have to do a separate request for each domain
                    Invocation(
                        name=StalwartMethods.query(StalwartMethods.DOMAIN),
                        arguments={
                            'accountId': self.account_id,
                            'filter': {'name': domain_name},
                            'limit': 5,
                            'position': 0,
                            'calculateTotal': False,
                        },
                        method_call_id=str(idx),
                    )
                    for idx, domain_name in enumerate(domain_names)
                ],
            )
        )

        domain_ids_by_domain = {}

        debug_dump = []
        for idx, _r in enumerate(response.method_responses):
            debug_dump.append(_r.arguments)
            id_list = _r.arguments.get('ids', [])
            domain_name = domain_names[idx]
            # Previously examples have required a domain to exist before we attach it to an account
            if len(id_list) == 0:
                raise DomainNotFoundError(domain_name)
            domain_ids_by_domain[domain_name] = id_list[0]

        self._debug_dump('set_account-domain_query', {'_': debug_dump})

        return domain_ids_by_domain

    def _handle_destroy(self, method: StalwartMethods, pkid: str | list[str]) -> None:
        """Generic JMap destroy command, pass in your Stalwart method and a list of pkids."""
        if isinstance(pkid, str):
            pkid = [pkid]

        response = self.client.request(
            JMapRequest(
                using=[
                    'urn:ietf:params:jmap:core',
                    'urn:stalwart:jmap',
                ],
                method_calls=[
                    Invocation(
                        name=StalwartMethods.destroy(method),
                        arguments={
                            'accountId': self.account_id,
                            'destroy': pkid,
                        },
                        method_call_id='0',
                    ),
                ],
            )
        )

        self._debug_dump(f'{method.replace("/", "_")}_handle_destroy', response.method_responses[0].arguments)

        error = response.method_responses[0].arguments.get('notDestroyed')
        if not error:
            return

        error_obj = list(error.values())[0]
        raise self._handle_jmap_error(error_obj, DomainSetError)

    #
    # Domain
    #

    def _get_domains_by_id(self, domain_ids: str | list[str]) -> list[stalwart.Domain]:
        self.preflight_check()

        if isinstance(domain_ids, str):
            domain_ids = [domain_ids]

        response = self.client.request(
            JMapRequest(
                using=[
                    'urn:ietf:params:jmap:core',
                    'urn:stalwart:jmap',
                ],
                method_calls=[
                    Invocation(
                        name=StalwartMethods.get(StalwartMethods.DOMAIN),
                        arguments={
                            'accountId': self.account_id,
                            'ids': domain_ids,
                        },
                        method_call_id='1',
                    ),
                ],
            )
        )

        if not response.method_responses or response.method_responses[0].arguments.get('total') == 0:
            raise DomainNotFoundError(domain_ids[0])

        if response.method_responses[0].name == 'error':
            raise self._handle_jmap_error(response.method_responses[0].arguments, DomainGetError)

        data = response.method_responses[0].arguments.get('list', [])
        self._debug_dump('_get_domains_by_id', response.method_responses[0].arguments)

        try:
            return [stalwart.Domain(**domain) for domain in data]
        except ValidationError as ex:
            logging.warning(f'[MailClient._get_domains_by_id({domain_ids}]: Failed pydantic validation!')
            sentry_sdk.capture_exception(ex)
            raise InvalidJMapResponseError(ex) from ex

    def get_domains_by_id(self, domain_ids: list[str]) -> list[stalwart.Domain]:
        """Return the Stalwart domains with the given ids. Ids that do not exist in Stalwart are skipped.

        :raises DomainGetError: If Stalwart answers a read with an error."""
        domains = []
        page_size = settings.STALWART_REGISTRY_PAGE_SIZE
        for start in range(0, len(domain_ids), page_size):
            try:
                domains += self._get_domains_by_id(domain_ids[start : start + page_size])
            except DomainNotFoundError:
                continue
        return domains

    def get_domain(self, domain: str) -> stalwart.Domain:
        """Retrieve a :any thunderbird_accounts.mail.types.stalwart.Domain:
        object from a given domain name.

        :raises DomainNotFoundError: If the domain is not found within Stalwart.
        :raises InvalidJMapResponseError: If the response from Stalwart presents a malformed Domain object."""
        self.preflight_check()

        response = self.client.request(
            JMapRequest(
                using=[
                    'urn:ietf:params:jmap:core',
                    'urn:stalwart:jmap',
                ],
                method_calls=[
                    Invocation(
                        name=StalwartMethods.query(StalwartMethods.DOMAIN),
                        arguments={
                            'accountId': self.account_id,
                            'filter': {'name': domain},
                            'limit': 25,
                            'position': 0,
                            'calculateTotal': True,
                        },
                        method_call_id='0',
                    ),
                    Invocation(
                        name=StalwartMethods.get(StalwartMethods.DOMAIN),
                        arguments={
                            'accountId': self.account_id,
                            '#ids': {'resultOf': '0', 'name': 'x:Domain/query', 'path': '/ids'},
                        },
                        method_call_id='1',
                    ),
                ],
            )
        )

        if not response.method_responses or response.method_responses[0].arguments.get('total') == 0:
            raise DomainNotFoundError(domain)

        data = response.method_responses[1].arguments.get('list', [])[0]
        self._debug_dump('get_domain', response.method_responses[1].arguments)

        try:
            return stalwart.Domain(**data)
        except ValidationError as ex:
            logging.warning(f'[MailClient.get_domain({domain}]: Failed pydantic validation!')
            sentry_sdk.capture_exception(ex)
            raise InvalidJMapResponseError(ex) from ex

    def create_domain(self, domain, description='', **kwargs) -> jmap.Id:
        self.preflight_check()

        # Compat
        is_enabled = kwargs.get('is_enabled', True)

        # If description is an empty string make it none
        if not description.strip():
            description = None

        # If the domain already exists, we ignore and return None
        try:
            self.get_domain(domain)
            raise DomainAlreadyExistsError(domain)
        except DomainNotFoundError:
            pass

        domain = stalwart.DomainCreate(
            name=domain,
            is_enabled=is_enabled,
            description=description,
            aliases={},
            certificate_management=stalwart.StalwartType(type='Manual'),
            dkim_management=stalwart.StalwartType(type='Manual'),
            dns_management=stalwart.StalwartType(type='Manual'),
            sub_addressing=stalwart.StalwartType(type='Enabled'),
        )

        temp_id = str(uuid.uuid4())
        response = self.client.request(
            JMapRequest(
                using=[
                    'urn:ietf:params:jmap:core',
                    'urn:stalwart:jmap',
                ],
                method_calls=[
                    Invocation(
                        name=StalwartMethods.set(StalwartMethods.DOMAIN),
                        arguments={
                            'accountId': self.account_id,
                            'create': {temp_id: domain.model_dump(exclude_unset=True)},
                        },
                        method_call_id='0',
                    ),
                ],
            )
        )

        self._debug_dump('create_domain', response.method_responses[0].arguments)

        error = response.method_responses[0].arguments.get('notCreated')
        if error:
            error_obj = error.get(temp_id, {})
            raise self._handle_jmap_error(error_obj, DomainSetError)

        data = response.method_responses[0].arguments.get('created', {})

        stalwart_pkid = data.get(temp_id, {}).get('id')

        # Just in case the account was not created and Stalwart missed an error check
        if not stalwart_pkid:
            raise DomainNotFoundError(domain)

        # Return the pkid
        return stalwart_pkid

    def update_domain(self, domain_name: str, data: stalwart.DomainUpdate):
        domain = self.get_domain(domain_name)
        if not domain.id:
            raise DomainNotFoundError(domain_name)

        response = self.client.request(
            JMapRequest(
                using=[
                    'urn:ietf:params:jmap:core',
                    'urn:stalwart:jmap',
                ],
                method_calls=[
                    Invocation(
                        name=StalwartMethods.set(StalwartMethods.DOMAIN),
                        arguments={
                            'accountId': self.account_id,
                            'update': {
                                domain.id: {
                                    **data.model_dump(exclude_unset=True),
                                }
                            },
                        },
                        method_call_id='0',
                    ),
                ],
            )
        )

        data = response.method_responses[0].arguments.get('updated', {})
        self._debug_dump('update_domain', data)

        # I've never seen this return anything useful tbh, but we'll return a generic dict for now.
        return data

    def delete_domain(self, domain_name: str) -> None:
        # Allow DomainNotFound to raise if the domain is not found
        domain = self.get_domain(domain_name)
        if not domain.id:
            raise DomainNotFoundError(domain_name)

        self.delete_dkim(domain_name)
        self._handle_destroy(StalwartMethods.DOMAIN, domain.id)

    #
    # Account
    #

    def list_principals(self) -> list[dict]:
        self.preflight_check()

        response = self.client.request(
            JMapRequest(
                using=[
                    'urn:ietf:params:jmap:core',
                    'urn:stalwart:jmap',
                ],
                method_calls=[
                    Invocation(
                        name=StalwartMethods.query(StalwartMethods.ACCOUNT),
                        arguments={
                            'accountId': self.account_id,
                            'limit': 100,
                            'position': 0,
                            'calculateTotal': False,
                        },
                        method_call_id='0',
                    ),
                    Invocation(
                        name=StalwartMethods.get(StalwartMethods.ACCOUNT),
                        arguments={
                            'accountId': self.account_id,
                            '#ids': {'resultOf': '0', 'name': 'x:Account/query', 'path': '/ids'},
                        },
                        method_call_id='1',
                    ),
                ],
            )
        )

        principals = response.method_responses[1].arguments.get('list', [])
        domain_names = self._domain_names_by_id(
            {alias['domainId'] for principal in principals for alias in (principal.get('aliases') or {}).values()}
        )

        # Legacy principal shape, which is what the admin listing reads.
        return [
            {
                'id': principal.get('id'),
                'name': principal.get('name'),
                'type': principal.get('@type'),
                'description': principal.get('description'),
                'emails': [
                    email
                    for email in (
                        principal.get('emailAddress'),
                        *[
                            f'{alias["name"]}@{domain_names[alias["domainId"]]}'
                            for alias in (principal.get('aliases') or {}).values()
                        ],
                    )
                    if email
                ],
                'roles': [role for role in [(principal.get('roles') or {}).get('@type')] if role],
                'members': principal.get('memberGroupIds') or [],
                'quota': (principal.get('quotas') or {}).get('maxDiskQuota'),
                'usedQuota': principal.get('usedDiskQuota'),
            }
            for principal in principals
        ]

    def _domain_names_by_id(self, domain_ids: set[str]) -> dict[str, str]:
        if not domain_ids:
            return {}
        return {domain.id: domain.name for domain in self._get_domains_by_id(list(domain_ids))}

    def get_account(self, principal_id: str) -> stalwart.Account:
        """Retrieve an :any thunderbird_accounts.mail.types.stalwart.Account: from a given
        primary thundermail address.

        :raises AccountNotFoundError: If the account is not found within Stalwart.
        :raises InvalidJMapResponseError: If the response from Stalwart presents a malformed AccountType object."""
        self.preflight_check()

        response = self.client.request(
            JMapRequest(
                using=[
                    'urn:ietf:params:jmap:core',
                    'urn:stalwart:jmap',
                ],
                method_calls=[
                    self._query_account_by_principal_id(principal_id),
                    Invocation(
                        name=StalwartMethods.get(StalwartMethods.ACCOUNT),
                        arguments={
                            'accountId': self.account_id,
                            '#ids': {'resultOf': '0', 'name': 'x:Account/query', 'path': '/ids'},
                        },
                        method_call_id='1',
                    ),
                ],
            )
        )

        if not response.method_responses or response.method_responses[0].arguments.get('total') == 0:
            raise AccountNotFoundError(principal_id)

        data = response.method_responses[1].arguments.get('list', [])[0]
        self._debug_dump('get_account', response.method_responses[1].arguments)

        aliases = data.get('aliases', {}).values()
        domain_names = self._domain_names_by_id({alias['domainId'] for alias in aliases})
        for alias in aliases:
            alias['full_address'] = f'{alias["name"]}@{domain_names[alias["domainId"]]}'

        try:
            return stalwart.Account(**data)
        except ValidationError as ex:
            logging.warning(f'[MailClient.get_account({principal_id}]: Failed pydantic validation!')
            sentry_sdk.capture_exception(ex)
            raise InvalidJMapResponseError(ex)

    def create_account(
        self,
        emails: list[str],
        principal_id: str,
        full_name: Optional[str] = None,
        app_password: Optional[str] = None,
        quota: Optional[int] = None,
    ) -> jmap.Id:
        """Creates a Stalwart Account object from the given values. Domains for aliases need to be created
        ahead of time.

        Note: App password is deprecated, it's not used within actual working code and so we'll remove it soon.

        :raises RuntimeError: If app_password is any value except for None.
        :raises DomainNotFoundError: If an email alias domain is not found within Stalwart.
        :raises AccountSetError: If there was an error with Stalwart or one of our parameters in the request.
        :raises AccountNotFoundError: If somehow the account was created but no id was returned."""
        self.preflight_check()

        if app_password:
            raise RuntimeError('app_password is a deprecated property and cannot be used.')

        account_name, account_domain = principal_id.split('@')

        domain_ids_by_domain = self._get_domain_ids_by_name([principal_id, *emails])

        alias_emails = [email for email in emails if email != principal_id]
        aliases = {
            str(idx): stalwart.EmailAlias(
                enabled=True, name=email.split('@')[0], domain_id=domain_ids_by_domain[email.split('@')[1]]
            )
            for idx, email in enumerate(alias_emails)
        }
        data = stalwart.Account(
            type=stalwart.Account.Types.USER.value,
            name=account_name,
            description=full_name,
            encryption_at_rest=stalwart.StalwartType(type='Disabled'),
            roles=stalwart.StalwartType(type='User'),
            permissions=stalwart.StalwartType(type='Inherit'),
            domain_id=domain_ids_by_domain[account_domain],
            aliases=aliases,
            # Stalwart rejects an explicit null; leave the field unset for an account without a quota.
            **({'quotas': stalwart.StorageQuota(max_disk_quota=quota)} if quota else {}),
        )

        temp_id = str(uuid.uuid4())
        response = self.client.request(
            JMapRequest(
                using=[
                    'urn:ietf:params:jmap:core',
                    'urn:stalwart:jmap',
                ],
                method_calls=[
                    Invocation(
                        name=StalwartMethods.set(StalwartMethods.ACCOUNT),
                        arguments={
                            'accountId': self.account_id,
                            'create': {
                                temp_id: {
                                    **data.model_dump(exclude_unset=True),
                                }
                            },
                        },
                        method_call_id='0',
                    ),
                ],
            )
        )

        error = response.method_responses[0].arguments.get('notCreated')
        if error:
            error_obj = error.get(temp_id, {})
            raise self._handle_jmap_error(error_obj, AccountSetError)

        data = response.method_responses[0].arguments.get('created', {})
        self._debug_dump('set_account', response.method_responses[0].arguments)

        stalwart_pkid = data.get(temp_id, {}).get('id')

        # Just in case the account was not created and Stalwart missed an error check
        if not stalwart_pkid:
            raise AccountNotFoundError(principal_id)

        return stalwart_pkid

    def update_account(self, principal_id: str, data: stalwart.AccountUpdate) -> dict:
        """"""
        self.preflight_check()

        response = self.client.request(
            JMapRequest(
                using=[
                    'urn:ietf:params:jmap:core',
                    'urn:stalwart:jmap',
                ],
                method_calls=[self._query_account_by_principal_id(principal_id)],
            )
        )

        if not response.method_responses or response.method_responses[0].arguments.get('total') == 0:
            raise AccountNotFoundError(principal_id)

        stalwart_pkid = response.method_responses[0].arguments.get('ids', [])[0]

        response = self.client.request(
            JMapRequest(
                using=[
                    'urn:ietf:params:jmap:core',
                    'urn:stalwart:jmap',
                ],
                method_calls=[
                    Invocation(
                        name=StalwartMethods.set(StalwartMethods.ACCOUNT),
                        arguments={
                            'accountId': self.account_id,
                            'update': {
                                stalwart_pkid: {
                                    **data.model_dump(exclude_unset=True),
                                }
                            },
                        },
                        method_call_id='0',
                    ),
                ],
            )
        )

        error = response.method_responses[0].arguments.get('notUpdated')
        if error:
            error_obj = list(error.values())[0]
            raise self._handle_jmap_error(error_obj, AccountSetError)

        data = response.method_responses[0].arguments.get('updated', {})
        self._debug_dump('patch_account', data)

        # I've never seen this return anything useful tbh, but we'll return a generic dict for now.
        return data

    def clear_app_passwords(self, principal_id: str) -> list[str]:
        """Destroy every app password on the account and return the destroyed ids.

        The admin addresses another account's credentials through x:AppPassword with that account's id; the
        get/set pair is chained with a result reference so the list cannot change between the two."""
        self.preflight_check()

        account = self.get_account(principal_id)
        response = self.client.request(
            JMapRequest(
                using=['urn:ietf:params:jmap:core', 'urn:stalwart:jmap'],
                method_calls=[
                    Invocation(
                        name=StalwartMethods.get(StalwartMethods.APP_PASSWORD),
                        arguments={'accountId': account.id, 'properties': ['id']},
                        method_call_id='0',
                    ),
                    Invocation(
                        name=StalwartMethods.set(StalwartMethods.APP_PASSWORD),
                        arguments={
                            'accountId': account.id,
                            '#destroy': {
                                'resultOf': '0',
                                'name': StalwartMethods.get(StalwartMethods.APP_PASSWORD),
                                'path': '/list/*/id',
                            },
                        },
                        method_call_id='1',
                    ),
                ],
            )
        )
        result = response.method_responses[1].arguments
        error = result.get('notDestroyed')
        if error:
            raise self._handle_jmap_error(list(error.values())[0], AppPasswordSetError)
        return result.get('destroyed') or []

    def delete_account(self, principal_id: str) -> None:
        """
        Deletes a Stalwart account from the given thundermail address.

        :raises AccountNotFoundError: If the account you're trying to delete does not exist.
        :raises AccountSetError: If there was a problem during the deletion process."""
        self.preflight_check()

        account = self.get_account(principal_id)
        response = self.client.request(
            JMapRequest(
                using=[
                    'urn:ietf:params:jmap:core',
                    'urn:stalwart:jmap',
                ],
                method_calls=[
                    Invocation(
                        name=StalwartMethods.destroy(StalwartMethods.ACCOUNT),
                        arguments={
                            'accountId': self.account_id,
                            'destroy': [account.id],
                        },
                        method_call_id='0',
                    ),
                ],
            )
        )

        # Error during deletion
        error = response.method_responses[0].arguments.get('notDestroyed')
        if error:
            error_obj = list(error.values())[0]
            raise self._handle_jmap_error(error_obj, AccountSetError)

        data = response.method_responses[0].arguments.get('destroyed', {})
        self._debug_dump('delete_account', data)

    def update_individual(
        self,
        principal_id: str,
        primary_email_address: Optional[str] = None,
        full_name: Optional[str] = None,
    ) -> None:
        """Updates Stalwart and changes their primary email address and/or full name"""

        # Only set fields may reach the patch: Stalwart rejects the whole update if name is sent as null.
        fields = {}
        if primary_email_address:
            local_part, domain_name = primary_email_address.split('@')
            fields['name'] = local_part
            fields['domain_id'] = self._get_domain_ids_by_name([primary_email_address])[domain_name]
        if full_name:
            fields['description'] = full_name

        if not fields:
            raise ValueError('You must provide at least one field to change.')

        self.update_account(principal_id, stalwart.AccountUpdate(**fields))

    def rename_identities(self, principal_id: str, old_name: str, new_name: str) -> int:
        """Rename the account's JMAP identities whose name is old_name, and return how many changed.
        Identities with any other name are left alone, since mail clients can create and rename their own.

        Stalwart copies the account description into an identity's name when it creates the identity and does
        not update it afterwards. Acting on another account's identities requires the `impersonate` permission.

        :raises AccountNotFoundError: If the account is not found within Stalwart.
        :raises IdentitySetError: If Stalwart rejects the identity read or update."""
        if old_name == new_name:
            return 0

        self.preflight_check()

        response = self.client.request(
            JMapRequest(
                using=['urn:ietf:params:jmap:core', 'urn:stalwart:jmap'],
                method_calls=[self._query_account_by_principal_id(principal_id)],
            )
        )

        if not response.method_responses or response.method_responses[0].arguments.get('total') == 0:
            raise AccountNotFoundError(principal_id)

        stalwart_pkid = response.method_responses[0].arguments.get('ids', [])[0]
        using = ['urn:ietf:params:jmap:core', 'urn:ietf:params:jmap:submission']

        response = self.client.request(
            JMapRequest(
                using=using,
                method_calls=[
                    Invocation(
                        name='Identity/get',
                        arguments={'accountId': stalwart_pkid, 'properties': ['name']},
                        method_call_id='0',
                    ),
                ],
            )
        )

        method_response = response.method_responses[0]
        if method_response.name == 'error':
            raise self._handle_jmap_error(method_response.arguments, IdentitySetError)

        identity_ids = [
            identity['id'] for identity in method_response.arguments.get('list', []) if identity.get('name') == old_name
        ]
        if not identity_ids:
            return 0

        response = self.client.request(
            JMapRequest(
                using=using,
                method_calls=[
                    Invocation(
                        name='Identity/set',
                        arguments={
                            'accountId': stalwart_pkid,
                            'update': {identity_id: {'name': new_name} for identity_id in identity_ids},
                        },
                        method_call_id='0',
                    ),
                ],
            )
        )

        method_response = response.method_responses[0]
        if method_response.name == 'error':
            raise self._handle_jmap_error(method_response.arguments, IdentitySetError)

        error = method_response.arguments.get('notUpdated')
        if error:
            raise self._handle_jmap_error(list(error.values())[0], IdentitySetError)

        return len(identity_ids)

    def update_quota(self, principal_id: str, quota: int) -> None:
        account = stalwart.AccountUpdate(**{'quotas/maxDiskQuota': quota})
        self.update_account(principal_id, account)

    def set_account_active(self, principal_id: str, active: bool) -> None:
        """Deactivate/Reactivate using role permissions, which every login path uses.
        `emailReceive` is kept. See docs/admin/users.md for rationale.

        Reactivation is a reset, not an inverse. If we start using non-default permissions,
        the distinction may matter."""
        if active:
            permissions = stalwart.AccountPermissions(type='Inherit')
        else:
            permissions = stalwart.AccountPermissions(
                type='Merge', enabled_permissions={}, disabled_permissions={'authenticate': True}
            )

        self.update_account(principal_id, stalwart.AccountUpdate(permissions=permissions))

    #
    # Alias / Email Address
    #

    def get_catch_all_addresses(self, recipient_addresses: list[str], domain_ids: list[str]) -> list[str]:
        """Return a catch-all alias (``@domain``) for each Stalwart domain id in ``domain_ids`` whose
        catchAllAddress is one of ``recipient_addresses``. Ids that do not exist in Stalwart are skipped."""
        if not recipient_addresses or not domain_ids:
            return []

        try:
            domains = self._get_domains_by_id(domain_ids)
        except DomainNotFoundError:
            return []

        recipients = {address.lower() for address in recipient_addresses}
        return [
            f'@{domain.name}'
            for domain in domains
            if domain.catch_all_address and domain.catch_all_address.lower() in recipients
        ]

    def save_email_addresses(self, principal_id: str, emails: str | list[str]) -> None:
        """Saves a list of new aliases to Stalwart.
        We need to first look-up the existing stalwart account to get a fresh list of aliases,
        then we retrieve domain ids to apply domains.

        FIXME: This does not check for dupes yet."""
        if isinstance(emails, str):
            emails = [emails]

        if len(emails) == 0:
            return

        account_emails = []
        for email in emails:
            local_part, domain_name = email.split('@', 1)
            if local_part:
                account_emails.append(email)
            else:
                self.update_domain(
                    domain_name,
                    stalwart.DomainUpdate(catch_all_address=principal_id),
                )

        if not account_emails:
            return

        with self._alias_update_lock(principal_id):
            # Retrieve a fresh list of our aliases
            account = self.get_account(principal_id)

            domain_ids_by_name = self._get_domain_ids_by_name(account_emails)

            first_id = 0
            if account.aliases:
                first_id = max(map(int, account.aliases.keys())) + 1

            # We're forming json pointer paths here, in this case `aliases/0: { ... data to update ... }`
            # if we pass the entire "list" it will simply replace everything.
            aliases = {
                f'aliases/{first_id + idx}': stalwart.EmailAlias(
                    name=alias.split('@')[0], domain_id=domain_ids_by_name[alias.split('@')[1]], enabled=True
                )
                for idx, alias in enumerate(account_emails)
            }
            account_update = stalwart.AccountUpdate(**aliases)  # ty: ignore[invalid-argument-type]
            self.update_account(principal_id, account_update)

    def replace_email_addresses(self, principal_id: str, emails: list[tuple[str, str]]) -> None:
        """Previously we replaced email addresses. That's fine,
        but for now let's just delete the old and add in the new."""
        to_remove, to_add = zip(*emails)
        self.delete_email_addresses(principal_id, list(to_remove))
        self.save_email_addresses(principal_id, list(to_add))

    def delete_email_addresses(self, principal_id: str, emails: str | list[str]) -> None:
        if isinstance(emails, str):
            emails = [emails]

        if len(emails) == 0:
            return

        account_emails = []
        for email in emails:
            local_part, domain_name = email.split('@', 1)
            if local_part:
                account_emails.append(email)
            else:
                self.update_domain(
                    domain_name,
                    stalwart.DomainUpdate(catch_all_address=None),
                )

        if not account_emails:
            return

        with self._alias_update_lock(principal_id):
            # Retrieve a fresh list of our aliases
            account = self.get_account(principal_id)
            domain_ids_by_name = self._get_domain_ids_by_name(account_emails)

            if not account.aliases:
                return  # EmailNotFound

            # Gross double loop to find a match between saved aliases, and aliases to remove / domain_ids
            ids_to_remove = []
            for idx, alias in account.aliases.items():
                for email in account_emails:
                    local_part, domain_name = email.split('@')
                    domain_id = domain_ids_by_name.get(domain_name)
                    if not domain_id:
                        continue
                    if alias.name == local_part and alias.domain_id == domain_id:
                        ids_to_remove.append(idx)

            # None out the aliases in question
            aliases = {f'aliases/{idx}': None for idx in ids_to_remove}
            account_update = stalwart.AccountUpdate(**aliases)
            self.update_account(principal_id, account_update)

    #
    # Lookup
    #

    def create_lookup_key(self, namespace: str, key: str) -> jmap.Id:
        """Upsert ``key`` to the in-memory lookup set ``namespace`` and return its Stalwart id
        there keeps its id. The change is not live until :any:`reload_lookup_stores` runs.

        :raises LookupKeySetError: If Stalwart rejects the key."""
        self.preflight_check()

        temp_id = str(uuid.uuid4())
        response = self.client.request(
            JMapRequest(
                using=['urn:ietf:params:jmap:core', 'urn:stalwart:jmap'],
                method_calls=[
                    Invocation(
                        name=StalwartMethods.set(StalwartMethods.MEMORY_LOOKUP_KEY),
                        arguments={
                            'accountId': self.account_id,
                            'create': {temp_id: {'namespace': namespace, 'key': key, 'isGlobPattern': False}},
                        },
                        method_call_id='0',
                    ),
                ],
            )
        )

        result = response.method_responses[0].arguments
        error = (result.get('notCreated') or {}).get(temp_id)
        if error:
            # (namespace, key) is unique in Stalwart, and the violation names the object holding it.
            existing_id = (error.get('objectId') or {}).get('id')
            if error.get('type') == 'primaryKeyViolation' and existing_id:
                return existing_id
            raise self._handle_jmap_error(error, LookupKeySetError)

        pkid = ((result.get('created') or {}).get(temp_id) or {}).get('id')
        if not pkid:
            raise self._handle_jmap_error(result, LookupKeySetError)
        return pkid

    def delete_lookup_key(self, pkid: str | list[str]) -> None:
        """Remove lookup keys by Stalwart id. Ids that no longer exist are ignored. The change is not live
        until :any:`reload_lookup_stores` runs.

        :raises LookupKeySetError: If Stalwart refuses to remove a key."""
        self.preflight_check()

        pkids = [pkid] if isinstance(pkid, str) else pkid
        # Stalwart rejects a set request over its maxObjectsInSet.
        batch_size = settings.STALWART_REGISTRY_SET_BATCH_SIZE
        for start in range(0, len(pkids), batch_size):
            response = self.client.request(
                JMapRequest(
                    using=['urn:ietf:params:jmap:core', 'urn:stalwart:jmap'],
                    method_calls=[
                        Invocation(
                            name=StalwartMethods.destroy(StalwartMethods.MEMORY_LOOKUP_KEY),
                            arguments={'accountId': self.account_id, 'destroy': pkids[start : start + batch_size]},
                            method_call_id='0',
                        ),
                    ],
                )
            )

            result = response.method_responses[0].arguments
            if response.method_responses[0].name == 'error':
                raise self._handle_jmap_error(result, LookupKeySetError)
            for error in (result.get('notDestroyed') or {}).values():
                if error.get('type') != 'notFound':
                    raise self._handle_jmap_error(error, LookupKeySetError)

    def remove_lookup_key(self, namespace: str, key: str) -> None:
        """Remove ``key`` from the in-memory lookup set ``namespace``, whether or not it is there. Stalwart
        can only search lookup keys by namespace, so the id is found by listing it.

        :raises LookupKeySetError: If Stalwart refuses."""
        pkid = self.list_lookup_keys(namespace).get(key)
        if pkid:
            self.delete_lookup_key(pkid)

    def list_lookup_keys(self, namespace: str) -> dict[str, jmap.Id]:
        """Return every key in the in-memory lookup set ``namespace``, mapped to its Stalwart id."""
        self.preflight_check()

        keys = {}
        position = 0
        while True:
            response = self.client.request(
                JMapRequest(
                    using=['urn:ietf:params:jmap:core', 'urn:stalwart:jmap'],
                    method_calls=[
                        Invocation(
                            name=StalwartMethods.query(StalwartMethods.MEMORY_LOOKUP_KEY),
                            arguments={
                                'accountId': self.account_id,
                                'filter': {'namespace': namespace},
                                'limit': settings.STALWART_REGISTRY_PAGE_SIZE,
                                'position': position,
                                'sort': [{'property': 'id', 'isAscending': True}],
                                'calculateTotal': False,
                            },
                            method_call_id='0',
                        ),
                        Invocation(
                            name=StalwartMethods.get(StalwartMethods.MEMORY_LOOKUP_KEY),
                            arguments={
                                'accountId': self.account_id,
                                '#ids': {
                                    'resultOf': '0',
                                    'name': StalwartMethods.query(StalwartMethods.MEMORY_LOOKUP_KEY),
                                    'path': '/ids',
                                },
                            },
                            method_call_id='1',
                        ),
                    ],
                )
            )

            for method_response in response.method_responses:
                if method_response.name == 'error':
                    raise self._handle_jmap_error(method_response.arguments, LookupKeySetError)

            ids = response.method_responses[0].arguments.get('ids') or []
            for entry in response.method_responses[1].arguments.get('list') or []:
                # The filter is a search index, so the namespace is checked again here.
                if entry.get('namespace') == namespace:
                    keys[entry['key']] = entry['id']

            if len(ids) < settings.STALWART_REGISTRY_PAGE_SIZE:
                return keys
            position += len(ids)

    def reload_lookup_stores(self) -> None:
        """Make Stalwart rebuild its in-memory lookup stores from the stored lookup keys.

        :raises LookupKeySetError: If Stalwart does not run the reload."""
        self.preflight_check()

        temp_id = str(uuid.uuid4())
        response = self.client.request(
            JMapRequest(
                using=['urn:ietf:params:jmap:core', 'urn:stalwart:jmap'],
                method_calls=[
                    Invocation(
                        name=StalwartMethods.set(StalwartMethods.ACTION),
                        arguments={
                            'accountId': self.account_id,
                            'create': {temp_id: {'@type': 'ReloadLookupStores'}},
                        },
                        method_call_id='0',
                    ),
                ],
            )
        )

        result = response.method_responses[0].arguments
        if response.method_responses[0].name == 'error':
            raise self._handle_jmap_error(result, LookupKeySetError)
        error = (result.get('notCreated') or {}).get(temp_id)
        if error:
            raise self._handle_jmap_error(error, LookupKeySetError)

    #
    # DKIM
    #

    def _get_dkim_dns_records(self, domain_name: str) -> list[stalwart.DnsRecord]:
        return [
            record
            for record in self._get_dns_records(domain_name)
            if record.type == 'TXT' and '_domainkey' in (record.name or '')
        ]

    def _get_dkim_selectors(self, domain_name: str) -> set[str]:
        """Return DKIM selectors already present in Stalwart's DNS records."""
        selectors = set()
        domain_name = domain_name.rstrip('.').lower()
        suffix = f'._domainkey.{domain_name}'

        for record in self._get_dkim_dns_records(domain_name):
            if record.type != 'TXT':
                continue

            record_name = (record.name or '').rstrip('.').lower()
            if not record_name.endswith(suffix):
                continue

            selector = record_name[: -len(suffix)]
            if selector:
                selectors.add(selector)

        return selectors

    def create_dkim(self, domain, stage: DkimSignatureStage = DkimSignatureStage.PENDING, algorithms=None):
        """Creates either a ed25519 or rsa dkim signature including private key that is submitted to Stalwart.

        FIXME: This function can be optimized to do both creations in one request, but for now it's split up."""
        dkim_algorithms = settings.STALWART_DKIM_ALGOS if algorithms is None else algorithms

        try:
            domain_obj = self.get_domain(domain)
        except DomainNotFoundError:
            raise

        pkid_list = []
        responses = []
        for algorithm in dkim_algorithms:
            selector = settings.STALWART_DKIM_ALGO_SELECTORS.get(algorithm)

            # cryptography's types are not really compatible with each other,
            # but they overlap enough for this to work.
            if algorithm == 'Ed25519':
                dkim_type = stalwart.DkimSignature.Types.DKIM1_Ed25519_SHA_256
                private_key = Ed25519PrivateKey.generate()
            elif algorithm == 'Rsa':
                dkim_type = stalwart.DkimSignature.Types.DKIM1_RSA_SHA_256
                private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            else:
                logging.warning(f'Unknown algorithm {algorithm}. DkimSignature creation is being skipped.')
                continue

            signature = stalwart.DkimSignature1(
                type=dkim_type.value,
                selector=selector,
                domain_id=domain_obj.id,
                stage=(
                    stage.value if settings.STALWART_DKIM_STAGE_MANAGEMENT_ENABLED else DkimSignatureStage.ACTIVE.value
                ),
                private_key=stalwart.SecretText(
                    type='Text',
                    secret=private_key.private_bytes(
                        encoding=_serialization.Encoding.PEM,
                        format=_serialization.PrivateFormat.PKCS8,
                        encryption_algorithm=_serialization.NoEncryption(),
                    ),
                ),
            )

            temp_id = str(uuid.uuid4())
            try:
                response = self.client.request(
                    JMapRequest(
                        using=[
                            'urn:ietf:params:jmap:core',
                            'urn:stalwart:jmap',
                        ],
                        method_calls=[
                            Invocation(
                                name=StalwartMethods.set(StalwartMethods.DKIM_SIGNATURE),
                                arguments={
                                    'accountId': self.account_id,
                                    'create': {
                                        temp_id: {**signature.model_dump(exclude_unset=True)},
                                    },
                                },
                                method_call_id='0',
                            ),
                        ],
                    )
                )

                error = response.method_responses[0].arguments.get('notCreated')
                if error:
                    error_obj = error.get(temp_id, {})
                    raise self._handle_jmap_error(error_obj, DomainSetError)

                data = response.method_responses[0].arguments.get('created', {})

                stalwart_pkid = data.get(temp_id, {}).get('id')
                responses.append(data)
                if not stalwart_pkid:
                    raise FailedToCreateDKIM(algorithm, domain, 'pkid not found')
                pkid_list.append(stalwart_pkid)
            except requests.RequestException as exc:
                raise FailedToCreateDKIM(algorithm, domain, str(exc)) from exc

        self._debug_dump('create_dkim', {'_': responses})

        # Return the pkid
        return pkid_list

    def get_dkim_signatures(self, domain_name: str) -> list[stalwart.DkimSignature]:
        self.preflight_check()

        domain = self.get_domain(domain_name)

        response = self.client.request(
            JMapRequest(
                using=[
                    'urn:ietf:params:jmap:core',
                    'urn:stalwart:jmap',
                ],
                method_calls=[
                    Invocation(
                        name=StalwartMethods.query(StalwartMethods.DKIM_SIGNATURE),
                        arguments={
                            'accountId': self.account_id,
                            'filter': {'domainId': domain.id},
                            'limit': 25,
                            'position': 0,
                            'calculateTotal': True,
                        },
                        method_call_id='0',
                    ),
                    Invocation(
                        name=StalwartMethods.get(StalwartMethods.DKIM_SIGNATURE),
                        arguments={
                            'accountId': self.account_id,
                            '#ids': {'resultOf': '0', 'name': 'x:DkimSignature/query', 'path': '/ids'},
                        },
                        method_call_id='1',
                    ),
                ],
            )
        )

        if len(response.method_responses) < 2:
            raise RuntimeError(f'Stalwart JMAP response did not include x:DkimSignature/get for {domain_name}')

        self._debug_dump('get_dkim_signatures', response.method_responses[1].arguments)

        # A domain with no signatures yields an empty list, not an error.
        dkim_signatures = response.method_responses[1].arguments.get('list', [])
        return [stalwart.DkimSignature(**signature) for signature in dkim_signatures]

    def delete_dkim(self, domain):
        """Removes all DKIM signatures for the domain from Stalwart. A domain with none is a no-op."""
        dkim_signature_ids = [signature.id for signature in self.get_dkim_signatures(domain)]
        if not dkim_signature_ids:
            return

        self._handle_destroy(StalwartMethods.DKIM_SIGNATURE, dkim_signature_ids)  # ty: ignore[invalid-argument-type]

    def ensure_dkim(self, domain_name: str, stage: DkimSignatureStage = DkimSignatureStage.PENDING):
        existing_selectors = self._get_dkim_selectors(domain_name)

        missing_algorithms = [
            algorithm
            for algorithm in settings.STALWART_DKIM_ALGOS
            if (settings.STALWART_DKIM_ALGO_SELECTORS.get(algorithm) or '').lower() not in existing_selectors
        ]

        if not missing_algorithms:
            return []

        return self.create_dkim(domain_name, stage=stage, algorithms=missing_algorithms)

    def activate_pending_dkim_signatures(self, domain_name: str) -> list[str]:
        if not settings.STALWART_DKIM_STAGE_MANAGEMENT_ENABLED:
            return []

        updates = {}
        for signature in self.get_dkim_signatures(domain_name):
            if signature.stage != DkimSignatureStage.PENDING.value:
                continue
            if not signature.id:
                raise RuntimeError(f'Pending DKIM signature for {domain_name} did not include an id')
            updates[signature.id] = {'stage': DkimSignatureStage.ACTIVE.value}

        if not updates:
            return []

        response = self.client.request(
            JMapRequest(
                using=[
                    'urn:ietf:params:jmap:core',
                    'urn:stalwart:jmap',
                ],
                method_calls=[
                    Invocation(
                        name=StalwartMethods.set(StalwartMethods.DKIM_SIGNATURE),
                        arguments={
                            'accountId': self.account_id,
                            'update': updates,
                        },
                        method_call_id='0',
                    ),
                ],
            )
        )

        if not response.method_responses:
            raise RuntimeError('Stalwart JMAP response did not include x:DkimSignature/set')

        method_response = response.method_responses[0]
        if method_response.name == 'error':
            raise RuntimeError(f'Stalwart JMAP error activating DKIM signatures: {method_response.arguments}')
        if method_response.name != StalwartMethods.set(StalwartMethods.DKIM_SIGNATURE):
            raise RuntimeError('Stalwart JMAP response did not include x:DkimSignature/set')
        if method_response.arguments.get('notUpdated'):
            raise RuntimeError(
                f'Stalwart failed to activate DKIM signatures: {method_response.arguments["notUpdated"]}'
            )

        updated = method_response.arguments.get('updated') or {}
        return list(updated.keys()) if isinstance(updated, dict) else updated

    def get_dkim_dns_records(self, domain_name: str) -> list[dict[str, str]]:
        if settings.STALWART_DKIM_STAGE_MANAGEMENT_ENABLED:
            signatures = [signature.model_dump(by_alias=True) for signature in self.get_dkim_signatures(domain_name)]
            return dkim_signatures_to_dns_records(domain_name, signatures)

        return [record.model_dump(exclude_none=True) for record in self._get_dkim_dns_records(domain_name)]

    #
    # DNS
    #

    def _get_dns_records(self, domain_name: str) -> list[stalwart.DnsRecord]:
        """Retrieve dns records for a particular domain.

        Previously we could fetch this nicely with a single endpoint that is already split up for us.
        Now we have to read/parse a zonefile via dnspython. I'm not 100% sure the end result will be the same."""
        domain = self.get_domain(domain_name)

        dns_records = []
        # Need to set a default ttl otherwise dnspython will yell at us
        dns_zone_str = f'$TTL 3600\n{domain.dns_zone_file}'

        # If we want to exclude the origin at some point in the future flip this to True.
        exclude_origin = False
        dns_zone_file = zone.from_text(
            dns_zone_str, origin=domain_name, relativize=exclude_origin, check_origin=False, allow_directives=True
        )
        for name, _ttl, rdata in dns_zone_file.iterate_rdatas():
            dns_records.append(
                stalwart.DnsRecord(type=rdatatype.to_text(rdata.rdtype), name=str(name), content=str(rdata))
            )

        return dns_records

    def build_expected_dns_records(self, cust_domain: str) -> list[dict]:
        """Build the full list of DNS records the user must configure for a customer domain.

        TODO: Remove this out of the api client.
        FIXME: Have this form and return DnsRecord"""
        from thunderbird_accounts.mail.dkim import build_customer_dkim_cname_records

        target_domain = settings.CONNECTION_INFO['SMTP']['HOST'].rstrip('.')
        target_domain_fqdn = f'{target_domain}.'
        spf_host = (settings.SPF_HOST or '').rstrip('.')
        normalized_cust_domain = cust_domain.rstrip('.')
        mx_name = '@' if len(normalized_cust_domain.split('.')) == 2 else f'{normalized_cust_domain}.'

        records = [
            {'type': 'MX', 'name': mx_name, 'content': target_domain_fqdn, 'priority': '10'},
            {
                'type': 'SRV',
                'name': f'_jmap._tcp.{normalized_cust_domain}.',
                'content': f'1 443 {target_domain}',
                'priority': '0',
            },
            {
                'type': 'SRV',
                'name': f'_caldavs._tcp.{normalized_cust_domain}.',
                'content': f'1 443 {target_domain}',
                'priority': '0',
            },
            {
                'type': 'SRV',
                'name': f'_carddavs._tcp.{normalized_cust_domain}.',
                'content': f'1 443 {target_domain}',
                'priority': '0',
            },
            {
                'type': 'SRV',
                'name': f'_imaps._tcp.{normalized_cust_domain}.',
                'content': f'1 993 {target_domain}',
                'priority': '0',
            },
            {
                'type': 'SRV',
                'name': f'_submission._tcp.{normalized_cust_domain}.',
                'content': f'1 587 {target_domain}',
                'priority': '0',
            },
            {
                'type': 'TXT',
                'name': f'{normalized_cust_domain}.',
                'content': f'v=spf1 include:{spf_host} -all',
                'priority': '-',
            },
            {
                'type': 'TXT',
                'name': f'_mta-sts.{normalized_cust_domain}.',
                'content': 'v=STSv1; id=18139500144460329770',
                'priority': '-',
            },
            {
                'type': 'TXT',
                'name': f'_smtp._tls.{normalized_cust_domain}.',
                'content': f'v=TLSRPTv1; rua=mailto:postmaster@{normalized_cust_domain}',
                'priority': '-',
            },
            {
                'type': 'TXT',
                'name': f'_dmarc.{normalized_cust_domain}.',
                'content': 'v=DMARC1; p=none;',
                'priority': '-',
            },
        ]

        records.extend(build_customer_dkim_cname_records(normalized_cust_domain))
        return records

    def check_domain_dns(self, domain_name: str) -> dict:
        """Check expected DNS records and return verification details for a custom domain.

        TODO: Remove this out of api client."""
        expected_records = self.build_expected_dns_records(domain_name)
        dns_records = enrich_dns_records_with_status(domain_name, expected_records)
        critical_errors = []
        warnings = []

        mx_records = [record for record in dns_records if record.get('type') == 'MX']
        if not any(record.get('status') == DNSRecordStatus.MATCH.value for record in mx_records):
            critical_errors.append(DomainVerificationErrors.MX_LOOKUP_ERROR)

        spf_records = [
            record
            for record in dns_records
            if record.get('type') == 'TXT' and record.get('content', '').startswith('v=spf1')
        ]
        if not any(record.get('status') == DNSRecordStatus.MATCH.value for record in spf_records):
            warnings.append(DomainVerificationErrors.SPF_RECORD_NOT_FOUND)

        dkim_records = [record for record in dns_records if '_domainkey' in record.get('name', '')]
        if not dkim_records or any(record.get('status') != DNSRecordStatus.MATCH.value for record in dkim_records):
            critical_errors.append(DomainVerificationErrors.DKIM_RECORD_NOT_FOUND)

        is_verified = len(critical_errors) == 0
        return {
            'is_verified': is_verified,
            'critical_errors': critical_errors,
            'warnings': warnings,
            'dns_records': dns_records,
        }
