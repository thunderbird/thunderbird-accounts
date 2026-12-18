from thunderbird_accounts.core.types import AuthenticatedHttpRequest
import json
import re
import logging
import secrets
import requests

import requests.exceptions
import sentry_sdk
import waffle
from django.conf import settings
from django.db import IntegrityError, transaction
from django.contrib.admin.views.decorators import staff_member_required
from django.contrib.auth.decorators import login_required
from django.http import HttpRequest, JsonResponse, Http404
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods
from django.utils.translation import gettext_lazy as _
from django.views.generic import TemplateView
from rest_framework.authentication import SessionAuthentication
from rest_framework.decorators import api_view, authentication_classes, permission_classes
from rest_framework.exceptions import ParseError
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response

from thunderbird_accounts.authentication.exceptions import KeycloakError
from thunderbird_accounts.authentication.middleware import AccountsOIDCBackend
from thunderbird_accounts.authentication.reserved import is_reserved
from thunderbird_accounts.mail.app_passwords import (
    APP_PASSWORD_CLIENT_ERRORS,
    AppPasswordNameError,
    app_password_error_response,
    app_password_management_required,
    is_internal_app_password,
    parse_app_password_name,
    serialize_app_password,
    visible_app_passwords,
)
from thunderbird_accounts.mail.clients import MailClient
from thunderbird_accounts.mail.display_name import (
    DISPLAY_NAME_PROHIBITED_CHARACTERS,
    has_prohibited_characters,
    is_too_long,
    set_display_name,
)
from thunderbird_accounts.mail.clients.mail_client_jmap import MailClientUserJMAP
from thunderbird_accounts.mail.dkim import build_customer_dkim_cname_records
from thunderbird_accounts.core.validators import normalize_custom_domain
from thunderbird_accounts.mail.exceptions import (
    AccessTokenNotFound,
    AccountNotFoundError,
    AppPasswordSetError,
    DomainAlreadyExistsError,
    DomainNotFoundError,
    EmailNotValidError,
    MAIL_CLIENT_ERRORS,
)
from thunderbird_accounts.mail.domain_verification import (
    acquire_verification_lock,
    release_verification_lock,
    verify_domain,
)
from thunderbird_accounts.mail.utils import (
    filter_app_passwords,
    is_address_taken,
    validate_email,
)

from thunderbird_accounts.mail.models import Account, Email, Domain
from thunderbird_accounts.mail import tasks as mail_tasks
from thunderbird_accounts.mail import utils
from thunderbird_accounts.mail import wildcard_senders
from thunderbird_accounts.subscription.decorators import active_subscription_required

# Ids like 'godaddy' or 'metanet-plesk'
# Added on the module level so it doesn't get recompiled on every method call
DNS_PROVIDER_ID_PATTERN = re.compile(r'[a-z0-9-]{1,50}')


def _capture_domain_exception(exception: Exception, domain: Domain, *, phase: str):
    sentry_sdk.set_context(
        'domain',
        {
            'phase': phase,
            'domain_name': domain.name,
            'domain_status': domain.status,
        },
    )
    sentry_sdk.capture_exception(exception)


@login_required
@require_http_methods(['POST'])
@active_subscription_required(error_message=_('An active subscription is required to set an app password.'))
@sensitive_post_parameters('password')
def app_password_set(request: HttpRequest):
    """Sets an app password for a remote Stalwart account"""

    try:
        data = json.loads(request.body)
        new_password = data.get('password')
        label = data.get('name')

        # Under JMAP Stalwart generates the secret, so only the legacy path takes a password from the user.
        if not label or (not new_password and not settings.STALWART_ADMIN_API_USE_JMAP):
            return JsonResponse({'success': False, 'error': str(_('Label and password are required'))}, status=400)

        if not request.user.stalwart_primary_email:
            return JsonResponse(
                {
                    'success': False,
                    'error': str(_('Thundermail account setup is still in progress. Please try again shortly.')),
                    'code': 'mail_account_not_ready',
                },
                status=409,
            )

        if settings.STALWART_ADMIN_API_USE_JMAP:
            access_token = request.session.get('oidc_access_token')
            if not access_token:
                return JsonResponse(
                    {'success': False, 'error': str(_('Your session has expired. Please sign in again.'))},
                    status=401,
                )

            canonical_label = request.user.stalwart_primary_email
            generated = MailClientUserJMAP(canonical_label, access_token).replace_app_password(canonical_label)
            return JsonResponse(
                {
                    'success': True,
                    'message': str(_('Password set successfully')),
                    'app_password': generated.secret,
                }
            )

        stalwart_client = MailClient()

        email_user = stalwart_client.get_account(request.user.stalwart_primary_email)

        # Find and delete all previously existing app passwords, keeping
        # the one created by the Appointment CalDAV setup flow.
        for secret in filter_app_passwords(email_user.get('secrets', [])):
            stalwart_client.delete_app_password(request.user.stalwart_primary_email, secret)

        # Create and save the new app password
        new_secret = utils.save_app_password(label, new_password)
        stalwart_client.save_app_password(request.user.stalwart_primary_email, new_secret)

        return JsonResponse({'success': True, 'message': str(_('Password set successfully'))})
    except AccountNotFoundError:
        return JsonResponse(
            {'success': False, 'error': str(_('Could not connect to Thundermail, please try again later.'))}, status=500
        )
    except json.JSONDecodeError:
        return JsonResponse({'success': False, 'error': str(_('Invalid request data'))}, status=400)
    except Exception as e:
        logging.error(f'Error setting app password: {e}')
        return JsonResponse(
            {'success': False, 'error': str(_('An error occurred while setting the password. Please try again.'))},
            status=500,
        )


