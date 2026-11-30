import logging
import uuid
from datetime import datetime, timedelta, timezone

import sentry_sdk
from celery import shared_task
from celery.signals import worker_process_shutdown
from django.conf import settings
from django.core.cache import cache
from django.db import OperationalError

from thunderbird_accounts.authentication.clients import KeycloakClient
from thunderbird_accounts.celery.base import DatabaseTask
from thunderbird_accounts.telemetry.client import capture, flush, hash_id, submit_event

logger = logging.getLogger(__name__)


@worker_process_shutdown.connect
def _flush_posthog_client(**kwargs):
    flush(timeout_seconds=settings.POSTHOG_EXIT_FLUSH_TIMEOUT_SECONDS)


def _retry_or_report(task, exc, message):
    """Log, retry with backoff, and only report to Sentry once retries are exhausted.

    Keeps transient PostHog/DB/Redis outages from spamming Sentry with one event
    per retry attempt while still surfacing persistent failures.
    """
    logger.warning(f'{message}: {exc}')
    if task.request.retries >= task.max_retries:
        sentry_sdk.capture_exception(exc)
    raise task.retry(exc=exc)


def _resolve_user_id(account_id=None, email=None):
    """Resolve a Stalwart accountId or email to a hashed Keycloak UUID.

    Tries accountId first (stable across email changes), then falls back
    to email lookup. Results are cached in Redis; misses are cached as ''.
    """
    from thunderbird_accounts.mail.models import Account, Email

    if not account_id and not email:
        return None

    cache_key = f'{settings.STALWART_USER_CACHE_PREFIX}{account_id or email}'
    cached = cache.get(cache_key)
    if cached is not None:
        return cached or None

    account = None
    if account_id is not None:
        account = Account.objects.select_related('user').filter(stalwart_id=str(account_id)).first()
    if account is None and email:
        account = Account.objects.select_related('user').filter(name=email).first()
    if account is None and email:
        email_obj = Email.objects.select_related('account__user').filter(address=email).first()
        if email_obj is not None:
            account = email_obj.account

    oidc_id = None
    if account and account.user and account.user.oidc_id:
        oidc_id = hash_id(account.user.oidc_id)

    cache.set(cache_key, oidc_id or '', settings.STALWART_USER_CACHE_TTL)
    return oidc_id


def _stalwart_event_map():
    if settings.STALWART_ADMIN_API_USE_JMAP:
        return {**settings.STALWART_EVENT_MAP, **settings.STALWART_EVENT_MAP_V016}
    return settings.STALWART_EVENT_MAP


def _process_stalwart_event(event):
    """Process a single Stalwart webhook event: enrich and capture to PostHog."""
    event_type = event.get('type', '')
    posthog_event = _stalwart_event_map().get(event_type)
    if not posthog_event:
        return False

    data = event.get('data', {})
    account_id = data.get('accountId')
    from_email = data.get('from')
    to_emails = data.get('to') or []

    if posthog_event == 'thundermail.message-sending.sent':
        identity_email = from_email
    else:
        identity_email = to_emails[0] if isinstance(to_emails, list) and to_emails else from_email

    distinct_id = _resolve_user_id(account_id=account_id, email=identity_email)
    if not distinct_id:
        logger.debug(f'Could not resolve user for event {event_type} (accountId={account_id}, email={identity_email})')
        return False

    # We only need one recipient per event to track number of mails sent, so we
    # emit a single PostHog event per Stalwart event keyed by Stalwart's id as
    # `uuid`. Keeping `stalwart_event_id` as a property makes the source event
    # queryable in PostHog.
    event_id = event.get('id')
    properties = {'stalwart_event_id': event_id}
    if 'size' in data:
        properties['size'] = data['size']

    # Stalwart event ids are integer strings; PostHog rejects events whose `uuid`
    # is not in UUID format with a 400 ("non-engage request missing event name
    # attribute" -- see PostHog/posthog#35684). Derive a deterministic UUID5 so
    # PostHog's (timestamp, distinct_id, event, uuid) dedup key is stable across
    # Celery retries of this batch.
    posthog_uuid = str(uuid.uuid5(uuid.NAMESPACE_URL, f'stalwart-event-{event_id}')) if event_id else None

    submit_event(
        distinct_id=distinct_id,
        event=posthog_event,
        properties=properties,
        service='thundermail',
        uuid=posthog_uuid,
        timestamp=event.get('createdAt'),
    )
    return True


