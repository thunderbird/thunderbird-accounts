from thunderbird_accounts.mail.clients.mail_client_interface import (
    MailClientInterface,
    DkimSignatureStage,
    DNSRecordStatus,
)
import base64
import logging
from enum import StrEnum
from typing import Optional

import requests
from django.conf import settings
from django.utils.crypto import get_random_string

from thunderbird_accounts.mail.exceptions import (
    AccountNotFoundError,
    DomainNotFoundError,
    FailedToCreateDKIM,
    FailedToReloadStalwart,
    StalwartError,
)


class StalwartErrors(StrEnum):
    """Errors defined in Stalwart's management api
    https://github.com/stalwartlabs/stalwart/blob/4d819a1041b0adfce3757df50929764afa10e27b/crates/http/src/management/mod.rs#L58
    """

    FIELD_ALREADY_EXISTS = 'fieldAlreadyExists'
    FIELD_MISSING = 'fieldMissing'
    NOT_FOUND = 'notFound'
    UNSUPPORTED = 'unsupported'
    ASSERT_FAILED = 'assertFailed'
    OTHER = 'other'


class DomainVerificationErrors(StrEnum):
    """Domain verification error codes returned by check_domain_dns()."""

    # Critical errors (fail verification)
    MX_LOOKUP_ERROR = 'mxLookupError'
    DKIM_RECORD_NOT_FOUND = 'dkimRecordNotFound'
    AUTODISCOVER_RECORD_FOUND = 'autodiscoverRecordFound'
    AUTODISCOVER_SRV_RECORD_FOUND = 'autodiscoverSrvRecordFound'

    # Warnings (do not fail verification)
    SPF_RECORD_NOT_FOUND = 'spfRecordNotFound'


class StaleDNSRecordCode(StrEnum):
    """Stale DNS records that should be removed to prevent issues with the Thundermail setup."""

    AUTODISCOVER_CNAME_UNEXPECTED = 'autodiscoverCnameUnexpected'
    AUTODISCOVER_SRV_UNEXPECTED = 'autodiscoverSrvUnexpected'


