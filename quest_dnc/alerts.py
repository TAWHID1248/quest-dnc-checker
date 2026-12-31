"""Email alerts to the admins."""

import logging

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.mail import send_mail

logger = logging.getLogger(__name__)


def alert_admins(key, subject, body, every=6 * 3600) -> None:
    """Email active admins, at most once per `every` seconds for each key."""
    logger.error('%s — %s', subject, body)
    try:
        if not cache.add(f'admin_alert_{key}', 1, every):
            return
    except Exception:
        pass                                # no cache: better a repeat than silence
    User = get_user_model()
    emails = list(User.objects.filter(role=User.Role.ADMIN, is_active=True).values_list('email', flat=True))
    if emails:
        send_mail(f'[CheckDNC] {subject}', body, settings.DEFAULT_FROM_EMAIL, emails, fail_silently=True)
