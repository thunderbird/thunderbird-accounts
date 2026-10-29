import json
from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch

import requests

from django.conf import settings
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings
from django.urls import reverse

from thunderbird_accounts.authentication.models import User
from thunderbird_accounts.authentication.utils import delete_user_data
from thunderbird_accounts.mail import tasks as mail_tasks
from thunderbird_accounts.mail import wildcard_senders
from thunderbird_accounts.mail.domain_verification import verify_domain
from thunderbird_accounts.mail.exceptions import LookupKeySetError
from thunderbird_accounts.mail.models import Account, Domain, Email
from thunderbird_accounts.subscription.models import Subscription

NAMESPACE = settings.STALWART_WILDCARD_SENDERS_NAMESPACE


class FakeStalwart:
    """Stands in for the domain, catch-all and lookup key parts of MailClientAdminJMAP. ``events`` records each
    change with the lookup keys present when it happened."""

    def __init__(self):
        self.domains = {}
        self.keys = {}
        self.reloads = 0
        self.next_id = 1
        self.fail_delete = False
        self.dns_verified = True
        self.events = []

    def add_domain(self, stalwart_id: str, name: str, catch_all_address: str | None = None):
        self.domains[stalwart_id] = SimpleNamespace(
            id=stalwart_id,
            name=name,
            catch_all_address=catch_all_address,
            is_enabled=True,
            get={'id': stalwart_id}.get,
        )

    def _domain_named(self, name):
        return next(domain for domain in self.domains.values() if domain.name == name)

    # Domains

    def get_domains_by_id(self, domain_ids):
        return [self.domains[domain_id] for domain_id in domain_ids if domain_id in self.domains]

    def get_domain(self, name):
        return self._domain_named(name)

    def ensure_dkim(self, name):
        pass

    def activate_pending_dkim_signatures(self, name):
        pass

    def check_domain_dns(self, name):
        return {'is_verified': self.dns_verified, 'critical_errors': [], 'warnings': [], 'dns_records': []}

    def update_domain(self, name, data):
        self.events.append(('update_domain', name, dict(self.keys)))
        self._domain_named(name).catch_all_address = data.catch_all_address

    def delete_domain(self, name):
        self.events.append(('delete_domain', name, dict(self.keys)))
        del self.domains[self._domain_named(name).id]

    # Aliases

    def _set_catch_alls(self, emails, address):
        for email in [emails] if isinstance(emails, str) else emails:
            if email.startswith('@'):
                self._domain_named(email[1:]).catch_all_address = address

    def save_email_addresses(self, principal_id, emails):
        self.events.append(('save', emails, dict(self.keys)))
        self._set_catch_alls(emails, principal_id)

    def delete_email_addresses(self, principal_id, emails):
        self.events.append(('delete', emails, dict(self.keys)))
        self._set_catch_alls(emails, None)

    def replace_email_addresses(self, principal_id, emails):
        self.events.append(('replace', emails, dict(self.keys)))
        self._set_catch_alls([old for old, _ in emails], None)
        self._set_catch_alls([new for _, new in emails], principal_id)

    # Lookup keys

    def create_lookup_key(self, namespace, key):
        assert namespace == NAMESPACE
        if key not in self.keys:
            self.keys[key] = f'key-{self.next_id}'
            self.next_id += 1
        return self.keys[key]

    def delete_lookup_key(self, pkid):
        if self.fail_delete:
            raise LookupKeySetError('forbidden', None, None)
        pkids = [pkid] if isinstance(pkid, str) else pkid
        self.keys = {key: value for key, value in self.keys.items() if value not in pkids}

    def remove_lookup_key(self, namespace, key):
        if key in self.keys:
            self.delete_lookup_key(self.keys[key])

    def list_lookup_keys(self, namespace):
        assert namespace == NAMESPACE
        return dict(self.keys)

    def reload_lookup_stores(self):
        self.reloads += 1