class MailClientLegacy(MailClientInterface):
    """A partial api client for Stalwart
    Docs: https://stalw.art/docs/api/management/endpoints
    Code: https://github.com/stalwartlabs/stalwart/tree/main/crates/http/src/management

    Important note: The principal_id field is principal object's name, not auto-incremented id!
    """

    def __init__(self):
        self.api_url = f'{settings.STALWART_BASE_API_URL}/api'
        self.api_auth_string = settings.STALWART_API_AUTH_STRING
        self.api_auth_method = settings.STALWART_API_AUTH_METHOD

        # Sanity check
        assert self.api_auth_method in ['basic', 'bearer']

        self.authorized_headers = {
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'Authorization': f'{self.api_auth_method} {self.api_auth_string}',
        }

    def _raise_for_error(self, response):
        data = response.json()
        error = data.get('error')
        # Only catch 'other' errors here
        if error == StalwartErrors.OTHER.value:
            details_and_reason = ': '.join([data.get('details'), data.get('reason')])
            raise StalwartError(details_and_reason)

    def list_principals(self, page=1, limit=100, type: Optional[str] = None) -> list[dict]:
        """Returns one page of principal objects from Stalwart.

        Docs: https://stalw.art/docs/api/management/endpoints/#list-principals
        """
        params = {'page': page, 'limit': limit}
        if type:
            params['type'] = type

        response = requests.get(
            f'{self.api_url}/principal',
            params=params,
            headers=self.authorized_headers,
            verify=settings.VERIFY_PRIVATE_LINK_SSL,
        )
        response.raise_for_status()
        self._raise_for_error(response)

        return response.json().get('data', {}).get('items', [])

    def _get_principal(self, principal_id: str) -> requests.Response:
        """Returns a response for a principal object from Stalwart

        Docs: https://stalw.art/docs/api/management/endpoints#fetch-principal

        Important: Don't use this directly!
        """
        response = requests.get(
            f'{self.api_url}/principal/{principal_id}',
            headers=self.authorized_headers,
            verify=settings.VERIFY_PRIVATE_LINK_SSL,
        )
        response.raise_for_status()
        self._raise_for_error(response)

        return response

    def _delete_principal(self, principal_id: str) -> requests.Response:
        """Deletes a principal object from Stalwart

        Docs: https://stalw.art/docs/api/management/endpoints/#delete-principal

        Important: Don't use this directly!
        """
        response = requests.delete(
            f'{self.api_url}/principal/{principal_id}',
            headers=self.authorized_headers,
            verify=settings.VERIFY_PRIVATE_LINK_SSL,
        )
        response.raise_for_status()
        self._raise_for_error(response)

        return response

    def _create_principal(self, principal_data: dict):
        """Returns a response for the creation of a principal object from Stalwart

        Docs: https://stalw.art/docs/api/management/endpoints#create-principal

        Important: Don't use this directly!
        """
        if not any([principal_data.get('type', principal_data.get('name'))]):
            raise TypeError('Principal object must contain type AND name.')

        principal_data = {
            'quota': 0,
            'secrets': [],
            'emails': [],
            'urls': [],
            'memberOf': [],
            'roles': [],
            'lists': [],
            'members': [],
            'enabledPermissions': [],
            'disabledPermissions': [],
            'externalMembers': [],
            **principal_data,
        }

        response = requests.post(
            f'{self.api_url}/principal/deploy',
            json=principal_data,
            headers=self.authorized_headers,
            verify=settings.VERIFY_PRIVATE_LINK_SSL,
        )

        response.raise_for_status()
        self._raise_for_error(response)

        return response

    def _update_principal(self, principal_id: str, update_data: list[dict]):
        patch_schema = {
            'type': ('set',),
            'name': ('set',),
            'description': ('set',),
            'quota': ('set',),
            'secrets': ('addItem', 'removeItem'),
            'emails': ('addItem', 'removeItem'),
            'urls': ('addItem', 'removeItem'),
            'memberOf': ('addItem', 'removeItem'),
            'roles': ('addItem', 'removeItem'),
            'lists': ('addItem', 'removeItem'),
            'members': ('addItem', 'removeItem'),
            'enabledPermissions': ('addItem', 'removeItem'),
            'disabledPermissions': ('addItem', 'removeItem'),
            'externalMembers': ('addItem', 'removeItem'),
        }

        # TODO: Look into bringing in pydantic to handle schema validation
        for data in update_data:
            allowed_actions = patch_schema.get(data.get('field'))
            if allowed_actions and data.get('action') not in allowed_actions:
                raise TypeError(f'{data.get("action")} is not allowed in')

        response = requests.patch(
            f'{self.api_url}/principal/{principal_id}',
            json=update_data,
            headers=self.authorized_headers,
            verify=settings.VERIFY_PRIVATE_LINK_SSL,
        )
        response.raise_for_status()
        self._raise_for_error(response)

        return response

    def get_telemetry(self):
        """We actually only use this for the health check"""
        response = requests.patch(
            f'{self.api_url}/telemetry/metrics',
            headers=self.authorized_headers,
            verify=settings.VERIFY_PRIVATE_LINK_SSL,
        )
        response.raise_for_status()
        self._raise_for_error(response)
        return response

    def _reload(self):
        response = requests.get(
            f'{self.api_url}/reload/',
            headers=self.authorized_headers,
            verify=settings.VERIFY_PRIVATE_LINK_SSL,
        )
        response.raise_for_status()
        self._raise_for_error(response)

        return response

    def get_domain(self, domain):
        response = self._get_principal(domain)

        data = response.json()
        error = data.get('error')

        logging.info(f'[MailClient.get_domain({domain}]: {data}')

        if error == StalwartErrors.NOT_FOUND.value:
            raise DomainNotFoundError(domain)

        assert data.get('data', {}).get('type') == 'domain'

        return data.get('data')

    def create_dkim(self, domain, stage: DkimSignatureStage = DkimSignatureStage.PENDING, algorithms=None):
        """
        Creates DKIM keys in Stalwart. Return list of response objects.
        Response objects may used for testing.
        Throws exception if request fails.
        """
        response_data = []
        dkim_algorithms = settings.STALWART_DKIM_ALGOS if algorithms is None else algorithms
        for algorithm in dkim_algorithms:
            data = {
                # Stalwart 0.15, creates defaults IDs when ID is None. Ex: `$algo-$domain`
                'id': None,
                'algorithm': algorithm,
                'domain': domain,
                'selector': settings.STALWART_DKIM_ALGO_SELECTORS.get(algorithm),
            }
            if settings.STALWART_DKIM_STAGE_MANAGEMENT_ENABLED:
                data['stage'] = stage.value

            try:
                response = requests.post(
                    f'{self.api_url}/dkim',
                    json=data,
                    headers=self.authorized_headers,
                    verify=settings.VERIFY_PRIVATE_LINK_SSL,
                )
                response.raise_for_status()
            except requests.RequestException as exc:
                raise FailedToCreateDKIM(algorithm, domain, str(exc)) from exc
            try:
                # Stalwart 0.15 requires reloading to sync persisent state with in-memory cache
                self._reload()
            except (requests.RequestException, StalwartError) as exc:
                raise FailedToReloadStalwart(domain, str(exc), algorithm=algorithm) from exc
            response_data.append(response.json().get('data'))
        return response_data

    def get_dkim_selectors(self, domain_name: str) -> set[str]:
        """Return DKIM selectors already present in Stalwart's DNS records."""
        selectors = set()
        domain_name = domain_name.rstrip('.').lower()
        suffix = f'._domainkey.{domain_name}'

        for record in self.get_dkim_dns_records(domain_name):
            if record.get('type') != 'TXT':
                continue

            record_name = record.get('name', '').rstrip('.').lower()
            if not record_name.endswith(suffix):
                continue

            selector = record_name[: -len(suffix)]
            if selector:
                selectors.add(selector)

        return selectors

    def ensure_dkim(self, domain_name: str, stage: DkimSignatureStage = DkimSignatureStage.PENDING) -> list[dict]:
        """Create only the configured DKIM selectors that are missing."""
        existing_selectors = self.get_dkim_selectors(domain_name)
        missing_algorithms = [
            algorithm
            for algorithm in settings.STALWART_DKIM_ALGOS
            if (settings.STALWART_DKIM_ALGO_SELECTORS.get(algorithm) or '').lower() not in existing_selectors
        ]

        if not missing_algorithms:
            return []

        return self.create_dkim(domain_name, stage=stage, algorithms=missing_algorithms)

    def activate_pending_dkim_signatures(self, domain_name: str) -> list[str]:
        """Activate pending DKIM signatures after their DNS records have been verified."""
        if not settings.STALWART_DKIM_STAGE_MANAGEMENT_ENABLED:
            return []

        updates = {}
        for signature in self.get_dkim_signatures(domain_name):
            if signature.get('stage') != DkimSignatureStage.PENDING.value:
                continue

            signature_id = signature.get('id')
            if not signature_id:
                raise RuntimeError(f'Pending DKIM signature for {domain_name} did not include an id')

            updates[signature_id] = {'stage': DkimSignatureStage.ACTIVE.value}

        if not updates:
            return []

        response = self.make_jmap_admin_call(
            {
                'using': ['urn:ietf:params:jmap:core', 'urn:stalwart:jmap'],
                'methodCalls': [
                    [
                        'x:DkimSignature/set',
                        {'update': updates},
                        'u',
                    ],
                ],
            }
        )

        for method_name, arguments, _call_id in response.get('methodResponses', []):
            if method_name == 'x:DkimSignature/set':
                if arguments.get('notUpdated'):
                    raise RuntimeError(f'Stalwart failed to activate DKIM signatures: {arguments["notUpdated"]}')

                updated = arguments.get('updated') or {}
                return list(updated.keys()) if isinstance(updated, dict) else updated

            if method_name == 'error':
                raise RuntimeError(f'Stalwart JMAP error activating DKIM signatures: {arguments}')

        raise RuntimeError('Stalwart JMAP response did not include x:DkimSignature/set')

    def delete_dkim(self, domain) -> Optional[requests.Response]:
        """
        Removes all dkim signatures for a given domain from Stalwart.

        Returns None if there's nothing to delete, otherwise returns the delete response.
        """

        # Look up all signature keys
        response = requests.get(
            f'{self.api_url}/settings/list',
            params={'prefix': 'signature'},
            headers=self.authorized_headers,
            verify=settings.VERIFY_PRIVATE_LINK_SSL,
        )
        response.raise_for_status()

        signature_settings = (response.json().get('data') or {}).get('items') or {}
        keys = self._signature_keys_for_domain(signature_settings, domain)
        if not keys:
            return None

        # Specify the keys to delete in the request body
        data = [{'type': 'delete', 'keys': [f'signature.{key}' for key in keys]}]

        response = requests.post(
            f'{self.api_url}/settings',
            json=data,
            headers=self.authorized_headers,
            verify=settings.VERIFY_PRIVATE_LINK_SSL,
        )
        response.raise_for_status()

        return response

    @staticmethod
    def _signature_keys_for_domain(signature_settings: dict[str, str], domain: str) -> list[str]:
        signer_ids = [key.removesuffix('.algorithm') for key in signature_settings if key.endswith('.algorithm')]
        domain_signer_ids = [
            signer_id
            for signer_id in signer_ids
            if signature_settings.get(f'{signer_id}.domain', '').lower() == domain.lower()
        ]

        keys = []
        for signer_id in domain_signer_ids:
            # Signer IDs can share a prefix, e.g. rsa-example.com and rsa-example.com.au
            longer_ids = [other_id for other_id in signer_ids if other_id.startswith(f'{signer_id}.')]
            keys += [
                key
                for key in signature_settings
                if key.startswith(f'{signer_id}.')
                and not any(key.startswith(f'{other_id}.') for other_id in longer_ids)
            ]
        return keys

    def create_account(
        self,
        emails: list[str],
        principal_id: str,
        full_name: Optional[str] = None,
        app_password: Optional[str] = None,
        quota: Optional[int] = None,
    ):
        data = {
            'type': 'individual',
            'name': principal_id,
            'description': full_name,
            'emails': emails,
            'roles': ['user'],
        }
        if quota:
            data['quota'] = quota
        if app_password:
            data['secrets'] = [app_password]
        response = self._create_principal(data)
        data = response.json()

        # Return the pkid
        return data.get('data')

    def get_account(self, principal_id: str) -> dict:
        response = self._get_principal(principal_id)

        data = response.json()
        error = data.get('error')

        if error == StalwartErrors.NOT_FOUND.value:
            raise AccountNotFoundError(principal_id)

        assert data.get('data', {}).get('type') == 'individual'

        # Return the pkid
        return data.get('data')

    def delete_account(self, principal_id: str):
        """Deletes a Stalwart principal object from the given principal_id"""
        return self._delete_principal(principal_id)

    def delete_app_password(self, principal_id: str, secret: str):
        response = self._update_principal(
            principal_id,
            [{'action': 'removeItem', 'field': 'secrets', 'value': secret}],
        )
        # Returns data: null on success...
        data = response.json()
        error = data.get('error')
        # I have no idea what the error is yet
        if error:
            logging.error(f'[delete_app_password] err: {data}')
            raise RuntimeError(data)

    def clear_app_passwords(self, principal_id: str) -> list[str]:
        secrets = self.get_account(principal_id).get('secrets', [])
        for secret in secrets:
            self.delete_app_password(principal_id, secret)
        return secrets

    def save_app_password(self, principal_id: str, secret: str):
        response = self._update_principal(
            principal_id,
            [{'action': 'addItem', 'field': 'secrets', 'value': secret}],
        )
        # Returns data: null on success...
        data = response.json()
        error = data.get('error')
        # I have no idea what the error is yet
        if error:
            logging.error(f'[save_app_password] err: {data}')
            raise RuntimeError(data)

    def save_email_addresses(self, principal_id: str, emails: str | list[str]):
        """Adds a new email address to a stalwart's individual principal by uuid."""

        if isinstance(emails, str):
            emails = [emails]

        response = self._update_principal(
            principal_id,
            [{'action': 'addItem', 'field': 'emails', 'value': email} for email in emails],
        )
        # Returns data: null on success...
        data = response.json()
        error = data.get('error')
        # I have no idea what the error is yet
        if error:
            logging.error(f'[save_email_addresses] err: {data}')
            raise RuntimeError(data)

    def replace_email_addresses(self, principal_id: str, emails: list[tuple[str, str]]):
        """Replaces an email address with a new one from a stalwart's individual principal by uuid."""

        actions = []
        for old_email, email in emails:
            actions.append({'action': 'removeItem', 'field': 'emails', 'value': old_email})
            actions.append({'action': 'addItem', 'field': 'emails', 'value': email})

        response = self._update_principal(principal_id, actions)
        # Returns data: null on success...
        data = response.json()
        error = data.get('error')
        # I have no idea what the error is yet
        if error:
            logging.error(f'[replace_email_addresses] err: {data}')
            raise RuntimeError(data)

    def delete_email_addresses(self, principal_id: str, emails: str | list[str]):
        """Deletes an address from a stalwart's individual principal by uuid."""

        if isinstance(emails, str):
            emails = [emails]

        response = self._update_principal(
            principal_id,
            [{'action': 'removeItem', 'field': 'emails', 'value': email} for email in emails],
        )
        # Returns data: null on success...
        data = response.json()
        error = data.get('error')
        # I have no idea what the error is yet
        if error:
            logging.error(f'[delete_email_addresses] err: {data}')
            raise RuntimeError(data)

    def update_individual(
        self,
        principal_id: str,
        primary_email_address: Optional[str] = None,
        full_name: Optional[str] = None,
    ):
        """Updates Stalwart and changes their primary email address and/or full name"""

        update_data = []
        if primary_email_address:
            update_data.append(
                {'action': 'set', 'field': 'name', 'value': primary_email_address},
            )
        if full_name:
            update_data.append(
                {'action': 'set', 'field': 'description', 'value': full_name},
            )

        if len(update_data) == 0:
            raise ValueError('You must provide at least one field to change.')

        response = self._update_principal(principal_id, update_data)

        # Returns data: null on success...
        data = response.json()
        error = data.get('error')
        # I have no idea what the error is yet
        if error:
            logging.error(f'[update_individual] err: {data}')
            raise RuntimeError(data)

    def rename_identities(self, principal_id: str, old_name: str, new_name: str) -> int:
        """Not supported through the legacy management API; identities are left as they are."""
        return 0

    def update_quota(self, principal_id: str, quota: int):
        update_data = [
            {'action': 'set', 'field': 'quota', 'value': quota},
        ]
        response = self._update_principal(principal_id, update_data)

        # Returns data: null on success...
        data = response.json()
        error = data.get('error')
        # I have no idea what the error is yet
        if error:
            logging.error(f'[update_individual] err: {data}')
            raise RuntimeError(data)

    # `authenticate` gates every login path
    # `email-receive` is left alone. See docs/admin/user.md for rationale.
    DEACTIVATION_DISABLED_PERMISSIONS = ('authenticate',)

    def set_account_active(self, principal_id: str, active: bool):
        action = 'removeItem' if active else 'addItem'
        update_data = [
            {'action': action, 'field': 'disabledPermissions', 'value': permission}
            for permission in self.DEACTIVATION_DISABLED_PERMISSIONS
        ]
        response = self._update_principal(principal_id, update_data)

        data = response.json()
        error = data.get('error')
        if error:
            logging.error(f'[set_account_active] err: {data}')
            raise RuntimeError(data)

    def make_api_key(self, principal_id, password):
        if not settings.IS_DEV:
            raise RuntimeError('You can only make api keys in dev.')

        basic_auth = base64.b64encode(f'{principal_id}:{password}'.encode()).decode()
        self.authorized_headers['Authorization'] = f'Basic {basic_auth}'

        api_key_name = 'tb-accounts-api-key'
        secret = get_random_string(32)
        data = {'type': 'apiKey', 'name': api_key_name, 'secrets': [secret], 'roles': ['admin']}

        response = self._create_principal(data)
        data = response.json()
        if data.get('error'):
            raise StalwartError(data.get('error'))

        response = self._get_principal(api_key_name)
        data = response.json()

        if not data.get('data', {}).get('id'):
            raise RuntimeError("Error calling stalwart's api")

        return base64.b64encode(f'{api_key_name}:{secret}'.encode()).decode()

    def create_domain(self, domain, description='', **kwargs):
        data = {
            'type': 'domain',
            'name': domain,
            'description': description,
        }
        response = self._create_principal(data)
        data = response.json()

        # Return the pkid
        return data.get('data')

    def delete_domain(self, domain_name: str):
        """Deletes a Stalwart domain object from the given domain_name"""
        response = self._delete_principal(domain_name)
        data = response.json()
        error = data.get('error')

        if error == StalwartErrors.NOT_FOUND.value:
            raise DomainNotFoundError(domain_name)
        elif error:
            logging.error(f'[delete_domain] err: {data}')
            raise RuntimeError(data)

    def get_dns_records(self, domain_name: str) -> list[dict]:
        response = requests.get(
            f'{self.api_url}/dns/records/{domain_name}',
            headers=self.authorized_headers,
            verify=settings.VERIFY_PRIVATE_LINK_SSL,
        )
        response.raise_for_status()
        self._raise_for_error(response)
        data = response.json()
        return data.get('data')

    def make_jmap_admin_call(self, call: dict) -> dict:
        response = requests.post(
            f'{settings.STALWART_BASE_JMAP_URL}/api',
            json=call,
            headers=self.authorized_headers,
            verify=settings.VERIFY_PRIVATE_LINK_SSL,
        )
        response.raise_for_status()
        return response.json()

    def get_dkim_signatures(self, domain_name: str) -> list[dict]:
        domain = self.get_domain(domain_name)
        domain_id = domain.get('id')
        if not domain_id:
            raise RuntimeError(f'Stalwart domain {domain_name} did not include an id')

        response = self.make_jmap_admin_call(
            {
                'using': ['urn:ietf:params:jmap:core', 'urn:stalwart:jmap'],
                'methodCalls': [
                    [
                        'x:DkimSignature/query',
                        {'filter': {'domainId': domain_id}},
                        'q',
                    ],
                    [
                        'x:DkimSignature/get',
                        {'#ids': {'resultOf': 'q', 'name': 'x:DkimSignature/query', 'path': '/ids'}},
                        'g',
                    ],
                ],
            }
        )

        for method_name, arguments, _call_id in response.get('methodResponses', []):
            if method_name == 'x:DkimSignature/get':
                return arguments.get('list', [])
            if method_name == 'error':
                raise RuntimeError(f'Stalwart JMAP error fetching DKIM signatures: {arguments}')

        raise RuntimeError('Stalwart JMAP response did not include x:DkimSignature/get')

    def get_dkim_dns_records(self, domain_name: str) -> list[dict]:
        if settings.STALWART_DKIM_STAGE_MANAGEMENT_ENABLED:
            try:
                from thunderbird_accounts.mail.dkim import dkim_signatures_to_dns_records

                return dkim_signatures_to_dns_records(domain_name, self.get_dkim_signatures(domain_name))
            except DomainNotFoundError:
                logging.info(f'[MailClient.get_dkim_dns_records] {domain_name} is not a Stalwart domain yet')
            except Exception as ex:
                logging.warning(f'[MailClient.get_dkim_dns_records] Falling back to DNS records endpoint: {ex}')

        return [
            record
            for record in self.get_dns_records(domain_name)
            if record.get('type') == 'TXT' and '_domainkey' in record.get('name', '')
        ]

    def build_expected_dns_records(self, cust_domain: str) -> list[dict]:
        """Build the full list of DNS records the user must configure for a customer domain."""
        from thunderbird_accounts.mail.dkim import build_customer_dkim_cname_records

        target_domain = settings.CONNECTION_INFO['SMTP']['HOST'].rstrip('.')
        target_domain_fqdn = f'{target_domain}.'
        spf_host = settings.SPF_HOST.rstrip('.')
        normalized_cust_domain = cust_domain.rstrip('.')
        mx_name = '@' if len(normalized_cust_domain.split('.')) == 2 else f'{normalized_cust_domain}.'

        records = [
            {'type': 'MX', 'name': mx_name, 'content': target_domain_fqdn, 'priority': '10'},
            {
                'type': 'SRV',
                'name': f'_jmap._tcp.{normalized_cust_domain}.',
                'content': f'0 443 {target_domain}',
                'priority': '0',
            },
            {
                'type': 'SRV',
                'name': f'_caldavs._tcp.{normalized_cust_domain}.',
                'content': f'0 443 {target_domain}',
                'priority': '0',
            },
            {
                'type': 'SRV',
                'name': f'_carddavs._tcp.{normalized_cust_domain}.',
                'content': f'0 443 {target_domain}',
                'priority': '0',
            },
            {
                'type': 'SRV',
                'name': f'_imaps._tcp.{normalized_cust_domain}.',
                'content': f'0 993 {target_domain}',
                'priority': '0',
            },
            {
                'type': 'SRV',
                'name': f'_submission._tcp.{normalized_cust_domain}.',
                'content': f'0 587 {target_domain}',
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
        """Check expected DNS records and return verification details for a custom domain."""
        # Circular import, so we import here
        from thunderbird_accounts.mail.dns import enrich_dns_records_with_status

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
