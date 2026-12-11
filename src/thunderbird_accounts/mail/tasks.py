import datetime
import logging
from typing import Optional

import requests
import sentry_sdk
from celery import shared_task
from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ImproperlyConfigured

from thunderbird_accounts.authentication.models import User
from thunderbird_accounts.celery.base import PatientExternalServiceTask
from thunderbird_accounts.celery.exceptions import TaskFailed
from thunderbird_accounts.celery.retry import (
    raise_retryable_external_service_error,
    retry_transient_external_service_errors,
)
from thunderbird_accounts.mail import wildcard_senders
from thunderbird_accounts.mail.clients import MailClient
from thunderbird_accounts.mail.dkim import (
    CloudflareDNSClient,
    build_hosted_dkim_txt_record_names,
    build_hosted_dkim_txt_records,
    delete_hosted_dkim_txt_records,
    publish_hosted_dkim_txt_records,
)
from thunderbird_accounts.mail.exceptions import (
    AccountNotFoundError,
    DomainNotFoundError,
    HostedDkimDeleteRetry,
    HostedDkimPublishRetry,
    InvalidJMapResponseError,
)
from thunderbird_accounts.mail.domain_verification import (
    extend_verification_lock,
    release_verification_lock,
    verify_domain,
)
from thunderbird_accounts.mail.models import Account, Domain, Email
from thunderbird_accounts.mail.notifications import send_domain_verification_result_email
from thunderbird_accounts.core.types import TaskReturnStatus

# Allow self-healing from problems accessing our DNS provider with generous retry policy.
# This smooths over outages on their end, but also quota overages on our end.
HOSTED_DKIM_PUBLISH_RETRY_DAYS = 14
HOSTED_DKIM_PUBLISH_MAX_RETRIES = 24 * HOSTED_DKIM_PUBLISH_RETRY_DAYS


def _stalwart_check_or_create_domain_entry(stalwart, domain):
    # Check if we have the domain
    try:
        stalwart.get_domain(domain)
    except DomainNotFoundError:
        # The domain doesn't exist in our records, we'll need to create it first
        # And then the dkim record for the domain
        # Annoyingly they all return null...
        stalwart.create_domain(domain)
        stalwart.create_dkim(domain)


def _catch_all_domain_changes(fn_name, emails) -> tuple[list[str], list[str]]:
    """The domain names whose catch-all the stalwart.*_email_addresses call ``fn_name`` removes and adds."""
    if 'replace_email_addresses' in fn_name:
        old_addresses, new_addresses = [email[0] for email in emails], [email[1] for email in emails]
    elif 'delete_email_addresses' in fn_name:
        old_addresses, new_addresses = emails, []
    else:
        old_addresses, new_addresses = [], emails

    def domain_names(addresses):
        return [address[1:].lower() for address in addresses if wildcard_senders.is_catch_all_address(address)]

    return domain_names(old_addresses), domain_names(new_addresses)


def _base_email_address_to_stalwart_account(fn_name, username, emails):
    """A slightly annoying generic stalwart.*_email_addresses caller.
    They were all the same except for like 1 difference so might as well bundle them up."""
    stalwart = MailClient()

    # Don't create or check domain/dkim entries for deletions
    if 'delete_email_addresses' not in fn_name:
        for email in emails:
            # If it's a replace then we're a tuple, grab the new address
            if 'replace_email_addresses' in fn_name:
                email = email[1]

            # FIXME: Only check this on unique occurrences of domains
            domain = email.split('@')[1]

            # Make sure the domain is in stalwart, otherwise we can't save this address
            _stalwart_check_or_create_domain_entry(stalwart, domain)

    fn = getattr(stalwart, fn_name)
    if not fn:
        logging.error(f'[base_email_address_to_stalwart_account] {fn_name} does not exist!')
        raise TaskFailed(
            f'{fn_name} does not exist',
            {
                'username': username,
                'emails': emails,
            },
        )

    # Catch-all changes carry the right to send from any address on the domain. The key goes before its
    # catch-all does, and is added only once the catch-all is in place.
    removed, added = _catch_all_domain_changes(fn_name, emails)
    for domain in Domain.objects.filter(name__in=removed, user__username=username):
        wildcard_senders.remove_domain(domain, stalwart)

    fn(username, emails)

    for domain in Domain.objects.filter(name__in=added, user__username=username):
        wildcard_senders.add_domain(domain, stalwart)

    # Update our main account
    try:
        account = Account.objects.get(name=username)
        now = datetime.datetime.now(datetime.UTC)
        if account.stalwart_updated_at < now:
            account.stalwart_updated_at = now
            account.save()
    except Account.DoesNotExist:
        logging.warning(f'Could not find account with the name {username}, skipping stalwart timestamp updates.')
        pass

    return {
        'username': username,
        'emails': emails,
        'task_status': TaskReturnStatus.SUCCESS,
    }


