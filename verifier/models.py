import uuid

from django.conf import settings
from django.db import models

from billing.credits import Service


def _generate_id():
    return f'VRF-{uuid.uuid4().hex[:8].upper()}'


class VerifyJob(models.Model):
    """One uploaded list checked for WhatsApp or Airbnb registration via CheckNumber.ai."""

    class ServiceType(models.TextChoices):
        WHATSAPP = Service.WHATSAPP.value, 'WhatsApp'
        AIRBNB = Service.AIRBNB.value, 'Airbnb'

    # Values match ScrubJob.Status, so scrubber/services.py works for both.
    class Status(models.TextChoices):
        QUEUED = 'queued', 'Queued'
        PROCESSING = 'processing', 'Processing'
        COMPLETED = 'completed', 'Completed'
        FAILED = 'failed', 'Failed'
        CANCELLED = 'cancelled', 'Cancelled'

    job_id = models.CharField(max_length=20, unique=True, editable=False, default=_generate_id)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='verify_jobs')
    service = models.CharField(max_length=20, choices=ServiceType.choices)
    filename = models.CharField(max_length=255, help_text='Original uploaded filename')
    file = models.FileField(upload_to='verify_uploads/%Y/%m/')
    result_file = models.FileField(upload_to='verify_results/%Y/%m/', blank=True, null=True)

    status = models.CharField(max_length=20, choices=Status.choices, default=Status.QUEUED)
    error_message = models.TextField(blank=True)

    total = models.PositiveIntegerField(default=0, help_text='Unique valid numbers')
    registered = models.PositiveIntegerField(default=0)
    not_registered = models.PositiveIntegerField(default=0)
    unverified = models.PositiveIntegerField(default=0, help_text='No answer from the provider (never charged)')
    processed_count = models.PositiveIntegerField(default=0)

    # Provider side
    submitted_at = models.DateTimeField(null=True, blank=True, help_text='Set just before the list is sent')
    provider_task_id = models.CharField(max_length=64, blank=True)
    provider_cost = models.DecimalField(max_digits=10, decimal_places=4, null=True, blank=True,
                                        help_text='What CheckNumber.ai charged us, USD')
    next_poll_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['user', 'service', '-created_at']),
            models.Index(fields=['status', 'next_poll_at']),
        ]

    def __str__(self):
        return f'{self.job_id} — {self.get_service_display()} ({self.get_status_display()})'
