"""
Celery task: process a ScrubJob end-to-end.

Pipeline
--------
1.  Load ScrubJob → mark PROCESSING
2.  Parse uploaded file (CSV/TXT/XLSX) keeping full rows; on resume also
    load remaining numbers from the partial file
3.  Hold the most credits the job can cost (every number clean)
4.  Start a background monitor thread that polls Redis every 300 ms for
    pause / cancel signals and sets a threading.Event immediately
5.  Process in chunks of CONTROL_CHECK_SIZE; _check_one skips new calls
    as soon as the stop_event is set, so queued calls halt within one
    API-call latency (~100 ms) of the user clicking pause
6.  Write clean and DNC result files (CSV or XLSX, all original columns
    kept, plus a dnc_status column: 'Clean' / 'Do Not Call' /
    'Unverified'; unverified rows go in the DNC file)
7.  In one transaction: charge the clean numbers, return the rest of the
    hold, and mark the job COMPLETED with its results
8.  Send completion email

Failed and cancelled jobs get their whole hold back; a paused job keeps it.

Pause / Resume / Cancel
-----------------------
- Redis key ``scrub_ctrl_{job.pk}`` carries the signal: 'pause' | 'cancel'
- Monitor thread sets a threading.Event within 300 ms of the key appearing
- dnc.run_checks receives the event; _check_one returns None (skip) when set
- BatchResult.unchecked holds numbers not sent to the API yet
- On pause: partial file = {clean, dnc, unverified, remaining} (unchecked + subsequent)
- On cancel: mark CANCELLED, delete partial file
- On resume: load remaining from partial file; the upload is re-parsed only
  to recover the original row data for the result files

Error handling
--------------
Any unhandled exception marks the job FAILED.  No Celery retries.
"""

import csv
import io
import json
import logging
import threading
import time
from contextlib import contextmanager
from datetime import date, datetime

from celery import shared_task
from django.conf import settings
from django.core.cache import cache
from django.core.files.base import ContentFile
from django.utils import timezone

from billing.credits import Service, final_cost, hold_credits, max_cost
from .dnc import run_checks
from .models import ScrubJob
from .phone import ParsedFile, cell_text, format_number, is_excel, parse_file
from .services import OPEN_STATUSES, close_job, complete_job

logger = logging.getLogger(__name__)

CONTROL_CHECK_SIZE = getattr(settings, 'SCRUB_CONTROL_CHECK_SIZE', 10_000)


# ── Control signal helpers ────────────────────────────────────────────────────

def _ctrl_key(job_pk: int) -> str:
    return f'scrub_ctrl_{job_pk}'


def _get_control(job_pk: int) -> str | None:
    return cache.get(_ctrl_key(job_pk))


def _clear_control(job_pk: int) -> None:
    cache.delete(_ctrl_key(job_pk))


def _control_monitor(job_pk: int, stop_event: threading.Event, interval: float = 0.3) -> None:
    """
    Background thread: poll Redis every `interval` seconds.
    Sets stop_event the moment a pause or cancel signal appears.
    Exits as soon as stop_event is set (either by us or by the main thread).
    """
    while not stop_event.is_set():
        if _get_control(job_pk) in ('pause', 'cancel'):
            stop_event.set()
            return
        time.sleep(interval)


# ── Partial-data persistence (pause / resume) ─────────────────────────────────

def _save_partial(
    job: ScrubJob,
    all_clean: list,
    all_dnc: list,
    all_unverified: list,
    remaining: list,
) -> None:
    """Serialise accumulated results + remaining work to storage."""
    payload = json.dumps({
        'clean':     all_clean,
        'dnc':       all_dnc,
        'unverified': all_unverified,
        'remaining': remaining,
    }).encode('utf-8')

    if job.partial_data_file:
        try:
            job.partial_data_file.delete(save=False)
        except Exception:
            pass

    job.partial_data_file.save(
        f'{job.job_id}_partial.json',
        ContentFile(payload),
        save=True,
    )
    logger.info(
        "Saved partial data for job %s — %d clean, %d dnc, %d remaining",
        job.job_id, len(all_clean), len(all_dnc), len(remaining),
    )


