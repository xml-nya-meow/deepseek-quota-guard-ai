"""Bounded creation-to-observation cost reads; no account-wide fallback."""
from collections import deque
from datetime import date, datetime, timedelta
from decimal import Decimal, localcontext
from hashlib import sha256
import json
import time
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4
import zlib

from . import MAX_INVENTORY_KEYS
from .core import TZ
from .cost_parser import parse_cost_response
from .platform_http import CostReadError, MAX_ADAPTIVE_KEYS, normalize_cost_scope


CHUNK_DAYS = 30
MAX_REQUESTS = 256
# Native one-shot adapters keep their original shared time budget.
MAX_READ_SECONDS = 45
# Keep the current day and the preceding week in one exact live query. Older
# blocks have stable boundaries, including when a ledger reopens on a new day.
RECENT_DAYS = 7
HISTORY_DAYS = CHUNK_DAYS - RECENT_DAYS
ROUND_TARGET_SECONDS = 75


def encode_checkpoint(state):
    """The same compact blob goes through IPC and into its own SQLite table."""
    return zlib.compress(json.dumps(state, separators=(',', ':')).encode(), level=1)


def decode_checkpoint(blob):
    if not blob or isinstance(blob, dict):
        return blob or {}
    if not isinstance(blob, bytes):
        return {}
    try:
        state = json.loads(zlib.decompress(blob))
    except (ValueError, zlib.error):
        return {}
    return state if isinstance(state, dict) else {}


def creation_periods(origins, end_date, observed_wall):
    try:
        last = date.fromisoformat(end_date)
        if (not isinstance(origins, dict) or not origins
                or type(observed_wall) not in (int, float)
                or datetime.fromtimestamp(observed_wall, TZ).date() != last):
            raise ValueError()
        normalize_cost_scope(list(origins), max_keys=MAX_INVENTORY_KEYS)
        periods = {}
        for key, stamp in origins.items():
            if type(stamp) is not int or not 0 < stamp <= observed_wall:
                raise ValueError()
            first = datetime.fromtimestamp(stamp, TZ).date()
            if first > last:
                raise ValueError()
            periods[key] = {'created_at': stamp, 'start_date': first.isoformat(),
                            'end_date': last.isoformat()}
        return periods
    except (ValueError, TypeError, OverflowError, OSError):
        raise CostReadError('创建日期证据不完整或无效，未应用创建以来费用。',
                            reason_code='LIFETIME_METADATA_INVALID') from None


def _read_plan(periods):
    groups = {}
    for key, period in periods.items():
        groups.setdefault((period['start_date'], period['end_date']), []).append(key)
    plan = []
    for (first, last), keys in sorted(groups.items()):
        cursor, finish = date.fromisoformat(first), date.fromisoformat(last)
        while cursor <= finish:
            end = min(cursor + timedelta(days=CHUNK_DAYS - 1), finish)
            plan.append((cursor.isoformat(), end.isoformat(), tuple(sorted(keys))))
            if len(plan) > MAX_REQUESTS:
                raise CostReadError('创建以来查询超过本轮分段上限，未截断或应用部分累计。',
                                    reason_code='LIFETIME_QUERY_LIMIT')
            cursor = end + timedelta(days=1)
    return plan


def _read_segment(reader, start, end, keys):
    url, payload = reader.read(start, end, tracking_ids=list(keys))
    return _parse_segment(url, payload, start, end, keys)


def _parse_segment(url, payload, start, end, keys):
    try:
        amounts = parse_cost_response(payload, url, start, end, tracking_ids=keys)
    except CostReadError as exc:
        if exc.reason_code != 'NO_USAGE_DATA':
            raise
        amounts = {}
    digest = sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()
    return amounts, digest


def _candidate_limit(reader, max_requests):
    # A throttled round probes only its first key.
    return MAX_ADAPTIVE_KEYS if max_requests > 1 and callable(getattr(type(reader), 'read_available', None)) else 1


