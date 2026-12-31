import logging
from datetime import timedelta

from celery import shared_task
from django.utils import timezone

from quest_dnc.alerts import alert_admins

from .emails import send_credit_invoice_email
from .models import CryptoPayment, Invoice

logger = logging.getLogger(__name__)


@shared_task(ignore_result=True)
def send_invoice_email_task(invoice_id):
    """Send the invoice email from the worker, where SMTP is configured."""
    try:
        invoice = Invoice.objects.select_related('user').get(pk=invoice_id)
    except Invoice.DoesNotExist:
        logger.warning("Invoice %s no longer exists; skipping email", invoice_id)
        return

    sent = send_credit_invoice_email(invoice)
    if sent != invoice.email_sent:
        invoice.email_sent = sent
        invoice.save(update_fields=['email_sent'])


@shared_task(ignore_result=True)
def alert_admins_task(key, subject, body):
    alert_admins(key, subject, body)


@shared_task(ignore_result=True, soft_time_limit=540, time_limit=580)
def recheck_crypto_payments():
    """
    Ask NOWPayments about unfinished payments (beat, every 10 minutes).

    Covers missed callbacks, and money sent after a payment expired, for which
    NOWPayments sends no callback at all.
    """
    from .crypto import refresh_payment     # crypto imports this module
    from .nowpayments import NowPaymentsError, nowpayments_enabled

    if not nowpayments_enabled():
        return
    now = timezone.now()
    due = (
        CryptoPayment.objects
        .exclude(status__in=('finished', 'failed', 'refunded'))
        .filter(created_at__gte=now - timedelta(days=14), checked_at__lte=now - timedelta(minutes=9))
        .order_by('checked_at').values_list('np_payment_id', flat=True)[:50]
    )
    for np_id in list(due):
        try:
            refresh_payment(np_id)
        except NowPaymentsError as exc:
            logger.warning('Crypto payment %s could not be re-checked: %s', np_id, exc)
        except Exception:
            logger.exception('Crypto payment %s could not be re-checked', np_id)