def _load_partial(job: ScrubJob) -> tuple[list, list, list, list] | None:
    """Load partial file: (clean, dnc, unverified, remaining), or None if unusable."""
    if not job.partial_data_file:
        return None
    try:
        job.partial_data_file.open('rb')
        data = json.loads(job.partial_data_file.read())
        job.partial_data_file.close()
        return data['clean'], data['dnc'], data.get('unverified', []), data['remaining']
    except Exception as exc:
        logger.warning("Could not load partial data for job %s: %s", job.job_id, exc)
        return None


def _delete_partial(job: ScrubJob) -> None:
    if job.partial_data_file:
        try:
            job.partial_data_file.delete(save=True)
        except Exception:
            pass


# ── Generic helpers ───────────────────────────────────────────────────────────

def _set_status(job: ScrubJob, status: str, **extra_fields) -> None:
    for attr, val in extra_fields.items():
        setattr(job, attr, val)
    job.status = status
    fields = ['status', 'error_message'] + list(extra_fields.keys())
    job.save(update_fields=list(dict.fromkeys(fields)))


@contextmanager
def _job_error_guard(job: ScrubJob):
    try:
        yield
    except Exception as exc:
        msg = f"{type(exc).__name__}: {exc}"
        logger.exception("ScrubJob %s failed: %s", job.job_id, msg)
        try:
            close_job(job, ScrubJob.Status.FAILED, msg)
        except Exception:
            logger.exception("Could not mark job %s failed or return its credits", job.job_id)
        raise


def _upload_name(job: ScrubJob) -> str:
    """Name used to pick the parser/output format: prefer whichever carries the extension."""
    for name in (job.filename, job.file.name if job.file else ''):
        if name and '.' in name.rsplit('/', 1)[-1]:
            return name
    return job.filename or ''


def _rows_for(parsed: ParsedFile, numbers: list) -> list:
    """Full original rows for the given numbers (falls back to the bare number)."""
    out = []
    for num in numbers:
        row = parsed.rows.get(num)
        out.append(list(row) if row is not None else [format_number(num)])
    return out


def _build_csv(header: list, rows: list) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator='\r\n')
    writer.writerow(header)
    for row in rows:
        writer.writerow([cell_text(c) for c in row])
    return ('\ufeff' + buf.getvalue()).encode('utf-8')


def _xlsx_cell(value):
    """Keep native numbers/dates for Excel output; everything else as text."""
    if value is None or value == '':
        return None
    if isinstance(value, (int, float, datetime, date)) and not isinstance(value, bool):
        return value
    return cell_text(value)


def _build_xlsx(header: list, rows: list) -> bytes:
    import openpyxl

    wb = openpyxl.Workbook(write_only=True)
    ws = wb.create_sheet('Results')
    ws.append(header)
    for row in rows:
        ws.append([_xlsx_cell(c) for c in row])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


STATUS_COLUMN = 'dnc_status'
STATUS_CLEAN   = 'Clean'
STATUS_DNC     = 'Do Not Call'
STATUS_UNVERIFIED = 'Unverified'


def _build_result_file(
    parsed: ParsedFile, groups: list[tuple[list, str]], excel: bool,
) -> tuple[str, bytes]:
    """
    Build a result file from (numbers, status) groups: every original column
    for each number, plus a trailing ``dnc_status`` column with the status.

    Returns (extension, bytes). Excel uploads get an .xlsx back, everything
    else gets a UTF-8 (BOM) CSV.
    """
    base_header = parsed.output_header
    width = len(base_header)
    header = base_header + [STATUS_COLUMN]
    rows = []
    for numbers, status in groups:
        for row in _rows_for(parsed, numbers):
            row = row[:width] + [''] * (width - len(row))   # align status column
            rows.append(row + [status])
    if excel:
        return '.xlsx', _build_xlsx(header, rows)
    return '.csv', _build_csv(header, rows)


