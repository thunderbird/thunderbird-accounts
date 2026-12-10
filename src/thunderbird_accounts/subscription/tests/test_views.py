from thunderbird_accounts.subscription.models import Plan, Price, Product, Subscription, SubscriptionItem, Transaction
import json
import requests
from unittest.mock import patch, MagicMock

from django.conf import settings
from django.test import TestCase, Client as RequestClient, override_settings
from django.contrib.messages import get_messages
from waffle.testutils import override_flag
from django.urls import reverse

from thunderbird_accounts.authentication.models import User
from thunderbird_accounts.authentication.models import AllowListEntry
from thunderbird_accounts.core.tests.utils import build_stalwart_account, oidc_force_login
from thunderbird_accounts.mail.exceptions import AccountNotFoundError


class PaddleCheckoutIsDoneTestCase(TestCase):
    def setUp(self):
        self.client = RequestClient()
        self.user = User.objects.create(username=f'test@{settings.PRIMARY_EMAIL_DOMAIN}', oidc_id='1234')
        oidc_force_login(self.client, self.user)
        self.url = reverse('paddle_is_done')
        self.txid = 'abc123'

    def set_paddle_transaction_id(self):
        """This actually tests set_paddle_transaction_id too!"""
        txid_response = self.client.put(reverse('paddle_txid'), data=json.dumps({'txid': self.txid}))
        self.assertEqual(txid_response.status_code, 200)
        data = txid_response.json()
        self.assertTrue(data.get('success'))

    def test_set_paddle_transaction_id_rejects_invalid_json(self):
        response = self.client.put(
            reverse('paddle_txid'),
            data='invalid json',
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json(), {'success': False, 'error': 'Invalid request data'})

    def test_set_paddle_transaction_id_rejects_invalid_utf8(self):
        response = self.client.put(
            reverse('paddle_txid'),
            data=b'\x80',
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json(), {'success': False, 'error': 'Invalid request data'})

    @override_settings(IS_DEV=False)
    def test_no_tx_id_in_session(self):
        """This route requires a transaction id in their session. So if they don't have a transaction id,
        we'll respond accordingly."""
        with patch('thunderbird_accounts.subscription.decorators.Client', MagicMock()) as paddle_client_mock:
            instance = paddle_client_mock()

            response = self.client.post(
                self.url,
                follow=False,
            )
            self.assertTrue(response)
            self.assertEqual(response.status_code, 200)

            data = response.json()
            self.assertTrue(data)
            self.assertEqual(data.get('status'), 'no-id?')

            instance.notifications.list.assert_not_called()

    @override_settings(IS_DEV=False)
    def test_no_tx_in_db(self):
        """This route should still return correctly (as draft) if there's no transaction in our db.
        We should also ensure IS_DEV=False does not call Paddle."""

        # Make sure we have a txid in session
        self.set_paddle_transaction_id()

        with patch('thunderbird_accounts.subscription.decorators.Client', MagicMock()) as paddle_client_mock:
            instance = paddle_client_mock()

            response = self.client.post(
                self.url,
                follow=False,
            )
            self.assertTrue(response)
            self.assertEqual(response.status_code, 200)

            data = response.json()
            self.assertTrue(data)
            self.assertEqual(data.get('status'), Transaction.StatusValues.DRAFT.value)

            instance.notifications.list.assert_not_called()

    @override_settings(IS_DEV=False)
    def test_user_payment_already_being_verified(self):
        """This route shouldn't run and instead return PAID if we're awaiting the Paddle webhook.
        Additionally we don't set a transaction id here because we explicitly
        remove it when we set the awaiting payment verification flag."""

        self.user.is_awaiting_payment_verification = True
        self.user.save()

        with patch('thunderbird_accounts.subscription.decorators.Client', MagicMock()) as paddle_client_mock:
            instance = paddle_client_mock()

            response = self.client.post(
                self.url,
                follow=False,
            )
            self.assertTrue(response)
            self.assertEqual(response.status_code, 200)

            data = response.json()
            self.assertTrue(data)
            self.assertEqual(data.get('status'), Transaction.StatusValues.PAID.value)

            instance.notifications.list.assert_not_called()

    @override_settings(IS_DEV=False)
    def test_transaction_found_but_not_doneish(self):
        """We found the transaction but it's not done enough for us to consider it done.
        We should also ensure IS_DEV=False does not call Paddle."""

        # Make sure we have a txid in session
        self.set_paddle_transaction_id()

        transaction = Transaction.objects.create(paddle_id=self.txid, status=Transaction.StatusValues.READY.value)
        self.assertIsNotNone(transaction)

        with patch('thunderbird_accounts.subscription.decorators.Client', MagicMock()) as paddle_client_mock:
            instance = paddle_client_mock()

            response = self.client.post(
                self.url,
                follow=False,
            )
            self.assertTrue(response)
            self.assertEqual(response.status_code, 200)

            data = response.json()
            self.assertTrue(data)
            self.assertEqual(data.get('status'), Transaction.StatusValues.READY.value)

            instance.notifications.list.assert_not_called()