@shared_task(base=DatabaseTask, **settings.POSTHOG_TASK_KWARGS)
def process_stalwart_events(self, events):
    """Process a batch of Stalwart webhook events: resolve users and forward to PostHog."""
    if not settings.POSTHOG_API_KEY:
        logger.debug('PostHog not configured, skipping Stalwart events')
        return {'task_status': 'skipped', 'reason': 'PostHog not configured'}

    submitted = 0
    skipped = 0

    try:
        for event in events:
            if _process_stalwart_event(event):
                submitted += 1
            else:
                skipped += 1

        if submitted:
            flush()
    except OperationalError:
        raise
    except Exception as exc:
        _retry_or_report(self, exc, 'Failed to process Stalwart events')

    if skipped:
        logger.info(f'Skipped {skipped} Stalwart events (unresolved user or unmapped type)')
    logger.info(f'Submitted {submitted} Stalwart events to PostHog')

    return {'task_status': 'success', 'events_submitted': submitted, 'events_skipped': skipped}


def _resolve_keycloak_subscription_statuses(user_ids):
    """Map Keycloak user IDs to their current Paddle subscription status.

    Prefer an active subscription if one exists; otherwise use the most recently
    updated known subscription. Users with no local subscription row are marked
    as ``none`` so incomplete sign-ups can be split from complete activity.
    """
    from thunderbird_accounts.subscription.models import Subscription

    if not user_ids:
        return {}

    statuses = {user_id: settings.POSTHOG_NO_SUBSCRIPTION_STATUS for user_id in user_ids}
    subscriptions = (
        Subscription.objects.select_related('user')
        .filter(user__oidc_id__in=user_ids)
        .order_by('user__oidc_id', '-webhook_updated_at', '-created_at')
    )
    for subscription in subscriptions:
        oidc_id = subscription.user.oidc_id
        status = subscription.status or settings.POSTHOG_NO_SUBSCRIPTION_STATUS
        if statuses[oidc_id] == Subscription.StatusValues.ACTIVE:
            continue
        if statuses[oidc_id] == settings.POSTHOG_NO_SUBSCRIPTION_STATUS or status == Subscription.StatusValues.ACTIVE:
            statuses[oidc_id] = status

    return statuses


def _fetch_keycloak_events(client, date_from):
    """Fetch all events from Keycloak, paginating in configured page-size chunks.

    Which event types Keycloak records is controlled by enabledEventTypes in the
    realm config; callers are responsible for filtering to relevant types.
    """
    all_events = []
    offset = 0
    while True:
        response = client.request(
            'events',
            params={
                'dateFrom': date_from,
                'first': offset,
                'max': settings.KEYCLOAK_EVENTS_PAGE_SIZE,
            },
        )
        page = response.json()
        all_events.extend(page)
        if len(page) < settings.KEYCLOAK_EVENTS_PAGE_SIZE:
            break
        offset += settings.KEYCLOAK_EVENTS_PAGE_SIZE
    return all_events