def create_mail_user(local_part: str) -> User:
    address = f'{local_part}@{settings.PRIMARY_EMAIL_DOMAIN}'
    user = User.objects.create(username=address, oidc_id=f'oidc-{local_part}')
    account = Account.objects.create(name=address, user=user, stalwart_id=local_part)
    Email.objects.create(address=address, type=Email.EmailType.PRIMARY, account=account)
    return user


def create_domain(stalwart: FakeStalwart, user: User, name: str, catch_all: bool = True) -> Domain:
    """A verified custom domain that is also in Stalwart, by default with a catch-all delivering to its owner."""
    stalwart_id = f'id-{name}'
    domain = Domain.objects.create(name=name, user=user, status=Domain.DomainStatus.VERIFIED, stalwart_id=stalwart_id)
    stalwart.add_domain(stalwart_id, name, user.stalwart_primary_email if catch_all else None)
    if catch_all:
        Email.objects.create(address=f'@{name}', type=Email.EmailType.ALIAS, account=user.account_set.first())
    return domain


@override_settings(STALWART_ADMIN_API_USE_JMAP=True)
class WildcardSenderKeyTests(TestCase):
    def setUp(self):
        self.user = create_mail_user('jane')
        self.primary = self.user.stalwart_primary_email
        self.stalwart = FakeStalwart()

    def test_add_domain_creates_the_key_from_stalwarts_domain_and_reloads(self):
        domain = create_domain(self.stalwart, self.user, 'custom.test')
        # Stalwart's stored form, not the local one, decides the key.
        self.stalwart.domains[domain.stalwart_id].name = 'xn--custom-stored.test'
        self.stalwart.domains[domain.stalwart_id].catch_all_address = 'Jane@Example.org'

        self.assertTrue(wildcard_senders.add_domain(domain, self.stalwart))

        self.assertEqual(self.stalwart.keys, {'jane@example.org|xn--custom-stored.test': 'key-1'})
        self.assertEqual(self.stalwart.reloads, 1)

    def test_domain_without_a_catch_all_gets_no_key(self):
        domain = create_domain(self.stalwart, self.user, 'third.test', catch_all=False)

        self.assertFalse(wildcard_senders.add_domain(domain, self.stalwart))
        self.assertEqual(self.stalwart.keys, {})
        self.assertEqual(self.stalwart.reloads, 0)

    def test_domain_that_is_not_in_stalwart_gets_no_key(self):
        unverified = Domain.objects.create(name='pending.test', user=self.user)
        missing = Domain.objects.create(name='missing.test', user=self.user, stalwart_id='gone')

        self.assertFalse(wildcard_senders.add_domain(unverified, self.stalwart))
        self.assertFalse(wildcard_senders.add_domain(missing, self.stalwart))
        self.assertEqual(self.stalwart.keys, {})

    def test_catch_all_on_an_unverified_domain_gets_no_key(self):
        for status in (Domain.DomainStatus.PENDING, Domain.DomainStatus.FAILED):
            domain = create_domain(self.stalwart, self.user, f'{status}.test')
            domain.status = status
            domain.save()

            self.assertFalse(wildcard_senders.add_domain(domain, self.stalwart))

        self.assertEqual(self.stalwart.keys, {})
        self.assertEqual(self.stalwart.reloads, 0)

    def test_catch_all_delivering_to_another_mailbox_gets_no_key(self):
        domain = create_domain(self.stalwart, self.user, 'custom.test')
        self.stalwart.domains[domain.stalwart_id].catch_all_address = 'other@example.org'

        self.assertFalse(wildcard_senders.add_domain(domain, self.stalwart))
        self.assertEqual(self.stalwart.keys, {})

    def test_key_of_a_domain_that_is_no_longer_verified_can_still_be_removed(self):
        domain = create_domain(self.stalwart, self.user, 'custom.test')
        wildcard_senders.add_domain(domain, self.stalwart)
        domain.status = Domain.DomainStatus.FAILED
        domain.save()

        self.assertTrue(wildcard_senders.remove_domain(domain, self.stalwart))
        self.assertEqual(self.stalwart.keys, {})

    def test_renamed_account_gets_no_key_for_an_unverified_domain(self):
        domain = create_domain(self.stalwart, self.user, 'custom.test')
        wildcard_senders.add_domain(domain, self.stalwart)
        domain.status = Domain.DomainStatus.FAILED
        domain.save()

        wildcard_senders.move_user_catch_alls(self.user, self.primary, 'new@example.org', self.stalwart)

        # The catch-all still follows the account; the right to send does not.
        self.assertEqual(self.stalwart.domains[domain.stalwart_id].catch_all_address, 'new@example.org')
        self.assertEqual(self.stalwart.keys, {})

    def test_key_longer_than_stalwart_stores_is_skipped(self):
        domain = create_domain(self.stalwart, self.user, 'custom.test')
        self.stalwart.domains[domain.stalwart_id].catch_all_address = f'{"a" * 250}@example.org'

        self.assertFalse(wildcard_senders.add_domain(domain, self.stalwart))
        self.assertEqual(self.stalwart.keys, {})

    def test_remove_domain_deletes_the_key_and_reloads(self):
        domain = create_domain(self.stalwart, self.user, 'custom.test')
        wildcard_senders.add_domain(domain, self.stalwart)

        self.assertTrue(wildcard_senders.remove_domain(domain, self.stalwart))

        self.assertEqual(self.stalwart.keys, {})
        self.assertEqual(self.stalwart.reloads, 2)

    def test_remove_domain_whose_key_is_absent_creates_none(self):
        domain = create_domain(self.stalwart, self.user, 'custom.test')

        self.assertTrue(wildcard_senders.remove_domain(domain, self.stalwart))

        self.assertEqual(self.stalwart.keys, {})
        self.assertEqual(self.stalwart.next_id, 1)

    def test_remove_domain_without_a_catch_all_touches_nothing(self):
        domain = create_domain(self.stalwart, self.user, 'third.test', catch_all=False)

        self.assertFalse(wildcard_senders.remove_domain(domain, self.stalwart))
        self.assertEqual(self.stalwart.reloads, 0)

    def test_remove_domain_raises_when_stalwart_refuses(self):
        domain = create_domain(self.stalwart, self.user, 'custom.test')
        wildcard_senders.add_domain(domain, self.stalwart)
        self.stalwart.fail_delete = True

        with self.assertRaises(LookupKeySetError):
            wildcard_senders.remove_domain(domain, self.stalwart)
        self.assertEqual(len(self.stalwart.keys), 1)

    def test_renamed_account_takes_its_catch_alls_and_keys_along(self):
        other = create_mail_user('other')
        moved = create_domain(self.stalwart, self.user, 'second.test')
        create_domain(self.stalwart, self.user, 'third.test', catch_all=False)
        untouched = create_domain(self.stalwart, other, 'other.test')
        for domain in (moved, untouched):
            wildcard_senders.add_domain(domain, self.stalwart)
        self.stalwart.reloads = 0

        count = wildcard_senders.move_user_catch_alls(self.user, self.primary, 'new@example.org', self.stalwart)

        self.assertEqual(count, 1)
        self.assertEqual(self.stalwart.domains[moved.stalwart_id].catch_all_address, 'new@example.org')
        self.assertEqual(
            set(self.stalwart.keys), {'new@example.org|second.test', f'{other.stalwart_primary_email}|other.test'}
        )
        self.assertEqual(self.stalwart.reloads, 1)
        # The old key was gone before the catch-all moved.
        self.assertNotIn(f'{self.primary}|second.test', self.stalwart.events[-1][2])

    @override_settings(STALWART_ADMIN_API_USE_JMAP=False)
    def test_legacy_stalwart_api_is_left_alone(self):
        domain = create_domain(self.stalwart, self.user, 'custom.test')

        self.assertFalse(wildcard_senders.add_domain(domain, self.stalwart))
        self.assertFalse(wildcard_senders.remove_domain(domain, self.stalwart))
        self.assertEqual(wildcard_senders.move_user_catch_alls(self.user, self.primary, 'new@example.org'), 0)
        self.assertEqual(self.stalwart.keys, {})