class PaddleInformationTestCase(TestCase):
    def setUp(self):
        self.client = RequestClient()
        self.user = User.objects.create(
            username=f'test@{settings.PRIMARY_EMAIL_DOMAIN}',
            recovery_email='recovery@example.com',
            oidc_id='1234',
        )
        oidc_force_login(self.client, self.user)
        self.url = reverse('paddle_info')

    def test_includes_discount_id_from_allow_list_entry(self):
        AllowListEntry.objects.create(email='recovery@example.com', user=self.user, discount_id='dsc_123')

        response = self.client.post(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json().get('discount_id'), 'dsc_123')

    def test_includes_null_discount_id_when_not_set(self):
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.json().get('discount_id'))


class PaddleTransactionCompleteCase(TestCase):
    def setUp(self):
        self.client = RequestClient()
        self.user = User.objects.create(
            username=f'test@{settings.PRIMARY_EMAIL_DOMAIN}', oidc_id='1234', is_awaiting_payment_verification=False
        )
        oidc_force_login(self.client, self.user)
        self.url = reverse('paddle_completed')
        self.txid = 'abc123'

    def set_paddle_transaction_session_data(self, payment_type):
        """This actually tests set_paddle_transaction_id too!"""
        txid_response = self.client.put(
            reverse('paddle_txid'), data=json.dumps({'txid': self.txid, 'payment_type': payment_type})
        )
        self.assertEqual(txid_response.status_code, 200)
        data = txid_response.json()
        self.assertTrue(data.get('success'))

    def _test_doneish_by_status(self, tx_status, is_popup_payment_provider=False):
        """Helper function so we can reduce some code without introducing artifacts between test runs."""
        # Make sure we have a txid and payment type in session
        payment_type = 'card' if not is_popup_payment_provider else 'paypal'
        ok_status_code = 200 if is_popup_payment_provider else 302
        ok_payment_verification = tx_status in [
            Transaction.StatusValues.PAID.value,
            Transaction.StatusValues.COMPLETED.value,
        ]

        self.set_paddle_transaction_session_data(payment_type)

        transaction = Transaction.objects.create(paddle_id=self.txid, status=tx_status.value)
        self.assertIsNotNone(transaction)

        with patch('thunderbird_accounts.subscription.tasks.dev_only_paddle_fake_webhook', MagicMock()) as task_mock:
            with patch('thunderbird_accounts.subscription.decorators.Client', MagicMock()) as paddle_client_mock:
                instance = paddle_client_mock()
                status_mock = MagicMock()

                status_mock.status = tx_status
                instance.transactions.get.return_value = status_mock

                self.assertFalse(self.user.is_awaiting_payment_verification)

                response = self.client.post(
                    self.url,
                    follow=False,
                )
                self.assertTrue(response)
                self.assertEqual(response.status_code, ok_status_code)

                self.user.refresh_from_db()
                self.assertEqual(self.user.is_awaiting_payment_verification, ok_payment_verification)

                instance.transactions.get.assert_called()
                instance.notifications.list.assert_not_called()
                task_mock.assert_not_called()

    @override_settings(IS_DEV=False)
    def test_transaction_found_and_is_not_doneish_by_being_ready(self):
        """We found the transaction but it's doneish (status=READY). This shouldn't do anything!

        We should also ensure IS_DEV=False does not call Paddle or the fake webhook task."""

        self._test_doneish_by_status(Transaction.StatusValues.READY)

    @override_settings(IS_DEV=False)
    def test_transaction_found_and_is_doneish_by_being_paid(self):
        """We found the transaction but it's doneish (status=PAID). This should trigger payment verification
        and remove txid from session.

        We should also ensure IS_DEV=False does not call Paddle or the fake webhook task."""

        self._test_doneish_by_status(Transaction.StatusValues.PAID)

    @override_settings(IS_DEV=False)
    def test_transaction_found_and_is_doneish_by_being_completed(self):
        """We found the transaction but it's doneish (status=COMPLETED). This should trigger payment verification
        and remove txid from session.

        We should also ensure IS_DEV=False does not call Paddle or the fake webhook task."""

        self._test_doneish_by_status(Transaction.StatusValues.COMPLETED)

    @override_settings(IS_DEV=False)
    def test_transaction_found_and_is_doneish_by_being_paid_popup_popup_edition(self):
        """We found the transaction but it's doneish (status=PAID). This should trigger payment verification
        and remove txid from session.

        We should also ensure IS_DEV=False does not call Paddle or the fake webhook task."""

        self._test_doneish_by_status(Transaction.StatusValues.PAID, True)

    @override_settings(IS_DEV=False)
    def test_transaction_found_and_is_doneish_by_being_completed_popup_edition(self):
        """We found the transaction but it's doneish (status=COMPLETED). This should trigger payment verification
        and remove txid from session.

        We should also ensure IS_DEV=False does not call Paddle or the fake webhook task."""

        self._test_doneish_by_status(Transaction.StatusValues.COMPLETED, True)

    def _post_completed_with_payment_type(self, payment_type, tx_status=Transaction.StatusValues.PAID):
        self.set_paddle_transaction_session_data(payment_type)

        with patch('thunderbird_accounts.subscription.decorators.Client', MagicMock()) as paddle_client_mock:
            status_mock = MagicMock()
            status_mock.status = tx_status
            paddle_client_mock().transactions.get.return_value = status_mock

            return self.client.post(self.url, follow=False)

    @override_settings(IS_DEV=False)
    def test_popup_payment_types_close_the_window(self):
        payment_types = [
            'paypal',
            'alipay',
            'bancontact',
            'blik',
            'ideal',
            'mb-way',
            'south-korea-local-card',
            'kakao-pay',
            'naver-pay',
            'samsung-pay',
            'payco',
            'pix',
            'upi',
            'mb_way',
            'south_korea_local_card',
            'kakao_pay',
            'naver_pay',
            'samsung_pay',
            'korea_local',
            'korea-local',
        ]
        for payment_type in payment_types:
            with self.subTest(payment_type=payment_type):
                response = self._post_completed_with_payment_type(payment_type)
                self.assertEqual(response.status_code, 200)
                self.assertTemplateUsed(response, 'close_window.html')
                content = response.content.decode()
                self.assertIn('window.close();', content)
                self.assertIn('}, 500);', content)
                self.assertLess(content.index('window.close();'), content.index('setTimeout('))
                self.assertLess(content.index('setTimeout('), content.index("window.location.replace('/subscribe')"))
                self.assertIn('if (!window.closed)', content)

    @override_settings(IS_DEV=False)
    def test_non_popup_payment_types_redirect(self):
        payment_types = [
            'card',
            'apple-pay',
            'google-pay',
            'apple_pay',
            'wechat-pay',
            'wire-transfer',
            'unknown',
            'none',
            'PayPal',
            'paypal-foo',
            'xpix',
            'mbway',
            'kakaopay',
            ' paypal',
            123,
            ['paypal'],
        ]
        for payment_type in payment_types:
            with self.subTest(payment_type=payment_type):
                response = self._post_completed_with_payment_type(payment_type)
                self.assertEqual(response.status_code, 302)
                self.assertEqual(response.url, '/subscribe')

    @override_settings(IS_DEV=False)
    def test_popup_payment_type_redirects_when_transaction_is_not_doneish(self):
        statuses = [
            Transaction.StatusValues.DRAFT,
            Transaction.StatusValues.READY,
            Transaction.StatusValues.BILLED,
            Transaction.StatusValues.CANCELED,
            Transaction.StatusValues.PAST_DUE,
        ]
        for tx_status in statuses:
            with self.subTest(tx_status=tx_status):
                response = self._post_completed_with_payment_type('south-korea-local-card', tx_status)

                self.assertEqual(response.status_code, 302)
                self.assertEqual(response.url, '/subscribe')
                self.user.refresh_from_db()
                self.assertFalse(self.user.is_awaiting_payment_verification)