@shared_task(base=PatientExternalServiceTask, bind=True)
@retry_transient_external_service_errors
def add_email_addresses_to_stalwart_account(self, username: str, emails: list[str]):
    try:
        return _base_email_address_to_stalwart_account('save_email_addresses', username, emails)
    except RuntimeError as ex:
        logging.error(f'[add_email_addresses_to_stalwart_account] Error adding email address to stalwart account {ex}')
        error = ex
    raise TaskFailed(
        str(error),
        {
            'username': username,
            'emails': emails,
        },
    )


@shared_task(base=PatientExternalServiceTask, bind=True)
@retry_transient_external_service_errors
def replace_email_addresses_on_stalwart_account(self, username: str, emails: list[tuple[str, str]]):
    try:
        return _base_email_address_to_stalwart_account('replace_email_addresses', username, emails)
    except RuntimeError as ex:
        logging.error(
            f'[replace_email_addresses_on_stalwart_account] Error replacing email address to stalwart account {ex}'
        )
        error = ex
    raise TaskFailed(
        str(error),
        {
            'username': username,
            'emails': emails,
        },
    )


@shared_task(base=PatientExternalServiceTask, bind=True)
@retry_transient_external_service_errors
def delete_email_addresses_from_stalwart_account(self, username: str, emails: list[str]):
    try:
        return _base_email_address_to_stalwart_account('delete_email_addresses', username, emails)
    except RuntimeError as ex:
        logging.error(
            f'[delete_email_addresses_from_stalwart_account] Error deleting email address to stalwart account {ex}'
        )
        error = ex
    raise TaskFailed(
        str(error),
        {
            'username': username,
            'emails': emails,
        },
    )


@shared_task(base=PatientExternalServiceTask, bind=True)
@retry_transient_external_service_errors
def update_quota_on_stalwart_account(self, username: str, quota: Optional[int]):
    """Updates the quota value on a stalwart account.
    This will cause the account's storage to be tracked by stalwart."""

    # Small fix for db defaulting to None
    if quota is None:
        quota = 0

    try:
        stalwart = MailClient()
        stalwart.update_quota(username, quota)
    except RuntimeError as ex:
        logging.error(f'[update_quota_on_stalwart_account] Error updating quota on stalwart account {ex}')
        raise TaskFailed(
            str(ex),
            {
                'username': username,
                'quota': quota,
            },
        )
    return {
        'username': username,
        'quota': quota,
        'task_status': TaskReturnStatus.SUCCESS,
    }