@override_settings(STALWART_ADMIN_API_USE_JMAP=True)
class WildcardSenderReconcileTests(TestCase):
    def setUp(self):
        self.user = create_mail_user('jane')
        self.primary = self.user.stalwart_primary_email
        self.stalwart = FakeStalwart()

    def test_adds_missing_keys_and_removes_unaccounted_ones(self):
        create_domain(self.stalwart, self.user, 'missing.test')
        create_domain(self.stalwart, self.user, 'present.test')
        create_domain(self.stalwart, self.user, 'nocatchall.test', catch_all=False)
        self.stalwart.keys = {f'{self.primary}|present.test': 'existing-id', 'gone@example.org|removed.test': 'orphan'}

        result = wildcard_senders.reconcile(self.stalwart)

        self.assertEqual(result['created'], [f'{self.primary}|missing.test'])
        self.assertEqual(result['removed'], ['gone@example.org|removed.test'])
        self.assertEqual(set(self.stalwart.keys), {f'{self.primary}|missing.test', f'{self.primary}|present.test'})
        self.assertEqual(self.stalwart.reloads, 1)

    def test_unverified_domains_get_no_key_and_lose_one_they_had(self):
        pending = create_domain(self.stalwart, self.user, 'pending.test')
        failed = create_domain(self.stalwart, self.user, 'failed.test')
        Domain.objects.filter(pk=pending.pk).update(status=Domain.DomainStatus.PENDING)
        Domain.objects.filter(pk=failed.pk).update(status=Domain.DomainStatus.FAILED)
        create_domain(self.stalwart, self.user, 'verified.test')
        self.stalwart.keys = {f'{self.primary}|failed.test': 'had-one'}

        result = wildcard_senders.reconcile(self.stalwart)

        self.assertEqual(result['removed'], [f'{self.primary}|failed.test'])
        self.assertEqual(set(self.stalwart.keys), {f'{self.primary}|verified.test'})

    def test_catch_all_delivering_to_another_mailbox_gets_no_key_and_loses_one_it_had(self):
        domain = create_domain(self.stalwart, self.user, 'custom.test')
        self.stalwart.domains[domain.stalwart_id].catch_all_address = 'other@example.org'
        self.stalwart.keys = {'other@example.org|custom.test': 'existing-id'}

        result = wildcard_senders.reconcile(self.stalwart)

        self.assertEqual(result['removed'], ['other@example.org|custom.test'])
        self.assertEqual(self.stalwart.keys, {})

    def test_stalwart_decides_which_catch_alls_exist(self):
        # A local catch-all row that Stalwart does not have, and a Stalwart catch-all without a local row.
        local_only = create_domain(self.stalwart, self.user, 'localonly.test')
        self.stalwart.domains[local_only.stalwart_id].catch_all_address = None
        stalwart_only = create_domain(self.stalwart, self.user, 'stalwartonly.test', catch_all=False)
        self.stalwart.domains[stalwart_only.stalwart_id].catch_all_address = self.primary

        wildcard_senders.reconcile(self.stalwart)

        self.assertEqual(set(self.stalwart.keys), {f'{self.primary}|stalwartonly.test'})

    def test_dry_run_changes_nothing(self):
        create_domain(self.stalwart, self.user, 'missing.test')
        self.stalwart.keys = {'gone@example.org|removed.test': 'orphan'}

        result = wildcard_senders.reconcile(self.stalwart, dry_run=True)

        self.assertEqual(result['created'], [f'{self.primary}|missing.test'])
        self.assertEqual(result['removed'], ['gone@example.org|removed.test'])
        self.assertEqual(self.stalwart.keys, {'gone@example.org|removed.test': 'orphan'})
        self.assertEqual(self.stalwart.reloads, 0)

    def test_reloads_even_when_already_in_step(self):
        create_domain(self.stalwart, self.user, 'custom.test')
        self.stalwart.keys = {f'{self.primary}|custom.test': 'existing-id'}

        with self.assertNumQueries(2):
            result = wildcard_senders.reconcile(self.stalwart)

        self.assertEqual(result, {'created': [], 'removed': [], 'failed': []})
        self.assertEqual(self.stalwart.reloads, 1)

    def test_rejected_key_does_not_block_removals_other_keys_or_the_reload(self):
        create_domain(self.stalwart, self.user, 'a-rejected.test')
        create_domain(self.stalwart, self.user, 'b-accepted.test')
        self.stalwart.keys = {'gone@example.org|removed.test': 'orphan'}
        create = self.stalwart.create_lookup_key

        def create_unless_rejected(namespace, key):
            if 'a-rejected.test' in key:
                raise LookupKeySetError('validationFailed', None, None)
            return create(namespace, key)

        self.stalwart.create_lookup_key = create_unless_rejected

        result = wildcard_senders.reconcile(self.stalwart)

        self.assertEqual(result['failed'], [f'{self.primary}|a-rejected.test'])
        self.assertEqual(result['created'], [f'{self.primary}|b-accepted.test'])
        self.assertEqual(set(self.stalwart.keys), {f'{self.primary}|b-accepted.test'})
        self.assertEqual(self.stalwart.reloads, 1)

    def test_reloads_when_stalwart_becomes_unreachable_while_creating(self):
        create_domain(self.stalwart, self.user, 'missing.test')
        self.stalwart.keys = {'gone@example.org|removed.test': 'orphan'}

        def unreachable(namespace, key):
            raise requests.ConnectionError()

        self.stalwart.create_lookup_key = unreachable

        with self.assertRaises(requests.ConnectionError):
            wildcard_senders.reconcile(self.stalwart)

        self.assertEqual(self.stalwart.keys, {})
        self.assertEqual(self.stalwart.reloads, 1)

    def test_failed_removal_stops_the_run(self):
        create_domain(self.stalwart, self.user, 'missing.test')
        self.stalwart.keys = {'gone@example.org|removed.test': 'orphan'}
        self.stalwart.fail_delete = True

        with self.assertRaises(LookupKeySetError):
            wildcard_senders.reconcile(self.stalwart)

        self.assertEqual(set(self.stalwart.keys), {'gone@example.org|removed.test'})

    def test_drift_that_a_second_read_does_not_confirm_is_left_alone(self):
        create_domain(self.stalwart, self.user, 'custom.test')
        key = f'{self.primary}|custom.test'
        self.stalwart.keys = {key: 'existing-id'}
        # The first read predates the catch-all, the second sees it.
        reads = iter([set(), {key}])

        with patch.object(wildcard_senders, '_expected_keys', lambda client: next(reads)):
            result = wildcard_senders.reconcile(self.stalwart)

        self.assertEqual(result, {'created': [], 'removed': [], 'failed': []})
        self.assertEqual(self.stalwart.keys, {key: 'existing-id'})

    @patch('thunderbird_accounts.mail.wildcard_senders.MailClient')
    def test_periodic_task_creates_keys_for_existing_catch_alls(self, mail_client_cls):
        create_domain(self.stalwart, self.user, 'custom.test')
        mail_client_cls.return_value = self.stalwart

        result = mail_tasks.reconcile_wildcard_senders.apply().get()

        self.assertEqual(result['created'], [f'{self.primary}|custom.test'])
        self.assertEqual(self.stalwart.reloads, 1)

    @override_settings(STALWART_ADMIN_API_USE_JMAP=False)
    @patch('thunderbird_accounts.mail.wildcard_senders.MailClient')
    def test_periodic_task_skips_the_legacy_stalwart_api(self, mail_client_cls):
        self.assertTrue(mail_tasks.reconcile_wildcard_senders.apply().get()['skipped'])
        mail_client_cls.assert_not_called()

    @patch('thunderbird_accounts.mail.wildcard_senders.MailClient')
    def test_command_reports_changes(self, mail_client_cls):
        create_domain(self.stalwart, self.user, 'custom.test')
        mail_client_cls.return_value = self.stalwart
        out = StringIO()

        call_command('sync_wildcard_senders', stdout=out)

        self.assertIn(f'created: {self.primary}|custom.test', out.getvalue())
        self.assertIn('1 created, 0 removed.', out.getvalue())

    @patch('thunderbird_accounts.mail.wildcard_senders.MailClient')
    def test_command_fails_when_stalwart_rejects_a_key(self, mail_client_cls):
        create_domain(self.stalwart, self.user, 'custom.test')

        def refuse(namespace, key):
            raise LookupKeySetError('validationFailed', None, None)

        self.stalwart.create_lookup_key = refuse
        mail_client_cls.return_value = self.stalwart

        with self.assertRaises(CommandError):
            call_command('sync_wildcard_senders', stdout=StringIO())

    @override_settings(STALWART_ADMIN_API_USE_JMAP=False)
    def test_command_refuses_the_legacy_stalwart_api(self):
        with self.assertRaises(CommandError):
            call_command('sync_wildcard_senders', stdout=StringIO())


