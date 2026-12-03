from paddle_billing.Notifications.Entities.Shared.PaymentMethodType import PaymentMethodType

POPUP_PAYMENT_METHOD_TYPES = frozenset(
    {
        PaymentMethodType.Paypal.value,
        PaymentMethodType.Alipay.value,
        PaymentMethodType.Bancontact.value,
        PaymentMethodType.Blik.value,
        PaymentMethodType.Ideal.value,
        PaymentMethodType.MbWay.value,
        PaymentMethodType.KoreaLocal.value,
        PaymentMethodType.SouthKoreaLocalCard.value,
        PaymentMethodType.KakaoPay.value,
        PaymentMethodType.NaverPay.value,
        PaymentMethodType.SamsungPay.value,
        PaymentMethodType.Payco.value,
        PaymentMethodType.Pix.value,
        PaymentMethodType.Upi.value,
    }
)


def is_popup_payment_type(payment_type: object) -> bool:
    """Paddle.js sends kebab-case types (``south-korea-local-card``) except in ``checkout.completed``."""
    if not isinstance(payment_type, str):
        return False
    return payment_type.replace('-', '_') in POPUP_PAYMENT_METHOD_TYPES
