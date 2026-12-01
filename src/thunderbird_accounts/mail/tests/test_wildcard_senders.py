import json
from io import StringIO
from unittest.mock import patch

from django.conf import settings
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings
from django.urls import reverse

from thunderbird_accounts.authentication.models import User
from thunderbird_accounts.authentication.utils import delete_user_data
from thunderbird_accounts.mail import wildcard_senders
from thunderbird_accounts.mail import tasks as mail_tasks
from thunderbird_accounts.mail.exceptions import LookupKeySetError
from thunderbird_accounts.mail.models import Account, Domain, Email
from thunderbird_accounts.subscription.models import Subscription

NAMESPACE = settings.STALWART_WILDCARD_SENDERS_NAMESPACE


class FakeLookupClient:
    """Stands in for the lookup key part of MailClientAdminJMAP."""

    def __init__(self, keys: dict[str, str] | None = None):
        self.keys = dict(keys or {})
        self.reloads = 0
        self.next_id = 1
        self.fail_delete = False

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


def create_domain(user: User, name: str, catch_all: bool = True, **kwargs) -> Domain:
    """A verified custom domain, by default with a catch-all delivering to its owner."""
    domain = Domain.objects.create(name=name, user=user, status=Domain.DomainStatus.VERIFIED, **kwargs)
    if catch_all:
        Email.objects.create(address=f'@{name}'.lower(), type=Email.EmailType.ALIAS, account=user.account_set.first())
    return domain


@override_settings(STALWART_ADMIN_API_USE_JMAP=True)
class WildcardSenderSyncTests(TestCase):
    def setUp(self):
        self.user = create_mail_user('Jane')
        self.primary = self.user.stalwart_primary_email.lower()
        self.client_ = FakeLookupClient()

    def test_add_domain_creates_a_lowercase_key_and_reloads(self):
        domain = create_domain(self.user, 'Custom.test')

        self.assertTrue(wildcard_senders.add_domain(domain, self.client_))

        key = f'{self.primary}|custom.test'
        self.assertEqual(self.client_.keys, {key: 'key-1'})
        self.assertEqual(self.client_.reloads, 1)
        domain.refresh_from_db()
        self.assertEqual((domain.wildcard_sender_key, domain.wildcard_sender_stalwart_id), (key, 'key-1'))

    def test_add_domain_is_a_no_op_once_the_key_is_recorded(self):
        domain = create_domain(self.user, 'custom.test')
        wildcard_senders.add_domain(domain, self.client_)

        self.assertFalse(wildcard_senders.add_domain(domain, self.client_))
        self.assertEqual(self.client_.reloads, 1)

    def test_owner_without_a_mailbox_gets_no_key(self):
        user = User.objects.create(username='nomailbox@example.org', oidc_id='oidc-nomailbox')
        domain = create_domain(user, 'custom.test', catch_all=False)

        self.assertFalse(wildcard_senders.add_domain(domain, self.client_))
        self.assertEqual(self.client_.keys, {})

    def test_key_longer_than_stalwart_stores_is_skipped(self):
        domain = create_domain(self.user, 'custom.test')

        self.assertFalse(wildcard_senders.add_domain(domain, self.client_, primary_email=f'{"a" * 250}@example.org'))
        self.assertEqual(self.client_.keys, {})

    def test_only_domains_with_a_catch_all_are_expected_to_have_a_key(self):
        with_catch_all = create_domain(self.user, 'second.test')
        without_catch_all = create_domain(self.user, 'third.test', catch_all=False)

        self.assertEqual(wildcard_senders.expected_key(with_catch_all), f'{self.primary}|second.test')
        self.assertIsNone(wildcard_senders.expected_key(without_catch_all))

    def test_catch_all_owned_by_another_account_does_not_count(self):
        other = create_mail_user('other')
        domain = create_domain(self.user, 'custom.test', catch_all=False)
        Email.objects.create(address='@custom.test', type=Email.EmailType.ALIAS, account=other.account_set.first())

        self.assertIsNone(wildcard_senders.expected_key(domain))

    def test_primary_address_change_rekeys_only_catch_all_domains_with_one_reload(self):
        domains = [create_domain(self.user, 'one.test'), create_domain(self.user, 'two.test')]
        create_domain(self.user, 'three.test', catch_all=False)
        for domain in domains:
            wildcard_senders.add_domain(domain, self.client_)
        self.client_.reloads = 0

        changed = wildcard_senders.sync_user_domains(self.user, self.client_, primary_email='New@Example.org')

        self.assertEqual(changed, 2)
        self.assertEqual(set(self.client_.keys), {'new@example.org|one.test', 'new@example.org|two.test'})
        self.assertEqual(self.client_.reloads, 1)

    def test_remove_domain_deletes_the_key_and_clears_the_record(self):
        domain = create_domain(self.user, 'custom.test')
        wildcard_senders.add_domain(domain, self.client_)

        self.assertTrue(wildcard_senders.remove_domain(domain, self.client_))

        self.assertEqual(self.client_.keys, {})
        self.assertEqual(self.client_.reloads, 2)
        domain.refresh_from_db()
        self.assertIsNone(domain.wildcard_sender_key)
        self.assertIsNone(domain.wildcard_sender_stalwart_id)

    def test_remove_domain_raises_and_keeps_the_record_when_stalwart_refuses(self):
        domain = create_domain(self.user, 'custom.test')
        wildcard_senders.add_domain(domain, self.client_)
        self.client_.fail_delete = True

        with self.assertRaises(LookupKeySetError):
            wildcard_senders.remove_domain(domain, self.client_)

        domain.refresh_from_db()
        self.assertEqual(domain.wildcard_sender_stalwart_id, 'key-1')

    @override_settings(STALWART_ADMIN_API_USE_JMAP=False)
    def test_legacy_stalwart_api_is_left_alone(self):
        domain = create_domain(self.user, 'custom.test')

        self.assertFalse(wildcard_senders.add_domain(domain, self.client_))
        self.assertEqual(wildcard_senders.sync_user_domains(self.user, self.client_), 0)
        self.assertFalse(wildcard_senders.remove_domain(domain, self.client_))
        self.assertEqual(self.client_.keys, {})


