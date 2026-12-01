from thunderbird_accounts.mail.types.jmap import BaseSchema, JMapType, Id
from enum import StrEnum
from typing import Optional, Annotated
from datetime import datetime
from pydantic import Field, ConfigDict, AliasChoices


class StalwartMethods(StrEnum):
    ACCOUNT = 'x:Account'
    ACTION = 'x:Action'
    APP_PASSWORD = 'x:AppPassword'
    DKIM_SIGNATURE = 'x:DkimSignature'
    DOMAIN = 'x:Domain'
    MEMORY_LOOKUP_KEY = 'x:MemoryLookupKey'

    # Helper methods

    @staticmethod
    def get(method: 'StalwartMethods'):
        return f'{method}/get'

    @staticmethod
    def set(method: 'StalwartMethods'):
        return f'{method}/set'

    @staticmethod
    def destroy(method: 'StalwartMethods'):
        return StalwartMethods.set(method)

    @staticmethod
    def query(method: 'StalwartMethods'):
        return f'{method}/query'


Duration = Annotated[str | int, Field()]
"""A field that takes in either ms as an integer or time followed by the unit as a string
Ref: https://stalw.art/docs/0.15/configuration/values/duration"""


class StalwartType(BaseSchema):
    """Stalwart uses custom types in the shape of {'@type': 'Type'} (like {'@type': 'Enabled'}
    in Domain.subAddressing's case)

    This is a shape to ingest that, but we don't do any processing on what what might be inside."""

    model_config = ConfigDict(serialize_by_alias=True)
    type: Optional[str] = Field(
        validation_alias=AliasChoices('@type', 'type'), serialization_alias='@type', default=None
    )


class SecretText(StalwartType):
    """
    ref: https://stalw.art/docs/ref/object/dkim-signature/#secrettext"""

    secret: str


class DnsServer(StalwartType):
    """I'm not writing out all of the types, please reference:
    https://stalw.art/docs/ref/object/dns-server/
    """

    model_config = ConfigDict(polymorphic_serialization=True)

    host: str
    port: int = 53
    key_name: str
    key: str
    protocol: str
    tsig_algorithm: str
    description: str
    member_tenant_id: Optional[str] = None
    timeout: Duration
    ttl: Duration
    polling_interval: Duration
    propagation_timeout: Duration
    propagation_delay: Optional[Duration] = None


class DkimSignature(StalwartType, JMapType):
    class Types(StrEnum):
        DKIM1_Ed25519_SHA_256 = 'Dkim1Ed25519Sha256'
        DKIM1_RSA_SHA_256 = 'Dkim1RsaSha256'
        DKIM2_Ed25519_SHA_256 = 'Dkim2Ed25519Sha256'
        DKIM2_RSA_SHA_256 = 'Dkim2RsaSha256'

    model_config = ConfigDict(polymorphic_serialization=True)
    private_key: SecretText
    public_key: Optional[str] = None
    domain_id: Id
    member_tenant_id: Optional[Id] = None
    selector: str
    created_at: Optional[datetime] = None
    next_transition_at: Optional[datetime] = None
    stage: str = 'active'


class DkimSignature1(DkimSignature):
    """Type is either Dkim1Ed25519Sha256 or Dkim1RsaSha256"""

    aud: Optional[str] = None
    canonicalization: str = 'relaxed/relaxed'
    expire: Optional[Duration] = None
    headers: dict[str, bool] = {'From': True, 'To': True, 'Date': True, 'Subject': True, 'Message-ID': True}
    report: Optional[bool] = True
    third_party: Optional[str] = None
    third_party_hash: Optional[str] = None


class DkimSignature2(DkimSignature):
    """Type is either Dkim2Ed25519Sha256 or Dkim2RsaSha256"""

    class Dkim2Flag(StrEnum):
        DO_NOT_MODIFY = 'donotmodify'
        DO_NOT_EXPLODE = 'donotexplode'
        FEEDBACK = 'feedback'

    flags: list[Dkim2Flag] = []


class DkimManagement(StalwartType):
    model_config = ConfigDict(polymorphic_serialization=True)


class DkimManagementProperties(DkimManagement):
    """@type = Automatic
    Ref: https://stalw.art/docs/ref/object/domain/#dkimmanagementproperties"""

    algorithms: dict[str, bool]
    selector_template: str
    rotate_after: Duration
    retire_after: Duration
    delete_after: Duration


class DnsManagement(StalwartType):
    model_config = ConfigDict(polymorphic_serialization=True)


class DnsManagementProperties(DnsManagement):
    dns_server_id: str
    origin: Optional[str] = None
    publish_records: dict


class SubAddressing(StalwartType):
    model_config = ConfigDict(polymorphic_serialization=True)


class SubAddressingCustom(StalwartType):
    custom_role: dict


class Domain(JMapType):
    """Stalwart Domain Type

    Ref: https://stalw.art/docs/ref/object/domain/"""

    name: str
    aliases: dict  # list[str]
    is_enabled: bool
    created_at: datetime | str
    description: Optional[str] = None
    logo: Optional[str] = None
    certificate_management: dict | StalwartType
    dkim_management: DkimManagement | DkimManagementProperties
    dns_management: DnsManagement | DnsManagementProperties
    dns_zone_file: str
    member_tenant_id: Optional[str] = None
    directory_id: Optional[str] = None
    catch_all_address: Optional[str] = None
    sub_addressing: SubAddressing | SubAddressingCustom
    allow_relaying: bool
    report_address_uri: Optional[str] = None


class DomainCreate(Domain):
    created_at: Optional[datetime] = None
    allow_relaying: Optional[bool] = None
    dns_zone_file: Optional[str] = None


