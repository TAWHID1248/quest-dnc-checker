"""Scrub pipeline tests: full-row result files for CSV and XLSX uploads (DNC lookup mocked)."""
import csv
import io
import tempfile
from unittest import mock

import openpyxl
from django.contrib.auth import get_user_model
from django.core import mail
from django.core.cache import cache
from django.core.files.base import ContentFile
from django.test import TestCase, override_settings

from billing.credits import InsufficientCreditsError, held_credits

from .dnc import BatchResult, run_checks
from .models import ScrubJob
from .tasks import run_scrub_job

User = get_user_model()
_MEDIA = tempfile.mkdtemp()


def _fake_run_checks(numbers, scrub_types, stop_event=None):
    """Numbers starting with 903 are DNC, everything else is clean."""
    dnc = [n for n in numbers if n.startswith('903')]
    clean = [n for n in numbers if not n.startswith('903')]
    return BatchResult(clean=clean, dnc_numbers=dnc, unchecked=[])


@override_settings(
    MEDIA_ROOT=_MEDIA,
    DEFAULT_FILE_STORAGE='django.core.files.storage.FileSystemStorage',
    CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}},
    EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
)
@mock.patch('scrubber.tasks.run_checks', side_effect=_fake_run_checks)
class ResultFileTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(email='u@example.com', password='x', credits=1000)

    def _job(self, name, payload):
        job = ScrubJob(user=self.user, filename=name, scrub_types=['federal_dnc'],
                       status=ScrubJob.Status.QUEUED)
        job.file.save(name, ContentFile(payload), save=True)
        return job

    def test_csv_keeps_all_columns(self, _rc):
        payload = (
            'CELLPHONE,FIRST,LAST,CITY\n'
            '9032757138,Georgia,Kirvy,Wills Point\n'
            '4405829719,Frank,Toth,North Royalton\n'
            '(440) 582-9719,Dup,Row,Nowhere\n'
            'bad,No,Phone,Here\n'
        ).encode()
        job = self._job('leads.csv', payload)
        run_scrub_job(job.pk)
        job.refresh_from_db()

        self.assertEqual(job.status, ScrubJob.Status.COMPLETED)
        self.assertEqual((job.total, job.clean, job.dnc), (2, 1, 1))
        self.assertTrue(job.result_file.name.endswith('_clean.csv'))

        clean = list(csv.reader(io.StringIO(job.result_file.read().decode('utf-8-sig'))))
        self.assertEqual(clean, [
            ['CELLPHONE', 'FIRST', 'LAST', 'CITY', 'dnc_status'],
            ['4405829719', 'Frank', 'Toth', 'North Royalton', 'Clean'],
        ])
        dnc = list(csv.reader(io.StringIO(job.result_file_dnc.read().decode('utf-8-sig'))))
        self.assertEqual(dnc[1], ['9032757138', 'Georgia', 'Kirvy', 'Wills Point', 'Do Not Call'])
        self.user.refresh_from_db()
        self.assertEqual(self.user.credits, 999)       # only the clean number is charged

    def test_xlsx_in_xlsx_out(self, _rc):
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(['Name', 'Phone', 'Zip'])
        ws.append(['Ann', 9032757138, 75169])
        ws.append(['Bob', 4405829719.0, 44133])
        buf = io.BytesIO()
        wb.save(buf)
        job = self._job('leads.xlsx', buf.getvalue())
        run_scrub_job(job.pk)
        job.refresh_from_db()

        self.assertEqual(job.status, ScrubJob.Status.COMPLETED)
        self.assertEqual((job.total, job.clean, job.dnc), (2, 1, 1))
        self.assertTrue(job.result_file.name.endswith('_clean.xlsx'))
        self.assertTrue(job.result_file_dnc.name.endswith('_dnc.xlsx'))

        out = openpyxl.load_workbook(io.BytesIO(job.result_file.read())).active
        rows = [list(r) for r in out.iter_rows(values_only=True)]
        self.assertEqual(rows, [['Name', 'Phone', 'Zip', 'dnc_status'], ['Bob', 4405829719, 44133, 'Clean']])
        out = openpyxl.load_workbook(io.BytesIO(job.result_file_dnc.read())).active
        rows = [list(r) for r in out.iter_rows(values_only=True)]
        self.assertEqual(rows, [['Name', 'Phone', 'Zip', 'dnc_status'], ['Ann', 9032757138, 75169, 'Do Not Call']])

    def test_plain_number_list_still_works(self, _rc):
        job = self._job('numbers.txt', b'(903) 275-7138\n440-582-9719\n')
        run_scrub_job(job.pk)
        job.refresh_from_db()
        clean = job.result_file.read().decode('utf-8-sig').splitlines()
        self.assertEqual(clean, ['phone_number,dnc_status', '440-582-9719,Clean'])

    def test_resume_after_pause_keeps_columns(self, _rc):
        payload = b'phone,name\n9032757138,A\n4405829719,B\n'
        job = self._job('leads.csv', payload)
        # Simulate a paused job: B still remaining, A already flagged DNC.
        job.total = 2
        job.status = ScrubJob.Status.PAUSED
        job.partial_data_file.save(
            'p.json',
            ContentFile(b'{"clean": [], "dnc": ["9032757138"], "remaining": ["4405829719"]}'),
            save=True,
        )
        run_scrub_job(job.pk)
        job.refresh_from_db()
        self.assertEqual(job.status, ScrubJob.Status.COMPLETED)
        clean = list(csv.reader(io.StringIO(job.result_file.read().decode('utf-8-sig'))))
        self.assertEqual(clean, [['phone', 'name', 'dnc_status'], ['4405829719', 'B', 'Clean']])
        dnc = list(csv.reader(io.StringIO(job.result_file_dnc.read().decode('utf-8-sig'))))
        self.assertEqual(dnc, [['phone', 'name', 'dnc_status'], ['9032757138', 'A', 'Do Not Call']])


