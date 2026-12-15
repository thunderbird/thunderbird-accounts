from django.contrib.auth.models import Group
import logging
from datetime import timedelta, datetime, UTC

import sentry_sdk
import waffle
from celery import shared_task
from django.conf import settings
from django.db import OperationalError, transaction
from django.db.models import Exists, OuterRef, QuerySet
from django.utils import timezone

from thunderbird_accounts.authentication.clients import KeycloakClient
from thunderbird_accounts.authentication.exceptions import GetUserError
from thunderbird_accounts.authentication.models import User, AllowListEntry
from thunderbird_accounts.authentication.utils import delete_user_data
from thunderbird_accounts.celery.base import DatabaseTask, PatientExternalServiceTask
from thunderbird_accounts.celery.exceptions import RetryableExternalServiceError, TaskFailed
from thunderbird_accounts.subscription.mailchimp import MailchimpClient
from thunderbird_accounts.subscription.models import Subscription

logger = logging.getLogger(__name__)

# While a 400 could indicate other kinds of "bad input", it's our clearest
# signal when Mailchimp rejects an email.
PERMANENT_RECOVERY_EMAIL_REJECTION_STATUS_CODE = 400

# When active, purge_incomplete_signups actually deletes stale users (via delete_user_data).
# When inactive (the default), it just parks them in the "Users to Purge" group so we can
# confirm the selection criteria are correct before nuking anyone.
# See https://github.com/thunderbird/thunderbird-accounts/issues/964 for more info.
PURGE_INCOMPLETE_SIGNUPS_SWITCH = 'purge-incomplete-signups'


def is_permanent_recovery_email_rejection(ex: TaskFailed) -> bool:
    """Return True when Mailchimp rejects the member create request."""
    return ex.other.get('error_status_code') == PERMANENT_RECOVERY_EMAIL_REJECTION_STATUS_CODE


def get_recovery_email_rejection_reason(ex: TaskFailed) -> str:
    reason = ex.other.get('error_msg_detail') or ex.other.get('error_msg_title') or ex.reason
    max_length = User._meta.get_field('recovery_email_rejection_reason').max_length
    return str(reason)[:max_length]


def get_stale_incomplete_signup_users(cutoff_hours: int) -> QuerySet[User]:
    """Incomplete sign-ups older than the cutoff hours."""
    cutoff = timezone.now() - timedelta(hours=cutoff_hours)
    has_subscription = Subscription.objects.filter(user_id=OuterRef('pk'))
    return (
        User.objects.filter(
            created_at__lt=cutoff,
            is_test_account=False,
            is_staff=False,
            is_superuser=False,
            is_awaiting_payment_verification=False,
            plan_id__isnull=True,
        )
        .annotate(has_subscription=Exists(has_subscription))
        .filter(has_subscription=False)
    )


def is_in_unverified_grace_period(user: User, keycloak: KeycloakClient, unverified_cutoff: datetime) -> bool:
    """Return True if the user's email is unverified and they are within the unverified grace period.

    :raises GetUserError: If there was an error during the keycloak user get api request"""
    return bool(user.oidc_id and user.created_at > unverified_cutoff and not keycloak.is_user_verified(user.oidc_id))


@shared_task(base=PatientExternalServiceTask, bind=True)
def tag_abandoned_cart_in_mailchimp(self):
    """Tag abandoned sign-up users with abandoned_cart in Mailchimp."""
    if not settings.USE_MAILCHIMP:
        return {
            'task_status': 'skipped',
            'tagged': 0,
            'errors': 0,
            'rejected': 0,
            'skipped': 0,
        }

    tagged = 0
    errors = 0
    rejected = 0
    skipped = 0
    language_fallback = settings.DEFAULT_LANGUAGE
    mailchimp_language_map = settings.ACCOUNTS_TO_MAILCHIMP_LANGUAGES
    mailchimp_tag = settings.ABANDONED_CART_MAILCHIMP_TAG
    client = MailchimpClient()

    for user in get_stale_incomplete_signup_users(cutoff_hours=settings.ABANDONED_CART_TAG_HOURS).iterator():
        try:
            if user.subscription_set.exists():
                skipped += 1
                logger.info(
                    f'tag_abandoned_cart_in_mailchimp: skipped {user.uuid} because a subscription exists',
                )
                continue

            if user.is_awaiting_payment_verification:
                skipped += 1
                logger.info(
                    f'tag_abandoned_cart_in_mailchimp: skipped {user.uuid} because payment verification is pending',
                )
                continue

            if not user.recovery_email:
                skipped += 1
                logger.info(
                    f'tag_abandoned_cart_in_mailchimp: skipped {user.uuid} because recovery_email is blank',
                )
                continue

            if user.recovery_email_rejected_at:
                skipped += 1
                logger.info(
                    'tag_abandoned_cart_in_mailchimp: skipped %s because recovery_email was rejected at %s',
                    user.uuid,
                    user.recovery_email_rejected_at,
                )
                continue

            language = mailchimp_language_map.get(user.language) or language_fallback
            client.add_or_tag_member(
                user.recovery_email,
                mailchimp_tag,
                language=language,
                error_context={'user_uuid': str(user.uuid)},
            )
        except (OperationalError, RetryableExternalServiceError):
            raise
        except TaskFailed as ex:
            errors += 1
            if is_permanent_recovery_email_rejection(ex):
                rejected += 1
                user.recovery_email_rejected_at = timezone.now()
                user.recovery_email_rejection_reason = get_recovery_email_rejection_reason(ex)
                user.save(
                    update_fields=[
                        'recovery_email_rejected_at',
                        'recovery_email_rejection_reason',
                        'updated_at',
                    ],
                )
                logger.warning(
                    'tag_abandoned_cart_in_mailchimp: marked recovery_email rejected for %s: %s',
                    user.uuid,
                    user.recovery_email_rejection_reason,
                )
                continue

            logger.warning(
                f'tag_abandoned_cart_in_mailchimp: mailchimp error for {user.uuid}: {ex.reason}',
            )
            continue
        except Exception as ex:
            errors += 1
            logger.exception(f'tag_abandoned_cart_in_mailchimp: failed to tag {user.uuid}: {ex}')
            continue
        else:
            tagged += 1

    result = {
        'task_status': 'completed',
        'tagged': tagged,
        'errors': errors,
        'rejected': rejected,
        'skipped': skipped,
    }
    logger.info('tag_abandoned_cart_in_mailchimp: %s', result)
    return result