def _send_completion_email(job: ScrubJob, cost: int) -> None:
    from django.conf import settings as django_settings
    from django.core.mail import send_mail

    user = job.user
    clean_rate = round((job.clean / job.total * 100), 1) if job.total else 0
    subject = f"DNC Scrub Complete — {job.job_id}"
    unverified = (
        f"  Unverified:     {job.unverified:,} (lookup failed; not charged, listed in the DNC file)\n"
        if job.unverified else ''
    )
    body = (
        f"Hello {user.display_name},\n\n"
        f"Your DNC scrub job {job.job_id} has completed successfully.\n\n"
        f"Results Summary\n"
        f"---------------\n"
        f"  File:           {job.filename}\n"
        f"  Total numbers:  {job.total:,}\n"
        f"  Clean:          {job.clean:,} ({clean_rate}%)\n"
        f"  DNC:            {job.dnc:,}\n"
        f"{unverified}"
        f"  Credits used:   {cost:,} (clean numbers only)\n\n"
        f"Log in to download your results:\n"
        f"https://app.checkdnc.net/scrubber/\n\n"
        f"— The CheckDNC Team"
    )
    send_mail(
        subject, body,
        django_settings.DEFAULT_FROM_EMAIL,
        [user.email],
        fail_silently=True,
    )
    logger.info("Sent completion email for job %s to %s", job.job_id, user.email)


# ── Custom exceptions ─────────────────────────────────────────────────────────

class NoValidNumbersError(Exception):
    pass


# ── Main pipeline ─────────────────────────────────────────────────────────────