@shared_task(
    base=PatientExternalServiceTask,
    bind=True,
    max_retries=HOSTED_DKIM_PUBLISH_MAX_RETRIES,
)
def publish_hosted_dkim_dns_records(self, domain_name: str):
    phase = 'initialize'
    dkim_dns_records = []
    hosted_records = []
    expected_record_count = len({selector for selector in settings.STALWART_DKIM_ALGO_SELECTORS.values() if selector})

    try:
        phase = 'fetch_stalwart_dkim_dns_records'
        stalwart = MailClient()
        dkim_dns_records = stalwart.get_dkim_dns_records(domain_name)

        phase = 'build_hosted_txt_records'
        hosted_records = build_hosted_dkim_txt_records(domain_name, dkim_dns_records)

        if settings.HOSTED_DKIM_CLOUDFLARE_ENABLED:
            phase = 'publish_cloudflare_txt_records'
            hosted_records = publish_hosted_dkim_txt_records(
                hosted_records,
                dns_client=CloudflareDNSClient(),
            )
            phase = 'validate_hosted_record_count'
            if len(hosted_records) < expected_record_count:
                reason = (
                    f'Expected {expected_record_count} hosted DKIM records for {domain_name}, got {len(hosted_records)}'
                )
                raise HostedDkimPublishRetry(
                    domain_name,
                    phase,
                    reason,
                    error_type='HostedDkimRecordCountMismatch',
                )
            skipped = False
        # Building and logging the full records is still useful for development.
        else:
            for record in hosted_records:
                logging.info(
                    'HOSTED_DKIM_CLOUDFLARE_ENABLED=false: skipping DNS update to set '
                    f'"{record["type"]} {record["name"]} {record["content"]}"'
                )
            skipped = True
    except ImproperlyConfigured as ex:
        logging.error(f'[publish_hosted_dkim_dns_records] Hosted DKIM is misconfigured: {ex}')
        raise TaskFailed(str(ex), {'domain': domain_name})
    except HostedDkimPublishRetry as ex:
        sentry_sdk.set_context('hosted_dkim_publish_retry', ex.context)
        logging.warning(f'[publish_hosted_dkim_dns_records] Error publishing hosted DKIM records: {ex}')
        raise
    except Exception as ex:
        retry_error = HostedDkimPublishRetry(
            domain_name,
            phase,
            str(ex),
            error_type=type(ex).__name__,
        )
        sentry_sdk.set_context('hosted_dkim_publish_retry', retry_error.context)
        logging.warning(f'[publish_hosted_dkim_dns_records] Error publishing hosted DKIM records: {retry_error}')
        raise retry_error from ex

    return {
        'domain_name': domain_name,
        'records': hosted_records,
        'skipped': skipped,
        'task_status': TaskReturnStatus.SUCCESS,
    }


@shared_task(base=PatientExternalServiceTask, bind=True)
def delete_hosted_dkim_dns_records(self, domain_name: str):
    phase = 'initialize'
    hosted_records = []

    try:
        phase = 'build_hosted_txt_record_names'
        hosted_records = [{'type': 'TXT', 'name': name} for name in build_hosted_dkim_txt_record_names(domain_name)]

        if settings.HOSTED_DKIM_CLOUDFLARE_ENABLED:
            phase = 'delete_cloudflare_txt_records'
            hosted_records = delete_hosted_dkim_txt_records(
                domain_name,
                dns_client=CloudflareDNSClient(),
            )
            skipped = False
        else:
            for record in hosted_records:
                logging.info(
                    '[delete_hosted_dkim_dns_records] '
                    'HOSTED_DKIM_CLOUDFLARE_ENABLED=false: skipping DNS delete for '
                    f'"{record["type"]} {record["name"]}"'
                )
            skipped = True
    except ImproperlyConfigured as ex:
        logging.error(f'[delete_hosted_dkim_dns_records] Hosted DKIM is misconfigured: {ex}')
        raise TaskFailed(str(ex), {'domain': domain_name})
    except HostedDkimDeleteRetry as ex:
        sentry_sdk.set_context('hosted_dkim_delete_retry', ex.context)
        logging.warning(f'[delete_hosted_dkim_dns_records] Error deleting hosted DKIM records: {ex}')
        raise
    except Exception as ex:
        retry_error = HostedDkimDeleteRetry(
            domain_name,
            phase,
            str(ex),
            error_type=type(ex).__name__,
        )
        sentry_sdk.set_context('hosted_dkim_delete_retry', retry_error.context)
        logging.warning(f'[delete_hosted_dkim_dns_records] Error deleting hosted DKIM records: {retry_error}')
        raise retry_error from ex

    return {
        'domain_name': domain_name,
        'records': hosted_records,
        'skipped': skipped,
        'task_status': TaskReturnStatus.SUCCESS,
    }