@override_settings(STALWART_ADMIN_API_USE_JMAP=True)
class WildcardSenderLifecycleTests(TestCase):
    """Pins the places where a domain's key is created and removed."""

    def setUp(self):
        self.user = create_mail_user('jane')
        self.primary = self.user.stalwart_primary_email
        Subscription.objects.create(user=self.user, status=Subscription.StatusValues.ACTIVE)
        self.client.force_login(self.user)
        self.stalwart = FakeStalwart()

    def _with_key(self, name: str) -> Domain:
        domain = create_domain(self.stalwart, self.user, name)
        wildcard_senders.add_domain(domain, self.stalwart)
        self.stalwart.reloads = 0
        return domain

    def _add_alias(self, alias, domain):
        return self.client.post(
            reverse('add_email_alias'),
            data=json.dumps({'email-alias': alias, 'domain': domain}),
            content_type='application/json',
        )

    def _remove_alias(self, address):
        return self.client.delete(
            reverse('remove_email_alias'),
            data=json.dumps({'email-alias': address}),
            content_type='application/json',
        )

    def _remove_domain(self, name):
        return self.client.delete(
            reverse('remove_custom_domain'),
            data=json.dumps({'domain-name': name}),
            content_type='application/json',
        )

    @patch('thunderbird_accounts.mail.views.MailClient')
    def test_adding_a_catch_all_creates_the_key_after_the_catch_all(self, mail_client_cls):
        create_domain(self.stalwart, self.user, 'second.test', catch_all=False)
        mail_client_cls.return_value = self.stalwart

        response = self._add_alias('*', 'second.test')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.stalwart.events, [('save', '@second.test', {})])
        self.assertEqual(self.stalwart.keys, {f'{self.primary}|second.test': 'key-1'})
        self.assertEqual(self.stalwart.reloads, 1)

    @patch('thunderbird_accounts.mail.views.MailClient')
    def test_adding_a_named_alias_creates_no_key(self, mail_client_cls):
        create_domain(self.stalwart, self.user, 'third.test', catch_all=False)
        mail_client_cls.return_value = self.stalwart

        response = self._add_alias('sales', 'third.test')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.stalwart.keys, {})
        self.assertEqual(self.stalwart.reloads, 0)

    @patch('thunderbird_accounts.mail.views.sentry_sdk.capture_exception')
    @patch('thunderbird_accounts.mail.views.MailClient')
    def test_catch_all_is_kept_when_the_key_cannot_be_created(self, mail_client_cls, capture):
        create_domain(self.stalwart, self.user, 'second.test', catch_all=False)

        def refuse(namespace, key):
            raise LookupKeySetError('forbidden', None, None)

        self.stalwart.create_lookup_key = refuse
        mail_client_cls.return_value = self.stalwart

        response = self._add_alias('*', 'second.test')

        self.assertEqual(response.status_code, 200)
        self.assertTrue(Email.objects.filter(address='@second.test').exists())
        capture.assert_called_once()

    @override_settings(CUSTOM_DOMAINS_DO_VERIFY=True)
    @patch('thunderbird_accounts.mail.domain_verification.check_stale_dns_records', return_value=[])
    @patch('thunderbird_accounts.mail.domain_verification.MailClient')
    def test_failed_reverification_removes_the_key(self, mail_client_cls, _stale):
        domain = self._with_key('custom.test')
        mail_client_cls.return_value = self.stalwart
        self.stalwart.dns_verified = False

        result = verify_domain(domain)

        self.assertFalse(result.is_verified)
        domain.refresh_from_db()
        self.assertEqual(domain.status, Domain.DomainStatus.FAILED)
        self.assertEqual(self.stalwart.keys, {})
        self.assertEqual(self.stalwart.reloads, 1)

    @override_settings(CUSTOM_DOMAINS_DO_VERIFY=True)
    @patch('thunderbird_accounts.mail.domain_verification.check_stale_dns_records', return_value=[])
    @patch('thunderbird_accounts.mail.domain_verification.MailClient')
    def test_failed_queued_reverification_removes_the_key(self, mail_client_cls, _stale):
        domain = self._with_key('custom.test')
        Domain.objects.filter(pk=domain.pk).update(status=Domain.DomainStatus.PENDING)
        domain.refresh_from_db()
        mail_client_cls.return_value = self.stalwart
        self.stalwart.dns_verified = False

        result = verify_domain(domain)

        self.assertFalse(result.is_verified)
        domain.refresh_from_db()
        self.assertEqual(domain.status, Domain.DomainStatus.FAILED)
        self.assertEqual(self.stalwart.keys, {})
        self.assertEqual(self.stalwart.reloads, 1)

    @override_settings(CUSTOM_DOMAINS_DO_VERIFY=True)
    @patch('thunderbird_accounts.mail.domain_verification.check_stale_dns_records', return_value=[])
    @patch('thunderbird_accounts.mail.domain_verification.MailClient')
    def test_domain_stays_verified_when_its_key_cannot_be_removed(self, mail_client_cls, _stale):
        domain = self._with_key('custom.test')
        mail_client_cls.return_value = self.stalwart
        self.stalwart.dns_verified = False
        self.stalwart.fail_delete = True

        with self.assertRaises(LookupKeySetError):
            verify_domain(domain)

        domain.refresh_from_db()
        self.assertEqual(domain.status, Domain.DomainStatus.VERIFIED)

    @patch('thunderbird_accounts.mail.domain_verification.check_stale_dns_records', return_value=[])
    @patch('thunderbird_accounts.mail.domain_verification.MailClient')
    def test_reverifying_a_failed_domain_restores_the_key(self, mail_client_cls, _stale):
        domain = create_domain(self.stalwart, self.user, 'custom.test')
        Domain.objects.filter(pk=domain.pk).update(status=Domain.DomainStatus.FAILED)
        domain.refresh_from_db()
        mail_client_cls.return_value = self.stalwart

        with patch.object(mail_tasks.publish_hosted_dkim_dns_records, 'delay'):
            self.assertTrue(verify_domain(domain).is_verified)

        self.assertEqual(self.stalwart.keys, {f'{self.primary}|custom.test': 'key-1'})

    @patch('thunderbird_accounts.mail.views.MailClient')
    def test_removing_a_catch_all_removes_the_key_first(self, mail_client_cls):
        self._with_key('second.test')
        mail_client_cls.return_value = self.stalwart

        response = self._remove_alias('@second.test')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.stalwart.events, [('delete', '@second.test', {})])
        self.assertEqual(self.stalwart.reloads, 1)
        self.assertFalse(Email.objects.filter(address='@second.test').exists())

    @patch('thunderbird_accounts.mail.views.MailClient')
    def test_catch_all_is_kept_when_its_key_cannot_be_removed(self, mail_client_cls):
        self._with_key('second.test')
        self.stalwart.fail_delete = True
        mail_client_cls.return_value = self.stalwart

        response = self._remove_alias('@second.test')

        self.assertEqual(response.status_code, 500)
        self.assertEqual(self.stalwart.events, [])
        self.assertTrue(Email.objects.filter(address='@second.test').exists())

    @patch('thunderbird_accounts.mail.views.MailClient')
    def test_removing_a_named_alias_leaves_the_key(self, mail_client_cls):
        self._with_key('second.test')
        Email.objects.create(
            address='sales@second.test', type=Email.EmailType.ALIAS, account=self.user.account_set.first()
        )
        mail_client_cls.return_value = self.stalwart

        response = self._remove_alias('sales@second.test')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(self.stalwart.keys), 1)

    @patch('thunderbird_accounts.mail.views.mail_tasks.delete_hosted_dkim_dns_records.delay')
    @patch('thunderbird_accounts.mail.views.MailClient')
    def test_removing_a_domain_removes_its_key_first(self, mail_client_cls, _delete_dkim):
        domain = self._with_key('second.test')
        mail_client_cls.return_value = self.stalwart

        response = self._remove_domain(domain.name)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [(name, keys) for name, _arg, keys in self.stalwart.events], [('delete', {}), ('delete_domain', {})]
        )
        self.assertFalse(Domain.objects.filter(pk=domain.pk).exists())

    @patch('thunderbird_accounts.mail.views.sentry_sdk')
    @patch('thunderbird_accounts.mail.views.MailClient')
    def test_domain_is_kept_when_its_key_cannot_be_removed(self, mail_client_cls, _sentry):
        domain = self._with_key('second.test')
        self.stalwart.fail_delete = True
        mail_client_cls.return_value = self.stalwart

        response = self._remove_domain(domain.name)

        self.assertEqual(response.status_code, 500)
        self.assertEqual(self.stalwart.events, [])
        self.assertTrue(Domain.objects.filter(pk=domain.pk).exists())

    @patch('thunderbird_accounts.mail.tasks.MailClient')
    def test_alias_tasks_follow_catch_all_changes(self, mail_client_cls):
        create_domain(self.stalwart, self.user, 'second.test', catch_all=False)
        create_domain(self.stalwart, self.user, 'third.test', catch_all=False)
        mail_client_cls.return_value = self.stalwart
        username = self.user.username
        second_key = f'{self.primary}|second.test'
        third_key = f'{self.primary}|third.test'

        mail_tasks.add_email_addresses_to_stalwart_account.apply(
            kwargs={'username': username, 'emails': ['@second.test', 'sales@third.test']}
        )
        self.assertEqual(set(self.stalwart.keys), {second_key})

        mail_tasks.replace_email_addresses_on_stalwart_account.apply(
            kwargs={'username': username, 'emails': [('@second.test', '@third.test')]}
        )
        self.assertEqual(set(self.stalwart.keys), {third_key})
        # The old key was gone before the catch-all moved.
        self.assertEqual(self.stalwart.events[-1][2], {})

        mail_tasks.delete_email_addresses_from_stalwart_account.apply(
            kwargs={'username': username, 'emails': ['@third.test']}
        )
        self.assertEqual(self.stalwart.keys, {})
        self.assertEqual(self.stalwart.events[-1][2], {})

    @patch('thunderbird_accounts.mail.tasks.delete_hosted_dkim_dns_records.delay')
    @patch('thunderbird_accounts.authentication.clients.KeycloakClient')
    @patch('thunderbird_accounts.mail.wildcard_senders.MailClient')
    @patch('thunderbird_accounts.mail.clients.MailClient')
    def test_deleting_a_user_removes_their_keys(self, _mail_client_cls, lookup_client_cls, _keycloak, _delete_dkim):
        self._with_key('second.test')
        lookup_client_cls.return_value = self.stalwart

        self.assertEqual(delete_user_data(self.user), [])

        self.assertEqual(self.stalwart.keys, {})
