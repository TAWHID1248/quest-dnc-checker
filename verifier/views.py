import os

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.http import FileResponse, Http404, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from billing.credits import credit_rate, held_credits
from scrubber.services import close_job

from . import checknumber
from .models import VerifyJob
from .tasks import UNAVAILABLE, start_job

ALLOWED_EXTENSIONS = {'.csv', '.txt', '.xlsx'}
MAX_FILE_SIZE = 80 * 1024 * 1024


def _job_json(job):
    return {
        'job_id': job.job_id,
        'filename': job.filename,
        'date': job.created_at.strftime('%b %d, %Y'),
        'status': job.status,
        'status_display': job.get_status_display(),
        'error': job.error_message,
        'total': job.total,
        'processed': job.processed_count,
        'registered': job.registered,
        'not_registered': job.not_registered,
        'unverified': job.unverified,
        'download_url': reverse('verifier:download', args=[job.job_id]) if job.result_file else None,
    }


@login_required
def home(request, service):
    if service not in VerifyJob.ServiceType.values:
        raise Http404
    if request.method == 'POST':
        return _upload(request, service)
    jobs = VerifyJob.objects.filter(user=request.user, service=service)[:20]
    return render(request, 'verifier/home.html', {
        'service': service,
        'service_name': VerifyJob.ServiceType(service).label,
        'rate': credit_rate(service),
        'minimum': settings.VERIFY_MIN_NUMBERS[service],
        'enabled': checknumber.enabled(),
        'held_credits': held_credits(request.user),
        'jobs': [_job_json(j) for j in jobs],
    })


def _upload(request, service):
    def error(message, status=400):
        return JsonResponse({'ok': False, 'error': message}, status=status)

    if not checknumber.enabled():
        return error('This check is not available right now.', 503)
    if request.user.credits <= 0:
        return error('You have no credits available. Please buy credits first.')
    uploaded = request.FILES.get('file')
    if not uploaded:
        return error('Please choose a file.')
    if os.path.splitext(uploaded.name)[1].lower() not in ALLOWED_EXTENSIONS:
        return error('Only .csv, .txt and .xlsx files are accepted.')
    if uploaded.size > MAX_FILE_SIZE:
        return error(f'File too large. The maximum is {MAX_FILE_SIZE // 1024 // 1024} MB.')

    job = VerifyJob.objects.create(
        user=request.user, service=service, filename=uploaded.name[-255:], file=uploaded,
    )
    try:
        start_job.delay(job.pk)
    except Exception:
        close_job(job, VerifyJob.Status.FAILED, UNAVAILABLE)
        return error('Could not start the check. Please try again in a moment.', 503)
    return JsonResponse({'ok': True, 'job': _job_json(job)})


@login_required
def status(request, job_id):
    return JsonResponse(_job_json(get_object_or_404(VerifyJob, job_id=job_id, user=request.user)))


@login_required
@require_POST
def cancel(request, job_id):
    """Only before the list is sent: after that the provider has already billed us."""
    job = get_object_or_404(VerifyJob, job_id=job_id, user=request.user)
    if not close_job(job, VerifyJob.Status.CANCELLED, only_from=(VerifyJob.Status.QUEUED,)):
        return JsonResponse({'ok': False, 'error': 'This check has already started.'}, status=400)
    return JsonResponse({'ok': True, 'job': _job_json(job)})


@login_required
def download(request, job_id):
    job = get_object_or_404(VerifyJob, job_id=job_id, user=request.user, status=VerifyJob.Status.COMPLETED)
    try:
        f = job.result_file.open('rb')
    except (OSError, ValueError):
        raise Http404
    return FileResponse(f, as_attachment=True, filename=os.path.basename(job.result_file.name))