@shared_task(base=PatientExternalServiceTask, bind=True)
@retry_transient_external_service_errors
def grant_mail_access_role(self, oidc_id: str):
    """Grant the Keycloak role that lets the user's mail clients through the provisioning gate.
    Only enqueue once the Stalwart principal exists. A separate task so a Keycloak failure
    retries the grant alone rather than re-running create_stalwart_account."""
    # Circular import: authentication.clients -> mail.utils -> mail.tasks.
    from thunderbird_accounts.authentication.clients import KeycloakClient
    from thunderbird_accounts.authentication.exceptions import RoleMappingError

    role_name = settings.KEYCLOAK_MAIL_ACCESS_ROLE

    try:
        KeycloakClient().grant_realm_role(oidc_id, role_name)
    except RoleMappingError as ex:
        if isinstance(ex.__cause__, requests.RequestException):
            raise_retryable_external_service_error(ex.__cause__)

        logging.error(f'[grant_mail_access_role] Error granting {role_name} to {oidc_id}: {ex}')
        raise TaskFailed(
            str(ex),
            {
                'oidc_id': oidc_id,
                'role_name': role_name,
            },
        )

    return {
        'oidc_id': oidc_id,
        'role_name': role_name,
        'task_status': TaskReturnStatus.SUCCESS,
    }


@shared_task(base=PatientExternalServiceTask, bind=True)
@retry_transient_external_service_errors
def create_stalwart_account(
    self,
    oidc_id: str,
    username: str,
    email: str,
    full_name: Optional[str] = None,
    app_password: Optional[str] = None,
    quota: Optional[int] = None,
):
    """Creates a Stalwart Account with the given parameters. OIDC ID is currently just used for error logging,
    but is still required. App Passwords can be set now, or later.

    Note: Email should be Thundermail address. Stalwart does not need your recovery email."""

    user = User.objects.get(oidc_id=oidc_id)

    stalwart = MailClient()
    domain = email.split('@')[1]

    if domain != settings.PRIMARY_EMAIL_DOMAIN:
        error = f'Cannot create Stalwart account with non-primary email domain: {domain}'
        logging.error(f'[create_stalwart_account] {error}')

        raise TaskFailed(
            str(error),
            {'oidc_id': oidc_id, 'user_uuid': user.uuid},
        )

    emails = [
        email,
        # Create every other allowed alias too
        *[
            email.replace(f'@{settings.PRIMARY_EMAIL_DOMAIN}', f'@{_domain}')
            for _domain in settings.ALLOWED_EMAIL_DOMAINS[1:]
        ],
    ]

    lock_key = f'create-stalwart-account-lock:{user.uuid}'
    if not cache.add(lock_key, 1, timeout=settings.CREATE_STALWART_ACCOUNT_LOCK_SECONDS):
        logging.info(f'[create_stalwart_account] Account [{user.uuid}] is being provisioned by another run, retrying.')
        raise self.retry(countdown=settings.CREATE_STALWART_ACCOUNT_LOCK_RETRY_SECONDS)

    try:
        return _provision_stalwart_account(
            stalwart, user, oidc_id, username, email, emails, full_name, app_password, quota
        )
    finally:
        cache.delete(lock_key)