def _read_candidates(reader, start, end, keys, observed, remaining):
    if (remaining >= 2 and len(keys) > 1 and getattr(reader, 'can_read_pair', False) is True):
        pair = keys[:2]
        receipts = reader.read_pair([(start, end, key) for key in pair])
        if len(receipts) != len(pair):
            raise CostReadError('双页费用回执不完整。', reason_code='COST_SCOPE_MISMATCH')
        totals, digests, observations = {}, {}, {}
        for key, (url, payload, began) in zip(pair, receipts):
            amounts, digest = _parse_segment(url, payload, start, end, [key])
            totals.update(amounts)
            digests[key] = digest
            observations[key] = began
        return pair, totals, digests, observations, len(receipts)
    if len(keys) == 1:
        amounts, digest = _read_segment(reader, start, end, keys)
        scope = keys
    else:
        url, payload = reader.read_available(start, end, tracking_ids=list(keys))
        actual = parse_qs(urlsplit(url).query).get('api_key_tracking_id', [])
        if sorted(actual) == sorted(keys):
            scope = keys
        elif actual == [keys[0]]:
            scope = keys[:1]
        else:
            raise CostReadError('费用回执与本次允许的 Key 范围不一致。', reason_code='COST_SCOPE_MISMATCH')
        amounts, digest = _parse_segment(url, payload, start, end, scope)
    return scope, amounts, dict.fromkeys(scope, digest), dict.fromkeys(scope, observed), 1


def _observation_source(content, previous_content, previous_source):
    if content == previous_content and previous_source:
        return previous_source
    # Start a new observed lineage when a checkpoint has been lost. Continued
    # reads of identical evidence reuse its source, including after a restart.
    prefix = previous_source or uuid4().hex
    return sha256((prefix + content).encode()).hexdigest()


def read_scoped_period_round(reader, start, end, keys, rotation, *, started_monotonic,
                             max_requests=MAX_REQUESTS, target_seconds=ROUND_TARGET_SECONDS):
    """Read the legacy ledger's exact configured range using visible controls."""
    ordered = sorted(keys)
    cursor = rotation.get('last_key', '')
    split = next((i for i, key in enumerate(ordered) if key > cursor), 0)
    totals, evidence, first_observed = {}, {}, None
    pending = ordered[split:] + ordered[:split]
    limit = _candidate_limit(reader, max_requests)
    requests = 0
    while pending and requests < max_requests:
        if requests and time.monotonic() - started_monotonic >= target_seconds:
            break
        observed = (time.time(), time.monotonic())
        rotation['last_key'] = pending[0]
        actual, amounts, digests, observations, used = _read_candidates(
            reader, start, end, pending[:limit], observed, max_requests - requests)
        requests += used
        rotation['last_key'] = actual[-1]
        del pending[:len(actual)]
        evidence.update(digests)
        if amounts:
            totals.update(amounts)
            if first_observed is None:
                first_observed = min((observations[key] for key in amounts), key=lambda t:t[1])
    if not totals:
        raise CostReadError('指定受管 Key 在所选期间暂无费用明细。', reason_code='NO_USAGE_DATA', retryable=True)
    content = sha256(json.dumps([start, end, ordered, evidence], sort_keys=True).encode()).hexdigest()
    source = _observation_source(content, rotation.get('content'), rotation.get('source'))
    rotation.update(content=content, source=source)
    return totals, source, first_observed


def _rolling_segments(period):
    start = date.fromisoformat(period['start_date'])
    end = date.fromisoformat(period['end_date'])
    while (end - start).days >= CHUNK_DAYS:
        next_start = start + timedelta(days=HISTORY_DAYS)
        yield start.isoformat(), (next_start - timedelta(days=1)).isoformat(), False
        start = next_start
    yield start.isoformat(), end.isoformat(), True


