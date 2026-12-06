"""Account continuity from two authenticated console self-identification responses."""
from hashlib import sha256
import json
import re
from uuid import UUID

from .core import AccountMismatch


BASE = 'https://platform.deepseek.com'
PRINCIPAL_URLS = (BASE + '/auth-api/v0/users/current', BASE + '/api/v0/users/get_user_summary')
_TAG = re.compile(r'dsacct1_[0-9a-f]{64}')


def is_principal(value):
    return isinstance(value, str) and _TAG.fullmatch(value) is not None


def account_tag(data):
    """Only an explicit, canonical account UUID qualifies. Raw IDs stay in memory."""
    value = data.get('account_id') if isinstance(data, dict) else None
    if not isinstance(value, str) or len(value) != 36:
        return None
    try:
        uuid = UUID(value)
    except ValueError:
        return None
    if value.lower() != str(uuid) or uuid.int == 0:
        return None
    return 'dsacct1_' + sha256(b'platform.deepseek.com/account/v1\0' + uuid.bytes).hexdigest()


def matched_principal(tags):
    if len(tags) != 2 or not all(is_principal(tag) for tag in tags):
        return None
    if tags[0] != tags[1]:
        raise AccountMismatch('平台的两份账户主体记录不一致，请核验登录账户。')
    return tags[0]


def verify_observations(account, observations):
    if (not is_principal(account) or not isinstance(observations, dict)
            or set(observations) != {'current', 'summary'}
            or matched_principal((observations['current'], observations['summary'])) != account):
        raise AccountMismatch('只读核验的两份账号主体记录未能匹配。')
    return account


def browser_account_tag(response):
    """Read a fresh same-origin self record; decline unknown or cached contracts."""
    from .platform_keys import _strict_object, _reject_constant
    if (response.status != 200 or response.from_service_worker or response.url not in PRINCIPAL_URLS
            or response.request.redirected_from is not None):
        return None
    headers = response.headers
    length = headers.get('content-length')
    if (headers.get('content-type', '').split(';')[0].strip().lower() != 'application/json'
            or 'no-store' not in {v.strip().lower() for v in headers.get('cache-control', '').split(',')}
            or (length is not None and (not length.isascii() or not length.isdigit() or int(length) > 65536))):
        return None
    body = response.body()
    if len(body) > 65536:
        return None
    try:
        obj = json.loads(body, object_pairs_hook=_strict_object, parse_constant=_reject_constant)
        inner = obj['data']
        if type(obj['code']) is int and obj['code'] == 0 and type(inner['biz_code']) is int and inner['biz_code'] == 0:
            return account_tag(inner['biz_data'])
    except (KeyError, TypeError, ValueError, RecursionError):
        pass
    return None