@never_cache
@api_view(['GET'])
@authentication_classes([SessionAuthentication])
@permission_classes([IsAuthenticated])
@active_subscription_required(error_message=_('An active subscription is required to manage app passwords.'))
@app_password_management_required
def app_password_list(request: Request, jmap_client: MailClientUserJMAP):
    """Lists the metadata (never the secret) of the app passwords the user manages themselves."""
    try:
        credentials = visible_app_passwords(jmap_client.get_app_passwords())
    except APP_PASSWORD_CLIENT_ERRORS as ex:
        return app_password_error_response(ex, _('Could not load your app passwords, please try again later.'))

    return Response(
        {
            'success': True,
            'username': request.user.stalwart_primary_email,
            'appPasswords': [serialize_app_password(credential) for credential in credentials],
        }
    )


@never_cache
@api_view(['POST'])
@authentication_classes([SessionAuthentication])
@permission_classes([IsAuthenticated])
@active_subscription_required(error_message=_('An active subscription is required to manage app passwords.'))
@app_password_management_required
def app_password_create(request: Request, jmap_client: MailClientUserJMAP):
    """Creates one more named app password; existing credentials are left untouched (RFC 8620 §5.3 create only)."""
    try:
        name = parse_app_password_name(request.data)
    except ParseError:
        return Response({'success': False, 'error': str(_('Invalid request data'))}, status=400)
    except AppPasswordNameError as ex:
        return Response({'success': False, 'error': ex.message}, status=400)

    try:
        created = jmap_client.save_app_password(name)
    except AppPasswordSetError as ex:
        if ex.type == 'overQuota':
            return Response(
                {
                    'success': False,
                    'error': str(
                        _(
                            'You have reached the maximum number of app passwords. '
                            'Remove one you no longer use before creating another.'
                        )
                    ),
                    'code': 'app_password_quota',
                },
                status=409,
            )
        return app_password_error_response(ex, _('Could not create the app password, please try again later.'))
    except APP_PASSWORD_CLIENT_ERRORS as ex:
        return app_password_error_response(ex, _('Could not create the app password, please try again later.'))

    # The secret only exists in this response, so no failure of the optional metadata reload may turn the
    # completed creation into an error.
    app_password = {'id': created.id, 'name': name, 'createdAt': None}
    try:
        for credential in jmap_client.get_app_passwords():
            if credential.id == created.id:
                app_password = serialize_app_password(credential)
                break
    except Exception as ex:
        logging.warning(f'[app_password_create] Created app password but could not reload its metadata: {ex}')

    return Response(
        {
            'success': True,
            'appPassword': app_password,
            'secret': created.secret,
            'username': request.user.stalwart_primary_email,
        }
    )


@never_cache
@api_view(['DELETE'])
@authentication_classes([SessionAuthentication])
@permission_classes([IsAuthenticated])
@active_subscription_required(error_message=_('An active subscription is required to manage app passwords.'))
@app_password_management_required
def app_password_revoke(request: Request, credential_id: str, jmap_client: MailClientUserJMAP):
    """Revokes exactly one of the user's own app passwords. Already-gone credentials answer 404 without erroring."""
    # The code lets the client tell "this credential is already gone" apart from any other 404.
    not_found = Response(
        {'success': False, 'error': str(_('App password not found.')), 'code': 'app_password_not_found'}, status=404
    )
    error_message = _('Could not remove the app password, please try again later.')

    try:
        credentials = jmap_client.get_app_passwords()
    except APP_PASSWORD_CLIENT_ERRORS as ex:
        return app_password_error_response(ex, error_message)

    target = next((credential for credential in credentials if credential.id == credential_id), None)
    if target is None:
        # Double submits land here; the credential is gone, which is what the caller wanted.
        logging.info(f'[app_password_revoke] Credential {credential_id!r} not found for user {request.user.uuid}')
        return not_found
    if is_internal_app_password(target.description):
        # Hidden internal credentials are never revocable from here, and must not look "already gone" either.
        logging.info(
            f'[app_password_revoke] Refused to revoke internal credential {credential_id!r} '
            f'for user {request.user.uuid}'
        )
        return Response({'success': False, 'error': str(_('App password not found.'))}, status=404)

    try:
        jmap_client.delete_app_password(credential_id)
    except AppPasswordSetError as ex:
        if ex.type == 'notFound':
            logging.info(
                f'[app_password_revoke] Credential {credential_id!r} was already gone for user {request.user.uuid}'
            )
            return not_found
        return app_password_error_response(ex, error_message)
    except APP_PASSWORD_CLIENT_ERRORS as ex:
        return app_password_error_response(ex, error_message)

    return Response({'success': True, 'id': credential_id})