class ActiveSubscriptionRequiredViewTestCase(TestCase):
    def setUp(self):
        self.client = RequestClient()
        self.user = User.objects.create(username=f'test@{settings.PRIMARY_EMAIL_DOMAIN}', oidc_id='1234')
        oidc_force_login(self.client, self.user)

    def test_paddle_portal_link_requires_active_subscription(self):
        response = self.client.get(reverse('paddle_portal'), HTTP_ACCEPT='text/html')

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse('vue_app'))

    def test_paddle_portal_link_rejects_post(self):
        response = self.client.post(reverse('paddle_portal'), HTTP_ACCEPT='text/html')

        self.assertEqual(response.status_code, 405)

    def test_paddle_portal_link_requires_login(self):
        response = RequestClient().get(reverse('paddle_portal'), HTTP_ACCEPT='text/html')

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, f'/oidc/authenticate/?next={reverse("paddle_portal")}')

    def _create_active_subscription(self, status=Subscription.StatusValues.ACTIVE):
        return Subscription.objects.create(user=self.user, status=status, paddle_customer_id='ctm_123')

    def test_paddle_portal_link_redirects_to_fresh_portal_session(self):
        self._create_active_subscription()

        with patch('thunderbird_accounts.subscription.decorators.init_paddle') as init_paddle_mock:
            sessions = init_paddle_mock.return_value.customer_portal_sessions
            sessions.create.return_value.urls.general.overview = 'https://portal.paddle.example/overview'

            first = self.client.get(reverse('paddle_portal'), HTTP_ACCEPT='text/html')
            second = self.client.get(reverse('paddle_portal'), HTTP_ACCEPT='text/html')

        self.assertEqual(first.status_code, 302)
        self.assertEqual(first.url, 'https://portal.paddle.example/overview')
        self.assertEqual(second.url, 'https://portal.paddle.example/overview')
        # Portal links must never be cached or reused, so each request creates its own session
        self.assertEqual(sessions.create.call_count, 2)
        self.assertEqual(sessions.create.call_args.args[0], 'ctm_123')

    def test_paddle_portal_link_works_while_past_due(self):
        self._create_active_subscription(status=Subscription.StatusValues.PAST_DUE)

        with patch('thunderbird_accounts.subscription.decorators.init_paddle') as init_paddle_mock:
            sessions = init_paddle_mock.return_value.customer_portal_sessions
            sessions.create.return_value.urls.general.overview = 'https://portal.paddle.example/overview'

            response = self.client.get(reverse('paddle_portal'), HTTP_ACCEPT='text/html')

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, 'https://portal.paddle.example/overview')
        self.assertEqual(sessions.create.call_args.args[0], 'ctm_123')

    def test_paddle_portal_link_redirects_to_dashboard_with_error_when_paddle_fails(self):
        self._create_active_subscription()

        with patch('thunderbird_accounts.subscription.decorators.init_paddle') as init_paddle_mock:
            init_paddle_mock.return_value.customer_portal_sessions.create.side_effect = Exception('Paddle is down')

            with self.assertLogs(level='ERROR'), patch('thunderbird_accounts.subscription.views.sentry_sdk'):
                response = self.client.get(reverse('paddle_portal'), HTTP_ACCEPT='text/html')

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, '/dashboard')

        messages = [str(message) for message in get_messages(response.wsgi_request)]
        self.assertEqual(len(messages), 1)
        self.assertIn('customer portal', messages[0])

    def test_subscription_plan_info_requires_active_subscription(self):
        response = self.client.post(reverse('subscription_plan_info'), HTTP_ACCEPT='application/json')

        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json(), {'success': False, 'error': 'No active subscription found'})

    @patch('thunderbird_accounts.subscription.views._', return_value='Informations sur l’abonnement incomplètes')
    def test_subscription_plan_info_translates_incomplete_subscription_error(self, translate):
        self._create_active_subscription()

        response = self.client.post(reverse('subscription_plan_info'), HTTP_ACCEPT='application/json')

        translate.assert_called_once_with('Subscription information incomplete')
        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.json(), {'success': False, 'error': translate.return_value})

    def test_subscription_plan_info_account_not_found(self):
        plan = Plan.objects.create(name='Test Plan')
        self.user.plan = plan
        self.user.save()
        product = Product.objects.create(
            name='Test Product', product_type=Product.TypeValues.STANDARD, status=Product.StatusValues.ACTIVE
        )
        price = Price.objects.create(
            name='Test Price', amount='1000', currency='USD', price_type=Price.TypeValues.STANDARD, product=product
        )
        subscription = Subscription.objects.create(user=self.user, status=Subscription.StatusValues.ACTIVE)
        SubscriptionItem.objects.create(subscription=subscription, product=product, price=price)

        with patch('thunderbird_accounts.subscription.views.MailClient') as mail_client_mock:
            mail_client_mock.return_value.get_account.side_effect = AccountNotFoundError('test@example.com')

            with self.assertLogs(level='WARNING') as logs:
                response = self.client.post(reverse('subscription_plan_info'), HTTP_ACCEPT='application/json')

        self.assertEqual(response.status_code, 404)
        self.assertEqual(logs.records[-1].levelname, 'WARNING')


