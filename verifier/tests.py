"""Verification jobs with CheckNumber.ai mocked in the format it really returns."""
import csv
import io
import tempfile
import zipfile
from datetime import timedelta
from decimal import Decimal
from unittest import mock

import requests
from django.contrib.auth import get_user_model
from django.core import mail
from django.core.cache import cache
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from billing.credits import held_credits
from scrubber.phone import normalize_e164

from . import checknumber, tasks
from .models import VerifyJob

User = get_user_model()
CSV = b'name,phone\nAnn,(202) 555-0100\nBob,+44 20 7183 8750\nCat,2025550101\nDup,1-202-555-0100\nBad,123\n'


def _zip(rows):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as z:
        z.writestr('t1/activated.txt', '12025550100\n')
        z.writestr('t1/all.csv', 'number,activated\n' + ''.join(f'{n},{a}\n' for n, a in rows))
    return buf.getvalue()


def _response(data=None, status=200, content=b''):
    r = requests.Response()
    r.status_code = status
    if data is None:
        r._content = content
    else:
        import json
        r._content = json.dumps(data).encode()
    return r


class PhoneTests(SimpleTestCase):
    def test_e164(self):
        for raw, expected in {
            '(202) 555-0100': '+12025550100', '1 202 555 0100': '+12025550100', '+1 202-555-0100': '+12025550100',
            '+44 20 7183 8750': '+442071838750', '442071838750': None, '+1 102 555 0100': None,
            '+123': None, '2026-12-24 10:00:00': None,
        }.items():
            self.assertEqual(normalize_e164(raw), expected, raw)


class ClientTests(SimpleTestCase):
    def test_result_zip(self):
        got = checknumber.parse_results(_zip([('12025550100', 'yes'), ('442071838750', 'no'), ('5', 'error')]))
        self.assertEqual(got, {'12025550100': True, '442071838750': False})

    def test_unknown_format_is_an_error(self):
        for bad in (b'not a zip', _zip([])[:20]):
            with self.assertRaises(checknumber.CheckNumberError):
                checknumber.parse_results(bad)

    def test_key_is_not_sent_to_the_result_link(self):
        with mock.patch('requests.get', return_value=_response(content=_zip([('1', 'yes')]))) as get:
            checknumber.fetch_results('https://storage.example/x.zip')
        self.assertNotIn('headers', get.call_args.kwargs)
        with self.assertRaises(checknumber.CheckNumberError):
            checknumber.fetch_results('http://169.254.169.254/')


