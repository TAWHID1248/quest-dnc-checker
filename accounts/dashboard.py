"""Numbers behind the dashboard and the Job History page: every service, one user."""

from datetime import timedelta

from django.db.models import CharField, F, Sum, Value
from django.db.models.functions import TruncDate
from django.utils import timezone

from billing.credits import Service
from billing.models import CreditTransaction
from scrubber.models import ScrubJob
from verifier.models import VerifyJob

CHART_DAYS = 30


def job_rows(user, service=''):
    """
    All jobs of a user as one list of dicts, newest first.

    `positive` is the good result: clean numbers for DNC, registered ones for
    WhatsApp and Airbnb. Both halves use the same annotations, because a UNION
    matches columns by position.
    """
    columns = ('job_id', 'filename', 'total', 'status', 'created_at', 'svc', 'positive', 'result')
    scrubs = ScrubJob.objects.filter(user=user).order_by().annotate(
        svc=Value(Service.DNC.value, output_field=CharField()), positive=F('clean'), result=F('result_file'),
    ).values(*columns)
    checks = VerifyJob.objects.filter(user=user).order_by().annotate(
        svc=F('service'), positive=F('registered'), result=F('result_file'),
    ).values(*columns)
    if service == Service.DNC:
        rows = scrubs
    elif service:
        rows = checks.filter(service=service)
    else:
        rows = scrubs.union(checks, all=True)
    return rows.order_by('-created_at')


def daily_checks(user, days=CHART_DAYS):
    """Numbers checked per day and service in completed jobs, plus the total per service."""
    today = timezone.localdate()
    dates = [today - timedelta(days=n) for n in range(days - 1, -1, -1)]
    per_day = {s.value: dict.fromkeys(dates, 0) for s in Service}

    def finished(model):
        # One day of slack for time zones; the exact cut is made on the local date below.
        return model.objects.filter(
            user=user, status='completed', created_at__gte=timezone.now() - timedelta(days=days + 1),
        ).order_by().annotate(day=TruncDate('created_at'))

    counts = [(Service.DNC.value, r['day'], r['n'])
              for r in finished(ScrubJob).values('day').annotate(n=Sum('total'))]
    counts += [(r['service'], r['day'], r['n'])
               for r in finished(VerifyJob).values('service', 'day').annotate(n=Sum('total'))]
    for service, day, n in counts:
        if day in per_day[service]:
            per_day[service][day] += n or 0

    return {
        'days': [d.strftime('%b %-d') for d in dates],
        'services': [
            {'key': s.value, 'name': s.label, 'values': list(per_day[s.value].values()),
             'total': sum(per_day[s.value].values())}
            for s in Service
        ],
    }


def summary(user):
    """The figures in the top cards."""
    dnc = ScrubJob.objects.filter(user=user, status='completed').aggregate(
        total=Sum('total'), clean=Sum('clean'), unverified=Sum('unverified'),
    )
    verified = VerifyJob.objects.filter(user=user, status='completed').aggregate(n=Sum('total'))['n'] or 0
    dnc_total = dnc['total'] or 0
    answered = dnc_total - (dnc['unverified'] or 0)
    month_start = timezone.localtime().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    used = CreditTransaction.objects.filter(
        user=user, type=CreditTransaction.Type.USAGE, created_at__gte=month_start,
    ).aggregate(n=Sum('amount'))['n'] or 0
    return {
        'numbers_checked': dnc_total + verified,
        'clean_rate': round((dnc['clean'] or 0) / answered * 100, 1) if answered > 0 else None,
        'credits_used_month': abs(used),
    }
