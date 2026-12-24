"""
WhatsApp / Airbnb verification jobs.

  start_job       parse the upload, hold credits, send the list to CheckNumber.ai
  poll_open_jobs  (beat, every 20 s) queue a poll for each job that is due
  poll_job        ask for progress; when done, build the result file and charge
  check_balance   (beat, hourly) email admins when our provider balance is low

Polling is driven by the database, not by a waiting task, so a long check never
occupies a worker and a restart loses nothing.

A list is sent to the provider at most once, because every submission costs us
money: `submitted_at` is claimed first, and a job whose submission outcome is
unknown is failed (credits returned) rather than sent again.
"""

import logging
from datetime import timedelta

from celery import shared_task
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.base import ContentFile
from django.core.mail import send_mail
from django.utils import timezone

from billing.credits import InsufficientCreditsError, final_cost, hold_credits, max_cost
from scrubber.phone import is_excel, normalize_e164, parse_file
from scrubber.results import build_result_file
from scrubber.services import close_job, complete_job

from . import checknumber
from .models import VerifyJob

logger = logging.getLogger(__name__)
Status = VerifyJob.Status

POLL_EVERY = timedelta(seconds=15)
POLL_LEASE = timedelta(minutes=10)          # one poll (incl. download) must fit in this
UNKNOWN_SUBMIT_AFTER = timedelta(minutes=10)
START_WITHIN = timedelta(hours=6)
FINISH_WITHIN = timedelta(hours=48)

RETURNED = 'Your credits were returned.'
UNAVAILABLE = f'This check is temporarily unavailable. {RETURNED} Please try again later.'


class JobError(Exception):
    """Ends the job; the message is shown to the user."""


def alert_admins(key, subject, body, every=6 * 3600) -> None:
    """Email active admins, at most once per `every` seconds for each key."""
    logger.error('%s — %s', subject, body)
    try:
        if not cache.add(f'verify_alert_{key}', 1, every):
            return
    except Exception:
        pass                                # no cache: better a repeat than silence
    User = get_user_model()
    emails = list(User.objects.filter(role=User.Role.ADMIN, is_active=True).values_list('email', flat=True))
    if emails:
        send_mail(f'[CheckDNC] {subject}', body, settings.DEFAULT_FROM_EMAIL, emails, fail_silently=True)


def _fail(job, message) -> None:
    if close_job(job, Status.FAILED, message, only_from=(Status.QUEUED, Status.PROCESSING)):
        logger.warning('Verify job %s failed: %s', job.job_id, message)


def _parse(job):
    job.file.open('rb')
    try:
        return parse_file(job.file, job.filename, normalizer=normalize_e164)
    finally:
        job.file.close()


# ── Start ────────────────────────────────────────────────────────────────────

@shared_task(name='verifier.tasks.start_job', acks_late=True, reject_on_worker_lost=True,
             soft_time_limit=900, time_limit=960)
def start_job(job_pk):
    # Claim. A redelivered message finds the job PROCESSING and unsubmitted, and
    # carries on; the submitted_at claim below stops a second submission.
    if not VerifyJob.objects.filter(
        pk=job_pk, status__in=(Status.QUEUED, Status.PROCESSING), submitted_at=None,
    ).update(status=Status.PROCESSING, updated_at=timezone.now()):
        return
    job = VerifyJob.objects.select_related('user').get(pk=job_pk)
    try:
        _submit(job)
    except (JobError, InsufficientCreditsError) as exc:
        _fail(job, str(exc))
    except Exception:
        logger.exception('Verify job %s could not be started', job.job_id)
        _fail(job, f'The file could not be processed. {RETURNED}')