@login_required
@require_http_methods(['POST'])
@active_subscription_required
@sensitive_post_parameters('display-name')
def display_name_set(request: HttpRequest):
    """Sets a display name for a remote Stalwart account"""

    try:
        data = json.loads(request.body)
        display_name = data.get('display-name')
    except json.JSONDecodeError:
        return JsonResponse({'success': False, 'error': str(_('Invalid request data'))}, status=400)

    display_name = display_name.strip() if isinstance(display_name, str) else ''
    if not display_name:
        return JsonResponse({'success': False, 'error': str(_('Display name is required'))}, status=400)

    if is_too_long(display_name):
        return JsonResponse({'success': False, 'error': str(_('Display name is too long.'))}, status=400)

    if has_prohibited_characters(display_name):
        return JsonResponse(
            {
                'success': False,
                'error': str(
                    _('Display name cannot contain any of these characters: %(characters)s')
                    % {'characters': DISPLAY_NAME_PROHIBITED_CHARACTERS}
                ),
            },
            status=400,
        )

    try:
        set_display_name(request.user, display_name)
    except (KeycloakError, *MAIL_CLIENT_ERRORS) as ex:
        logging.error(f'Error setting display name: {ex}')
        return JsonResponse(
            {'success': False, 'error': str(_('Could not update your display name, please try again later.'))},
            status=500,
        )

    return JsonResponse({'success': True, 'message': str(_('Display name set successfully'))})


@login_required
@require_http_methods(['POST'])
@active_subscription_required
def create_custom_domain(request: AuthenticatedHttpRequest):
    """Creates a custom domain for the user"""
    data = json.loads(request.body)
    domain_name = data.get('domain-name')

    if not domain_name:
        return JsonResponse({'success': False, 'error': _('Domain name is required')}, status=400)

    domain_name = normalize_custom_domain(domain_name)
    if not domain_name:
        return JsonResponse({'success': False, 'error': _('Enter a valid domain name.')}, status=400)

    custom_domain_count = request.user.domains.count()

    if custom_domain_count >= request.user.plan.mail_domain_count:
        return JsonResponse(
            {'success': False, 'error': _('You have reached the maximum number of custom domains')}, status=400
        )

    try:
        stalwart_client = MailClient()

        try:
            domain = stalwart_client.get_domain(domain_name)
            if domain:
                raise DomainAlreadyExistsError(domain_name)
        except DomainNotFoundError:
            pass

        # New domains are created in Stalwart at verification, not here, because Stalwart treats a Domain as
        # local even while it is disabled. The DKIM CNAMEs a customer needs before then have fixed targets.
        # Only an environment still on the pre-v0.16 Stalwart API creates DKIM keys at this point.
        if not request.user.is_migrated:
            # If request fails the dkim will hit our general exception catch
            # we want this to happen before the local reference (Domain model) is created
            # so we're not missing any dkim records in the dns record list.
            stalwart_client.create_dkim(domain_name)

        with transaction.atomic():
            try:
                Domain.objects.create(
                    name=domain_name,
                    user=request.user,
                    # Set by verify_domain, when the domain is created in Stalwart.
                    stalwart_id=None,
                    stalwart_created_at=None,
                )
            except IntegrityError:
                raise DomainAlreadyExistsError(domain_name)
            if not request.user.is_migrated:
                # Hosted records are published only once the row is durable, so a failed creation has none to
                # remove and a publish can never race the delete of the same domain.
                transaction.on_commit(lambda: mail_tasks.publish_hosted_dkim_dns_records.delay(domain_name))

    except DomainAlreadyExistsError:
        return JsonResponse(
            {
                'success': False,
                'error': _('This domain is already configured.'),
                # This error returns a code so that the frontend can show a i18n message with a link to contact page
                'code': 'domain_already_configured',
            },
            status=400,
        )

    except Exception as e:
        logging.error(f'Error creating custom domain: {e}')
        return JsonResponse(
            {'success': False, 'error': 'An error occurred while creating the custom domain. Please try again later.'},
            status=500,
        )

    return JsonResponse({'success': True, 'domain_name': domain_name})