def _provision_stalwart_account(
    stalwart,
    user: User,
    oidc_id: str,
    username: str,
    email: str,
    emails: list[str],
    full_name: Optional[str],
    app_password: Optional[str],
    quota: Optional[int],
):
    from thunderbird_accounts.subscription.tasks import add_subscriber_to_mailchimp_list

    domain = email.split('@')[1]
    _stalwart_check_or_create_domain_entry(stalwart, domain)
    for alias in emails[1:]:
        _domain = alias.split('@')[1]
        _stalwart_check_or_create_domain_entry(stalwart, _domain)

    # Lookup the account first, this shouldn't happen but if we have a left-over account then it's a problem.
    stalwart_account = None

    try:
        stalwart_account = stalwart.get_account(username)
    except AccountNotFoundError:
        pass
    except InvalidJMapResponseError as ex:
        # Cover any jmap response errors, these also require manual fixing (re-running activate sub features)
        sentry_sdk.capture_exception(ex)
        raise TaskFailed(
            str(ex.validation_error),
            {'oidc_id': oidc_id, 'user_uuid': user.uuid},
        )
    except Exception as ex:
        # Any other error means we couldn't confirm the account is absent. Fail the task rather than
        # continuing on and risk creating a duplicate / linking an orphaned account.
        sentry_sdk.capture_exception(ex)
        raise TaskFailed(
            str(ex),
            {'oidc_id': oidc_id, 'user_uuid': user.uuid},
        )

    if stalwart_account is not None:
        stalwart_pkid = stalwart_account.get('id')
        # Never adopt a principal that isn't already linked to this user's Account (#1239).
        linked_account = (
            Account.objects.filter(user=user, name=user.username, stalwart_id=stalwart_pkid).first()
            if stalwart_pkid is not None and username == user.username
            else None
        )
        if linked_account:
            held_addresses = _principal_addresses(stalwart_account)
            repaired = _save_account_email_rows(
                linked_account, user.username, [alias for alias in emails[1:] if alias.lower() in held_addresses]
            )
            grant_mail_access_role.delay(oidc_id)
            if repaired:
                logging.warning(
                    f'[create_stalwart_account] Account [{user.uuid}] was linked without a primary Email row, repaired.'
                )
                if settings.USE_MAILCHIMP:
                    add_subscriber_to_mailchimp_list.delay(str(user.uuid))
            else:
                logging.info(
                    f'[create_stalwart_account] Account [{user.uuid}] is already provisioned, skipping create.'
                )
            return {
                'oidc_id': oidc_id,
                'stalwart_pkid': stalwart_pkid,
                'user_uuid': user.uuid,
                'task_status': TaskReturnStatus.SUCCESS,
                'skipped': True,
                'repaired': repaired,
            }

        logging.error(f'[create_stalwart_account] Account [{user.uuid}] already exists in Stalwart!')
        raise TaskFailed(
            str('Account already exists in Stalwart'),
            {
                'oidc_id': oidc_id,
                'user_uuid': user.uuid,
                'stalwart_pkid': stalwart_pkid,
            },
        )

    # We need to create this after dkim and domain records exist
    pkid = stalwart.create_account(emails, username, full_name, app_password, quota)
    now = datetime.datetime.now(datetime.UTC)

    # Don't create the account if we already have it (this is safe as this object contains no info by itself)
    # Also create their account objects
    account, account_was_created = Account.objects.update_or_create(
        name=user.username,
        defaults={
            'active': True,
            'quota': quota,
            'stalwart_id': pkid,
            'stalwart_updated_at': now,
        },
        create_defaults={
            'active': True,
            'quota': quota,
            'stalwart_id': pkid,
            'stalwart_updated_at': now,
            'user_id': user.uuid,
            'stalwart_created_at': now,
        },
    )

    if not account_was_created:
        # Something is wrong, why wasn't this removed? Let's bug sentry about it.
        logging.error(
            f'[create_stalwart_account] Account reference [{account.uuid}] already existed. '
            'It should probably not exist.'
        )

    # Edge-case: don't override an existing stalwart_created_at timestamp
    if not account.stalwart_created_at:
        account.stalwart_created_at = now
        account.save()

    _save_account_email_rows(account, user.username, emails[1:])

    grant_mail_access_role.delay(oidc_id)

    # Fire off the task to add folks to the mailing list (so we can send them a welcome email)
    if settings.USE_MAILCHIMP:
        add_subscriber_to_mailchimp_list.delay(str(user.uuid))

    return {
        'oidc_id': oidc_id,
        'stalwart_pkid': pkid,
        'user_uuid': user.uuid,
        'task_status': TaskReturnStatus.SUCCESS,
        'skipped': False,
        'repaired': False,
    }