def _submit(job) -> None:
    numbers = _parse(job).numbers
    minimum = settings.VERIFY_MIN_NUMBERS[job.service]
    if len(numbers) < minimum:
        raise JobError(f'{job.get_service_display()} checks need at least {minimum:,} valid numbers; '
                       f'this file has {len(numbers):,}. Nothing was charged.')
    if len(numbers) > checknumber.MAX_NUMBERS:
        raise JobError(f'A file can have at most {checknumber.MAX_NUMBERS:,} numbers. Please split it.')

    job.total = len(numbers)
    job.save(update_fields=['total', 'updated_at'])
    hold_credits(job.user, job.service, max_cost(job.service, job.total), job.job_id)

    if not VerifyJob.objects.filter(pk=job.pk, status=Status.PROCESSING, submitted_at=None).update(
        submitted_at=timezone.now(),
    ):
        return                              # a duplicate run got here first, or it was cancelled
    try:
        task = checknumber.submit(job.service, numbers)
    except checknumber.CheckNumberRejected as exc:
        reason = 'our balance is too low' if exc.status == 402 else str(exc)
        alert_admins(f'rejected_{exc.status}', 'CheckNumber.ai refused a job',
                     f'{job.job_id} ({job.get_service_display()}, {job.total:,} numbers): {reason}. '
                     'The customer was not charged.')
        raise JobError(UNAVAILABLE)
    except checknumber.CheckNumberError as exc:
        alert_admins('submit_unknown', 'CheckNumber.ai did not confirm a job',
                     f'{job.job_id}: {exc}. It may have been accepted and billed to us; '
                     'the customer was not charged.')
        raise JobError(UNAVAILABLE)
    VerifyJob.objects.filter(pk=job.pk).update(
        provider_task_id=task.task_id, provider_cost=task.cost, next_poll_at=timezone.now() + POLL_EVERY,
    )
    logger.info('Verify job %s sent: task %s, %d numbers, cost %s',
                job.job_id, task.task_id, job.total, task.cost)


# ── Poll ─────────────────────────────────────────────────────────────────────

@shared_task(name='verifier.tasks.poll_open_jobs')
def poll_open_jobs():
    now = timezone.now()
    open_jobs = VerifyJob.objects.filter(status__in=(Status.QUEUED, Status.PROCESSING))
    for pk in open_jobs.filter(next_poll_at__lte=now).values_list('pk', flat=True):
        poll_job.delay(pk)

    # Jobs whose worker died at a bad moment.
    lost = open_jobs.filter(provider_task_id='', submitted_at__lt=now - UNKNOWN_SUBMIT_AFTER)
    never_started = open_jobs.filter(submitted_at=None, created_at__lt=now - START_WITHIN)
    for job in [*lost, *never_started]:
        alert_admins('stuck', 'A verification job got stuck', f'{job.job_id} was failed and its credits returned.')
        _fail(job, UNAVAILABLE)


@shared_task(name='verifier.tasks.poll_job', soft_time_limit=540, time_limit=580)
def poll_job(job_pk):
    now = timezone.now()
    # Lease the job so overlapping polls do nothing.
    if not VerifyJob.objects.filter(
        pk=job_pk, status=Status.PROCESSING, next_poll_at__lte=now,
    ).exclude(provider_task_id='').update(next_poll_at=now + POLL_LEASE):
        return
    job = VerifyJob.objects.select_related('user').get(pk=job_pk)
    try:
        finished = _poll(job)
    except JobError as exc:
        _fail(job, str(exc))
        return
    except checknumber.CheckNumberError as exc:
        logger.warning('Verify job %s: %s; will ask again', job.job_id, exc)
        finished = False
    if finished:
        return
    if job.submitted_at < now - FINISH_WITHIN:
        alert_admins('timeout', 'A verification job timed out',
                     f'{job.job_id} (task {job.provider_task_id}) was failed and its credits returned.')
        _fail(job, UNAVAILABLE)
        return
    VerifyJob.objects.filter(pk=job.pk, status=Status.PROCESSING).update(next_poll_at=timezone.now() + POLL_EVERY)