@login_required
@require_http_methods(['GET'])
@active_subscription_required
def list_custom_domains(request: AuthenticatedHttpRequest):
    """Lists the user's custom domains and their verification status"""
    domains = [
        {'name': domain.name, 'status': domain.status, 'setupIncomplete': domain.is_setup_incomplete}
        for domain in request.user.domains.all()
    ]
    return JsonResponse({'success': True, 'domains': domains})


@login_required
@require_http_methods(['GET'])
@active_subscription_required
def get_custom_domain_verification_result(request: AuthenticatedHttpRequest):
    """Gets the outcome of the last verification attempt, e.g. to show which records need fixing"""
    domain = request.user.domains.filter(name=request.GET.get('domain-name', '').lower()).first()
    if not domain:
        return JsonResponse({'success': False, 'error': _('Domain not found')}, status=404)

    return JsonResponse(
        {
            # Empty when the domain was never verified or the last attempt failed before it produced a result
            **(domain.last_verification_result or {}),
            'success': True,
            'status': domain.status,
            'dns_provider': domain.dns_provider,
            'last_verification_attempt': domain.last_verification_attempt,
        }
    )


@login_required
@require_http_methods(['GET'])
@active_subscription_required
def get_dns_records(request: HttpRequest):
    """Gets the DNS records for a custom domain"""
    domain = request.user.domains.get(name=request.GET.get('domain-name'))
    if not domain:
        return JsonResponse({'success': False, 'error': _('Domain not found')}, status=404)

    try:
        stalwart_client = MailClient()
        dns_records = stalwart_client.build_expected_dns_records(domain.name)

        return JsonResponse(
            {
                'success': True,
                'critical_errors': [],
                'warnings': [],
                'dns_records': dns_records,
                'stale_dns_records': [],
                'dkim_cname_records': build_customer_dkim_cname_records(domain.name),
            }
        )
    except Exception as e:
        logging.error(f'Error getting DNS records: {e}')
        return JsonResponse(
            {'success': False, 'error': 'An error occurred while getting the DNS records. Please try again later.'},
            status=500,
        )


# Backend responses that indicate the operation may succeed if attempted later.
# A numeric 5xx range would be too broad: statuses such as 501 and 505 describe
# conditions that retrying does not normally resolve.
_TRANSIENT_BACKEND_STATUS_CODES = frozenset({500, 502, 503, 504})


def _is_transient_backend_error(exc: requests.RequestException) -> bool:
    """Whether a MailClient/requests failure is a transient upstream outage.

    True for an explicitly retryable backend response, or for a connection/timeout
    error where no response was received. Other request failures are treated as
    genuine errors rather than assuming that retrying will resolve them.
    """
    response = getattr(exc, 'response', None)
    if response is not None:
        return response.status_code in _TRANSIENT_BACKEND_STATUS_CODES

    return isinstance(exc, (requests.ConnectionError, requests.Timeout))


def _domain_verification_error(domain, exc) -> JsonResponse:
    """Mark the domain FAILED and return the generic 500 verification error."""
    domain.status = Domain.DomainStatus.FAILED
    domain.save()
    logging.error(f'Error verifying domain: {exc}')
    return JsonResponse(
        {'success': False, 'error': 'An error occurred while verifying the domain. Please try again later.'},
        status=500,
    )


