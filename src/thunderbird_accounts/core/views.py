from thunderbird_accounts.mail.types import stalwart
from thunderbird_accounts.core.utils import get_feature_flags
from thunderbird_accounts.subscription.utils import get_visible_plan_info
from thunderbird_accounts.authentication.exceptions import AuthenticationUnavailable
import sys

import sentry_sdk
from django.conf import settings
from django.contrib import messages
from django.http import HttpRequest, HttpResponseRedirect
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils.html import json_script
from django.utils.translation import get_language, gettext, gettext_lazy as _
from django.contrib.messages import get_messages

from thunderbird_accounts.mail.clients import MailClient
from thunderbird_accounts.mail.exceptions import MAIL_CLIENT_ERRORS, AccountNotFoundError
from thunderbird_accounts.mail.utils import decode_app_password, filter_app_passwords

from thunderbird_accounts.legal.models import LegalDocument, LegalDocumentResponse


# Keep in sync with the public routes in assets/app/vue/router.ts.
PUBLIC_VUE_ROUTES = frozenset(
    {
        '/sign-up',
        '/sign-up/complete',
        '/contact',
        '/chill',
    }
)


def handle_500(request: HttpRequest, template_name=None):
    """Overrides Django's default 500 error page with our own"""
    # Retrieve the last known exception
    last_exception = sys.exc_info()[1]

    error_title = gettext('Unknown Error')
    if last_exception and isinstance(last_exception, AuthenticationUnavailable):
        error_title = gettext('Thunderbird Accounts is currently unavailable')

    # We ignore template_name and use our own here.
    return TemplateResponse(
        request,
        'errors/tbpro_500.html',
        {
            'error_title': error_title,
            'page_load_data_script': json_script(
                {'isErrorPage': True, 'errorTitle': error_title, 'language': get_language()}, 'pageLoadData'
            ),
        },
        status=500,
    )