def _poll(job) -> bool:
    """One status check. True when the job has ended."""
    try:
        task = checknumber.get_task(job.provider_task_id)
    except checknumber.CheckNumberRejected as exc:
        if exc.status not in (404, 410):
            raise                           # e.g. a key being replaced: keep asking
        task = checknumber.Task(job.provider_task_id, 'failed')
    if task.status == 'failed':
        alert_admins('task_failed', 'CheckNumber.ai failed a job',
                     f'{job.job_id} (task {job.provider_task_id}). The customer was not charged.')
        raise JobError(UNAVAILABLE)
    if task.status != 'exported' or not task.result_url:
        VerifyJob.objects.filter(pk=job.pk).update(processed_count=min(task.done, job.total))
        return False
    _finish(job, checknumber.fetch_results(task.result_url), task.cost)
    return True


def _finish(job, results, provider_cost) -> None:
    parsed = _parse(job)
    groups = {'yes': [], 'no': [], 'unverified': []}
    answer = {True: 'yes', False: 'no', None: 'unverified'}
    for number in parsed.numbers:
        groups[answer[results.get(checknumber.digits(number))]].append(number)
    if not groups['yes'] and not groups['no']:
        alert_admins('no_answers', 'CheckNumber.ai returned no usable answers',
                     f'{job.job_id} (task {job.provider_task_id}). The customer was not charged.')
        raise JobError(UNAVAILABLE)

    ext, content = build_result_file(
        parsed, [(numbers, status) for status, numbers in groups.items()],
        is_excel(job.filename), column=job.service,
    )
    job.result_file.save(f'{job.job_id}_{job.service}{ext}', ContentFile(content), save=False)
    job.registered, job.not_registered = len(groups['yes']), len(groups['no'])
    job.unverified = len(groups['unverified'])
    job.processed_count = job.total
    if provider_cost is not None:
        job.provider_cost = provider_cost
    cost = final_cost(job.service, positive=job.registered, negative=job.not_registered)
    if not complete_job(job, cost, ['registered', 'not_registered', 'unverified', 'processed_count',
                                    'provider_cost', 'result_file']):
        job.result_file.delete(save=False)
        return
    logger.info('Verify job %s completed: %d yes, %d no, %d unverified, %d credits',
                job.job_id, job.registered, job.not_registered, job.unverified, cost)
    _send_completion_email(job, cost)


def _send_completion_email(job, cost) -> None:
    name = job.get_service_display()
    rows = [(f'On {name}', job.registered), (f'Not on {name}', job.not_registered)]
    if job.unverified:
        rows.append(('No answer (free)', job.unverified))
    rows.append(('Credits used', cost))
    summary = '\n'.join(f'  {label + ":":<20}{count:,}' for label, count in rows)
    try:
        send_mail(
            f'{name} check complete — {job.job_id}',
            f'Hello {job.user.display_name},\n\n'
            f'Your {name} check of {job.filename} is complete.\n\n{summary}\n\n'
            f'Download your results:\n{settings.SITE_URL}/verify/{job.service}/\n\n— The CheckDNC Team',
            settings.DEFAULT_FROM_EMAIL, [job.user.email], fail_silently=True,
        )
    except Exception:
        logger.exception('Completion email for %s failed', job.job_id)


# ── Provider balance ─────────────────────────────────────────────────────────

@shared_task(name='verifier.tasks.check_balance')
def check_balance():
    if not checknumber.enabled():
        return
    try:
        balance = checknumber.balance()
    except (checknumber.CheckNumberError, KeyError) as exc:
        logger.warning('CheckNumber.ai balance check failed: %s', exc)
        return
    if balance < settings.CHECKNUMBER_LOW_BALANCE:
        alert_admins('low_balance', f'CheckNumber.ai balance is low: ${balance}',
                     'WhatsApp and Airbnb checks stop when it runs out. Top up at https://checknumber.ai.',
                     every=24 * 3600)