@login_required
@require_http_methods(['POST'])
@active_subscription_required
def verify_custom_domain(request: AuthenticatedHttpRequest):
    """Verifies a custom domain"""
    data = json.loads(request.body)
    domain_name = data.get('domain-name')
    if not domain_name:
        return JsonResponse({'success': False, 'error': _('Domain name is required')}, status=400)

    domain_name = domain_name.lower()

    domain = request.user.domains.get(name=domain_name)
    if not domain:
        return JsonResponse({'success': False, 'error': _('Domain not found')}, status=404)

    # Optional, sent when the user picks who manages their DNS. Provider ids are matched by the frontend.
    dns_provider = data.get('dns-provider')
    if dns_provider is not None:
        if not isinstance(dns_provider, str) or not DNS_PROVIDER_ID_PATTERN.fullmatch(dns_provider):
            return JsonResponse({'success': False, 'error': _('Invalid DNS provider')}, status=400)
        if domain.dns_provider != dns_provider:
            domain.dns_provider = dns_provider
            domain.save(update_fields=['dns_provider'])

    if waffle.flag_is_active(request, settings.WAFFLE_FLAG_CUSTOM_DOMAINS_REVAMP):
        if acquire_verification_lock(domain.uuid):
            previous_status = domain.status
            # A re-verification starts over, so the domain shouldn't keep claiming to be verified meanwhile.
            # This has to be saved before queueing, or the task could finish first and be overwritten.
            if previous_status == Domain.DomainStatus.VERIFIED:
                domain.status = Domain.DomainStatus.PENDING
                domain.save(update_fields=['status'])
            try:
                mail_tasks.verify_custom_domain_and_notify.delay(str(domain.uuid))
            except Exception:
                if domain.status != previous_status:
                    domain.status = previous_status
                    domain.save(update_fields=['status'])
                release_verification_lock(domain.uuid)
                raise
        return JsonResponse({'success': True, 'queued': True}, status=202)

    # One verification of a domain at a time: two at once would both create it in Stalwart, and the one that lost
    # would mark a domain FAILED that the other had just verified.
    if not acquire_verification_lock(domain.uuid):
        return JsonResponse({'success': False, 'code': 'verification_in_progress'}, status=409)

    try:
        result = verify_domain(domain)
        return JsonResponse({'success': result.is_verified, **result.response_data})
    except requests.RequestException as e:
        # For transient errors, return 503 to the frontend, warn in the logs but don't call Sentry.
        if _is_transient_backend_error(e):
            logging.warn(f'Error verifying domain (mail backend unavailable): {e}')
            return JsonResponse(
                {'success': False, 'code': 'mail_backend_unavailable'},
                status=503,
            )
        # A non-transient backend error (e.g. a 4xx) is a genuine failure.
        return _domain_verification_error(domain, e)
    except Exception as e:
        return _domain_verification_error(domain, e)
    finally:
        release_verification_lock(domain.uuid)


@login_required
@require_http_methods(['DELETE'])
@active_subscription_required
def remove_custom_domain(request: AuthenticatedHttpRequest):
    """Removes a custom domain"""
    data = json.loads(request.body)
    domain_name = data.get('domain-name')

    if not domain_name:
        return JsonResponse({'success': False, 'error': _('Domain name is required')}, status=400)

    domain_name = domain_name.lower()
    try:
        domain = request.user.domains.get(name=domain_name)
    except Domain.DoesNotExist:
        logging.info(f'Custom domain {domain_name} was already removed for user {request.user.uuid}')
        return JsonResponse({'success': True})

    try:
        account = Account.objects.get(user=request.user)
    except Account.DoesNotExist:
        logging.info(f'remove_custom_domain: Account not found for user {request.user.uuid}')
        return JsonResponse(
            {'success': False, 'error': _('There was an error retrieving your mail account.')},
            status=404,
        )

    # Any aliases using this domain are removed along with it
    domain_aliases = Email.objects.filter(
        type=Email.EmailType.ALIAS,
        account=account,
        address__iendswith=f'@{domain_name}',
    )

    alias_addresses = [alias.address.lower() for alias in domain_aliases]

    stalwart_client = MailClient()
    cleanup_phase = 'load_local_domains'
    try:
        cleanup_phase = 'delete_wildcard_sender'
        wildcard_senders.remove_domain(domain, stalwart_client)

        if alias_addresses:
            cleanup_phase = 'delete_stalwart_aliases'
            stalwart_client.delete_email_addresses(request.user.stalwart_primary_email, alias_addresses)
            cleanup_phase = 'delete_local_aliases'
            domain_aliases.delete()

        cleanup_phase = 'load_local_domains'
        domains = request.user.domains.filter(name__iexact=domain_name).all()
        # There should only be one here, but just in case...
        for _domain in domains:
            if _domain.stalwart_id or request.user.is_migrated:
                try:
                    cleanup_phase = 'delete_stalwart_domain'
                    stalwart_client.delete_domain(_domain.name)
                except DomainNotFoundError as ex:
                    # stalwart_id is set when the domain is created in Stalwart, so a missing one is only
                    # worth reporting when we have it. Either way, carry on and delete the local ref.
                    if _domain.stalwart_id:
                        _capture_domain_exception(ex, domain, phase='delete_stalwart_domain_not_found')

            if not request.user.is_migrated:
                # The v0.16 delete_domain removes the domain's signatures itself; the legacy one does not.
                cleanup_phase = 'delete_dkim'
                stalwart_client.delete_dkim(_domain.name)

            # Hosted records may have been published (at creation for a legacy domain, at verification for a
            # migrated one), so they are removed for every one.
            cleanup_phase = 'delete_hosted_dkim_dns_records'
            mail_tasks.delete_hosted_dkim_dns_records.delay(_domain.name)
            break

        cleanup_phase = 'delete_local_domain'
        domain.delete()

    except Exception as e:
        logging.error(f'Error removing custom domain: {e}')
        _capture_domain_exception(e, domain, phase=cleanup_phase)
        return JsonResponse(
            {'success': False, 'error': 'An error occurred while removing the custom domain. Please try again later.'},
            status=500,
        )

    return JsonResponse({'success': True})