def run_scrub_job(job_id: int) -> dict:
    try:
        job = ScrubJob.objects.select_related('user').get(pk=job_id)
    except ScrubJob.DoesNotExist:
        logger.error("run_scrub_job called with unknown job_id=%s", job_id)
        raise

    is_resume = job.status == ScrubJob.Status.PAUSED
    logger.info(
        "%s scrub job %s for user %s",
        "Resuming" if is_resume else "Starting",
        job.job_id, job.user_id,
    )

    with _job_error_guard(job):

        # ── 1. Mark processing ──────────────────────────────────────
        # Skip jobs that already ended: cancelled while queued, or a finished
        # job whose Celery message was delivered a second time.
        claimed = ScrubJob.objects.filter(pk=job.pk, status__in=OPEN_STATUSES).update(
            status=ScrubJob.Status.PROCESSING, updated_at=timezone.now(),
        )
        if not claimed:
            job.refresh_from_db()
            logger.info("Job %s is already %s; skipping", job.job_id, job.status)
            return {'job_id': job.job_id, 'status': job.status}
        job.status = ScrubJob.Status.PROCESSING

        # ── 2. Get the list of numbers to process ───────────────────
        # The upload is always re-parsed (also on resume) so every result row
        # can carry the user's original columns, not just the phone number.
        if not job.file:
            raise FileNotFoundError(f"No file attached to job {job.job_id}")
        try:
            job.file.open('rb')
            parsed = parse_file(job.file, _upload_name(job))
        finally:
            job.file.close()

        logger.info(
            "Job %s: parsed %d rows → %d unique valid numbers, %d invalid, %d duplicates",
            job.job_id, parsed.total_rows, len(parsed.numbers),
            parsed.invalid, parsed.duplicates,
        )

        partial = _load_partial(job) if is_resume else None
        if partial:
            all_clean, all_dnc, all_unverified, remaining = partial
            total = job.total  # set during the first run
            logger.info(
                "Job %s resuming — %d remaining, %d clean, %d dnc already done",
                job.job_id, len(remaining), len(all_clean), len(all_dnc),
            )
        else:
            if not parsed.numbers:
                raise NoValidNumbersError(
                    f"File contained {parsed.total_rows} rows but zero valid US phone numbers."
                )

            total = len(parsed.numbers)
            all_clean, all_dnc, all_unverified = [], [], []
            remaining = parsed.numbers

            job.total = total
            job.save(update_fields=['total'])

        # ── 3. Hold credits ─────────────────────────────────────────
        # A resumed or redelivered job keeps the hold it already has.
        hold_credits(
            job.user, Service.DNC, max_cost(Service.DNC, total), job.job_id, scrub_job=job,
        )

        # ── 4. Start background control monitor ─────────────────────
        stop_event = threading.Event()
        monitor = threading.Thread(
            target=_control_monitor,
            args=(job.pk, stop_event),
            daemon=True,
        )
        monitor.start()

        scrub_types = job.scrub_types or ['federal_dnc']

        # ── 5. Process in chunks, checking stop_event each time ─────
        try:
            while remaining:
                chunk = remaining[:CONTROL_CHECK_SIZE]

                result = run_checks(chunk, scrub_types, stop_event=stop_event)

                all_clean.extend(result.clean)
                all_dnc.extend(result.dnc_numbers)
                all_unverified.extend(result.unverified)

                if stop_event.is_set():
                    # Build what's truly left: skipped numbers from this chunk
                    # + everything after this chunk
                    still_remaining = result.unchecked + remaining[CONTROL_CHECK_SIZE:]

                    ctrl = _get_control(job.pk)

                    job.clean = len(all_clean)
                    job.dnc = len(all_dnc)
                    job.unverified = len(all_unverified)
                    job.processed_count = total - len(still_remaining)
                    job.save(update_fields=['clean', 'dnc', 'unverified', 'processed_count'])

                    if ctrl == 'cancel':
                        _delete_partial(job)
                        close_job(job, ScrubJob.Status.CANCELLED)
                        _clear_control(job.pk)
                        logger.info("Job %s cancelled", job.job_id)
                        return {'job_id': job.job_id, 'status': 'cancelled'}

                    # Default: treat as pause (covers both explicit 'pause' and
                    # the edge case where the key expired before we read it)
                    _save_partial(job, all_clean, all_dnc, all_unverified, still_remaining)
                    _set_status(
                        job, ScrubJob.Status.PAUSED,
                        processed_count=total - len(still_remaining),
                    )
                    _clear_control(job.pk)
                    logger.info(
                        "Job %s paused — %d remaining", job.job_id, len(still_remaining),
                    )
                    return {'job_id': job.job_id, 'status': 'paused'}

                # Full chunk completed — advance
                remaining = remaining[CONTROL_CHECK_SIZE:]

                job.clean = len(all_clean)
                job.dnc = len(all_dnc)
                job.unverified = len(all_unverified)
                job.processed_count = total - len(remaining)
                job.save(update_fields=['clean', 'dnc', 'unverified', 'processed_count'])

        finally:
            stop_event.set()   # always stop the monitor thread
            monitor.join(timeout=2)

        # ── 6. Write result files (same format as the upload) ───────
        excel_out = is_excel(_upload_name(job))
        ext, clean_bytes = _build_result_file(parsed, [(all_clean, STATUS_CLEAN)], excel_out)
        job.result_file.save(
            f"{job.job_id}_clean{ext}",
            ContentFile(clean_bytes),
            save=False,
        )
        ext, dnc_bytes = _build_result_file(
            parsed, [(all_dnc, STATUS_DNC), (all_unverified, STATUS_UNVERIFIED)], excel_out,
        )
        job.result_file_dnc.save(
            f"{job.job_id}_dnc{ext}",
            ContentFile(dnc_bytes),
            save=False,
        )

        # ── 7. Charge and publish the results together ──────────────
        job.total = total
        job.clean = len(all_clean)
        job.dnc = len(all_dnc)
        job.unverified = len(all_unverified)
        job.state_dnc = 0
        job.processed_count = total
        job.error_message = ''
        cost = final_cost(Service.DNC, positive=job.clean, negative=job.dnc)
        completed = complete_job(job, cost, [
            'total', 'clean', 'dnc', 'unverified', 'state_dnc', 'processed_count',
            'result_file', 'result_file_dnc', 'error_message',
        ])
        if not completed:
            # Cancelled (or finished by a duplicate run) in the meantime.
            job.result_file.delete(save=False)
            job.result_file_dnc.delete(save=False)
            logger.info("Job %s became %s while processing; results discarded", job.job_id, job.status)
            return {'job_id': job.job_id, 'status': job.status}

        logger.info(
            "Job %s COMPLETED — total=%d clean=%d dnc=%d unverified=%d cost=%d",
            job.job_id, total, job.clean, job.dnc, job.unverified, cost,
        )

        _delete_partial(job)

        # ── 8. Completion email ─────────────────────────────────────
        try:
            _send_completion_email(job, cost)
        except Exception:
            logger.exception("Failed to send completion email for job %s", job.job_id)

    return {
        'job_id':    job.job_id,
        'status':    job.status,
        'total':     job.total,
        'clean':     job.clean,
        'dnc':       job.dnc,
        'state_dnc': job.state_dnc,
        'unverified': job.unverified,
    }


@shared_task(
    bind=True,
    name='scrubber.tasks.process_scrub_job',
    max_retries=0,
    acks_late=True,
    reject_on_worker_lost=True,
    time_limit=3600,
    soft_time_limit=3300,
)
def process_scrub_job(self, job_id: int) -> dict:
    return run_scrub_job(job_id)