@shared_task(base=DatabaseTask, **settings.POSTHOG_TASK_KWARGS)
def poll_keycloak_events(self):
    """Poll the Keycloak Admin API for recent user events and submit them to PostHog.

    Keycloak's eventsExpiration is set short (30 min) to keep the events table small.
    This task runs every 15 minutes, deduplicating via a cached set of seen event IDs.
    Each event is hashed, stripped of PII, and submitted directly to PostHog.
    """
    if not settings.POSTHOG_API_KEY:
        logger.debug('POSTHOG_API_KEY not configured, skipping Keycloak event polling')
        return {'task_status': 'skipped', 'reason': 'POSTHOG_API_KEY not configured'}

    now = datetime.now(timezone.utc)
    today = now.strftime('%Y-%m-%d')

    cutoff_ms = int((now - timedelta(seconds=settings.KEYCLOAK_EVENT_POLL_INTERVAL_SECONDS + 30)).timestamp() * 1000)

    seen_event_ids = set(cache.get(settings.KEYCLOAK_SEEN_EVENTS_CACHE_KEY, []))

    try:
        client = KeycloakClient()

        # dateFrom=today is intentionally coarse; Keycloak's eventsExpiration (30 min)
        # limits the number of events available, so the response is always small.
        raw_events = _fetch_keycloak_events(client, today)
        event_map = settings.KEYCLOAK_EVENT_MAP
        all_events = [e for e in raw_events if e.get('time', 0) >= cutoff_ms and e.get('type') in event_map]

    except Exception as exc:
        _retry_or_report(self, exc, 'Failed to fetch Keycloak events')

    if not all_events:
        logger.info('No Keycloak events found in polling window')
        return {'task_status': 'success', 'events_submitted': 0, 'events_skipped': 0}

    # Batch-resolve subscription status once per poll so every Keycloak activity
    # event can be split by the Paddle status already stored in Accounts.
    unique_user_ids = {e['userId'] for e in all_events if e.get('userId')}
    subscription_statuses = _resolve_keycloak_subscription_statuses(unique_user_ids)

    try:
        submitted = 0
        skipped = 0
        for event in all_events:
            event_id = event.get('id', '')
            if event_id in seen_event_ids:
                skipped += 1
                continue

            kc_type = event['type']
            user_id = event.get('userId')
            event_name = event_map[kc_type]

            if not user_id:
                skipped += 1
                continue

            # INTROSPECT_TOKEN events carry `clientId=stalwart` at the top
            # level (the introspection-endpoint caller), and the real token
            # owner in `details.token_issued_for`. Other event types
            # (LOGIN, REFRESH_TOKEN, CODE_TO_TOKEN) already carry the
            # correct client at the top level and have no `token_issued_for`
            # in details, so the fallback path returns the unchanged value.
            details = event.get('details') or {}
            caller_client_id = event.get('clientId')
            # Attributed client (e.g. desktop): prefer token_issued_for on introspection.
            client_id = details.get('token_issued_for') or caller_client_id

            capture(
                event=event_name,
                keycloak_user_id=user_id,
                properties={
                    'clientId': client_id,
                    'keycloakCallerClientId': caller_client_id,
                    'keycloak_event_type': kc_type,
                    'keycloak_event_id': event_id,
                    'is_error': kc_type.endswith('_ERROR'),
                    'subscription_status': subscription_statuses.get(user_id, settings.POSTHOG_NO_SUBSCRIPTION_STATUS),
                },
            )
            submitted += 1

        # Cache every event ID from this poll so the next run can skip them.
        # Only IDs from the current poll are stored (not unioned with previous
        # runs) because Keycloak's eventsExpiration (30 min) guarantees older
        # events won't reappear.
        flush()
        all_seen_ids = [e['id'] for e in all_events if e.get('id')]
        cache.set(settings.KEYCLOAK_SEEN_EVENTS_CACHE_KEY, all_seen_ids, settings.KEYCLOAK_SEEN_EVENTS_CACHE_TTL)
    except Exception as exc:
        _retry_or_report(self, exc, 'Failed to submit events to PostHog')

    if skipped:
        logger.info(f'Skipped {skipped} events (no userId or already seen)')
    logger.info(f'Submitted {submitted} Keycloak events to PostHog')
    return {'task_status': 'success', 'events_submitted': submitted, 'events_skipped': skipped}