@login_required
@require_http_methods(['POST'])
@active_subscription_required
def add_email_alias(request: HttpRequest):
    """Adds an email alias"""
    data = json.loads(request.body)
    email_alias = data.get('email-alias')
    domain = data.get('domain')
    is_shared_domain = domain in settings.ALLOWED_EMAIL_DOMAINS
    # Verification is the proof of ownership, so an unverified domain is treated as not found.
    is_custom_domain = (
        not is_shared_domain and request.user.domains.filter(status=Domain.DomainStatus.VERIFIED, name=domain).exists()
    )
    is_catch_all = is_custom_domain and (email_alias == '*' or email_alias == '')

    # We don't need to specify the asterisk for catch-all on stalwart's end.
    if is_catch_all:
        email_alias = ''

    email_alias = email_alias.lower()

    full_email_alias = f'{email_alias}@{domain}'

    if not is_catch_all and email_alias and '+' in email_alias:
        return JsonResponse(
            {'success': False, 'error': _('The + symbol is not allowed.')},
            status=400,
        )

    if domain in settings.ALLOWED_EMAIL_DOMAINS and len(email_alias) < settings.MIN_CUSTOM_DOMAIN_ALIAS_LENGTH:
        return JsonResponse(
            {'success': False, 'error': _('Email alias must be at least 3 characters long.')},
            status=400,
        )

    # A lone * is only meaningful as a catch-all request on a custom domain.
    if not is_catch_all and '*' in email_alias:
        return JsonResponse(
            {'success': False, 'error': _('The * symbol is not allowed as part of an alias name.')},
            status=400,
        )

    if not is_catch_all:
        # min_length=1 because the domain-specific minimum has already been checked above.
        try:
            validate_email(full_email_alias, min_length=1)
        except EmailNotValidError as ex:
            return JsonResponse({'success': False, 'error': ex.error_message}, status=400)

    if (not is_catch_all and not email_alias) or not domain:
        return JsonResponse({'success': False, 'error': _('Email alias and domain are required.')}, status=400)

    # Checked before the reserved/taken checks so their 403 cannot reveal addresses on a domain the user does not own.
    if not is_custom_domain and not is_shared_domain:
        return JsonResponse({'success': False, 'error': _('Domain not found.')}, status=404)

    if not is_catch_all and not is_custom_domain and is_reserved(email_alias):
        return JsonResponse({'success': False, 'error': _('You cannot use this email address.')}, status=403)

    # The Stalwart lookup only matches mailbox names on the primary domain, so it cannot answer for a custom domain.
    if is_address_taken(full_email_alias, check_remote=is_shared_domain):
        return JsonResponse({'success': False, 'error': _('You cannot use this email address.')}, status=403)

    # Get the user's account
    try:
        account = Account.objects.get(user=request.user)
    except Account.DoesNotExist:
        logging.error(f'Account not found for user {request.user.uuid}')
        return JsonResponse(
            {'success': False, 'error': _('There was an error retrieving your mail account.')},
            status=404,
        )

    emails = account.email_set.filter(type=Email.EmailType.ALIAS.value).all()
    shared_domain_aliases = list(
        filter(None, [email.address.split('@')[1] in settings.ALLOWED_EMAIL_DOMAINS for email in emails])
    )

    # If it's a shared domain, add one to the count and see if we go over the plan's limit.
    if is_shared_domain and len(shared_domain_aliases) + 1 > request.user.plan.mail_address_count:
        return JsonResponse(
            {'success': False, 'error': _('You cannot create anymore aliases.')},
            status=400,
        )

    # Create the email alias record locally
    try:
        email_obj, created = Email.objects.get_or_create(
            address=full_email_alias,
            defaults={
                'type': Email.EmailType.ALIAS.value,
                'account': account,
            },
        )

        if not created:
            logging.info('Alias creation found an existing local email record for the requested address')
            return JsonResponse(
                {'success': False, 'error': _('This email address is not available.')},
                status=400,
            )
    except IntegrityError:
        logging.info('Alias creation hit a local duplicate-address race')
        return JsonResponse(
            {'success': False, 'error': _('This email address is not available.')},
            status=400,
        )
    except Exception as e:
        logging.error(f'Error creating email alias: {e}')
        return JsonResponse(
            {'success': False, 'error': _('An error occurred while creating the email alias. Please try again later.')},
            status=500,
        )

    # Create the email alias in Stalwart
    try:
        stalwart_client = MailClient()
        stalwart_client.save_email_addresses(request.user.stalwart_primary_email, full_email_alias)
    except Exception as e:
        # If Stalwart creation fails, delete the local Email object
        email_obj.delete()

        logging.error(f'Error adding email alias: {e}')
        return JsonResponse(
            {'success': False, 'error': _('An error occurred while adding the email alias. Please try again later.')},
            status=500,
        )

    if is_catch_all:
        try:
            wildcard_senders.add_domain(request.user.domains.get(name=domain), stalwart_client)
        except Exception as e:
            # The catch-all receives without it; `manage.py sync_wildcard_senders` repairs a missing key.
            logging.warning(f'[add_email_alias] Could not add the wildcard sender key for {domain}: {e}')
            sentry_sdk.capture_exception(e)

    return JsonResponse({'success': True, 'email_alias': full_email_alias})