@shared_task(base=DatabaseTask, bind=True)
def purge_incomplete_signups(self):
    """Delete abandoned sign-up users older than INCOMPLETE_SIGNUP_PURGE_HOURS.

    Only targets users with no Subscription records (including lapsed/canceled) who are not
    waiting on payment verification after checkout.

    Users whose email is unverified on keycloak are kept until INCOMPLETE_SIGNUP_UNVERIFIED_PURGE_HOURS.
    """
    deleted = 0
    errors = 0
    skipped = 0

    # Fetch or create the "Users to purge" group
    group, _ = Group.objects.get_or_create(name='Users to Purge')
    if not group:
        result = {
            'task_status': 'failed',
            'deleted': 0,
            'errors': 0,
            'skipped': 0,
        }
        return result

    switch_status = waffle.switch_is_active(PURGE_INCOMPLETE_SIGNUPS_SWITCH)
    logger.info(f'purge_incomplete_signups: Running with {PURGE_INCOMPLETE_SIGNUPS_SWITCH} = {switch_status}')

    keycloak = KeycloakClient()
    unverified_cutoff = timezone.now() - timedelta(hours=settings.INCOMPLETE_SIGNUP_UNVERIFIED_PURGE_HOURS)

    for user in get_stale_incomplete_signup_users(cutoff_hours=settings.INCOMPLETE_SIGNUP_PURGE_HOURS).iterator():
        try:
            with transaction.atomic():
                user = User.objects.select_for_update().get(pk=user.pk)

                # Now that we have a locked fresh copy of the user, we can safely check for subscriptions
                # and payment verification so we avoid race conditions
                if user.subscription_set.exists():
                    skipped += 1
                    logger.info('purge_incomplete_signups: skipped %s because a subscription exists', user.uuid)
                    continue

                if user.is_awaiting_payment_verification:
                    skipped += 1
                    logger.info(
                        'purge_incomplete_signups: skipped %s because payment verification is pending',
                        user.uuid,
                    )
                    continue

                if is_in_unverified_grace_period(user, keycloak, unverified_cutoff):
                    skipped += 1
                    logger.info(
                        'purge_incomplete_signups: skipped %s because email is not verified',
                        user.uuid,
                    )
                    continue

                if switch_status:
                    logger.info('purge_incomplete_signups: purging %s', user.uuid)
                    purge_errors = delete_user_data(user)
                else:
                    user.groups.add(group)
                    purge_errors = []

        except User.DoesNotExist:
            skipped += 1
            continue
        except OperationalError:
            raise
        except Exception as ex:
            errors += 1
            sentry_sdk.capture_exception(ex)
            logger.exception('purge_incomplete_signups: failed to delete %s', user.uuid)
            continue

        if purge_errors:
            errors += 1
            logger.warning(
                'purge_incomplete_signups: partial deletion for %s: %s',
                user.uuid,
                purge_errors,
            )
        else:
            deleted += 1

    # Keeping this until we fully remove the switch
    # Remove any users that no longer match criteria
    for user in group.user_set.iterator():
        if any(
            [
                user.is_superuser,
                user.is_staff,
                user.is_test_account,
                user.is_awaiting_payment_verification,
                user.plan,
                user.subscription_set.count() > 0,
            ]
        ):
            user.groups.remove(group)
            continue

        try:
            if is_in_unverified_grace_period(user, keycloak, unverified_cutoff):
                user.groups.remove(group)
        except GetUserError:
            logger.warning('purge_incomplete_signups: could not check email verification for %s', user.uuid)

    result = {
        'task_status': 'completed',
        'deleted': deleted,
        'errors': errors,
        'skipped': skipped,
    }
    logger.info('purge_incomplete_signups: %s', result)
    return result


@shared_task(base=DatabaseTask, bind=True)
def purge_stale_test_allow_list_entries(self):
    entries = AllowListEntry.objects.filter(
        is_test_entry=True,
        created_at__lte=datetime.now(UTC) - timedelta(minutes=settings.TEST_ALLOW_LIST_ENTRIES_STALE_TIME_IN_MINS),
    )

    users_deleted = 0
    entries_deleted = 0
    errors = 0

    for entry in entries.iterator():
        if entry.user:
            ret = delete_user_data(entry.user)
            if len(ret) > 0:
                errors += 1
                logger.error(f'Error deleting user data: {ret}')
            users_deleted += 1
        entry.delete()
        entries_deleted += 1

    result = {
        'task_status': 'completed',
        'deleted': entries_deleted,
        'users_deleted': users_deleted,
        'errors': errors,
    }
    logger.info(
        f'purge_stale_test_allow_list_entries: deleted {entries_deleted} stale entries '
        f'and {users_deleted} associated users.'
    )
    return result
