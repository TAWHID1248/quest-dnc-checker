"""
Central credit system — the only place that changes `user.credits`.

Every service (DNC, WhatsApp, Airbnb) spends from the same balance, and every
purchase, grant, refund and charge goes through this module so the balance and
the CreditTransaction ledger always move together under a row lock.

Adding / removing credits
    add_credits(user, amount, type, ...)      purchase, bonus, admin grant
    remove_credits(user, amount, type, ...)   admin removal, refund claw-back

Spending on a job
    hold_credits(...)     when the job starts: reserve the most it can cost
    settle_hold(...)      when it finishes: charge the real cost, return the rest
    release_hold(...)     when it fails or is cancelled: return everything

`user.credits` is the *available* balance, so credits on hold are already
subtracted from it. A hold is not a ledger entry; only the final charge is.
That gives:  sum(ledger) == user.credits + active holds.

All hold functions are safe to repeat: a job (identified by `reference`) has at
most one hold, and it can be settled or released once.

Lock order is always user row first, then the hold row.
"""

import logging
from decimal import Decimal

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import models, transaction
from django.db.models import Sum
from django.utils import timezone

from .models import CreditHold, CreditTransaction

logger = logging.getLogger(__name__)


class Service(models.TextChoices):
    DNC = 'dnc', 'DNC'
    WHATSAPP = 'whatsapp', 'WhatsApp'
    AIRBNB = 'airbnb', 'Airbnb'


# Services that charge only for positive results (DNC: clean numbers).
# Every other service charges for each number that got an answer, yes or no.
POSITIVE_ONLY = {Service.DNC}


class InsufficientCreditsError(Exception):
    """The balance does not cover the requested amount; the message is user-facing."""


class HoldNotActiveError(Exception):
    """The hold was already released (e.g. the job was cancelled meanwhile)."""


# ── Rates ────────────────────────────────────────────────────────────────────

def credit_rate(service) -> int:
    """Credits per number for a service (CREDIT_RATES setting)."""
    return settings.CREDIT_RATES[Service(service).value]


def max_cost(service, count: int) -> int:
    """The most a job of `count` numbers can cost — the amount to put on hold."""
    return count * credit_rate(service)


def final_cost(service, *, positive: int, negative: int = 0) -> int:
    """
    What a finished job costs.

    positive / negative are the numbers with a confirmed answer: clean / DNC,
    or registered / not registered. Numbers that could not be checked must not
    be passed in; they are never charged.
    """
    billable = positive if Service(service) in POSITIVE_ONLY else positive + negative
    return billable * credit_rate(service)


# ── Balance changes ──────────────────────────────────────────────────────────

def _lock_user(user_id):
    return get_user_model().objects.select_for_update().get(pk=user_id)


def _sync(user, locked) -> None:
    """Show the new balance on the caller's instance without another query."""
    if user is not locked and hasattr(user, 'credits'):
        user.credits = locked.credits


def _write_ledger(locked, amount, type, **fields) -> CreditTransaction:
    return CreditTransaction.objects.create(
        user=locked, type=type, amount=amount, balance_after=locked.credits, **fields,
    )


def add_credits(user, amount, type, *, price=0, note='') -> CreditTransaction:
    """Add credits to the balance and record why."""
    amount = Decimal(amount)
    if amount <= 0:
        raise ValueError('amount must be positive')
    with transaction.atomic():
        locked = _lock_user(user.pk)
        locked.credits += amount
        locked.save(update_fields=['credits'])
        txn = _write_ledger(locked, amount, type, price=price, note=note)
    _sync(user, locked)
    return txn


def remove_credits(user, amount, type, *, note='', up_to=False) -> CreditTransaction | None:
    """
    Take credits off the balance; never below zero.

    With up_to=True, removes as much as is available instead of raising, and
    returns None when there was nothing to remove.
    """
    amount = Decimal(amount)
    if amount <= 0:
        raise ValueError('amount must be positive')
    with transaction.atomic():
        locked = _lock_user(user.pk)
        if up_to:
            amount = min(amount, max(locked.credits, Decimal(0)))
            if not amount:
                return None
        elif locked.credits < amount:
            raise InsufficientCreditsError(
                f'Cannot remove {amount:,.0f} credits; only {locked.credits:,.0f} are available.'
            )
        locked.credits -= amount
        locked.save(update_fields=['credits'])
        txn = _write_ledger(locked, -amount, type, note=note)
    _sync(user, locked)
    return txn


