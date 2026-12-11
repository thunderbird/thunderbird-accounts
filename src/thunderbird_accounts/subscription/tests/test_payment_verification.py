from unittest.mock import patch

from django.conf import settings
from django.test import TestCase

from thunderbird_accounts.authentication.models import User
from thunderbird_accounts.subscription.models import Plan, Subscription
from thunderbird_accounts.subscription.payment_verification import mark_awaiting_payment_verification


class MarkAwaitingPaymentVerificationTestCase(TestCase):
    def setUp(self):
        self.user = User.objects.create(username=f'test@{settings.PRIMARY_EMAIL_DOMAIN}', oidc_id='1234')

    def assert_awaiting(self, expected):
        self.user.refresh_from_db()
        self.assertEqual(self.user.is_awaiting_payment_verification, expected)

    def test_marks_user_without_plan_or_subscription(self):
        mark_awaiting_payment_verification(self.user)
        self.assert_awaiting(True)

    def test_skips_user_with_plan(self):
        self.user.plan = Plan.objects.create(name='Test Plan')
        self.user.save()
        mark_awaiting_payment_verification(self.user)
        self.assert_awaiting(False)

    def test_skips_user_with_entitled_subscription(self):
        Subscription.objects.create(user=self.user, status=Subscription.StatusValues.ACTIVE)
        mark_awaiting_payment_verification(self.user)
        self.assert_awaiting(False)

    def test_locked_row_is_skipped_without_error(self):
        with patch.object(User.objects, 'select_for_update', return_value=User.objects.none()) as select:
            mark_awaiting_payment_verification(self.user)
        select.assert_called_once_with(skip_locked=True)
        self.assert_awaiting(False)