class DomainUpdate(DomainCreate):
    name: Optional[str] = None
    aliases: Optional[dict] = None
    is_enabled: Optional[bool] = None
    certificate_management: Optional[dict | StalwartType] = None
    dkim_management: Optional[DkimManagement | DkimManagementProperties] = None
    dns_management: Optional[DnsManagement | DnsManagementProperties] = None
    sub_addressing: Optional[SubAddressing | SubAddressingCustom] = None


class Credential(StalwartType):
    model_config = ConfigDict(polymorphic_serialization=True)

    class Types(StrEnum):
        PASSWORD = 'Password'
        APP_PASSWORD = 'AppPassword'
        API_KEY = 'ApiKey'


class PasswordCredential(Credential):
    secret: str
    otpAuth: Optional[str] = None
    expires_at: Optional[datetime] = None
    allowed_ips: Optional[dict] = None


class SecondaryCredential(Credential):
    """Read-only query object"""

    description: str
    secret: str
    created_at: Optional[datetime] = None
    permissions: StalwartType
    allowed_ips: Optional[dict] = None


class AppPassword(JMapType):
    """A mix of the above credential objects"""

    # Optional: a required field here aborts the whole get_app_passwords list over one credential.
    description: Optional[str] = None
    secret: Optional[str] = None  # Server set
    created_at: Optional[datetime] = None
    expires_at: Optional[datetime] = None
    permissions: Optional[StalwartType] = None
    allowed_ips: Optional[dict] = None


class EmailAlias(BaseSchema):
    enabled: bool
    name: str
    domain_id: str
    description: Optional[str] = None
    full_address: Optional[str] = None  # Our extra, filled in with get_account


class StorageQuota(BaseSchema):
    """Ref: https://stalw.art/docs/ref/object/account/#storagequota"""

    max_emails: Optional[int] = None
    max_mailboxes: Optional[int] = None
    max_email_submissions: Optional[int] = None
    max_email_identities: Optional[int] = None
    max_participant_identities: Optional[int] = None
    max_sieve_scripts: Optional[int] = None
    max_push_subscriptions: Optional[int] = None
    max_calendars: Optional[int] = None
    max_calendar_event_notifications: Optional[int] = None
    max_address_books: Optional[int] = None
    max_contact_cards: Optional[int] = None
    max_files: Optional[int] = None
    max_folders: Optional[int] = None
    max_masked_addresses: Optional[int] = None
    max_app_passwords: Optional[int] = None
    max_api_keys: Optional[int] = None
    max_public_keys: Optional[int] = None
    max_disk_quota: Optional[int] = None


class AccountPermissions(StalwartType):
    """Account permissions. ``@type`` is ``Inherit``, ``Merge`` or ``Replace``; the permission maps are
    ``{name: true}`` objects. ``Replace`` with empty maps leaves the account with no permissions at all.

    Ref: https://stalw.art/docs/ref/object/account/#permissions"""

    enabled_permissions: Optional[dict[str, bool]] = None
    disabled_permissions: Optional[dict[str, bool]] = None


class Account(JMapType, StalwartType):
    """Stalwart Account Type

    .. code-block:: json

        {
          "name": "admin",
          "domainId": "b",
          "credentials": {
            "0": {
              "credentialId": "a",
              "secret": "****",
              "expiresAt": null,
              "allowedIps": {},
              "@type": "Password"
            }
          },
          "createdAt": "2026-07-08T20:45:29Z",
          "memberGroupIds": {},
          "memberTenantId": null,
          "roles": {
            "@type": "Admin"
          },
          "permissions": {
            "@type": "Inherit"
          },
          "quotas": {},
          "aliases": {},
          "description": "System administrator",
          "locale": "en_US",
          "timeZone": null,
          "encryptionAtRest": {
            "@type": "Disabled"
          },
          "@type": "User",
          "usedDiskQuota": 0,
          "emailAddress": "admin@example.org",
          "id": "b"
        }

    Ref: https://stalw.art/docs/ref/object/account/
    """

    class Types(StrEnum):
        USER = 'User'
        GROUP = 'Group'

    name: str
    domain_id: Optional[str | dict] = None
    email_address: Optional[str] = None
    credentials: Optional[dict[str, PasswordCredential | SecondaryCredential]] = None
    created_at: Optional[datetime] = None
    member_groups_ids: Optional[dict] = None
    member_tenant_id: Optional[str] = None
    roles: StalwartType | dict
    permissions: StalwartType
    quotas: Optional[StorageQuota] = None
    used_disk_quota: Optional[int] = None
    aliases: Optional[dict[str, EmailAlias]] = None
    description: Optional[str] = None
    locale: Optional[str] = 'en_US'
    timezone: Optional[str] = None
    encryption_at_rest: StalwartType


class AccountUpdate(Account):
    """An Account model that has no required fields.
    If you are updating an object rather than replacing the entire object you'll need to use json pointers.
    `save_email_addresses` has the best existing example at the moment."""

    name: Optional[str] = None
    permissions: Optional[AccountPermissions | StalwartType] = None
    roles: Optional[StalwartType | dict] = None
    encryption_at_rest: Optional[StalwartType] = None
    locale: Optional[str] = None


class DnsRecord(BaseSchema):
    """Not an existing stalwart type, but it's the response format of the old dns record endpoint.
    Ref: https://stalw.art/docs/0.15/api/management/endpoints/#obtain-dns-records-for-domain"""

    type: Optional[str] = None
    name: Optional[str] = None
    content: Optional[str] = None
    priority: Optional[str] = None  # Custom!