def read_lifetime_round(reader, periods, names, account_id, checkpoint, *, emit,
                        started_monotonic, max_requests=MAX_REQUESTS,
                        target_seconds=ROUND_TARGET_SECONDS, retry_turns=None):
    """Advance a bounded round. The caller saves the returned checkpoint only
    after a second inventory and creation-time check. Every open interval used
    in a published total was read in this call. Prior open intervals never seal
    themselves, even when their last day is now in the past.
    """
    prior = decode_checkpoint(checkpoint)
    if prior.get('account_id') != account_id:
        prior = {}
    records = {}
    intervals = {}
    history = []
    current = []
    # Scheduling hints for failed reads carry no amounts, receipts or authority.
    retry_turns = {} if retry_turns is None else retry_turns
    sequence = prior.get('sequence', 0)
    first_turn = max(sequence, max(retry_turns.values(), default=0))
    missing = {}
    for key, period in sorted(periods.items()):
        saved = prior.get('records', {}).get(key, {})
        if saved.get('created_at') != period['created_at'] or saved.get('name') != names[key]:
            saved = {}
        cells = {}
        records[key] = {'created_at': period['created_at'], 'name': names[key], 'cells': cells}
        intervals[key] = list(_rolling_segments(period))
        missing[key] = 0
        for start, end, live in intervals[key]:
            cell = saved.get('cells', {}).get(start, {})
            # A moving tail with a different end may only carry its turn in
            # the queue. A historical slot must have been read as history.
            if cell.get('end') == end and cell.get('live') is live:
                cells[start] = cell
            turn = max(cell.get('turn', 0), retry_turns.get((key, start, end), 0))
            item = (turn, key, start, end)
            if live:
                current.append(item)
            else:
                if cells.get(start, {}).get('amount') is None:
                    missing[key] += 1
                history.append(item)
    # Oldest attempt first. Among unseen segments finish one key's history
    # first, so a large roster can produce usable totals during backfill.
    backfill = [item for item in history
                if records[item[1]]['cells'].get(item[2], {}).get('amount') is None]
    oldest_verified = min((item for item in history
                           if records[item[1]]['cells'].get(item[2], {}).get('amount') is not None),
                          default=None)
    # Check one previously verified block per round. Rotate this audit even
    # when an unrelated Key has permanently empty historical intervals.
    history = deque(sorted(backfill))
    current.sort()
    limit = _candidate_limit(reader, max_requests)
    live_reads = {}
    count = len(current) + len(history) + int(oldest_verified is not None)
    emit('lifetime_query_planned', count=len(periods), segment_count=count)
    requests = 0
    while requests < min(max_requests, count):
        ordinal = requests + 1
        if (not current and not history and oldest_verified is None
                or ordinal > 1 and time.monotonic() - started_monotonic >= target_seconds):
            break
        ready_index = next((i for i, (_, key, _, _) in enumerate(current) if not missing[key]), None)
        # Reserve regular turns for history, including already witnessed blocks.
        # The persisted sequence also rotates when a slow round fits one request.
        have_history = bool(history) or oldest_verified is not None
        # During backfill, sample current intervals regularly as well. Once a
        # complete total is within reach, give its live interval two of three
        # turns. On a slow machine the rotation continues in the next process.
        turn = first_turn + ordinal - 1
        live_turn = turn % 3 != 1 if ready_index is not None else turn % 3 == 0
        live = bool(current) and (not have_history or live_turn)
        if live:
            _, key, start, end = current.pop(ready_index if ready_index is not None else 0)
        elif oldest_verified is not None and (not history or turn % 12 < 3):
            _, key, start, end = oldest_verified
            oldest_verified = None
        else:
            _, key, start, end = history.popleft()
        candidates = [key]
        if live and limit > 1 and not missing[key]:
            for _, other_key, other_start, other_end in current:
                if other_start == start and other_end == end and not missing[other_key]:
                    candidates.append(other_key)
                    if len(candidates) == limit:
                        break
        emit('lifetime_segment_started', segment_index=ordinal, segment_count=count,
             count=len(candidates), start_date=start, end_date=end)
        observed = (time.time(), time.monotonic())
        try:
            actual, amounts, digests, observations, used = _read_candidates(
                reader, start, end, candidates, observed, max_requests - requests)
        except CostReadError as exc:
            if exc.retryable:
                retry_turns[(key, start, end)] = turn + 1
            raise
        if len(actual) > 1:
            consumed = set(actual[1:])
            current = [item for item in current if item[1] not in consumed]
        requests += used
        sequence += used
        for key in actual:
            retry_turns.pop((key, start, end), None)
            amount = amounts.get(key)
            cells = records[key]['cells']
            if live:
                live_reads[key] = observations[key]
            else:
                was_missing = cells.get(start, {}).get('amount') is None
                missing[key] += int(amount is None) - int(was_missing)
            cells[start] = {'turn': sequence, 'end': end, 'live': live,
                            'amount': None if amount is None else format(amount, 'f'),
                            'digest': digests[key]}
        emit('lifetime_segment_completed', segment_index=ordinal, segment_count=count,
             count=len(amounts), missing_count=len(actual) - len(amounts))
    with localcontext() as context:
        context.prec = 50
        totals = {}
        sources = {}
        for key in sorted(live_reads):
            if missing[key]:
                continue
            cells = records[key]['cells']
            if any(cells[start]['amount'] is None for start, _, _ in intervals[key]):
                continue
            totals[key] = sum((Decimal(cells[start]['amount']) for start, _, _ in intervals[key]), Decimal(0))
            sources[key] = [(start, end, cells[start]['digest']) for start, end, _ in intervals[key]]
    content = prior.get('content', '')
    source = prior.get('source', '')
    if totals:
        digest = sha256(json.dumps([account_id, periods, sources], sort_keys=True).encode()).hexdigest()
        if digest != content:
            # A freshly re-observed subset may rotate A -> B -> A. Preserve
            # repeat-read idempotency and distinguish it from replaying old A.
            source = _observation_source(digest, content, source)
            content = digest
    new_checkpoint = {'account_id': account_id, 'sequence': sequence, 'records': records,
                      'content': content, 'source': source}
    # Only the open intervals of the returned keys contribute to action age.
    # This conservative timestamp precedes even the model's first page action.
    first_live_read = min((live_reads[key] for key in totals), key=lambda pair: pair[1], default=None)
    return totals or None, source if totals else '', new_checkpoint, first_live_read