def home(request: HttpRequest):
    """The main route for our VueJS app.
    This prepares some data for the initial form load (like authentication information, plan information, and the like.)
    """
    app_passwords = []
    user_display_name = None
    custom_domains = []
    email_addresses = []
    max_custom_domains = None
    max_email_aliases = None
    needs_tos_acceptance = False
    recovery_email = request.user.recovery_email if request.user.is_authenticated else None

    # This state can only really happen when a user hits PermissionDenied immediately upon logging in.
    # They will be logged in via Keycloak and then a redirect loop will happen as we deny them permission,
    # redirect them to login. Since the store_token function occurs before the permission check, we can
    # use these conditions to ship the user to logout and thus "fixing" the redirect loop.
    if request.session.get('oidc_access_token') and not request.user.is_authenticated:
        return HttpResponseRedirect(reverse('logout'))

    if request.user.is_authenticated and request.user.has_active_subscription:
        try:
            account = request.user.account_set.first()
            if not account:
                raise AccountNotFoundError(username=request.user.stalwart_primary_email)

            stalwart_client = MailClient()

            email_user = stalwart_client.get_account(request.user.stalwart_primary_email)
            if isinstance(email_user, dict):
                user_display_name = email_user.get('description')

                # Get user's app passwords from Stalwart, excluding internal ones
                for secret in filter_app_passwords(email_user.get('secrets', [])):
                    app_passwords.append(decode_app_password(secret))

                # Get user's email addresses from Stalwart
                email_addresses = email_user.get('emails', [])
            elif isinstance(email_user, stalwart.Account):
                user_display_name = email_user.description
                email_addresses = [email_user.email_address]
                email_addresses += [alias.full_address for alias in email_user.aliases.values()]
                for credential in (email_user.credentials or {}).values():
                    if credential.type != stalwart.Credential.Types.APP_PASSWORD:
                        continue

                    description = getattr(credential, 'description', '')
                    if description and not description.startswith(settings.APPOINTMENT_APP_PASSWORD_PREFIX):
                        app_passwords.append(description)

                # Catch-alls live on the Domain object rather than in the account's aliases. This lookup runs last
                # so a failure leaves the addresses and app passwords gathered above intact.
                domain_ids = (
                    request.user.domains.exclude(stalwart_id__isnull=True)
                    .exclude(stalwart_id='')
                    .values_list('stalwart_id', flat=True)
                )
                catch_alls = stalwart_client.get_catch_all_addresses(email_addresses, list(domain_ids))
                email_addresses = email_addresses + catch_alls
        except AccountNotFoundError:
            app_passwords = []
            messages.error(request, _('Could not connect to Thundermail, please try again later.'))
        except MAIL_CLIENT_ERRORS as ex:
            sentry_sdk.capture_exception(ex)
            messages.error(
                request,
                _('Thundermail is experiencing some connection issues, some aspects of the site may be unavailable.'),
            )

        # Get user's custom domains
        domains = request.user.domains.all()
        custom_domains = [
            {
                'name': domain.name,
                'status': domain.status,
            }
            for domain in domains
        ]

        # Get user's plan info constraints
        if request.user.plan:
            max_custom_domains = request.user.plan.mail_domain_count
            max_email_aliases = request.user.plan.mail_address_count
    elif not request.user.is_authenticated:  # Only if the user is not authenticated
        if request.path not in PUBLIC_VUE_ROUTES:
            return HttpResponseRedirect(reverse('login'))

    # Check if the user needs to accept the latest legal documents
    if request.user.is_authenticated:
        legal_doc_count = LegalDocument.objects.filter(is_current=True).count()
        accepted_current_doc_count = (
            LegalDocument.objects.filter(
                is_current=True,
                responses__user=request.user,
                responses__action=LegalDocumentResponse.Action.ACCEPTED,
            )
            .distinct()
            .count()
        )
        needs_tos_acceptance = legal_doc_count != accepted_current_doc_count

    form_data = request.session.get('form_data')
    if request.session.get('form_data'):
        # Clear form_data for any additional reloads
        request.session['form_data'] = {}

    # Json script will create a json blob that's correctly escaped
    script_tag = json_script(
        {
            'connectionInfo': settings.CONNECTION_INFO,
            'appPasswords': app_passwords,
            'appPasswordIsGenerated': settings.STALWART_ADMIN_API_USE_JMAP,
            'allowedDomains': settings.ALLOWED_EMAIL_DOMAINS if settings.ALLOWED_EMAIL_DOMAINS else [],
            'customDomains': custom_domains,
            'emailAddresses': email_addresses,
            'maxCustomDomains': max_custom_domains,
            'maxEmailAliases': max_email_aliases,
            'tbProAppointmentUrl': settings.TB_PRO_APPOINTMENT_URL,
            'tbProSendUrl': settings.TB_PRO_SEND_URL,
            'tbProWaitListUrl': settings.TB_PRO_WAIT_LIST_URL,
            'tbProPrimaryDomain': settings.PRIMARY_EMAIL_DOMAIN,
            'webmailUrl': settings.WEBMAIL_URL,
            'serverMessages': [
                {'level': message.level, 'message': str(message.message)} for message in get_messages(request)
            ],
            'formData': form_data or None,
            'features': get_feature_flags(),
            'needsTosAcceptance': needs_tos_acceptance,
            'recoveryEmail': recovery_email,
            'planInfo': get_visible_plan_info(),
            'paddleToken': settings.PADDLE_TOKEN,
            'paddleEnvironment': settings.PADDLE_ENV,
            'isAuthenticated': request.user.is_authenticated,
            'hasActiveSubscription': request.user.has_active_subscription if request.user.is_authenticated else False,
            'isAwaitingPaymentVerification': request.user.is_awaiting_payment_verification
            if request.user.is_authenticated
            else False,
            'userEmail': request.user.email if request.user.is_authenticated else None,
            'userFullName': request.user.get_full_name() if request.user.is_authenticated else None,
            'username': request.user.username if request.user.is_authenticated else None,
            'userDisplayName': user_display_name,
            'language': getattr(request, 'LANGUAGE_CODE', None),
            'accountLanguage': getattr(request, 'account_language', None),
            'accountLanguageChoices': getattr(request, 'account_language_choices', {}),
        },
        'pageLoadData',
    )

    return TemplateResponse(
        request,
        'index.html',
        {
            'page_load_data_script': script_tag,
        },
    )