def _principal_addresses(stalwart_account) -> set[str]:
    if isinstance(stalwart_account, dict):
        addresses = stalwart_account.get('emails') or []
    else:
        addresses = [
            stalwart_account.email_address,
            *(alias.full_address for alias in (stalwart_account.aliases or {}).values()),
        ]
    return {address.lower() for address in addresses if address}


def _save_account_email_rows(account: Account, primary_address: str, aliases: list[str]) -> bool:
    _, primary_created = Email.objects.update_or_create(
        address=primary_address,
        create_defaults={
            'type': Email.EmailType.PRIMARY.value,
            'account_id': account.uuid,
        },
    )
    for alias in aliases:
        Email.objects.update_or_create(
            address=alias,
            create_defaults={
                'type': Email.EmailType.ALIAS.value,
                'account_id': account.uuid,
            },
        )
    return primary_created


@shared_task(bind=True)
def reconcile_wildcard_senders(self):
    """Periodic repair of Stalwart's wildcard senders lookup. Its first run creates the keys for catch-alls
    that predate the lookup."""
    if not wildcard_senders.is_enabled():
        return {'task_status': TaskReturnStatus.SUCCESS, 'skipped': True}

    result = wildcard_senders.reconcile()
    if result['removed']:
        # A key without a catch-all is a send right nothing accounts for.
        logging.warning(f'[reconcile_wildcard_senders] Removed unaccounted keys: {result["removed"]}')
    if result['created']:
        logging.info(f'[reconcile_wildcard_senders] Created missing keys: {result["created"]}')

    if result['failed']:
        logging.error(f'[reconcile_wildcard_senders] Stalwart rejected keys: {result["failed"]}')

    return {**result, 'task_status': TaskReturnStatus.SUCCESS}


class VerifyCustomDomainTask(PatientExternalServiceTask):
    """Holds the domain's verification lock for as long as the task is retrying."""

    def on_retry(self, exc, task_id, args, kwargs, einfo):
        extend_verification_lock(
            args[0],
            settings.CELERY_PATIENT_TASK_RETRY_BACKOFF_MAX + settings.CUSTOM_DOMAIN_VERIFICATION_LOCK_SECONDS,
        )

    def on_failure(self, exc, task_id, args, kwargs, einfo):
        # Retries ran out: don't leave the domain pending, as the view reset it when queueing.
        Domain.objects.filter(uuid=args[0], status=Domain.DomainStatus.PENDING).update(
            status=Domain.DomainStatus.FAILED, last_verification_attempt=datetime.datetime.now(datetime.UTC)
        )
        release_verification_lock(args[0])


@shared_task(base=VerifyCustomDomainTask, bind=True)
def verify_custom_domain_and_notify(self, domain_uuid: str):
    """Verifies a custom domain, then emails its owner the overall result."""
    try:
        domain = Domain.objects.select_related('user').get(uuid=domain_uuid)
    except Domain.DoesNotExist:
        logging.info(f'[verify_custom_domain_and_notify] Domain {domain_uuid} no longer exists, skipping.')
        release_verification_lock(domain_uuid)
        return {'domain_uuid': domain_uuid, 'task_status': TaskReturnStatus.SUCCESS}

    try:
        verify_domain(domain)
    except Exception as ex:
        # Transient mail backend failures are retried by the task base; anything else fails the verification.
        if isinstance(ex, requests.RequestException):
            raise_retryable_external_service_error(ex)
        logging.exception(f'[verify_custom_domain_and_notify] Error verifying domain {domain.name}: {ex}')
        domain.status = Domain.DomainStatus.FAILED
        domain.last_verification_attempt = datetime.datetime.now(datetime.UTC)
        domain.save()

    release_verification_lock(domain.uuid)

    try:
        send_domain_verification_result_email(domain)
    except Exception as ex:
        # The verification result is already saved; a notification failure must not fail or retry the task.
        logging.warning(f'[verify_custom_domain_and_notify] Could not email result for {domain.name}: {ex}')

    return {
        'domain_uuid': domain_uuid,
        'status': domain.status,
        'task_status': TaskReturnStatus.SUCCESS,
    }
