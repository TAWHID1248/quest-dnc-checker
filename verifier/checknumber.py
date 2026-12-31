"""
CheckNumber.ai API client (https://docs.checknumber.ai).

Batch only: submit a file of numbers, poll the task, download a zip. Observed
live (Dec 2026): the zip holds <task>/all.csv with `number,activated` rows,
numbers come back without the leading '+', and `activated` is yes / no.
"""

import csv
import io
import re
import zipfile
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

import requests
from django.conf import settings

API_BASE = 'https://api.nchk.cc/v1'
TASK_TYPES = {'whatsapp': 'ws', 'airbnb': 'airbnb'}
MAX_NUMBERS = 1_000_000                     # provider limit per task
MAX_RESULT_BYTES = 200 * 1024 * 1024        # guard against a broken or hostile zip


class CheckNumberError(Exception):
    """Temporary or unknown problem; asking again later may work."""


class CheckNumberRejected(CheckNumberError):
    """The provider gave a definite no; retrying the same request will not help."""

    def __init__(self, status, detail=''):
        self.status = status
        super().__init__(f'HTTP {status}: {detail}')


@dataclass
class Task:
    task_id: str
    status: str
    done: int = 0
    result_url: str = ''
    cost: Decimal | None = None


def enabled() -> bool:
    return bool(settings.CHECKNUMBER_API_KEY)


def _call(method, path, timeout=30, **kwargs) -> dict:
    try:
        resp = requests.request(method, API_BASE + path, timeout=timeout,
                                headers={'X-API-Key': settings.CHECKNUMBER_API_KEY}, **kwargs)
    except requests.RequestException as exc:
        raise CheckNumberError(f'{path}: {type(exc).__name__}') from exc
    if 400 <= resp.status_code < 500 and resp.status_code not in (408, 429) or resp.status_code == 503:
        raise CheckNumberRejected(resp.status_code, resp.text[:300])
    if not resp.ok:
        raise CheckNumberError(f'{path}: HTTP {resp.status_code}')
    try:
        return resp.json()
    except ValueError as exc:
        raise CheckNumberError(f'{path}: response is not JSON') from exc


def _amount(data, key):
    try:
        return Decimal(data[key]['amount'])
    except (KeyError, TypeError, InvalidOperation):
        return None


def _task(data) -> Task:
    if not data.get('task_id'):
        raise CheckNumberError('response has no task_id')
    cost = _amount(data, 'actual_amount')
    return Task(
        task_id=data['task_id'],
        status=data.get('status', ''),
        done=(data.get('success') or 0) + (data.get('failure') or 0),
        result_url=data.get('result_url') or '',
        cost=_amount(data, 'estimated_amount') if cost is None else cost,
    )


def balance(timeout=30) -> Decimal:
    """Our remaining CheckNumber.ai balance in USD."""
    try:
        amount = Decimal(str(_call('GET', '/balance', timeout=timeout)['balance']))
    except (KeyError, TypeError, InvalidOperation) as exc:
        raise CheckNumberError('response has no balance') from exc
    if not amount.is_finite():
        raise CheckNumberError('response has no balance')
    return amount


def submit(service, numbers) -> Task:
    """Start a task for E.164 numbers. This spends our CheckNumber.ai balance."""
    payload = '\n'.join(numbers).encode()
    return _task(_call('POST', '/tasks', timeout=120, data={'task_type': TASK_TYPES[service]},
                       files={'file': ('numbers.txt', payload, 'text/plain')}))


def get_task(task_id) -> Task:
    return _task(_call('POST', '/gettasks', data={'task_id': task_id}))


def digits(number) -> str:
    return re.sub(r'\D', '', str(number))


def fetch_results(url) -> dict[str, bool]:
    """
    Download a finished task: {digits of the number: is registered}.

    Numbers without a clear yes/no are left out. The API key is not sent: the
    link is a pre-signed storage URL.
    """
    if not url.startswith('https://'):
        raise CheckNumberError('result link is not https')
    try:
        resp = requests.get(url, timeout=120)
        resp.raise_for_status()
    except requests.RequestException as exc:
        raise CheckNumberError(f'result download: {type(exc).__name__}') from exc
    return parse_results(resp.content)


def parse_results(content: bytes) -> dict[str, bool]:
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as z:
            info = next(i for i in z.infolist() if i.filename.rsplit('/', 1)[-1].lower() == 'all.csv')
            if info.file_size > MAX_RESULT_BYTES:
                raise CheckNumberError('result file is too large')
            text = z.read(info).decode('utf-8-sig')
        rows = csv.DictReader(io.StringIO(text))
        rows.fieldnames = [f.strip().lower() for f in rows.fieldnames or []]
        answers = {'yes': True, 'no': False}
        return {
            digits(r['number']): answers[a]
            for r in rows if (a := (r['activated'] or '').strip().lower()) in answers
        }
    except (zipfile.BadZipFile, StopIteration, KeyError, UnicodeDecodeError) as exc:
        raise CheckNumberError(f'unexpected result format: {type(exc).__name__}') from exc