@override_settings(
    MEDIA_ROOT=tempfile.mkdtemp(), CHECKNUMBER_API_KEY='k', CHECKNUMBER_LOW_BALANCE=5,
    DEFAULT_FILE_STORAGE='django.core.files.storage.FileSystemStorage',
    VERIFY_MIN_NUMBERS={'whatsapp': 2, 'airbnb': 2},
    CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}},
    EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
)
class JobTests(TestCase):
    """CSV holds 3 unique valid numbers: WhatsApp holds 6 credits, Airbnb 15."""

    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(email='u@example.com', password='x', credits=100)
        self.admin = User.objects.create_user(email='boss@example.com', password='x', role='admin')
        self.client.force_login(self.user)
        self.api = mock.patch('requests.request', side_effect=self._api).start()
        self.download = mock.patch('requests.get').start()
        self.addCleanup(mock.patch.stopall)
        self.submit_reply = _response({'task_id': 't1', 'status': 'pending',
                                       'estimated_amount': {'amount': '0.006', 'currency': 'USD'}}, 202)
        self.task = {'task_id': 't1', 'status': 'processing', 'success': 1, 'failure': 0}

    def _api(self, method, url, **kwargs):
        if url.endswith('/tasks'):
            if isinstance(self.submit_reply, Exception):
                raise self.submit_reply
            return self.submit_reply
        return self.task if isinstance(self.task, requests.Response) else _response(self.task)

    def _submissions(self):
        return [c for c in self.api.call_args_list if c.args[1].endswith('/tasks')]

    def _job(self, service='whatsapp', payload=CSV, name='leads.csv', start=True):
        job = VerifyJob(user=self.user, service=service, filename=name)
        job.file.save(name, ContentFile(payload), save=True)
        if start:
            tasks.start_job(job.pk)
            job.refresh_from_db()
        return job

    def _poll(self, job):
        VerifyJob.objects.filter(pk=job.pk).update(next_poll_at=timezone.now())
        tasks.poll_job(job.pk)
        job.refresh_from_db()

    def _export(self, rows):
        self.task = {'task_id': 't1', 'status': 'exported', 'success': 3, 'failure': 0,
                     'result_url': 'https://s3.example/r.zip', 'actual_amount': {'amount': '0.0061'}}
        self.download.return_value = _response(content=_zip(rows))

    def assertCredits(self, available, held=0):
        self.user.refresh_from_db()
        self.assertEqual((self.user.credits, held_credits(self.user)), (available, held))

    def test_whatsapp_end_to_end(self):
        job = self._job()
        call = self._submissions()[0].kwargs
        self.assertEqual(call['data'], {'task_type': 'ws'})
        self.assertEqual(call['files']['file'][1], b'+12025550100\n+442071838750\n+12025550101')
        self.assertCredits(94, held=6)

        self._poll(job)
        self.assertEqual((job.status, job.processed_count), ('processing', 1))

        self._export([('12025550100', 'yes'), ('442071838750', 'no'), ('12025550101', 'yes')])
        self._poll(job)
        self.assertEqual((job.status, job.registered, job.not_registered, job.unverified), ('completed', 2, 1, 0))
        self.assertEqual(job.provider_cost, Decimal('0.0061'))
        self.assertCredits(94)                                  # yes and no are both charged
        rows = list(csv.reader(io.StringIO(job.result_file.read().decode('utf-8-sig'))))
        self.assertEqual(rows, [['name', 'phone', 'whatsapp'], ['Ann', '(202) 555-0100', 'yes'],
                                ['Cat', '2025550101', 'yes'], ['Bob', '+44 20 7183 8750', 'no']])
        self.assertIn('Credits used:       6', mail.outbox[0].body)
        self._poll(job)                                         # finished: nothing more happens
        self.assertEqual(self.user.credit_transactions.count(), 1)
        self.assertContains(self.client.get('/accounts/profile/?tab=history'), f'WHATSAPP check · Job {job.job_id}')
        self.assertEqual(self.client.get(f'/verify/jobs/{job.job_id}/download/').status_code, 200)

    def test_airbnb_rate_and_free_unverified(self):
        job = self._job('airbnb')
        self.assertCredits(85, held=15)
        self._export([('12025550100', 'yes'), ('442071838750', 'no')])
        self._poll(job)
        self.assertEqual(job.unverified, 1)
        self.assertCredits(90)

    def test_too_few_numbers_never_reaches_the_provider(self):
        job = self._job(payload=b'2025550100\n')
        self.assertEqual(job.status, 'failed')
        self.assertIn('at least 2', job.error_message)
        self.assertEqual(self._submissions(), [])
        self.assertCredits(100)

    def test_not_enough_credits_never_reaches_the_provider(self):
        User.objects.filter(pk=self.user.pk).update(credits=5)
        self.assertEqual(self._job().status, 'failed')
        self.assertEqual(self._submissions(), [])
        self.assertCredits(5)

    def test_provider_out_of_balance_refunds_and_alerts_once(self):
        self.submit_reply = _response({'error': 'insufficient'}, 402)
        job = self._job()
        self._job()
        self.assertEqual((job.status, job.error_message), ('failed', tasks.UNAVAILABLE))
        self.assertCredits(100)
        self.assertEqual([m.to for m in mail.outbox], [['boss@example.com']])

    def test_unknown_submission_is_not_repeated(self):
        self.submit_reply = requests.Timeout()
        job = self._job()
        tasks.start_job(job.pk)
        self.assertEqual((job.status, len(self._submissions())), ('failed', 1))
        self.assertCredits(100)

    def test_redelivered_start_submits_once(self):
        job = self._job()
        tasks.start_job(job.pk)
        self.assertEqual(len(self._submissions()), 1)
        self.assertCredits(94, held=6)

    def test_provider_outage_while_polling_keeps_waiting(self):
        job = self._job()
        for reply in (_response({}, 500), _response({}, 401), _response(content=b'<html>')):
            self.task = reply
            self._poll(job)
            self.assertEqual(job.status, 'processing')
            self.assertLess(job.next_poll_at, timezone.now() + timedelta(minutes=1))
        self.assertCredits(94, held=6)

    def test_failed_or_expired_task_refunds(self):
        for task in ({'task_id': 't1', 'status': 'failed'}, _response({'error': 'task_expired'}, 410)):
            job = self._job()
            self.task = task
            self._poll(job)
            self.assertEqual(job.status, 'failed')
        self.assertCredits(100)

    def test_answers_for_other_numbers_refund(self):
        job = self._job()
        self._export([('999', 'yes')])
        self._poll(job)
        self.assertEqual(job.status, 'failed')
        self.assertCredits(100)

    def test_leased_job_is_not_polled_twice(self):
        job = self._job()
        tasks.poll_job(job.pk)                                  # not due yet
        self.assertEqual(len(self.api.call_args_list), 1)

    def test_sweep_polls_due_jobs_and_fails_stuck_ones(self):
        due, lost, old = self._job(), self._job(), self._job(start=False)
        past = timezone.now() - timedelta(hours=7)
        VerifyJob.objects.filter(pk=due.pk).update(next_poll_at=past)
        VerifyJob.objects.filter(pk=lost.pk).update(provider_task_id='', next_poll_at=None, submitted_at=past)
        VerifyJob.objects.filter(pk=old.pk).update(created_at=past)
        with mock.patch('verifier.tasks.poll_job.delay') as delay:
            tasks.poll_open_jobs()
        delay.assert_called_once_with(due.pk)
        self.assertEqual(set(VerifyJob.objects.filter(status='failed')), {lost, old})
        self.assertCredits(94, held=6)

    def test_job_older_than_the_limit_is_refunded(self):
        job = self._job()
        VerifyJob.objects.filter(pk=job.pk).update(submitted_at=timezone.now() - timedelta(hours=49))
        self._poll(job)
        self.assertEqual(job.status, 'failed')
        self.assertCredits(100)

    def test_low_balance_alert(self):
        with mock.patch('verifier.checknumber.balance', side_effect=[Decimal('5.82'), Decimal('4.9'), Decimal('4')]):
            for _ in range(3):
                tasks.check_balance()
        self.assertEqual([m.subject for m in mail.outbox], ['[CheckDNC] CheckNumber.ai balance is low: $4.9'])

    def test_upload_and_cancel_before_start(self):
        with mock.patch('verifier.tasks.start_job.delay') as delay:
            r = self.client.post('/verify/whatsapp/', {'file': SimpleUploadedFile('a.csv', CSV)})
        self.assertTrue(r.json()['ok'])
        self.assertTrue(delay.called)
        url = f"/verify/jobs/{r.json()['job']['job_id']}/cancel/"
        self.assertTrue(self.client.post(url).json()['ok'])
        tasks.start_job(delay.call_args.args[0])
        self.assertEqual(self._submissions(), [])
        running = self._job()
        self.assertEqual(self.client.post(f'/verify/jobs/{running.job_id}/cancel/').status_code, 400)

    def test_upload_errors(self):
        self.assertEqual(self.client.post('/verify/airbnb/').status_code, 400)
        r = self.client.post('/verify/airbnb/', {'file': SimpleUploadedFile('a.pdf', b'x')})
        self.assertIn('.xlsx', r.json()['error'])
        with mock.patch('verifier.tasks.start_job.delay', side_effect=OSError):
            r = self.client.post('/verify/airbnb/', {'file': SimpleUploadedFile('a.csv', CSV)})
        self.assertEqual((r.status_code, VerifyJob.objects.get().status), (503, 'failed'))

    def test_jobs_are_private(self):
        job = self._job()
        self.client.force_login(self.admin)
        for path in ('', 'download/'):
            self.assertEqual(self.client.get(f'/verify/jobs/{job.job_id}/{path}').status_code, 404)

    def test_pages(self):
        self.assertContains(self.client.get('/verify/airbnb/'), '5 credits per number')
        self.assertEqual(self.client.get('/verify/telegram/').status_code, 404)
        with override_settings(CHECKNUMBER_API_KEY=''):
            r = self.client.get('/verify/whatsapp/')
            self.assertContains(r, 'not available right now')
            self.assertNotContains(r, 'Airbnb Check')