@override_flag(settings.WAFFLE_FLAG_SEND_STORAGE, active=True)
@override_settings(TB_PRO_SEND_API_URL='https://send-backend.example.org/', TB_PRO_SEND_API_KEY='test-key')
class SendStorageInfoViewTestCase(TestCase):
    def setUp(self):
        self.client = RequestClient()
        self.plan = Plan.objects.create(name='Test Plan', send_storage_bytes=10_000_000)
        self.user = User.objects.create(
            username=f'test@{settings.PRIMARY_EMAIL_DOMAIN}', oidc_id='sub/1234', plan=self.plan
        )
        Subscription.objects.create(
            paddle_id='sub_1234',
            paddle_customer_id='cus_1234',
            status=Subscription.StatusValues.ACTIVE,
            user=self.user,
        )
        oidc_force_login(self.client, self.user)
        self.url = reverse('subscription_send_storage')

    def _mock_response(self, status_code=200, data=None):
        response = MagicMock()
        response.status_code = status_code
        response.ok = 200 <= status_code < 400
        response.json.return_value = data
        return response

    def test_requires_active_subscription(self):
        Subscription.objects.filter(user=self.user).delete()

        response = self.client.post(self.url, HTTP_ACCEPT='application/json')

        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json(), {'success': False, 'error': 'No active subscription found'})

    @override_flag(settings.WAFFLE_FLAG_SEND_STORAGE, active=False)
    def test_returns_404_when_flag_is_off(self):
        with patch('thunderbird_accounts.subscription.send_client.requests.get') as mock_get:
            response = self.client.post(self.url, HTTP_ACCEPT='application/json')

        self.assertEqual(response.status_code, 404)
        mock_get.assert_not_called()

    def test_returns_send_storage_usage(self):
        with patch(
            'thunderbird_accounts.subscription.send_client.requests.get',
            return_value=self._mock_response(data={'active': 1234, 'limit': 5678}),
        ) as get_mock:
            response = self.client.post(self.url, HTTP_ACCEPT='application/json')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'success': True, 'sendStorage': {'used': 1234, 'total': 5678}})

        # The subject is url-encoded and the integration key is sent as a bearer token
        args, kwargs = get_mock.call_args
        self.assertEqual(args[0], 'https://send-backend.example.org/api/internal/users/sub%2F1234/storage')
        self.assertEqual(kwargs['headers']['Authorization'], 'Bearer test-key')

    def test_user_not_found_on_send_falls_back_to_plan_limit(self):
        with patch(
            'thunderbird_accounts.subscription.send_client.requests.get',
            return_value=self._mock_response(status_code=404),
        ):
            response = self.client.post(self.url, HTTP_ACCEPT='application/json')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'success': True, 'sendStorage': {'used': 0, 'total': 10_000_000}})

    def test_send_error_response(self):
        with patch(
            'thunderbird_accounts.subscription.send_client.requests.get',
            return_value=self._mock_response(status_code=503),
        ):
            response = self.client.post(self.url, HTTP_ACCEPT='application/json')

        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json(), {'success': False, 'error': 'Error getting Send storage usage'})

    def test_send_connection_error(self):
        with patch(
            'thunderbird_accounts.subscription.send_client.requests.get',
            side_effect=requests.ConnectionError('boom'),
        ):
            response = self.client.post(self.url, HTTP_ACCEPT='application/json')

        self.assertEqual(response.status_code, 502)

    def test_send_malformed_response(self):
        with patch(
            'thunderbird_accounts.subscription.send_client.requests.get',
            return_value=self._mock_response(data={'unexpected': True}),
        ):
            response = self.client.post(self.url, HTTP_ACCEPT='application/json')

        self.assertEqual(response.status_code, 502)

    @override_settings(TB_PRO_SEND_API_KEY='')
    def test_send_api_not_configured(self):
        with patch('thunderbird_accounts.subscription.send_client.requests.get') as get_mock:
            response = self.client.post(self.url, HTTP_ACCEPT='application/json')

        self.assertEqual(response.status_code, 503)
        get_mock.assert_not_called()