# ── Holds ────────────────────────────────────────────────────────────────────

def hold_credits(user, service, amount, reference, *, scrub_job=None) -> CreditHold:
    """
    Reserve `amount` credits for the job `reference`.

    Returns the job's existing hold if it already has one (a resumed or
    redelivered job). Raises InsufficientCreditsError when the balance is short
    and HoldNotActiveError when the job was already charged or refunded.
    """
    amount = Decimal(amount)
    if amount <= 0:
        raise ValueError('amount must be positive')
    with transaction.atomic():
        locked = _lock_user(user.pk)
        hold = CreditHold.objects.select_for_update().filter(reference=reference).first()
        if hold:
            if hold.status != CreditHold.Status.ACTIVE:
                raise HoldNotActiveError(f'{reference} is already {hold.status}')
            _sync(user, locked)
            return hold
        if locked.credits < amount:
            raise InsufficientCreditsError(
                f'This job needs up to {amount:,.0f} credits and your available balance is '
                f'{locked.credits:,.0f}. Please top up and re-submit.'
            )
        locked.credits -= amount
        locked.save(update_fields=['credits'])
        hold = CreditHold.objects.create(
            user=locked, service=Service(service), amount=amount,
            reference=reference, scrub_job=scrub_job,
        )
    _sync(user, locked)
    logger.info('Held %s credits of user %s for %s', amount, user.pk, reference)
    return hold


def _lock_hold(reference):
    """Lock (user, hold) in the standard order; (None, None) if there is no hold."""
    user_id = CreditHold.objects.filter(reference=reference).values_list('user_id', flat=True).first()
    if user_id is None:
        return None, None
    locked = _lock_user(user_id)
    return locked, CreditHold.objects.select_for_update().get(reference=reference)


def settle_hold(reference, cost) -> CreditHold:
    """
    Charge `cost` for a finished job and return the rest of its hold.

    Never charges more than was held, and settling twice charges once. Raises HoldNotActiveError if the hold was
    released, in which case the results must not be delivered.
    """
    cost = Decimal(cost)
    if cost < 0:
        raise ValueError('cost cannot be negative')
    with transaction.atomic():
        locked, hold = _lock_hold(reference)
        if hold is None or hold.status == CreditHold.Status.RELEASED:
            raise HoldNotActiveError(f'{reference} has no active credit hold')
        if hold.status == CreditHold.Status.SETTLED:
            return hold
        cost = min(cost, hold.amount)       # e.g. a rate raised while the job was paused
        unused = hold.amount - cost
        if unused:
            locked.credits += unused
            locked.save(update_fields=['credits'])
        hold.status = CreditHold.Status.SETTLED
        hold.charged = cost
        hold.closed_at = timezone.now()
        hold.save(update_fields=['status', 'charged', 'closed_at'])
        if cost:
            _write_ledger(
                locked, -cost, CreditTransaction.Type.USAGE,
                service=hold.service, scrub_job_id=hold.scrub_job_id, note=f'Job {reference}',
            )
    logger.info('Charged %s of %s held credits for %s', cost, hold.amount, reference)
    return hold


def release_hold(reference) -> bool:
    """Return a job's held credits. True if anything was returned; safe to repeat."""
    with transaction.atomic():
        locked, hold = _lock_hold(reference)
        if hold is None or hold.status != CreditHold.Status.ACTIVE:
            return False
        locked.credits += hold.amount
        locked.save(update_fields=['credits'])
        hold.status = CreditHold.Status.RELEASED
        hold.closed_at = timezone.now()
        hold.save(update_fields=['status', 'closed_at'])
    logger.info('Released %s held credits for %s', hold.amount, reference)
    return True


def held_credits(user) -> Decimal:
    """Credits currently reserved by the user's unfinished jobs."""
    return CreditHold.objects.filter(
        user=user, status=CreditHold.Status.ACTIVE,
    ).aggregate(s=Sum('amount'))['s'] or Decimal(0)
