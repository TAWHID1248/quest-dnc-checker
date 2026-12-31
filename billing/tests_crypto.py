"""Crypto purchases with the NOWPayments API mocked."""
import hashlib
import hmac
import json
from datetime import timedelta
from unittest import mock

import requests
from django.contrib.auth import get_user_model
from django.core import mail
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from . import crypto, nowpayments
from .models import CryptoOrder, CryptoPayment, Invoice, Payment
from .tasks import recheck_crypto_payments

User = get_user_model()
SETTINGS = dict(
    NOWPAYMENTS_API_KEY='k', NOWPAYMENTS_IPN_SECRET='s3cret', NOWPAYMENTS_SANDBOX=False,
    SITE_URL='https://app.example.com', CELERY_TASK_ALWAYS_EAGER=True,
    CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}},
    EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
)


def sign(text, secret='s3cret'):
    return hmac.new(secret.encode(), text.encode(), hashlib.sha512).hexdigest()


def response(data, status=200):
    r = requests.Response()
    r.status_code = status
    r._content = json.dumps(data).encode()
    return r


@override_settings(**SETTINGS)
class SignatureTests(SimpleTestCase):
    def test_sorted_keys_and_exact_numbers(self):
        body = b'{"b":0.0000001,"a":15.0,"c":{"z":"\xc3\xa9/","y":null},"n":5312822613}'
        good = sign('{"a":15.0,"b":0.0000001,"c":{"y":null,"z":"é/"},"n":5312822613}')
        self.assertTrue(nowpayments.verify_signature(body, good))
        self.assertTrue(nowpayments.verify_signature(body, good.upper()))
        self.assertFalse(nowpayments.verify_signature(body.replace(b'15.0', b'16.0'), good))

    def test_both_documented_array_forms(self):
        body = b'{"ids":[7,8],"a":1}'
        self.assertTrue(nowpayments.verify_signature(body, sign('{"a":1,"ids":[7,8]}')))
        self.assertTrue(nowpayments.verify_signature(body, sign('{"a":1,"ids":{"0":7,"1":8}}')))

    def test_rejected(self):
        for body, sig in ((b'{}', ''), (b'{}', 'é'), (b'nope', sign('nope')), (b'{}', sign('{}', 'other'))):
            self.assertFalse(nowpayments.verify_signature(body, sig))
        with override_settings(NOWPAYMENTS_IPN_SECRET=''):
            self.assertFalse(nowpayments.verify_signature(b'{}', sign('{}', '')))