@login_required
@require_http_methods(['DELETE'])
@active_subscription_required
def remove_email_alias(request: HttpRequest):
    """Removes an email alias"""
    data = json.loads(request.body)
    email_alias = data.get('email-alias')

    if not email_alias:
        return JsonResponse({'success': False, 'error': _('Email alias is required.')}, status=400)

    email_alias = email_alias.lower()

    # Get the account
    try:
        account = Account.objects.get(user=request.user)
    except Account.DoesNotExist:
        logging.error(f'Account not found for user {request.user.uuid}')
        return JsonResponse(
            {'success': False, 'error': _('There was an error retrieving your mail account to update.')},
            status=404,
        )

    # Get the local Email object
    try:
        email_obj = Email.objects.get(address__iexact=email_alias, type=Email.EmailType.ALIAS, account=account)
    except Email.DoesNotExist:
        # Finding the alias is already gone is success, so logging at info level as merely notable.
        logging.info(f'Email alias not found for user {request.user.uuid} and email {email_alias}')
        return JsonResponse(
            {'success': False, 'error': _('Email alias not found.')},
            status=404,
        )

    # Remove from Stalwart
    try:
        stalwart_client = MailClient()
        if wildcard_senders.is_catch_all_address(email_alias):
            catch_all_domain = request.user.domains.filter(name__iexact=email_alias[1:]).first()
            if catch_all_domain:
                wildcard_senders.remove_domain(catch_all_domain, stalwart_client)
        stalwart_client.delete_email_addresses(request.user.stalwart_primary_email, email_alias)
    except Exception as e:
        logging.error(f'Error removing email alias: {e}')
        return JsonResponse(
            {'success': False, 'error': _('An error occurred while removing the email alias. Please try again later.')},
            status=500,
        )

    # Remove the local Email object
    try:
        email_obj.delete()
    except Exception as e:
        # Don't return an error since Stalwart deletion succeeded
        # Just log the error for investigation
        logging.error(f'Error deleting email alias record: {e}')

    return JsonResponse({'success': True})