def read_lifetime_costs(reader, periods, *, emit=None, started_monotonic=None,
                        max_read_seconds=MAX_READ_SECONDS):
    """Return only totals whose every requested segment has key evidence.

    An empty successful response is not a zero. Missing any segment removes
    that key's accumulated amount rather than presenting a lower bound as a
    complete lifetime total. A malformed response aborts the whole observation.
    """
    emit = emit or (lambda *_args, **_kwargs: None)
    # Local CPU model operations need a longer but still bounded shared budget.
    # The default retains the native-reader budget for legacy adapter callers.
    if type(max_read_seconds) not in (int, float) or not 0 < max_read_seconds <= 540:
        raise ValueError('invalid lifetime read budget')
    plan = _read_plan(periods)
    started = time.monotonic() if started_monotonic is None else started_monotonic
    totals = {key: Decimal(0) for key in periods}
    complete = set(periods)
    sources = []
    emit('lifetime_query_planned', count=len(periods), segment_count=len(plan))

    def check_time():
        if time.monotonic() - started >= max_read_seconds:
            raise CostReadError('创建以来查询超过本轮时限，未应用部分累计；请保留原账本。',
                                reason_code='LIFETIME_QUERY_TIMEOUT', retryable=True)

    with localcontext() as context:
        context.prec = 50
        for ordinal, (start, end, keys) in enumerate(plan, 1):
            check_time()
            emit('lifetime_segment_started', segment_index=ordinal, segment_count=len(plan),
                 count=len(keys), start_date=start, end_date=end)
            amounts, digest = _read_segment(reader, start, end, keys)
            check_time()
            complete.difference_update(set(keys) - set(amounts))
            for key, amount in amounts.items():
                totals[key] += amount
            sources.append({'start': start, 'end': end, 'scope': keys,
                            'payload_sha256': digest})
            emit('lifetime_segment_completed', segment_index=ordinal, segment_count=len(plan),
                 count=len(amounts), missing_count=len(set(keys) - set(amounts)))
        check_time()
    if not complete:
        raise CostReadError('受管 Key 的创建以来费用尚无完整分段证据；未知时段未按零元计算。',
                            reason_code='LIFETIME_PERIOD_INCOMPLETE', retryable=True)
    digest = sha256(json.dumps({'fee_basis': 'key_lifetime', 'key_periods': periods,
                               'segments': sources}, sort_keys=True).encode()).hexdigest()
    return {key: totals[key] for key in sorted(complete)}, digest