@override_settings(**SETTINGS)
class CryptoTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(email='u@example.com', password='x')
        User.objects.filter(pk=self.user.pk).update(credits=0)
        self.admin = User.objects.create_superuser(email='boss@example.com', password='x')
        self.client.force_login(self.user)
        self.remote = {}                    # payment id → what the API returns
        self.api = mock.patch('requests.request', side_effect=self._api).start()
        self.invoice_mail = mock.patch('billing.services.send_invoice_email_task').start()
        self.addCleanup(mock.patch.stopall)

    def _api(self, method, url, **kwargs):
        if url.endswith('/invoice'):
            return response({'id': '4522', 'invoice_url': 'https://nowpayments.io/payment/?iid=4522'})
        found = self.remote.get(url.rsplit('/', 1)[-1])
        if isinstance(found, Exception):
            raise found
        return response(found) if found else response({}, 404)

    def _order(self, tier='Basic'):
        r = self.client.post(reverse('billing:create_crypto_checkout'), {'tier': tier})
        self.assertRedirects(r, 'https://nowpayments.io/payment/?iid=4522', fetch_redirect_response=False)
        return CryptoOrder.objects.latest('pk')

    def _pay(self, order, status='finished', np_id='111', ipn=None, **changes):
        """NOWPayments changes a payment and calls us."""
        self.remote[np_id] = {
            'payment_id': int(np_id), 'invoice_id': 4522, 'order_id': order.order_id, 'payment_status': status,
            'price_amount': 20, 'price_currency': 'usd', 'pay_amount': 20.1, 'actually_paid': 20.1,
            'pay_currency': 'usdttrc20', **changes,
        }
        return self._ipn({'payment_id': int(np_id), 'payment_status': status, **(ipn or {})}, order)

    def _ipn(self, body, order=None, sig=None):
        text = json.dumps(body, sort_keys=True, separators=(',', ':'))
        with self.captureOnCommitCallbacks(execute=True):
            r = self.client.post(reverse('billing:nowpayments_webhook'), text, content_type='application/json',
                                 HTTP_X_NOWPAYMENTS_SIG=sig or sign(text))
        if order:
            order.refresh_from_db()
        self.user.refresh_from_db()
        return r

    def test_purchase(self):
        order = self._order()
        sent = self.api.call_args.kwargs['json']
        self.assertEqual((sent['price_amount'], sent['price_currency'], sent['order_id']), (20.0, 'usd', order.order_id))
        self.assertEqual(sent['ipn_callback_url'], 'https://app.example.com/billing/webhook/nowpayments/')
        self.assertNotIn(self.user.email, json.dumps(sent))

        self._pay(order, 'waiting', actually_paid=0)
        self.assertEqual(order.status, 'pending')
        self._pay(order, 'confirming')
        self.assertEqual((order.status, self.user.credits), ('confirming', 0))
        self.assertContains(self.client.get(reverse('billing:home')), order.order_id)
        self._pay(order)
        self._pay(order)                                        # repeated callback
        self.assertEqual((order.status, self.user.credits), ('paid', 250_000))
        payment = Payment.objects.get()
        self.assertEqual((payment.provider, payment.amount, payment.provider_ref), ('crypto', 20, order.order_id))
        self.assertEqual(Invoice.objects.get().payment, payment)
        self.assertEqual(mail.outbox, [])
        r = self.client.get(reverse('billing:crypto_return', args=[order.order_id]), follow=True)
        self.assertContains(r, '250,000 credits added')

    def test_callback_body_is_not_trusted(self):
        order = self._order()
        self._pay(order, 'waiting', ipn={'payment_status': 'finished', 'actually_paid': 999})
        self.assertEqual((order.status, self.user.credits), ('pending', 0))

    def test_bad_signature(self):
        self.assertEqual(self._ipn({'payment_id': 111}, sig='0' * 128).status_code, 401)
        self.assertEqual(self.api.call_count, 0)

    def test_api_down_asks_for_a_retry(self):
        self.remote['111'] = requests.ConnectionError()
        self.assertEqual(self._ipn({'payment_id': 111}).status_code, 503)

    def test_payments_that_need_review(self):
        for changes in (
            {'status': 'partially_paid', 'actually_paid': 12},
            {'actually_paid': 12},                              # "finished" but short
            {'actually_paid': None},
            {'price_amount': 1},
            {'price_currency': 'eur'},
            {'ipn': {'parent_payment_id': 99}},                 # repeated deposit
            {'parent_payment_id': 99},
        ):
            with self.subTest(changes):
                mail.outbox.clear()
                order = self._order()
                np_id = str(1000 + order.pk)
                self._pay(order, np_id=np_id, **changes)
                self._pay(order, np_id=np_id, **changes)
                self.assertEqual((order.status, self.user.credits), ('review', 0))
                self.assertEqual([m.to for m in mail.outbox], [['boss@example.com']])
                self.assertIn(order.order_id, mail.outbox[0].body)

    def test_payment_for_another_invoice_or_order_is_ignored(self):
        order = self._order()
        self._pay(order, invoice_id=9)
        self._pay(order, order_id='CRY-NOPE')
        self.assertEqual((order.status, self.user.credits, CryptoPayment.objects.count()), ('pending', 0, 0))

    def test_switching_coin_then_paying(self):
        order = self._order()
        self._pay(order, 'waiting', '111', actually_paid=0)
        self._pay(order, 'finished', '222')
        self._pay(order, 'expired', '111', actually_paid=0)
        self.assertEqual((order.status, self.user.credits), ('paid', 250_000))

    def test_second_full_payment_is_flagged_not_granted(self):
        order = self._order()
        self._pay(order, np_id='111')
        self._pay(order, np_id='222')
        self.assertEqual((order.status, self.user.credits, len(mail.outbox)), ('paid', 250_000, 1))
        self.assertIn('extra money', order.review_reason)

    def test_expired_then_paid_late_is_found_by_the_recheck(self):
        order = self._order()
        self._pay(order, 'expired', actually_paid=0)
        self.assertEqual(order.status, 'failed')
        self.remote['111'].update(payment_status='finished', actually_paid=20.1)
        CryptoPayment.objects.update(checked_at=timezone.now() - timedelta(hours=2))
        recheck_crypto_payments()
        self.user.refresh_from_db()
        self.assertEqual(self.user.credits, 250_000)
        calls = self.api.call_count
        CryptoPayment.objects.update(checked_at=timezone.now() - timedelta(hours=2))
        recheck_crypto_payments()                               # finished: not asked again
        self.assertEqual(self.api.call_count, calls)

    def test_recheck_continues_after_an_error(self):
        a, b = self._order(), self._order()
        self._pay(a, 'waiting', '111')
        self._pay(b, 'waiting', '222')
        self.remote['111'] = requests.Timeout()
        self.remote['222']['payment_status'] = 'finished'
        CryptoPayment.objects.update(checked_at=timezone.now() - timedelta(hours=2))
        recheck_crypto_payments()
        b.refresh_from_db()
        self.assertEqual(b.status, 'paid')

    def _action(self, name, order):
        self.client.force_login(self.admin)
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse('admin:billing_cryptoorder_changelist'),
                             {'action': name, '_selected_action': [order.pk]})
        order.refresh_from_db()
        self.user.refresh_from_db()

    def test_admin_approves_once(self):
        order = self._order()
        self._pay(order, 'partially_paid', actually_paid=19)
        self._action('approve', order)
        self._action('approve', order)
        self.assertEqual((order.status, self.user.credits), ('paid', 250_000))
        self._pay(order, 'finished')                            # the rest arrives later
        self.assertEqual(self.user.credits, 250_000)

    def test_admin_closes(self):
        order = self._order()
        self._action('close', order)
        self.assertEqual(order.status, 'pending')               # only orders in review
        self._pay(order, 'partially_paid', actually_paid=5)
        self._action('close', order)
        self.assertEqual(order.status, 'closed')
        self._pay(order, 'finished')
        self.assertEqual((order.status, self.user.credits), ('review', 0))

    def test_checkout_errors(self):
        url = reverse('billing:create_crypto_checkout')
        self.assertEqual(self.client.post(url, {'tier': 'Starter'}).status_code, 400)
        with mock.patch('requests.request', return_value=response({}, 500)):
            self.assertRedirects(self.client.post(url, {'tier': 'Basic'}), reverse('billing:home'))
        self.assertEqual(CryptoOrder.objects.count(), 0)
        with override_settings(NOWPAYMENTS_API_KEY=''):
            self.assertRedirects(self.client.post(url, {'tier': 'Basic'}), reverse('billing:home'))
            self.assertNotContains(self.client.get(reverse('billing:home')), 'Pay with Crypto')
        self.assertContains(self.client.get(reverse('billing:home')), 'Pay with Crypto')

    def test_orders_are_private(self):
        order = self._order()
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(reverse('billing:crypto_return', args=[order.order_id])).status_code, 404)

    @override_settings(NOWPAYMENTS_SANDBOX=True)
    def test_sandbox_uses_the_sandbox_api(self):
        self._order()
        self.assertTrue(self.api.call_args.args[1].startswith('https://api-sandbox.nowpayments.io/'))