@override_settings(STALWART_ADMIN_API_USE_JMAP=True)
class WildcardSenderReconcileTests(TestCase):
    def setUp(self):
        self.user = create_mail_user('jane')
        self.primary = self.user.stalwart_primary_email

    def test_adds_missing_relinks_existing_and_removes_unaccounted_keys(self):
        missing = create_domain(self.user, 'missing.test')
        relinked = create_domain(self.user, 'relinked.test')
        create_domain(self.user, 'nocatchall.test', catch_all=False)
        client = FakeLookupClient(
            {f'{self.primary}|relinked.test': 'existing-id', 'gone@example.org|removed.test': 'orphan-id'}
        )

        result = wildcard_senders.reconcile(client)

        self.assertEqual(result['created'], [f'{self.primary}|missing.test'])
        self.assertEqual(result['removed'], ['gone@example.org|removed.test'])
        self.assertEqual(set(client.keys), {f'{self.primary}|missing.test', f'{self.primary}|relinked.test'})
        self.assertEqual(client.reloads, 1)
        missing.refresh_from_db()
        relinked.refresh_from_db()
        self.assertEqual(missing.wildcard_sender_stalwart_id, 'key-1')
        self.assertEqual(relinked.wildcard_sender_stalwart_id, 'existing-id')

    def test_dry_run_changes_nothing(self):
        domain = create_domain(self.user, 'missing.test')
        client = FakeLookupClient({'gone@example.org|removed.test': 'orphan-id'})

        result = wildcard_senders.reconcile(client, dry_run=True)

        self.assertEqual(result['created'], [f'{self.primary}|missing.test'])
        self.assertEqual(result['removed'], ['gone@example.org|removed.test'])
        self.assertEqual(client.keys, {'gone@example.org|removed.test': 'orphan-id'})
        self.assertEqual(client.reloads, 0)
        domain.refresh_from_db()
        self.assertIsNone(domain.wildcard_sender_key)

    def test_no_reload_when_already_in_step(self):
        create_domain(self.user, 'custom.test')
        client = FakeLookupClient({f'{self.primary}|custom.test': 'existing-id'})

        self.assertEqual(wildcard_senders.reconcile(client), {'created': [], 'removed': []})
        self.assertEqual(client.reloads, 0)

    def test_cost_does_not_grow_with_domains_that_have_no_catch_all(self):
        for index in range(5):
            create_domain(self.user, f'plain{index}.test', catch_all=False)
        key = f'{self.primary}|custom.test'
        create_domain(self.user, 'custom.test', wildcard_sender_key=key, wildcard_sender_stalwart_id='existing-id')
        client = FakeLookupClient({key: 'existing-id'})

        # Catch-alls, their primary addresses, and their domains.
        with self.assertNumQueries(3):
            wildcard_senders.reconcile(client)

    def test_drift_that_a_second_read_does_not_confirm_is_left_alone(self):
        domain = create_domain(self.user, 'custom.test')
        key = f'{self.primary}|custom.test'
        client = FakeLookupClient({key: 'existing-id'})
        real = wildcard_senders._expected_domains
        # The first read predates the catch-all, the second sees it.
        reads = iter([{}, real()])

        with patch.object(wildcard_senders, '_expected_domains', lambda: next(reads)):
            result = wildcard_senders.reconcile(client)

        self.assertEqual(result, {'created': [], 'removed': []})
        self.assertEqual(client.keys, {key: 'existing-id'})
        domain.refresh_from_db()
        self.assertIsNone(domain.wildcard_sender_key)

    def test_removing_a_key_clears_the_record_that_pointed_at_it(self):
        domain = create_domain(self.user, 'custom.test', catch_all=False)
        domain.wildcard_sender_key = f'{self.primary}|custom.test'
        domain.wildcard_sender_stalwart_id = 'stale-id'
        domain.save()
        client = FakeLookupClient({domain.wildcard_sender_key: 'stale-id'})

        wildcard_senders.reconcile(client)

        self.assertEqual(client.keys, {})
        domain.refresh_from_db()
        self.assertIsNone(domain.wildcard_sender_stalwart_id)

    @patch('thunderbird_accounts.mail.wildcard_senders.MailClient')
    def test_periodic_task_creates_keys_for_existing_catch_alls(self, mail_client_cls):
        create_domain(self.user, 'custom.test')
        client = FakeLookupClient()
        mail_client_cls.return_value = client

        result = mail_tasks.reconcile_wildcard_senders.apply().get()

        self.assertEqual(result['created'], [f'{self.primary}|custom.test'])
        self.assertEqual(client.reloads, 1)

    @override_settings(STALWART_ADMIN_API_USE_JMAP=False)
    @patch('thunderbird_accounts.mail.wildcard_senders.MailClient')
    def test_periodic_task_skips_the_legacy_stalwart_api(self, mail_client_cls):
        self.assertTrue(mail_tasks.reconcile_wildcard_senders.apply().get()['skipped'])
        mail_client_cls.assert_not_called()

    @patch('thunderbird_accounts.mail.wildcard_senders.MailClient')
    def test_command_reports_changes(self, mail_client_cls):
        create_domain(self.user, 'custom.test')
        mail_client_cls.return_value = FakeLookupClient()
        out = StringIO()

        call_command('sync_wildcard_senders', stdout=out)

        self.assertIn(f'created: {self.primary}|custom.test', out.getvalue())
        self.assertIn('1 created, 0 removed.', out.getvalue())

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

    def _stalwart(self, events: list | None = None) -> FakeLookupClient:
        """A lookup client that also accepts alias and domain calls, recording the keys present at each."""
        client = FakeLookupClient()
        events = events if events is not None else []
        client.events = events
        client.save_email_addresses = lambda principal, emails: events.append(('save', emails, dict(client.keys)))
        client.delete_email_addresses = lambda principal, emails: events.append(('delete', emails, dict(client.keys)))
        client.delete_domain = lambda name: events.append(('delete_domain', name, dict(client.keys)))
        return client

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

    @patch('thunderbird_accounts.mail.views.MailClient')
    def test_adding_a_catch_all_creates_the_key_after_the_catch_all(self, mail_client_cls):
        create_domain(self.user, 'second.test', catch_all=False)
        client = self._stalwart()
        mail_client_cls.return_value = client

        response = self._add_alias('*', 'second.test')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(client.events, [('save', '@second.test', {})])
        self.assertEqual(client.keys, {f'{self.primary}|second.test': 'key-1'})
        self.assertEqual(client.reloads, 1)

    @patch('thunderbird_accounts.mail.views.MailClient')
    def test_adding_a_named_alias_creates_no_key(self, mail_client_cls):
        create_domain(self.user, 'third.test', catch_all=False)
        client = self._stalwart()
        mail_client_cls.return_value = client

        response = self._add_alias('sales', 'third.test')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(client.keys, {})
        self.assertEqual(client.reloads, 0)

    @patch('thunderbird_accounts.mail.views.sentry_sdk.capture_exception')
    @patch('thunderbird_accounts.mail.views.MailClient')
    def test_catch_all_is_kept_when_the_key_cannot_be_created(self, mail_client_cls, capture):
        create_domain(self.user, 'second.test', catch_all=False)
        client = self._stalwart()

        def refuse(namespace, key):
            raise LookupKeySetError('forbidden', None, None)

        client.create_lookup_key = refuse
        mail_client_cls.return_value = client

        response = self._add_alias('*', 'second.test')

        self.assertEqual(response.status_code, 200)
        self.assertTrue(Email.objects.filter(address='@second.test').exists())
        capture.assert_called_once()

    @patch('thunderbird_accounts.mail.views.MailClient')
    def test_removing_a_catch_all_removes_the_key_first(self, mail_client_cls):
        domain = create_domain(self.user, 'second.test')
        client = self._stalwart()
        wildcard_senders.add_domain(domain, client)
        mail_client_cls.return_value = client

        response = self._remove_alias('@second.test')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(client.events, [('delete', '@second.test', {})])
        self.assertFalse(Email.objects.filter(address='@second.test').exists())

    @patch('thunderbird_accounts.mail.views.MailClient')
    def test_catch_all_is_kept_when_its_key_cannot_be_removed(self, mail_client_cls):
        domain = create_domain(self.user, 'second.test')
        client = self._stalwart()
        wildcard_senders.add_domain(domain, client)
        client.fail_delete = True
        mail_client_cls.return_value = client

        response = self._remove_alias('@second.test')

        self.assertEqual(response.status_code, 500)
        self.assertEqual(client.events, [])
        self.assertTrue(Email.objects.filter(address='@second.test').exists())

    @patch('thunderbird_accounts.mail.views.MailClient')
    def test_removing_a_named_alias_leaves_the_key(self, mail_client_cls):
        domain = create_domain(self.user, 'second.test')
        Email.objects.create(
            address='sales@second.test', type=Email.EmailType.ALIAS, account=self.user.account_set.first()
        )
        client = self._stalwart()
        wildcard_senders.add_domain(domain, client)
        mail_client_cls.return_value = client

        response = self._remove_alias('sales@second.test')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(client.keys), 1)

    @patch('thunderbird_accounts.mail.views.mail_tasks.delete_hosted_dkim_dns_records.delay')
    @patch('thunderbird_accounts.mail.views.MailClient')
    def test_removing_a_domain_removes_its_key_first(self, mail_client_cls, _delete_dkim):
        domain = create_domain(self.user, 'second.test', stalwart_id='domain-id')
        client = self._stalwart()
        wildcard_senders.add_domain(domain, client)
        mail_client_cls.return_value = client

        response = self.client.delete(
            reverse('remove_custom_domain'),
            data=json.dumps({'domain-name': domain.name}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual([(name, keys) for name, _arg, keys in client.events], [('delete', {}), ('delete_domain', {})])
        self.assertFalse(Domain.objects.filter(pk=domain.pk).exists())

    @patch('thunderbird_accounts.mail.views.sentry_sdk')
    @patch('thunderbird_accounts.mail.views.MailClient')
    def test_domain_is_kept_when_its_key_cannot_be_removed(self, mail_client_cls, _sentry):
        domain = create_domain(self.user, 'second.test', stalwart_id='domain-id')
        client = self._stalwart()
        wildcard_senders.add_domain(domain, client)
        client.fail_delete = True
        mail_client_cls.return_value = client

        response = self.client.delete(
            reverse('remove_custom_domain'),
            data=json.dumps({'domain-name': domain.name}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 500)
        self.assertEqual(client.events, [])
        self.assertTrue(Domain.objects.filter(pk=domain.pk).exists())

    @patch('thunderbird_accounts.mail.tasks.MailClient')
    def test_alias_tasks_follow_catch_all_changes(self, mail_client_cls):
        second = create_domain(self.user, 'second.test', catch_all=False)
        create_domain(self.user, 'third.test', catch_all=False)
        client = self._stalwart()
        client.replace_email_addresses = lambda principal, emails: client.events.append(
            ('replace', emails, dict(client.keys))
        )
        client.get_domain = lambda name: None
        mail_client_cls.return_value = client
        username = self.user.username
        second_key = f'{self.primary}|second.test'
        third_key = f'{self.primary}|third.test'

        mail_tasks.add_email_addresses_to_stalwart_account.apply(
            kwargs={'username': username, 'emails': ['@second.test', 'sales@third.test']}
        )
        self.assertEqual(client.keys, {second_key: 'key-1'})

        mail_tasks.replace_email_addresses_on_stalwart_account.apply(
            kwargs={'username': username, 'emails': [('@second.test', '@third.test')]}
        )
        self.assertEqual(set(client.keys), {third_key})
        # The old key was gone before the catch-all moved.
        self.assertEqual(client.events[-1][2], {})

        mail_tasks.delete_email_addresses_from_stalwart_account.apply(
            kwargs={'username': username, 'emails': ['@third.test']}
        )
        self.assertEqual(client.keys, {})
        self.assertEqual(client.events[-1][2], {})
        second.refresh_from_db()
        self.assertIsNone(second.wildcard_sender_key)

    @patch('thunderbird_accounts.mail.tasks.delete_hosted_dkim_dns_records.delay')
    @patch('thunderbird_accounts.authentication.clients.KeycloakClient')
    @patch('thunderbird_accounts.mail.wildcard_senders.MailClient')
    @patch('thunderbird_accounts.mail.clients.MailClient')
    def test_deleting_a_user_removes_their_keys(self, _mail_client_cls, lookup_client_cls, _keycloak, _delete_dkim):
        domain = create_domain(self.user, 'second.test', stalwart_id='domain-id')
        client = FakeLookupClient()
        wildcard_senders.add_domain(domain, client)
        lookup_client_cls.return_value = client

        self.assertEqual(delete_user_data(self.user), [])

        self.assertEqual(client.keys, {})