class SubscriptionPlanInfoTypedAccountTestCase(TestCase):
    @patch('thunderbird_accounts.subscription.views.MailClient')
    def test_returns_typed_account_storage_values(self, mock_mail_client_cls):
        product = Product.objects.create(
            paddle_id='pro_typed',
            name='Typed Product',
            description='Typed plan description',
            product_type=Product.TypeValues.STANDARD,
            status=Product.StatusValues.ACTIVE,
        )
        price = Price.objects.create(
            paddle_id='pri_typed',
            paddle_product_id=product.paddle_id,
            name='Typed Price',
            amount='1200',
            currency='USD',
            price_type=Price.TypeValues.STANDARD,
            billing_cycle_frequency='1',
            billing_cycle_interval=Price.IntervalValues.MONTH,
            product=product,
        )
        plan = Plan.objects.create(
            name='Typed Plan',
            mail_address_count=5,
            mail_domain_count=2,
            mail_storage_bytes=100,
            send_storage_bytes=200,
            product=product,
        )
        user = User.objects.create(
            username=f'typed-plan@{settings.PRIMARY_EMAIL_DOMAIN}',
            oidc_id='typed-plan',
            plan=plan,
        )
        subscription = Subscription.objects.create(user=user, status=Subscription.StatusValues.ACTIVE)
        SubscriptionItem.objects.create(
            quantity=1,
            paddle_price_id=price.paddle_id,
            paddle_product_id=product.paddle_id,
            subscription=subscription,
            price=price,
            product=product,
        )
        mock_mail_client_cls.return_value.get_account.return_value = build_stalwart_account(
            email_address=user.username,
            quota=12_000,
            used_quota=3_000,
        )
        oidc_force_login(self.client, user)

        response = self.client.post(reverse('subscription_plan_info'), HTTP_ACCEPT='application/json')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['subscription']['features']['mailStorage'], 12_000)
        self.assertEqual(response.json()['subscription']['usedQuota'], 3_000)
