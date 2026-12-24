"""
Job state changes that also move credits.

A job's final status and its credit hold must change together, so each function
locks the job row, checks the job is still open, and updates both in one
transaction. Lock order: job, then user, then hold.

Works for ScrubJob and verifier.VerifyJob, which share the same status values.
"""

from django.db import transaction

from billing.credits import release_hold, settle_hold

from .models import ScrubJob

OPEN_STATUSES = (
    ScrubJob.Status.PENDING,
    ScrubJob.Status.QUEUED,
    ScrubJob.Status.PROCESSING,
    ScrubJob.Status.PAUSED,
)


def close_job(job, status: str, error_message: str = '', only_from=OPEN_STATUSES) -> bool:
    """
    Mark an open job CANCELLED or FAILED and return its held credits.

    Returns False, changing nothing, if the job is no longer in `only_from`
    (e.g. it completed and was charged a moment earlier).
    """
    with transaction.atomic():
        locked = type(job).objects.select_for_update().get(pk=job.pk)
        if locked.status not in only_from:
            job.status = locked.status
            return False
        job.status = locked.status = status
        job.error_message = locked.error_message = error_message
        locked.save(update_fields=['status', 'error_message', 'updated_at'])
        release_hold(job.job_id)
    return True


def complete_job(job, cost: int, update_fields: list) -> bool:
    """
    Charge `cost`, return the unused hold and publish the results together.

    `job` carries the result fields to save. Returns False, charging nothing
    and saving nothing, if the job was closed while it was being processed.
    """
    with transaction.atomic():
        current = type(job).objects.select_for_update().get(pk=job.pk)
        if current.status != ScrubJob.Status.PROCESSING:
            job.status = current.status
            return False
        settle_hold(job.job_id, cost)
        job.status = ScrubJob.Status.COMPLETED
        job.save(update_fields=['status', 'updated_at', *update_fields])
    return True
