"""Central credit system: rates, ledger, holds and concurrency."""
import threading
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.db import connection
from django.db.models import Sum
from django.test import TestCase, TransactionTestCase, override_settings, skipUnlessDBFeature

from .credits import (
    HoldNotActiveError, InsufficientCreditsError, Service, add_credits, final_cost,
    held_credits, hold_credits, max_cost, release_hold, remove_credits, settle_hold,
)
from .models import CreditHold, CreditTransaction

User = get_user_model()
T = CreditTransaction.Type


def _user(credits=0, email='c@example.com'):
    user = User.objects.create_user(email=email, password='x')
    if credits:
        add_credits(user, credits, T.PURCHASE)
    return user


class RateTests(TestCase):
    def test_rates_are_1_2_5(self):
        self.assertEqual([max_cost(s, 10) for s in Service], [10, 20, 50])

    def test_dnc_charges_clean_only(self):
        self.assertEqual(final_cost(Service.DNC, positive=7, negative=3), 7)

    def test_whatsapp_and_airbnb_charge_yes_and_no(self):
        self.assertEqual(final_cost(Service.WHATSAPP, positive=7, negative=3), 20)
        self.assertEqual(final_cost(Service.AIRBNB, positive=7, negative=3), 50)


class BalanceTests(TestCase):
    def assertBalanced(self, user):
        """The invariant: ledger total == available balance + active holds."""
        user.refresh_from_db()
        ledger = user.credit_transactions.aggregate(s=Sum('amount'))['s'] or 0
        self.assertEqual(ledger, user.credits + held_credits(user))

    def test_add_uses_the_database_balance_not_a_stale_one(self):
        user = _user(100)
        stale = User.objects.get(pk=user.pk)
        add_credits(user, 50, T.PURCHASE)
        txn = add_credits(stale, 25, T.ADJUSTMENT, note='bonus')
        self.assertEqual((stale.credits, txn.balance_after, txn.note), (175, 175, 'bonus'))
        self.assertBalanced(user)

    def test_remove_never_goes_below_zero(self):
        user = _user(100)
        with self.assertRaises(InsufficientCreditsError):
            remove_credits(user, 101, T.ADJUSTMENT)
        self.assertEqual(remove_credits(user, 500, T.REFUND, up_to=True).amount, -100)
        self.assertIsNone(remove_credits(user, 500, T.REFUND, up_to=True))
        self.assertBalanced(user)

    def test_hold_then_settle_returns_the_rest(self):
        user = _user(100)
        hold_credits(user, Service.DNC, 80, 'JOB-1')
        self.assertEqual((user.credits, held_credits(user)), (20, 80))
        self.assertBalanced(user)
        settle_hold('JOB-1', 30)
        settle_hold('JOB-1', 30)                       # repeat charges nothing
        user.refresh_from_db()
        self.assertEqual((user.credits, held_credits(user)), (70, 0))
        usage = user.credit_transactions.get(type=T.USAGE)
        self.assertEqual((usage.amount, usage.service, usage.balance_after), (-30, 'dnc', 70))
        self.assertBalanced(user)

    def test_release_returns_everything_once(self):
        user = _user(100)
        hold_credits(user, Service.AIRBNB, 100, 'JOB-1')
        self.assertTrue(release_hold('JOB-1'))
        self.assertFalse(release_hold('JOB-1'))
        self.assertFalse(release_hold('NO-SUCH-JOB'))
        user.refresh_from_db()
        self.assertEqual(user.credits, 100)
        with self.assertRaises(HoldNotActiveError):
            settle_hold('JOB-1', 10)
        with self.assertRaises(HoldNotActiveError):
            hold_credits(user, Service.AIRBNB, 100, 'JOB-1')
        self.assertBalanced(user)

    def test_settled_job_cannot_be_released(self):
        user = _user(100)
        hold_credits(user, Service.DNC, 50, 'JOB-1')
        settle_hold('JOB-1', 50)
        self.assertFalse(release_hold('JOB-1'))
        self.assertBalanced(user)

    def test_same_job_is_held_once(self):
        user = _user(100)
        first = hold_credits(user, Service.DNC, 60, 'JOB-1')
        self.assertEqual(hold_credits(user, Service.DNC, 60, 'JOB-1'), first)
        user.refresh_from_db()
        self.assertEqual(user.credits, 40)

    def test_held_credits_cannot_be_spent_by_another_job(self):
        user = _user(100)
        hold_credits(user, Service.DNC, 60, 'JOB-1')
        with self.assertRaises(InsufficientCreditsError):
            hold_credits(user, Service.DNC, 60, 'JOB-2')
        self.assertEqual(CreditHold.objects.count(), 1)

    def test_cost_is_capped_and_zero_cost_has_no_ledger_entry(self):
        user = _user(100)
        hold_credits(user, Service.DNC, 10, 'JOB-1')
        self.assertEqual(settle_hold('JOB-1', 25).charged, 10)
        hold_credits(user, Service.DNC, 10, 'JOB-2')
        settle_hold('JOB-2', 0)
        self.assertEqual(user.credit_transactions.filter(type=T.USAGE).count(), 1)
        self.assertBalanced(user)

    @override_settings(CREDIT_RATES={'dnc': 3, 'whatsapp': 2, 'airbnb': 5})
    def test_rates_come_from_settings(self):
        self.assertEqual(max_cost(Service.DNC, 10), 30)


@skipUnlessDBFeature('has_select_for_update')
class ConcurrencyTests(TransactionTestCase):
    """Needs a database with row locks (PostgreSQL); skipped on SQLite."""

    def _together(self, *calls):
        barrier, outcomes = threading.Barrier(len(calls)), []

        def run(call):
            try:
                barrier.wait(timeout=10)
                outcomes.append(call())
            except Exception as exc:
                outcomes.append(exc)
            finally:
                connection.close()

        threads = [threading.Thread(target=run, args=(c,)) for c in calls]
        [t.start() for t in threads]
        [t.join(timeout=30) for t in threads]
        self.assertEqual(len(outcomes), len(calls))
        return outcomes

    def test_simultaneous_jobs_cannot_overspend(self):
        user = _user(100)
        out = self._together(*[
            lambda i=i: hold_credits(User.objects.get(pk=user.pk), Service.DNC, 30, f'JOB-{i}')
            for i in range(8)
        ])
        self.assertEqual(sum(isinstance(o, CreditHold) for o in out), 3)
        self.assertEqual(sum(isinstance(o, InsufficientCreditsError) for o in out), 5)
        user.refresh_from_db()
        self.assertEqual((user.credits, held_credits(user)), (10, 90))

    def test_settle_and_release_race_has_one_winner(self):
        user = _user(1000)
        for i in range(10):
            before = User.objects.get(pk=user.pk).credits
            ref = f'JOB-{i}'
            hold_credits(user, Service.DNC, 50, ref)
            self._together(lambda: settle_hold(ref, 20), lambda: release_hold(ref),
                           lambda: settle_hold(ref, 20))
            after = User.objects.get(pk=user.pk).credits
            settled = CreditHold.objects.get(reference=ref).status == CreditHold.Status.SETTLED
            self.assertEqual(before - after, Decimal(20 if settled else 0))
