from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from billing.models import CreditTransaction
from scrubber.models import ScrubJob
from verifier.models import VerifyJob

from .dashboard import daily_checks, job_rows, summary


@override_settings(STATICFILES_STORAGE='django.contrib.staticfiles.storage.StaticFilesStorage')
class DashboardTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(email='a@example.com', password='x')
        self.other = User.objects.create_user(email='b@example.com', password='x')
        self.client.force_login(self.user)

    def scrub(self, user=None, days_ago=0, **fields):
        fields = {'filename': 'dnc.csv', 'total': 100, 'clean': 60, 'dnc': 30, 'unverified': 10,
                  'status': 'completed', 'result_file': 'r.csv', **fields}
        job = ScrubJob.objects.create(user=user or self.user, **fields)
        ScrubJob.objects.filter(pk=job.pk).update(created_at=timezone.now() - timedelta(days=days_ago))
        return job

    def verify(self, service='airbnb', **fields):
        return VerifyJob.objects.create(user=self.user, service=service, filename=f'{service}.csv', file='f.csv',
                                        **{'total': 50, 'registered': 20, 'status': 'completed', **fields})

    def test_new_account(self):
        page = self.client.get(reverse('dashboard'))
        self.assertContains(page, 'No jobs yet')
        self.assertContains(page, 'after your first job')
        self.assertNotContains(page, 'dashboard.js')
        self.assertIsNone(summary(self.user)['clean_rate'])

    def test_figures(self):
        self.scrub()
        self.verify()
        self.scrub(status='failed', total=999, clean=0)
        self.scrub(user=self.other)
        for amount, kind in ((-60, 'usage'), (1000, 'purchase')):
            CreditTransaction.objects.create(user=self.user, amount=Decimal(amount), type=kind)
        self.assertEqual(summary(self.user), {
            'numbers_checked': 150, 'clean_rate': 66.7, 'credits_used_month': 60,
        })
        self.assertContains(self.client.get(reverse('dashboard')), 'dashboard.js')

    def test_daily_checks(self):
        self.scrub()
        self.scrub(days_ago=29)
        self.scrub(days_ago=31)
        self.verify('whatsapp')
        data = daily_checks(self.user)
        totals = {s['key']: s['total'] for s in data['services']}
        self.assertEqual(totals, {'dnc': 200, 'whatsapp': 50, 'airbnb': 0})
        dnc = data['services'][0]['values']
        self.assertEqual((len(data['days']), len(dnc), dnc[0], dnc[-1]), (30, 30, 100, 100))

    def test_history_merges_services(self):
        old = self.scrub(days_ago=2)
        new = self.verify()
        self.scrub(user=self.other)
        rows = list(job_rows(self.user))
        self.assertEqual([(r['job_id'], r['svc'], r['positive'], r['filename']) for r in rows],
                         [(new.job_id, 'airbnb', 20, 'airbnb.csv'), (old.job_id, 'dnc', 60, 'dnc.csv')])

    def test_history_page(self):
        dnc, air = self.scrub(), self.verify()
        url = reverse('job_history')
        page = self.client.get(url)
        self.assertContains(page, reverse('scrubber:download_result', args=[dnc.job_id]))
        self.assertContains(page, air.job_id)
        self.assertNotContains(page, reverse('verifier:download', args=[air.job_id]))   # no result file
        self.assertNotContains(self.client.get(url, {'service': 'airbnb'}), dnc.job_id)
        self.assertContains(self.client.get(url, {'service': 'nonsense', 'page': 'x'}), dnc.job_id)
        self.client.logout()
        self.assertEqual(self.client.get(url).status_code, 302)