@override_settings(
    MEDIA_ROOT=_MEDIA,
    DEFAULT_FILE_STORAGE='django.core.files.storage.FileSystemStorage',
    CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}},
    EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
)
class JobCreditTests(TestCase):
    """What a job costs in each way it can end. File: 1 DNC + 2 clean numbers."""

    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(email='j@example.com', password='x', credits=100)
        self.job = ScrubJob(user=self.user, filename='n.txt', scrub_types=['federal_dnc'],
                            status=ScrubJob.Status.QUEUED)
        self.job.file.save('n.txt', ContentFile(b'9032757138\n4405829719\n4405829720\n'), save=True)

    def _run(self, run_checks=_fake_run_checks):
        with mock.patch('scrubber.tasks.run_checks', side_effect=run_checks):
            return run_scrub_job(self.job.pk)

    def assertCredits(self, available, held=0):
        self.user.refresh_from_db()
        self.assertEqual((self.user.credits, held_credits(self.user)), (available, held))

    def _pause(self):
        def pause(numbers, scrub_types, stop_event=None):
            stop_event.set()
            cache.set(f'scrub_ctrl_{self.job.pk}', 'pause')
            return BatchResult(clean=['4405829719'], dnc_numbers=[], unverified=['9032757138'],
                               unchecked=['4405829720'])
        self._run(pause)
        self.job.refresh_from_db()
        self.assertEqual(self.job.status, ScrubJob.Status.PAUSED)

    def test_maximum_is_held_while_running(self):
        def check(*args, **kwargs):
            self.assertCredits(97, held=3)
            return _fake_run_checks(*args, **kwargs)
        self._run(check)
        self.assertCredits(98)

    def test_redelivered_task_charges_once(self):
        self._run()
        self._run()
        self.assertCredits(98)
        self.assertEqual(self.job.credit_transactions.count(), 1)

    def test_restart_after_worker_crash_reuses_the_hold(self):
        def crash(*args, **kwargs):
            raise KeyboardInterrupt            # not an Exception: skips the error guard
        with self.assertRaises(KeyboardInterrupt):
            self._run(crash)
        self.assertCredits(97, held=3)
        self._run()
        self.assertCredits(98)

    def test_failed_job_is_free(self):
        with self.assertRaises(RuntimeError):
            self._run(RuntimeError('boom'))
        self.job.refresh_from_db()
        self.assertEqual(self.job.status, ScrubJob.Status.FAILED)
        self.assertCredits(100)

    def test_not_enough_credits_fails_without_charge(self):
        User.objects.filter(pk=self.user.pk).update(credits=2)
        with self.assertRaises(InsufficientCreditsError):
            self._run()
        self.job.refresh_from_db()
        self.assertEqual(self.job.status, ScrubJob.Status.FAILED)
        self.assertCredits(2)

    def test_pause_keeps_hold_and_resume_charges_clean_only(self):
        self._pause()
        self.assertCredits(97, held=3)
        self._run()
        self.job.refresh_from_db()
        self.assertEqual((self.job.status, self.job.clean, self.job.dnc, self.job.unverified),
                         ('completed', 2, 0, 1))
        self.assertCredits(98)

    def test_cancel_while_paused_returns_hold(self):
        self._pause()
        self.client.force_login(self.user)
        resp = self.client.post(f'/scrubber/control/{self.job.job_id}/', {'action': 'cancel'})
        self.assertTrue(resp.json()['ok'])
        self.assertCredits(100)

    def test_unreadable_pause_file_restarts_the_job(self):
        self._pause()
        self.job.partial_data_file.save('bad.json', ContentFile(b'{oops'), save=True)
        self._run()
        self.job.refresh_from_db()
        self.assertEqual((self.job.clean, self.job.dnc), (2, 1))
        self.assertCredits(98)

    def test_admin_cancel_during_run_is_free_and_discards_results(self):
        admin = User.objects.create_user(email='a@example.com', password='x', role='admin')
        self.client.force_login(admin)

        def cancelled_meanwhile(*args, **kwargs):
            with mock.patch('django.core.cache.cache.set'):      # the signal never arrives
                self.client.post(f'/panel/scrub-jobs/{self.job.job_id}/force-cancel/')
            return _fake_run_checks(*args, **kwargs)
        with mock.patch('scrubber.tasks._get_control', return_value=None):
            self._run(cancelled_meanwhile)
        self.job.refresh_from_db()
        self.assertEqual(self.job.status, ScrubJob.Status.CANCELLED)
        self.assertFalse(self.job.result_file)
        self.assertCredits(100)

    def test_unverified_numbers_are_free_and_not_marked_dnc(self):
        def one_error(numbers, scrub_types, stop_event=None):
            return BatchResult(clean=['4405829719'], dnc_numbers=['9032757138'],
                               unverified=['4405829720'])
        self._run(one_error)
        self.job.refresh_from_db()
        self.assertEqual((self.job.clean, self.job.dnc, self.job.unverified), (1, 1, 1))
        self.assertIn('Unverified', self.job.result_file_dnc.read().decode('utf-8-sig'))
        self.assertNotIn('Unverified', self.job.result_file.read().decode('utf-8-sig'))
        self.assertIn('Credits used:   1 ', mail.outbox[0].body)
        self.assertCredits(99)

    @override_settings(DNC_API_KEY='k')
    def test_api_error_is_unverified_and_not_cached(self):
        def lookup(number, api_key, stop_event=None):
            return (number, True, False) if number == '1' else (number, number == '2', True)
        with mock.patch('scrubber.dnc._check_one', side_effect=lookup):
            result = run_checks(['1', '2', '3'], [])
        self.assertEqual((result.clean, result.dnc_numbers, result.unverified), (['3'], ['2'], ['1']))
        self.assertIsNone(cache.get('dnc_result:1'))

    def test_pages_show_held_credits(self):
        self._pause()
        self.client.force_login(self.user)
        self.assertContains(self.client.get('/scrubber/'), 'On hold for unfinished jobs')
        self.assertContains(self.client.get('/dashboard/'), '3 on hold')
        self._run()
        self.assertContains(self.client.get('/accounts/profile/?tab=history'), 'DNC check')


class StaffCreditTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(email='a@example.com', password='x', role='admin',
                                              is_staff=True, is_superuser=True)
        self.user = User.objects.create_user(email='s@example.com', password='x', credits=50)
        self.client.force_login(self.admin)

    def _adjust(self, amount):
        with mock.patch('admin_panel.views.send_invoice_email_task'):
            self.client.post(f'/panel/clients/{self.user.pk}/credits/', {'amount': amount, 'notes': 'why'})
        self.user.refresh_from_db()
        return self.user.credits

    def test_panel_adjustments(self):
        self.assertEqual(self._adjust(100), 150)
        self.assertEqual(self._adjust(-30), 120)
        self.assertEqual(self._adjust(-500), 120)      # refused: more than the balance
        self.assertEqual(self._adjust(0), 120)
        self.assertEqual(list(self.user.credit_transactions.order_by('pk').values_list('amount', 'note')),
                         [(100, 'why'), (-30, 'why')])

    def test_editing_a_user_never_touches_the_balance(self):
        """A job may hold credits between the page's read and its save."""
        real_save = User.save

        def save_after_hold(instance, *args, **kwargs):
            User.objects.filter(pk=self.user.pk).update(credits=7)
            return real_save(instance, *args, **kwargs)
        with mock.patch.object(User, 'save', save_after_hold):
            self.client.post(f'/panel/clients/{self.user.pk}/edit/',
                             {'name': 'New', 'role': 'client', 'is_active': '1'})
            self.user.refresh_from_db()
            self.assertEqual((self.user.name, self.user.credits), ('New', 7))
            self.client.force_login(self.user)
            self.client.post('/accounts/profile/?tab=profile', {'name': 'Mine'})
        self.user.refresh_from_db()
        self.assertEqual((self.user.name, self.user.credits), ('Mine', 7))

    def test_django_admin_edit_saves_without_balance(self):
        url = f'/admin/accounts/customuser/{self.user.pk}/change/'
        form = self.client.get(url).context['adminform'].form
        data = {k: ('' if v is None else v) for k, v in form.initial.items() if k in form.fields}
        data.update(name='Edited', groups=[], user_permissions=[])
        self.client.post(url, data)
        self.user.refresh_from_db()
        self.assertEqual((self.user.name, self.user.credits), ('Edited', 50))


@override_settings(
    MEDIA_ROOT=_MEDIA,
    DEFAULT_FILE_STORAGE='django.core.files.storage.FileSystemStorage',
)
class UploadViewTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(email='v@example.com', password='x', credits=10)
        self.client.force_login(self.user)

    def _post(self, name, payload):
        from django.core.files.uploadedfile import SimpleUploadedFile
        with mock.patch('scrubber.tasks.process_scrub_job.delay') as delay:
            resp = self.client.post(
                '/scrubber/',
                {'file': SimpleUploadedFile(name, payload), 'scrub_types': ['federal_dnc']},
                HTTP_X_REQUESTED_WITH='XMLHttpRequest',
            )
        return resp, delay

    def test_xlsx_accepted(self):
        resp, delay = self._post('leads.xlsx', b'PK\x03\x04fake')
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertTrue(resp.json()['ok'])
        self.assertTrue(delay.called)

    def test_xls_rejected(self):
        resp, _ = self._post('leads.xls', b'old')
        self.assertEqual(resp.status_code, 400)
        self.assertIn('.xlsx', resp.json()['error'])
