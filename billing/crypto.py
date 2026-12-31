"""
Crypto purchases through NOWPayments.

One CryptoOrder per click on "Pay with crypto". Its hosted invoice can collect
several payments (the buyer switches coin, sends twice, sends too little), each
stored as a CryptoPayment. Credits are granted once per order, and only for a
payment that is finished, in full, and a perfect match for the order. Anything
else that involves money goes to an admin (Django admin → Crypto orders).
"""

import logging
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from . import nowpayments
from .models import CryptoOrder, CryptoPayment, Payment
from .services import _record_purchase
from .tasks import alert_admins_task

logger = logging.getLogger(__name__)
Status = CryptoOrder.Status

IN_PROGRESS = {'confirming', 'confirmed', 'sending'}
DEAD = {'failed', 'refunded', 'expired'}
MIN_PAID_SHARE = Decimal('0.99')            # allows for rounding, not for underpayment


def start_order(user, tier, *, ipn_url, return_url, cancel_url) -> CryptoOrder:
    """Create an order and its hosted invoice. `return_url` is called with the order id."""
    order = CryptoOrder.objects.create(
        user=user, tier_name=tier['name'], price=tier['price'], credits=tier['credits'],
    )
    try:
        order.invoice_id, order.invoice_url = nowpayments.create_invoice(
            order_id=order.order_id, amount=order.price,
            description=f"CheckDNC {tier['name']} plan, {tier['credits_display']} credits",
            ipn_url=ipn_url, return_url=return_url(order.order_id), cancel_url=cancel_url,
        )
    except nowpayments.NowPaymentsError:
        order.delete()
        raise
    order.save(update_fields=['invoice_id', 'invoice_url', 'updated_at'])
    return order


def refresh_payment(payment_id, parent_payment_id='') -> None:
    """Fetch a payment from NOWPayments and apply it. Raises NowPaymentsError."""
    data = nowpayments.get_payment(str(payment_id))
    if data is None:
        logger.error('NOWPayments payment %s not found', payment_id)
        return
    apply_payment(data, parent_payment_id)


def _decimal(value) -> Decimal:
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return Decimal(0)
    return number if number.is_finite() else Decimal(0)


def _problem(order, payment, data) -> str:
    """Why a finished payment must not be granted automatically ('' if it is fine)."""
    if payment.parent_payment_id:
        return 'it is a repeated or wrong-coin deposit'
    if str(data.get('price_currency') or '').lower() != 'usd' or _decimal(data.get('price_amount')) != order.price:
        return f"its price is {data.get('price_amount')} {data.get('price_currency')}, not ${order.price}"
    if payment.pay_amount <= 0 or payment.actually_paid < payment.pay_amount * MIN_PAID_SHARE:
        return 'it was not paid in full'
    return ''


def apply_payment(data: dict, parent_payment_id='') -> None:
    """
    Record a payment fetched from the API and update its order.

    Safe to repeat and to run concurrently: the order row is locked, and
    Payment.crypto_order_id is unique.
    """
    np_id = str(data.get('payment_id') or '')
    status = str(data.get('payment_status') or '').lower()
    with transaction.atomic():
        order = CryptoOrder.objects.select_for_update().filter(order_id=str(data.get('order_id') or '')).first()
        if not np_id or order is None or str(data.get('invoice_id') or '') != order.invoice_id:
            logger.error('NOWPayments payment %s matches no order (order %r, invoice %r)',
                         np_id, data.get('order_id'), data.get('invoice_id'))
            return
        payment = CryptoPayment.objects.filter(np_payment_id=np_id).first()
        if payment is None:
            payment = CryptoPayment(np_payment_id=np_id, order=order)
        elif payment.order_id != order.pk:
            logger.error('NOWPayments payment %s changed order; ignored', np_id)
            return
        before = payment.status
        payment.status = status
        payment.pay_currency = str(data.get('pay_currency') or '')[:32]
        payment.pay_amount = _decimal(data.get('pay_amount'))
        payment.actually_paid = _decimal(data.get('actually_paid'))
        parent = data.get('parent_payment_id') or parent_payment_id
        if parent:
            payment.parent_payment_id = str(parent)[:32]
        payment.checked_at = timezone.now()
        payment.save()
        if status == before:
            return                          # a repeated callback or a re-check: nothing new

        if status == 'finished':
            problem = _problem(order, payment, data)
            if order.status == Status.PAID:
                problem = 'the order was already paid, so this is extra money'
            elif order.status == Status.CLOSED:
                problem = 'an admin had already closed the order'
            if problem:
                _needs_review(order, payment, problem)
            else:
                grant(order)
        elif status == 'partially_paid':
            _needs_review(order, payment, 'it was not paid in full')
        elif status == 'refunded':
            _needs_review(order, payment, 'it was refunded')
        elif status in IN_PROGRESS and order.status in (Status.PENDING, Status.FAILED):
            _set_status(order, Status.CONFIRMING)
        elif status in DEAD and order.status in (Status.PENDING, Status.CONFIRMING):
            if not order.payments.exclude(status__in=DEAD).exists():
                _set_status(order, Status.FAILED)


def _set_status(order, status) -> None:
    order.status = status
    order.save(update_fields=['status', 'review_reason', 'updated_at'])


def _needs_review(order, payment, reason) -> None:
    text = f'Payment {payment.np_payment_id}: {reason}.'
    order.review_reason = f'{order.review_reason}\n{text}'.strip()
    # A paid order stays paid: its credits are already granted.
    _set_status(order, order.status if order.status == Status.PAID else Status.REVIEW)
    body = (
        f'Order {order.order_id}, {order.user.email}, {order.tier_name} ${order.price}.\n{text}\n'
        f'Paid {payment.actually_paid.normalize():f} of {payment.pay_amount.normalize():f} '
        f'{payment.pay_currency.upper()}.\n\n'
        f'No credits were added for this payment. Review it: '
        f'{settings.SITE_URL}/admin/billing/cryptoorder/{order.pk}/change/'
    )
    transaction.on_commit(lambda: alert_admins_task.delay(
        f'crypto_{payment.np_payment_id}_{payment.status}', 'A crypto payment needs review', body,
    ))


def grant(order) -> Payment | None:
    """Give the package credits for an order, once. The caller holds the order lock."""
    payment = _record_purchase(
        user=order.user, amount=order.price, credits=order.credits, tier_name=order.tier_name,
        provider=Payment.Provider.CRYPTO,
        idempotency_field='crypto_order_id', idempotency_value=order.order_id,
    )
    if payment:
        _set_status(order, Status.PAID)
    return payment
