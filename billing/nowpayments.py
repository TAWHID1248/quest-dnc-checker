"""
NOWPayments API client (https://documenter.getpostman.com/view/7907941/2s93JusNJt).

  * creating a hosted invoice, where the buyer picks a coin and pays
  * verifying callback (IPN) signatures
  * fetching a payment, the authoritative record
"""

import hashlib
import hmac
import json

import requests
from django.conf import settings

LIVE_API = 'https://api.nowpayments.io/v1'
SANDBOX_API = 'https://api-sandbox.nowpayments.io/v1'
TIMEOUT = 20


class NowPaymentsError(Exception):
    """NOWPayments could not be reached or refused the request."""


def nowpayments_enabled() -> bool:
    return bool(settings.NOWPAYMENTS_API_KEY and settings.NOWPAYMENTS_IPN_SECRET)


def _call(method, path, **kwargs):
    base = SANDBOX_API if settings.NOWPAYMENTS_SANDBOX else LIVE_API
    try:
        resp = requests.request(method, base + path, timeout=TIMEOUT,
                                headers={'x-api-key': settings.NOWPAYMENTS_API_KEY}, **kwargs)
    except requests.RequestException as exc:
        raise NowPaymentsError(f'{path}: {type(exc).__name__}') from exc
    if resp.status_code == 404:
        return None
    if not resp.ok:
        raise NowPaymentsError(f'{path}: HTTP {resp.status_code} {resp.text[:200]}')
    try:
        data = resp.json()
    except ValueError as exc:
        raise NowPaymentsError(f'{path}: response is not JSON') from exc
    if not isinstance(data, dict):
        raise NowPaymentsError(f'{path}: unexpected response')
    return data


def create_invoice(*, order_id, amount, description, ipn_url, return_url, cancel_url) -> tuple[str, str]:
    """Create a hosted invoice priced in USD: (invoice id, URL to send the buyer to)."""
    data = _call('POST', '/invoice', json={
        'price_amount': float(amount),
        'price_currency': 'usd',
        'order_id': order_id,
        'order_description': description,
        'ipn_callback_url': ipn_url,
        'success_url': return_url,
        'partially_paid_url': return_url,
        'cancel_url': cancel_url,
    }) or {}
    invoice_id, url = str(data.get('id') or ''), str(data.get('invoice_url') or '')
    if not invoice_id or not url.startswith('https://'):
        raise NowPaymentsError('/invoice: response has no id or link')
    return invoice_id, url


def get_payment(payment_id: str) -> dict | None:
    """A payment as NOWPayments has it now, or None if it does not exist."""
    if not payment_id.isdigit():
        return None
    return _call('GET', f'/payment/{payment_id}')


# ── Callback signature ───────────────────────────────────────────────────────

class _Number(str):
    """A JSON number kept exactly as it was sent (0.0000001 vs 1e-07 changes the signature)."""


def _canonical(value, arrays_as_objects) -> str:
    """JSON.stringify of `value` with sorted keys, as NOWPayments signs it."""
    if isinstance(value, _Number):
        return str(value)
    if isinstance(value, list) and arrays_as_objects:
        return '{' + ','.join(f'"{i}":{_canonical(v, True)}' for i, v in enumerate(value)) + '}'
    if isinstance(value, list):
        return '[' + ','.join(_canonical(v, False) for v in value) + ']'
    if isinstance(value, dict):
        return '{' + ','.join(
            f'{json.dumps(k, ensure_ascii=False)}:{_canonical(value[k], arrays_as_objects)}' for k in sorted(value)
        ) + '}'
    return json.dumps(value, ensure_ascii=False)


def verify_signature(payload: bytes, signature: str) -> bool:
    """
    Check `x-nowpayments-sig`: HMAC-SHA512 of the body with its keys sorted.

    Their Node.js sample turns arrays into objects while sorting and their PHP
    and Python samples do not, so both forms are accepted. Either one needs the secret.
    """
    secret = settings.NOWPAYMENTS_IPN_SECRET
    if not secret or not signature:
        return False
    try:
        data = json.loads(payload, parse_float=_Number, parse_int=_Number)
        forms = [_canonical(data, flag).encode() for flag in (False, True)]
    except (ValueError, RecursionError):
        return False
    received = signature.strip().lower().encode()
    return any(
        hmac.compare_digest(hmac.new(secret.encode(), form, hashlib.sha512).hexdigest().encode(), received)
        for form in forms
    )