@csrf_exempt
@require_http_methods(['POST'])
def appointment_caldav_setup(request: HttpRequest):
    """Auto-setup for CalDAV for Appointment.
    This is meant to be called by Appointment's backend only.
    Receives an OIDC token, retrieves the user's Stalwart account
    and creates or retrieves a special App Password to be used in Appointment's CalDAV auto-setup"""

    error_response = JsonResponse(
        {'success': False, 'error': _('An error has occurred while setting up the Appointment CalDAV.')},
        status=400,
    )

    if not settings.APPOINTMENT_CALDAV_SECRET:
        logging.error('Appointment CalDAV secret is not set')
        error_response.status_code = 500
        return error_response

    try:
        data = json.loads(request.body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        logging.error('Invalid JSON body during Appointment CalDAV setup')
        error_response.status_code = 400
        return error_response

    appointment_secret = data.get('appointment-secret')

    # This endpoint is only meant to be called by Appointment's backend
    # so we need to verify a shared secret between them before proceeding
    if not appointment_secret or appointment_secret != settings.APPOINTMENT_CALDAV_SECRET:
        logging.error('Invalid appointment secret during Appointment CalDAV setup')
        return error_response

    access_token = data.get('oidc-access-token')

    if not access_token:
        logging.warning('OIDC access token is missing during Appointment CalDAV setup')
        return error_response

    # Validate the access token against the OIDC provider to identify the user
    try:
        oidc_backend = AccountsOIDCBackend(None)
        user = oidc_backend.get_user_from_access_token(access_token)
    except Exception as ex:
        sentry_sdk.capture_exception(ex)
        error_response.status_code = 401
        return error_response

    if not user:
        logging.error('User not found for access token during Appointment CalDAV setup')
        error_response.status_code = 404
        return error_response

    if not user.is_active:
        logging.info(f'Deactivated user {user.uuid} refused during Appointment CalDAV setup')
        error_response.status_code = 403
        return error_response

    if not user.has_active_subscription:
        logging.error('User does not have an active subscription during Appointment CalDAV setup')
        error_response.status_code = 400
        return error_response

    primary_email = user.stalwart_primary_email
    if not primary_email:
        logging.info(f'Primary Stalwart email not found during Appointment CalDAV setup for user {user.uuid}')
        return JsonResponse(
            {
                'success': False,
                'error': _('Thundermail account setup is still in progress. Please try again shortly.'),
                'code': 'mail_account_not_ready',
            },
            status=409,
        )

    # Use a special label for the App Password to be used in Appointment's CalDAV auto-setup
    label = f'{settings.APPOINTMENT_APP_PASSWORD_PREFIX}{primary_email}'

    try:
        if settings.STALWART_ADMIN_API_USE_JMAP:
            generated = MailClientUserJMAP(primary_email, access_token).replace_app_password(label)
            return JsonResponse({'success': True, 'app_password': generated.secret})

        stalwart_client = MailClient()
        email_user = stalwart_client.get_account(primary_email)

        # Remove any existing app password for this label so we can
        # replace it with a fresh one.
        expected_prefix = f'$app${label}$'
        for secret in email_user.get('secrets', []):
            if secret.startswith(expected_prefix):
                stalwart_client.delete_app_password(primary_email, secret)

        # Generate a random base64 password, hash it for Stalwart
        # storage, and return the base64 password to the caller for CalDAV auth.
        base64_password = secrets.token_urlsafe(64)
        app_password_hash = utils.save_app_password(label, base64_password)
        stalwart_client.save_app_password(primary_email, app_password_hash)

        return JsonResponse({'success': True, 'app_password': base64_password})

    except Exception as ex:
        sentry_sdk.capture_exception(ex)
        error_response.status_code = 500
        return error_response


@login_required
@active_subscription_required
def jmap_test_page(request: HttpRequest):
    from thunderbird_accounts.mail.tiny_jmap_client import TinyJMAPClient

    """A test script that should not be ran in non-dev environments.
    This is based off the jmap spec sample code:
    https://github.com/fastmail/JMAP-Samples/blob/main/python3/top-ten.py"""
    user = request.user
    access_token = request.session['oidc_access_token']
    inboxes = []

    try:
        if not access_token:
            raise AccessTokenNotFound('Access token is not in session object. User may need to re-login.')

        client = TinyJMAPClient(
            hostname=settings.STALWART_BASE_JMAP_URL,
            username=user.username,
            token=access_token,
        )
        account_id = client.get_account_id()

        inbox_res = client.make_jmap_call(
            {
                'using': ['urn:ietf:params:jmap:core', 'urn:ietf:params:jmap:mail'],
                'methodCalls': [
                    [
                        'Mailbox/query',
                        {
                            'accountId': account_id,
                            'filter': {'role': 'inbox', 'hasAnyRole': True},
                        },
                        'a',
                    ]
                ],
            }
        )
        inboxes = inbox_res['methodResponses'][0][1]['ids']
    except (AccessTokenNotFound, requests.exceptions.HTTPError, Exception) as ex:
        logging.error('Jmap test route failed')
        logging.exception(ex)

    return JsonResponse(
        {
            'jmap_url': f'{settings.STALWART_BASE_JMAP_URL}/.well-known/jmap',
            'username': user.username,
            'connection': len(inboxes) > 0,
        }
    )


@method_decorator(never_cache, name='dispatch')
@method_decorator(staff_member_required, name='dispatch')
class AdminStalwartList(TemplateView):
    template_name = 'admin_stalwart_view.html'

    def get_context_data(self, **kwargs):
        # Just raise a 404 to make this easy
        if not self.request.user or not self.request.user.is_authenticated or not self.request.user.is_superuser:
            raise Http404()

        context = super().get_context_data(**kwargs)

        stalwart = MailClient()
        data = stalwart.list_principals()

        context.update(
            {
                'app_label': 'mail',
                'items': [
                    {
                        'id': principal.get('id'),
                        'name': principal.get('name'),
                        'type': principal.get('type'),
                        'description': principal.get('description'),
                        'emails': principal.get('emails'),
                        'roles': principal.get('roles'),
                        'members': principal.get('members'),
                        'quota': principal.get('quota'),
                        'quota_used': principal.get('usedQuota'),
                    }
                    for principal in data
                ],
            }
        )

        return context
