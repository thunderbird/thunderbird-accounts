from django.db import transaction as dj_transaction

from thunderbird_accounts.authentication.models import User


def mark_awaiting_payment_verification(user: User):
    with dj_transaction.atomic():
        locked_user = User.objects.select_for_update(skip_locked=True).filter(pk=user.uuid).first()
        if locked_user and not locked_user.plan and not locked_user.has_active_subscription:
            locked_user.is_awaiting_payment_verification = True
            locked_user.save()
