"""Stage-bound local model operations on the existing isolated console page.

The host prepares only generic pages. Every target control and confirmation is
chosen by the model. A request route checks read scope and the final mutation;
it never repairs a model-selected target or creates a replacement request.
"""
from __future__ import annotations

from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from decimal import Decimal
from functools import partial
import json
import re
import time
from urllib.parse import parse_qs, urlsplit
from playwright.sync_api import Error as PlaywrightError

from . import MAX_INVENTORY_KEYS
from .core import GuardError
from .platform_http import BASE, COST_PATH, CostReadError, cost_url, normalize_cost_scope, MAX_BODY_BYTES
from .platform_http import MAX_ADAPTIVE_KEYS, read_retry_after
from .platform_keys import EDIT_URL, DeleteTarget
from .operator_contract import MODEL_TOOLS, validate_action, public_ready
from .operator_runtime import OperatorError
from .operator_layout import ObservedStep

STAGE_SECONDS = 180
MAX_ACTIONS = 20
_READ_API_PATHS = frozenset({
    '/api/v0/users/get_api_keys', '/auth-api/v0/users/current',
    '/api/v0/users/get_user_summary', '/api/v0/client/settings',
})
# Observed session validation, not a management mutation. All other POSTs are
# denied while the operator owns the page (including create/edit/logout).
_SESSION_CHECK_PATH = '/auth-api/v0/users/auth_token/check_device'
_STATIC_TYPES = frozenset({'script', 'stylesheet', 'image', 'font', 'media', 'manifest'})
_FULL_ID = re.compile(r'(?<![a-zA-Z0-9_-])[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}(?![a-zA-Z0-9_-])')
_CONFIRMED_NAME = re.compile(
    r'^[ \t]*(?:(?:api[ _-]*)?key[ _-]*(?:name|名称|名稱)|密钥名称|金鑰名稱|名称|名稱|name)'
    r'[ \t]*(?:[:：][ \t]*(?:\n[ \t]*)?|\n[ \t]*)([^\r\n]+)$', re.IGNORECASE | re.MULTILINE)
_REASONS = {
    'KEY_LAST_NORMAL_RETAINED': '自动管理已保留最后一枚普通 Key。',
    'AI_OPERATOR_BLOCKED': '本地 AI 未能完成当前页面操作，管理已暂停；请查看诊断记录。',
    'AI_OPERATOR_TIMEOUT': '本地 AI 页面操作超过本轮时限，已停止继续操作。',
    'AI_OPERATOR_ACTION_LIMIT': '本地 AI 页面操作达到步骤上限，已停止继续操作。',
    'AI_OPERATOR_SCOPE_REJECTED': '网页请求的目标或范围不符合本次任务，已阻止发送。',
    'AI_OPERATOR_WRITE_REJECTED': '网页写入请求未通过目标与一次性许可校验，已阻止发送。',
    'AI_OPERATOR_STALE_REFERENCE': '页面控件已变化，需要重新观察。',
    'AI_OPERATOR_PAGE_CHANGED': '页面离开本次阶段或登录失效，请重新核验登录。',
    'AI_OPERATOR_ACTION_FAILED': '网页动作未完成，需要重新观察；尚未据此确认任何删除。',
    'AI_OPERATOR_UNSUPPORTED': '本地 AI 请求了不支持的操作，已停止。',
    'AI_OPERATOR_RESPONSE_INVALID': '网页费用响应未通过格式检查，本次费用未应用。',
    'AI_OPERATOR_RESULT_UNKNOWN': '删除请求可能已经发送，结果待核实；禁止自动重试。',
}


class WebOperatorError(GuardError):
    def __init__(self, reason_code, *, may_have_submitted=False):
        self.reason_code = reason_code if reason_code in _REASONS else 'AI_OPERATOR_ACTION_FAILED'
        self.may_have_submitted = bool(may_have_submitted)
        super().__init__(_REASONS[self.reason_code])


def _remaining(deadline, cap=10):
    left = deadline - time.monotonic()
    if left <= 0:
        raise WebOperatorError('AI_OPERATOR_TIMEOUT')
    return min(left, cap)


def _strict_json(raw):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError('duplicate field')
            result[key] = value
        return result
    def constant(_):raise ValueError('non-finite number')
    return json.loads(raw, parse_float=Decimal, object_pairs_hook=pairs, parse_constant=constant)


def _public_value(value):
    value = re.sub(r'(?i)sk-[a-z0-9_*.-]+', '[KEY REDACTED]', str(value))
    return re.sub(r'(?i)Bearer\s+[^\s,;"<>]+', '[AUTH REDACTED]', value)


def _same_origin(url):
    try:
        p = urlsplit(url)
        return p.scheme == 'https' and p.netloc == 'platform.deepseek.com' and not p.fragment
    except (TypeError, ValueError):
        return False


def _query(url):
    return {key: tuple(sorted(values)) for key, values in parse_qs(
        urlsplit(url).query, keep_blank_values=True, strict_parsing=True).items()}


def same_cost_request(actual, expected):
    try:
        return (_same_origin(actual) and urlsplit(actual).path == COST_PATH
                and _query(actual) == _query(expected))
    except (ValueError, TypeError):
        return False


def _forward_once(route, *, timeout_ms):
    """Forward this browser-originated request once, never follow a redirect.

    A redirect can bypass Playwright's subsequent route callbacks. Therefore
    the approved original request uses fetch with redirects/retries disabled,
    and only a non-redirect response is returned to the renderer. There is no
    new request body, alternate target or fallback send on this path.
    """
    response = None
    try:
        response = route.fetch(max_redirects=0,max_retries=0,timeout=timeout_ms)
        if response.url != route.request.url or 300 <= response.status < 400:
            raise WebOperatorError('AI_OPERATOR_SCOPE_REJECTED')
        # APIResponse.body is decoded. Do not retain wire compression/length
        # headers while fulfilling those decoded bytes to the browser.
        headers = {k:v for k,v in response.headers.items()
                   if k.lower() not in {'content-encoding','content-length','transfer-encoding'}}
        route.fulfill(status=response.status,headers=headers,body=response.body())
    finally:
        if response is not None:
            response.dispose()


def _install_write_boundary(context):
    """Keep delayed page retries blocked even after a model stage finishes.

    Installed only after interactive login. A new login disposes this context.
    The active stage forwards approved original requests itself. The remaining
    lower route grants no fee or write requests, including delayed retries.
    """
    if getattr(context, '_operator_write_boundary', None) is not None:
        return
    def boundary(route):
        request = route.request
        method = request.method.upper()
        path = urlsplit(request.url).path
        try:
            if _same_origin(request.url) and method in ('GET', 'HEAD'):
                if (path in _READ_API_PATHS or
                        request.resource_type in _STATIC_TYPES and not path.startswith(('/api/','/auth-api/')) or
                        request.is_navigation_request() and path in ('/api_keys','/usage')):
                    return _forward_once(route,timeout_ms=20000)
            if (_same_origin(request.url) and method == 'POST'
                    and path == _SESSION_CHECK_PATH):
                return _forward_once(route,timeout_ms=20000)
        except Exception:
            pass
        try:route.abort('blockedbyclient')
        except Exception:pass
    context.route('**/*', boundary)
    # WebSockets and service workers must not bypass HTTP request authorization.
    if hasattr(context, 'route_web_socket'):
        context.route_web_socket('**/*', lambda socket: socket.close(code=1008, reason='Operation boundary'))
    context._operator_write_boundary = boundary


class OperatorRequestGate:
    """One stage, one origin, one fixed read scope or one once-only mutation."""
    def __init__(self, page, *, expected_cost=None, prepared=None, permit=None,
                 inventory=(), deadline=None, emit=None):
        self.page = page
        self.expected_cost = expected_cost
        self.batch_read = False
        self.prepared = prepared
        self.permit = permit
        self.inventory = tuple(inventory)
        self.deadline = deadline or time.monotonic() + STAGE_SECONDS
        self.emit = emit or (lambda *_a, **_k: None)
        self.sent = False
        self.attempted = False
        self.violation = None
        self.last_rejection = None
        self.response = None
        self.response_error = None
        self.retry_after_seconds = None
        self.response_retryable = False
        self.write_completed = False
        self.model_action_started = False
        self.confirmation_conflict = False
        self.target_row_selected = False
        self.inflight = set()
        self._write_request = None
        self._read_requests = set()
        self._callback = self.route
        self._response_callback = self.capture_response
        self._popup_callback = self.close_popup
        self._failed_callback = self.request_failed
        self._download_callback = lambda download: download.cancel()
        self.read_peer = None

    def activate(self, confirmation_text):
        self.model_action_started = True
        if not isinstance(self.prepared, DeleteTarget) or not confirmation_text:
            return
        # The visible confirmation may close before the browser sends its POST.
        # Latch conflicting identity for this stage, without interpreting a button
        # label or preventing cancellation. An incidental request UUID is not a key.
        inventory_ids = {item.casefold() for item in self.inventory}
        target_id = self.prepared.tracking_id.casefold()
        for match in _CONFIRMED_NAME.finditer(confirmation_text):
            value = match.group(1).strip()
            unquoted = value[1:-1] if (value[:1], value[-1:]) in (
                ('"', '"'), ("'", "'"), ('“', '”'), ('「', '」')) else value
            if self.prepared.name not in (value, unquoted):
                self.confirmation_conflict = True
        for match in _FULL_ID.finditer(confirmation_text):
            value = match.group().casefold()
            preceding = confirmation_text[:match.start()].rstrip(' \t\n|:：#=')
            named_target = bool(self.prepared.name) and preceding.endswith(self.prepared.name)
            associated = (value in inventory_ids or named_target
                          or re.search(r'(?:tracking[\s_-]*id|跟踪\s*ID|追蹤\s*ID)$', preceding, re.I))
            if associated and value != target_id:
                self.confirmation_conflict = True

    def request_started(self, request):
        if request.resource_type in ('fetch', 'xhr') and _same_origin(request.url):
            self.inflight.add(request)

    def request_finished(self, request):
        self.inflight.discard(request)

    def check_error(self):
        if self.violation:
            raise WebOperatorError(self.violation, may_have_submitted=self.sent)
        if self.response_error:
            raise CostReadError('本次 AI 操作取得的费用响应不可用，请重新核验登录和网络。',
                                reason_code=self.response_error, retryable=self.response_retryable,
                                retry_after=self.retry_after_seconds)

    def _reject(self, route, reason, *, fatal=True, empty=False):
        self.last_rejection = reason
        if fatal:self.violation = reason
        self.emit('operator_request_rejected', reason_code=reason, phase='request_boundary')
        if empty:
            # Page bootstrap may ask for account-wide costs. Never send that
            # request; an explicit local rejection keeps target controls usable.
            route.fulfill(status=403, content_type='application/json', body='{"code":403,"msg":"scope required"}')
        else:
            route.abort('blockedbyclient')

    def route(self, route):
        request = route.request
        try:
            _remaining(self.deadline)
            if not _same_origin(request.url):
                # Background analytics/fonts are never sent, but their absence
                # is not itself proof that the business page is unusable.
                # Navigation/popups still invalidate the active operation.
                return self._reject(route, 'AI_OPERATOR_SCOPE_REJECTED',
                                    fatal=request.is_navigation_request())
            try:
                if request.frame.page is not self.page:
                    return self._reject(route, 'AI_OPERATOR_SCOPE_REJECTED')
            except Exception:
                return self._reject(route, 'AI_OPERATOR_SCOPE_REJECTED')
            path = urlsplit(request.url).path
            method = request.method.upper()
            if path in (COST_PATH, '/api/v0/usage/by_api_key/amount'):
                if method != 'GET':
                    return self._reject(route, 'AI_OPERATOR_SCOPE_REJECTED')
                expected = self.expected_cost
                if path != COST_PATH:
                    # Token amount is not necessary for fee authority.
                    return self._reject(route, 'AI_OPERATOR_SCOPE_REJECTED', fatal=False, empty=True)
                if expected and self.model_action_started and same_cost_request(request.url, expected):
                    self._read_requests.add(request)
                    return _forward_once(route,timeout_ms=int(_remaining(self.deadline,20)*1000))
                supplied = parse_qs(urlsplit(request.url).query).get('api_key_tracking_id', [])
                allowed = parse_qs(urlsplit(expected or '').query).get('api_key_tracking_id', [])
                wrong_target = bool(supplied and set(supplied) - set(allowed))
                # Some visually similar tables submit each row immediately.
                # An intermediate single-key GET must neither reach the server
                # nor make us spend the rest of this stage trying more rows.
                partial = self.batch_read and self.model_action_started and bool(supplied) and set(supplied) < set(allowed)
                return self._reject(route, 'AI_OPERATOR_SCOPE_REJECTED', fatal=wrong_target or partial, empty=True)
            if method in ('GET', 'HEAD'):
                if path.startswith(('/api/', '/auth-api/')) and path not in _READ_API_PATHS:
                    return self._reject(route, 'AI_OPERATOR_SCOPE_REJECTED')
                if request.is_navigation_request() and path not in ('/api_keys', '/usage'):
                    return self._reject(route, 'AI_OPERATOR_PAGE_CHANGED')
                if (not request.is_navigation_request() and path not in _READ_API_PATHS
                        and request.resource_type not in _STATIC_TYPES):
                    return self._reject(route, 'AI_OPERATOR_SCOPE_REJECTED')
                return _forward_once(route,timeout_ms=int(_remaining(self.deadline,20)*1000))
            if method == 'POST' and path == _SESSION_CHECK_PATH:
                return _forward_once(route,timeout_ms=int(_remaining(self.deadline,20)*1000))
            if method != 'POST' or request.url != EDIT_URL or self.prepared is None or self.permit is None:
                return self._reject(route, 'AI_OPERATOR_WRITE_REJECTED')
            if not self.model_action_started or self.confirmation_conflict:
                return self._reject(route, 'AI_OPERATOR_WRITE_REJECTED')
            if self.attempted or self.sent or self.page.url != BASE + '/api_keys':
                return self._reject(route, 'AI_OPERATOR_WRITE_REJECTED')
            if not isinstance(self.prepared, DeleteTarget):
                return self._reject(route, 'AI_OPERATOR_WRITE_REJECTED')
            body = request.post_data
            if not isinstance(body, str) or len(body.encode('utf-8')) > 4096:
                return self._reject(route, 'AI_OPERATOR_WRITE_REJECTED')
            actual = _strict_json(body)
            expected_body = {'action': 'delete', 'name': None,
                             'redacted_key': self.prepared.sensitive_id,
                             'created_at': self.prepared.created_at,
                             'tracking_id': self.prepared.tracking_id}
            if actual != expected_body or type(actual.get('created_at')) is not int:
                return self._reject(route, 'AI_OPERATOR_WRITE_REJECTED')
            self.attempted = True
            self.permit.prepare_browser_request(request, self.prepared.tracking_id, self.inventory)
            self.permit.ready.set()
            self.emit('operator_submission_waiting', phase='permit_ready')
            if not self.permit.decided.wait(_remaining(self.deadline, 20)) or not self.permit.allowed:
                return self._reject(route, 'AI_OPERATOR_WRITE_REJECTED')
            # No model inference, page navigation or target replacement occurs
            # between the existing short-lived permit and the actual request.
            self.permit.consume_for_click()
            self.sent = True  # conservative if transport subsequently fails
            self._write_request = request
            _forward_once(route,timeout_ms=int(_remaining(self.deadline,20)*1000))
            self.emit('operator_submission_dispatched', phase='may_submit', count=1)
        except Exception as exc:
            if self.sent:
                self.violation = 'AI_OPERATOR_RESULT_UNKNOWN'
            elif self.attempted and getattr(exc, 'reason_code', None) == 'KEY_LAST_NORMAL_RETAINED':
                self.violation = 'KEY_LAST_NORMAL_RETAINED'
            else:
                self.violation = 'AI_OPERATOR_WRITE_REJECTED' if self.prepared else 'AI_OPERATOR_SCOPE_REJECTED'
            try:route.abort('blockedbyclient')
            except Exception:pass

    def capture_response(self, response):
        if self.sent and response.request is self._write_request:
            # A response status alone does not establish successful deletion.
            # Independent inventory verification remains the only result proof.
            try:
                if response.url != EDIT_URL or response.status != 200:
                    raise ValueError('write status')
                if response.headers.get('content-type','').partition(';')[0].strip().lower() != 'application/json':
                    raise ValueError('write media')
                raw = response.body()  # waits for the full body, not just headers
                if len(raw) > MAX_BODY_BYTES:raise ValueError('write size')
                result = _strict_json(raw)
                if not isinstance(result,dict) or type(result.get('code')) is not int or result['code'] != 0:
                    raise ValueError('write envelope')
                data = result.get('data')
                if (not isinstance(data,dict) or type(data.get('biz_code')) is not int
                        or data['biz_code'] != 0 or 'biz_data' not in data
                        or data['biz_data'] is not None and not isinstance(data['biz_data'],dict)):
                    raise ValueError('write business')
                self.write_completed = True
            except Exception:
                self.violation = 'AI_OPERATOR_RESULT_UNKNOWN'
            return
        if (not self.expected_cost or response.request not in self._read_requests
                or not same_cost_request(response.url, self.expected_cost)):return
        try:
            if response.status in (401, 403):
                self.response_error = 'AUTH_REQUIRED';return
            if self.batch_read and response.status in (400, 422):
                self.response_retryable = True
                self.response_error = 'AI_OPERATOR_UNSUPPORTED';return
            if response.status != 200:
                self.response_retryable = response.status == 429 or response.status >= 500
                self.retry_after_seconds = read_retry_after(response.headers.get('retry-after'))
                self.response_error = 'HTTP_ERROR';return
            if response.headers.get('content-type', '').partition(';')[0].strip().lower() != 'application/json':
                raise ValueError('media type')
            raw = response.body()
            if len(raw) > MAX_BODY_BYTES:raise ValueError('body limit')
            self.response = (self.expected_cost, _strict_json(raw))
            self.emit('operator_cost_response_observed', phase='READ', bytes=len(raw), http_status=200)
        except Exception:
            self.response_error = 'RESPONSE_NOT_JSON'

    def request_failed(self, request):
        self.request_finished(request)
        if request is self._write_request:
            self.violation = 'AI_OPERATOR_RESULT_UNKNOWN'

    def close_popup(self, page):
        if page is not self.page and page is not self.read_peer:
            self.violation = 'AI_OPERATOR_PAGE_CHANGED'
            try:page.close()
            except Exception:pass

    def __enter__(self):
        _install_write_boundary(self.page.context)
        # A paired READ owns just this page. The context boundary still rejects
        # unexpected fee/write requests from idle pages, popups and late retries.
        self.route_owner = self.page if self.read_peer is not None else self.page.context
        self.route_owner.route('**/*', self._callback)
        self.page.on('response', self._response_callback)
        self.page.on('request', self.request_started)
        self.page.on('requestfinished', self.request_finished)
        self.page.on('requestfailed', self._failed_callback)
        self.page.on('download', self._download_callback)
        self.page.context.on('page', self._popup_callback)
        return self

    def __exit__(self, *_):
        self.route_owner.unroute('**/*', self._callback)
        self.page.remove_listener('response', self._response_callback)
        self.page.remove_listener('request', self.request_started)
        self.page.remove_listener('requestfinished', self.request_finished)
        self.page.remove_listener('requestfailed', self._failed_callback)
        self.page.remove_listener('download', self._download_callback)
        self.page.context.remove_listener('page', self._popup_callback)


# This observer never uses the task target. Secret cells are removed by their
# column heading before text extraction; known credential patterns are scrubbed
# again as defense in depth. Full IDs come only from the public Tracking field.
_OBSERVE_JS = r"""(includeTables = false) => {
 const visible=e=>e.isConnected&&e.getClientRects().length&&getComputedStyle(e).visibility!=='hidden';
 const scrub=s=>(s||'').replace(/sk-[A-Za-z0-9_*.-]+/gi,'[KEY REDACTED]').replace(/Bearer\s+[^\s,;"<>]+/gi,'[AUTH REDACTED]');
 const privateHeading = label => /^(?:key|secret|api[ _-]?key|密钥|金鑰)$/i.test((label || '').trim());
 const secretCell=e=>{const td=e.closest('td,th');if(!td)return false;const t=td.closest('table');
    const first=t?.tHead?.rows[t.tHead.rows.length-1] || t?.rows[0];
    const h=first?.cells[td.cellIndex];return h?.tagName==='TH' && privateHeading(h.textContent);};
 const text=e=>{if(!e)return '';if(secretCell(e))return '[KEY REDACTED]';const c=e.cloneNode(true);
   const originalRows=e.matches('tr')?[e]:Array.from(e.querySelectorAll('tr'));
   const clonedRows=c.matches('tr')?[c]:Array.from(c.querySelectorAll('tr'));
   originalRows.forEach((r,i)=>Array.from(r.cells||[]).forEach((td,j)=>{if(secretCell(td)&&clonedRows[i]?.cells[j])clonedRows[i].cells[j].textContent='[KEY REDACTED]';}));
    for(const n of c.querySelectorAll('script,style,input[type=password],input[type=hidden],[data-sensitive],[hidden],[aria-hidden="true"]'))n.remove();
   const walker=document.createTreeWalker(c,NodeFilter.SHOW_TEXT);const parts=[];let current;
   while(current=walker.nextNode()){const value=current.textContent.trim();if(value)parts.push(value)}
   return scrub(parts.join(' | ')).replace(/\s+/g,' ').trim();};
 const modal=Array.from(document.querySelectorAll('dialog[open],[role=dialog][aria-modal=true],[role=alertdialog][aria-modal=true]')).find(visible);
 const controls=Array.from(document.querySelectorAll('button,a[href],input:not([type=hidden]):not([type=password]),select,[role=button],[role=checkbox],[role=option],[role=menuitem],[tabindex="0"]'));
 const nodes=[];window.__quotaOperatorNodes=[];
  for(const el of controls){if(!visible(el)||secretCell(el)||el.closest('[data-sensitive],[hidden],[aria-hidden="true"]')||(modal&&!modal.contains(el)))continue;
   const tag=el.tagName.toLowerCase();const type=(el.getAttribute('type')||'').toLowerCase();
   if(tag==='input'&&!['','text','search','date','datetime-local','number','checkbox'].includes(type))continue;
   const holder=el.closest('dialog,[role=dialog]')||el.closest('tr,[data-key-row],article,section,li,.key-row')||el.parentElement;
   let context=text(holder);const row=el.closest('tr'),table=row?.closest('table');
   if(row&&table){const heads=Array.from(table.querySelectorAll('thead th'));const idx=heads.findIndex(h=>h.textContent.trim().toLowerCase()==='tracking id');
     const field=row.cells[idx];if(field){const values=[field.getAttribute('title'),...Array.from(field.querySelectorAll('[title],[aria-label]')).flatMap(x=>[x.getAttribute('title'),x.getAttribute('aria-label')])];
       const ids=values.join(' ').match(/[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}/gi)||[];context+=' '+Array.from(new Set(ids)).join(' ');}}
   const label=scrub(el.getAttribute('aria-label')||text(el)||el.getAttribute('placeholder')||el.getAttribute('title')||'');
   window.__quotaOperatorNodes.push(el);
   const checkbox = tag==='input' && type==='checkbox';
   const checked = checkbox ? (el.indeterminate ? 'mixed' : el.checked) : el.getAttribute('aria-checked');
   const expanded = el.getAttribute('aria-expanded'), popup = el.getAttribute('aria-haspopup');
   // Only record the comparison, never the href, its query or its fragment.
   const reload = tag==='a' && el.closest('nav,[role=navigation]') && !el.closest('form,table,dialog,[role=dialog]') &&
     !el.hasAttribute('download') && el.href===location.href && !el.hash &&
     (el.target || document.querySelector('base[target]')?.target || '_self').toLowerCase()==='_self';
   nodes.push({tag,role:el.getAttribute('role')||(checkbox?'checkbox':tag==='a'?'link':tag==='select'?'combobox':tag==='input'?'textbox':'button'),
     ...(reload ? {reloads_current_page:true} : {}),
     ...(checked===null ? {} : {checked:checked==='true' ? true : checked==='false' ? false : checked}),
     ...(['true','false'].includes(expanded) ? {expanded:expanded==='true'} : {}),
     ...(['menu','listbox','tree','grid','dialog','true'].includes(popup) ? {has_popup:popup} : {}),
     text:label,context,input_type:type,disabled:!!el.disabled||el.getAttribute('aria-disabled')==='true',
     value:!checkbox&&(tag==='input'||tag==='select')?scrub(el.value):null,
     options:tag==='select'?Array.from(el.options).map(o=>({value:scrub(o.value),text:scrub(o.text)})):null});}
  const main=document.querySelector('main,[role=main]')||document.body;
  const snapshot={nodes,page_text:text(modal||main),readiness:{document_state:document.readyState,main_present:!!main,
   busy:!!document.querySelector('[aria-busy=true],[role=progressbar]'),content_ready:!!main&&main.children.length>0}};
  if (modal) {
    const parts = [], walker = document.createTreeWalker(modal, NodeFilter.SHOW_TEXT);
    for (let part; (part = walker.nextNode());) {
      const el = part.parentElement;
      if (visible(el) && !secretCell(el) && !el.closest('script,style,[hidden],[data-sensitive],[aria-hidden=true]'))
        parts.push(part.textContent);
    }
    snapshot.confirmation_text = scrub(parts.map(p => p.trim()).filter(Boolean).join('\n'));
  }
  // Even two adjacent rows can offer indistinguishable actions. Retain the
  // Tracking ID column and original element references irrespective of length.
  if (!includeTables && !(modal || main).querySelector('tbody tr'))
    return snapshot;

  // Only present visible text outside nested tables. Cells are described once in
  // document order. No task, desired ID or backend inventory enters this observer.
  const hidden = 'script,style,[hidden],[aria-hidden="true"],[data-sensitive],input[type=password],input[type=hidden]';
  const publicText = (root, table = null) => {
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    const words = [];
    let part;
    while ((part = walker.nextNode())) {
      const parent = part.parentElement;
      if (parent.closest('table') !== table || parent.closest(hidden) || !visible(parent)) continue;
      const value = part.textContent.trim();
      if (value) words.push(value);
    }
    return scrub(words.join(' | ')).replace(/\s+/g, ' ').trim();
  };
  const publicId = (cell, table) => {
    const shown = publicText(cell, table);
    const labels = [cell, ...cell.querySelectorAll('[title],[aria-label]')]
      .filter(el => visible(el) && !el.closest(hidden) && el.closest('table') === table)
      .flatMap(el => [el.getAttribute('title'), el.getAttribute('aria-label')]);
    const ids = labels.join(' ').match(/[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}/gi) || [];
    const shortened = shown.match(/^([a-f0-9-]+)\s*(?:…|\.{3})\s*([a-f0-9-]+)$/i);
    if (shortened && ids.some(id => !id.toLowerCase().startsWith(shortened[1].toLowerCase())
                                     || !id.toLowerCase().endsWith(shortened[2].toLowerCase()))) return shown;
    return [shown, ...[...new Set(ids)].filter(id => !shown.includes(id))].filter(Boolean).join(' ');
  };
  const elements = window.__quotaOperatorNodes;
  const rowControls = new Map();
  elements.forEach((el, index) => {
    const row = el.closest('tr');
    if (row) {
      if (!rowControls.has(row)) rowControls.set(row, []);
      rowControls.get(row).push(index);
    }
  });
  const tables = [];
  for (const table of (modal || document).querySelectorAll('table')) {
    if (!visible(table) || table.closest(hidden)) continue;
    const rows = Array.from(table.rows).filter(row => visible(row) && !row.closest(hidden));
    const headerRows = rows.filter(row => row.parentElement === table.tHead);
    if (!headerRows.length && rows[0] && Array.from(rows[0].cells).every(cell => cell.tagName === 'TH')) {
      headerRows.push(rows[0]);
    }
    const headers = headerRows.map(row => Array.from(row.cells, cell => publicText(cell, table)));
    const columns = headers[headers.length - 1] || [];
    const publicRows = rows.filter(row => !headerRows.includes(row)).map(row => {
      const cells = Array.from(row.cells, (cell, col) => {
        const heading = (columns[col] || '').trim().toLowerCase();
        if (privateHeading(heading) || cell.closest('[data-sensitive]')) {
          return '[KEY REDACTED]';
        }
        return heading === 'tracking id' ? publicId(cell, table) : publicText(cell, table);
      });
      return {cells, control_indices: rowControls.get(row) || []};
    });
    tables.push({headers, rows:publicRows});
  }
  const outsideContexts = elements.map(el => {
    if (el.closest('table')) return '';
    const holder = el.closest('dialog,[role=dialog],[data-key-row],article,section,li,.key-row') || el.parentElement;
    return publicText(holder);
  });
  snapshot.table_layout = {page_text:publicText(modal || main), tables, outside_contexts:outsideContexts};
  return snapshot;
}"""


_QUEUE_DELETE_CLICK = r"""(el, proof) => {
    function permitted() {
        if (!el.isConnected || !el.getClientRects().length || el.disabled) return false;
        const state = (""" + _OBSERVE_JS + r""")(true);
        const idx = window.__quotaOperatorNodes.indexOf(el);
        if (idx < 0 || JSON.stringify(state.nodes[idx]) !== JSON.stringify(proof.node)) return false;
        if (proof.modal !== null) return state.confirmation_text === proof.modal && proof.selected;
        if (state.confirmation_text !== undefined) return false;
        let selected = false, matchingNames = 0, matchingIds = 0, recognized = 0;
        for (const table of state.table_layout?.tables || []) {
            const columns = (table.headers.at(-1) || []).map(h => h.trim().toLowerCase());
            const names = columns.flatMap((v,i) => ['name','key name','名称','名稱'].includes(v) ? [i] : []);
            const ids = columns.flatMap((v,i) => v === 'tracking id' ? [i] : []);
            if (names.length !== 1 || ids.length !== 1) continue;
            recognized++;
            for (const row of table.rows) {
                const name = row.cells[names[0]];
                const full = new Set((row.cells[ids[0]] || '').match(
                    /(?<![\w-])[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}(?![\w-])/gi) || []);
                if (name === proof.name) matchingNames++;
                if (full.has(proof.id)) matchingIds++;
                if (name === proof.name && full.size === 1 && full.has(proof.id)
                        && row.control_indices.includes(idx)) selected = true;
            }
        }
        return recognized === 1 && matchingNames === 1 && matchingIds === 1 && selected;
    }
    if (!permitted()) return false;
    // A table may replace/rebind the very same element before the native dialog
    // task runs. Repeat the proof in that JS task, immediately before the click.
    setTimeout(() => { if (permitted()) el.click(); }, 0);
    return true;
}"""


def _row_evidence(layout, index):
    """Evidence displayed for this control before a model action."""
    for table in layout['tables']:
        for row in table['rows']:
            if index in row['control_indices']:
                return table['headers'], row['cells']
    return None


def _focus_inventory(observation, task):
    """Search public Tracking ID cells; leave global navigation and all matching rows available."""
    layout = observation.get('table_layout')
    if not layout:
        return observation
    target_ids = set(task.get('target_ids') or [task['target_id']])
    hidden = set()
    tables = []
    for table in layout['tables']:
        headings = table['headers'][-1] if table['headers'] else []
        columns = [i for i, name in enumerate(headings) if name.strip().casefold() == 'tracking id']
        if len(columns) != 1:
            tables.append(table)
            continue
        index = columns[0]
        rows = []
        for row in table['rows']:
            cell = row['cells'][index] if index < len(row['cells']) else ''
            tokens = re.findall(r'[A-Za-z0-9_.:-]+', cell)
            if target_ids.intersection(tokens):
                rows.append(row)
            else:
                hidden.update(row['control_indices'])
        tables.append({**table, 'rows': rows})
    if not hidden and all(len(t['rows']) == len(old['rows']) for t, old in zip(tables, layout['tables'])):
        return observation
    visible = [i for i in range(len(observation['nodes'])) if i not in hidden]
    remap = {old: new for new, old in enumerate(visible)}
    tables = [{**table, 'rows': [
        {**row, 'control_indices': [remap[i] for i in row['control_indices']]} for row in table['rows']
    ]} for table in tables]
    return {**observation, 'focused_inventory': True, 'page_text': layout['page_text'],
            'nodes': [observation['nodes'][i] for i in visible],
            'table_layout': {**layout, 'tables': tables,
                             'outside_contexts': [layout['outside_contexts'][i] for i in visible]}}


def _settled_actionable_list(observation):
    if (observation.get('dialog') or 'confirmation_text' in observation
            or observation['action_state'].get('status') != 'completed' or not public_ready(observation)):
        return False
    nodes = observation['nodes']
    return any(not nodes[index].get('disabled') for table in observation.get('table_layout', {}).get('tables', [])
               for row in table['rows'] for index in row['control_indices'])


def _mark_completed_date_fields(observation, requested):
    """Keep a correctly set date visible while avoiding another no-op fill."""
    fields = {'start date': 'start_date', '开始日期': 'start_date', '起始日期': 'start_date',
              'end date': 'end_date', '结束日期': 'end_date', '截止日期': 'end_date'}
    nodes = []
    for node in observation['nodes']:
        endpoint = fields.get(node['text'].strip().casefold())
        if (node.get('tag') == 'input' and node.get('input_type') in ('text', 'date', '')
                and endpoint is not None and node.get('value') == requested[endpoint]):
            node = {**node, 'date_already_set': True}
        nodes.append(node)
    return {**observation, 'nodes': nodes}


def _page_commands(observation, *, disabled):
    """Visible, named buttons outside table rows, independent of DOM order."""
    rows = {i for table in observation.get('table_layout', {}).get('tables', [])
            for row in table['rows'] for i in row['control_indices']}
    buttons = [n for i, n in enumerate(observation['nodes'])
               if i not in rows and n.get('role') == 'button' and n.get('text')]
    names = Counter(n['text'] for n in buttons)
    return {n['text'] for n in buttons if names[n['text']] == 1 and n.get('disabled') is disabled}


def _scoped_checkboxes(observation, requested_ids):
    """Match an unambiguous row control to a complete, requested Tracking ID."""
    matches = {}
    for table in observation.get('table_layout', {}).get('tables', []):
        headings = table['headers'][-1] if table['headers'] else []
        columns = [i for i, heading in enumerate(headings) if heading.strip().casefold() == 'tracking id']
        if len(columns) != 1:
            continue
        names = [i for i, heading in enumerate(headings) if heading.strip().casefold() in
                 ('name', 'key name', '名称', '名稱')]
        for row in table['rows']:
            if columns[0] >= len(row['cells']) or len(row['control_indices']) != 1:
                continue
            node = observation['nodes'][row['control_indices'][0]]
            ids = set(_FULL_ID.findall(row['cells'][columns[0]]))
            if node.get('role') == 'checkbox' and len(ids) == 1 and ids.issubset(requested_ids):
                key = ids.pop()
                label = node.get('text', '').casefold()
                name = row['cells'][names[0]].strip() if len(names) == 1 and names[0] < len(row['cells']) else ''
                name_match = name and re.search(r'(?<![a-z0-9])' + re.escape(name.casefold()) + r'(?![a-z0-9])', label)
                if key.casefold() in _FULL_ID.findall(label) or name_match:
                    matches[node['ref']] = key
    occurrences = Counter(matches.values())
    return {ref: key for ref, key in matches.items() if occurrences[key] == 1}


def _preserve_read_selection(observation, checkboxes, history):
    """Preserve a row selection the model made and the fresh page confirms."""
    if not history or not checkboxes:
        return observation
    selected = set()
    enabled = _page_commands(observation, disabled=False)
    just_cleared = None
    for step in history:
        previous_clear, just_cleared = just_cleared, None
        control = step.get('observed_control') or {}
        if (step.get('action', {}).get('arguments', {}).get('action') != 'click'
                or step.get('result', {}).get('status') != 'completed' or not control.get('row_tracking_id')
                or control.get('document_epoch') != observation['document_epoch']):
            continue
        selector = (control['row_tracking_id'], control.get('text'))
        if control.get('checked') is True:
            just_cleared = selector
        # Some forms always enable submission. Also recognize an observed
        # uncheck / recheck of the same row with no intervening action.
        elif control.get('checked') is False and (selector == previous_clear
                or enabled.intersection(control.get('disabled_page_commands', []))):
            selected.add(selector)
    if not selected:
        return observation
    nodes = []
    for node in observation['nodes']:
        if node.get('checked') is True and (checkboxes.get(node['ref']), node['text']) in selected:
            node = {**node, 'selection_already_set': True}
        nodes.append(node)
    return {**observation, 'nodes': nodes}


def _batch_selection(observation, ids):
    """Recognize one visible filter table. All requested checkboxes must still
    have exact row identities, and no other checkbox may contribute to the query.
    """
    boxes = _scoped_checkboxes(observation, set(ids))
    if set(boxes.values()) != set(ids):
        return None
    nodes = observation['nodes']
    for node in nodes:
        if node.get('role') != 'checkbox':
            continue
        if node['ref'] in boxes:
            if node.get('disabled') or type(node.get('checked')) is not bool:
                return None
        elif node.get('checked') is not False:
            return None
    tables = observation.get('table_layout', {}).get('tables', [])
    if len(tables) != 1:
        return None
    table = tables[0]
    column = next(i for i, name in enumerate(table['headers'][-1]) if name.strip().casefold() == 'tracking id')
    occurrences = Counter(key for row in table['rows'] if column < len(row['cells'])
                          for key in set(_FULL_ID.findall(row['cells'][column])))
    return boxes if all(occurrences[key] == 1 for key in ids) else None


def _batch_view(observation, boxes, command):
    selected = {node['ref'] for node in observation['nodes']
                if node['ref'] in boxes and node.get('checked') is True}
    pending = len(selected) < len(boxes)
    inside = {i for table in observation['table_layout']['tables']
              for row in table['rows'] for i in row['control_indices']}
    nodes = []
    for i, node in enumerate(observation['nodes']):
        if node['ref'] in selected:
            node = {**node, 'selection_already_set': True}
        elif pending and i not in inside and node.get('role') == 'button' and node['text'] == command:
            node = {**node, 'selection_incomplete': True}
        elif selected and node.get('role') == 'link' and node['ref'] in observation.get('reload_links', ()):
            node = {**node, 'would_reset_selection': True}
        nodes.append(node)
    return {**observation, 'nodes': nodes, 'batch_selection': True}


def _batch_form_state(view):
    # Fresh references change on every observation. Compare public row IDs,
    # checked states, dates, commands and feedback in their actual DOM order.
    return (view['document_epoch'], view['url'], view['page_text'], view['table_layout'],
            [{k: v for k, v in n.items() if k != 'ref'} for n in view['nodes']])


def _batch_action_identity(action, view):
    args = action['arguments']
    index = next((i for i, node in enumerate(view['nodes']) if node['ref'] == args.get('ref')), None)
    return action['tool'], index, {k: v for k, v in args.items() if k != 'ref'}


class WebOperator:
    def __init__(self, page, runtime, *, emit=None, stage=None):
        self.page = page
        self.runtime = runtime
        self.emit = emit or (lambda *_a, **_k: None)
        self.stage = stage or (lambda *_a, **_k: None)
        self.epoch = 0
        self.sequence = 0
        self.nodes = {}
        self._observed_elements = None
        self.dialog = None
        self.dialog_ref = None
        self.last_action = {'status':'idle'}
        self.history = []
        self.used_batch = False
        self._delete_gate = None
        self._dialog_callback = self._on_dialog
        self._navigation_callback = self._on_navigation

    def _on_navigation(self, frame):
        if frame == self.page.main_frame:
            self.epoch += 1
            if self._delete_gate is not None:
                self._delete_gate.target_row_selected = False
            self._clear_nodes()

    def _clear_nodes(self):
        if self._observed_elements is not None:
            try:
                self._observed_elements.dispose()
            except PlaywrightError:
                pass  # The document may have navigated away.
            self._observed_elements = None
        self.nodes.clear()

    def _on_dialog(self, dialog):
        self.dialog = dialog
        self.dialog_ref = f'dialog-{self.epoch}-{self.sequence}'

    def _observe(self, *, include_tables=None):
        self.sequence += 1
        ref = f'obs-{self.epoch}-{self.sequence}'
        if self.dialog is not None:
            message = re.sub(r'(?i)sk-[a-z0-9_*.-]+', '[KEY REDACTED]', self.dialog.message)
            message = re.sub(r'(?i)Bearer\s+[^\s,;"<>]+', '[AUTH REDACTED]', message)
            return {'observation_ref':ref,'document_epoch':self.epoch,'url':self.page.url,
                    'page_text':'Native dialog is open.','nodes':[],
                    'dialog':{'ref':self.dialog_ref,'type':self.dialog.type,'message':message},
                    'action_state':self.last_action,'readiness':{'status':'native_dialog'},'observed_at':time.time()}
        self._clear_nodes()
        if include_tables is None:
            include_tables = getattr(self.runtime, 'read_observation', 'flat') == 'table'
        # Capture the description and original elements in the same JS turn.
        # One array handle is sufficient even for hundreds of rows. Materialize
        # only the element the model actually selected from this observation.
        capture = self.page.evaluate_handle(
            '(tables) => { const snapshot = (' + _OBSERVE_JS + ')(tables); '
            'return {snapshot, elements: window.__quotaOperatorNodes.slice()}; }', include_tables)
        try:
            snapshot = capture.evaluate('(value) => value.snapshot')
            self._observed_elements = capture.get_property('elements')
        finally:
            capture.dispose()
        reload_links = []
        for i, node in enumerate(snapshot['nodes']):
            node_ref = f'{ref}-n{i+1}'
            node['ref'] = node_ref
            self.nodes[node_ref] = (i, self.epoch, dict(node))
            if node.pop('reloads_current_page', False):
                reload_links.append(node_ref)
        if reload_links:
            snapshot['reload_links'] = reload_links
        return {**snapshot,'observation_ref':ref,'document_epoch':self.epoch,'url':self.page.url,
                'dialog':None,'action_state':self.last_action,'observed_at':time.time()}

    def _action(self, action, observation, deadline, *, activate=None):
        try:
            return self._perform_action(action,observation,deadline,activate=activate)
        except PlaywrightError:
            raise WebOperatorError('AI_OPERATOR_ACTION_FAILED') from None

    def _perform_action(self, action, observation, deadline, *, activate=None):
        activate = activate or (lambda _confirmation: None)
        tool, args = action.get('tool'), action.get('arguments')
        if tool not in MODEL_TOOLS or not validate_action(tool,args,observation)[0]:
            raise WebOperatorError('AI_OPERATOR_UNSUPPORTED')
        _remaining(deadline)
        if tool == 'report_blocker':raise WebOperatorError('AI_OPERATOR_BLOCKED')
        if tool == 'poll_action':
            self.page.wait_for_timeout(min(100, int(_remaining(deadline)*1000)))
            return {'status':'completed'}, None
        if tool == 'handle_dialog':
            if self.dialog is None or args['ref'] != self.dialog_ref:
                raise WebOperatorError('AI_OPERATOR_STALE_REFERENCE')
            dialog = self.dialog
            if args['action'] == 'accept':
                if self._delete_gate is not None and not self._delete_gate.target_row_selected:
                    raise WebOperatorError('AI_OPERATOR_SCOPE_REJECTED')
                activate(observation['dialog']['message'])
                if self._delete_gate is not None and self._delete_gate.confirmation_conflict:
                    raise WebOperatorError('AI_OPERATOR_WRITE_REJECTED')
                dialog.accept(args.get('text'))
            else:dialog.dismiss()
            self.dialog = self.dialog_ref = None
            return {'status':'completed'}, {'type':dialog.type}
        value = self.nodes.get(args['ref'])
        if value is None or value[1] != self.epoch or self.dialog is not None or self._observed_elements is None:
            raise WebOperatorError('AI_OPERATOR_STALE_REFERENCE')
        original_index, _, node = value
        handle = self._observed_elements.get_property(str(original_index))
        try:
            return self._act_on_element(handle.as_element(), node, args, observation, deadline, activate)
        finally:
            handle.dispose()

    def _act_on_element(self, element, node, args, observation, deadline, activate):
        if not element or not element.is_visible() or not element.is_enabled():
            raise WebOperatorError('AI_OPERATOR_STALE_REFERENCE')
        # Any public text/row replacement invalidates this reference. This
        # does not select another element or infer target identity for the AI.
        if not element.evaluate('(el)=>el.isConnected'):
            raise WebOperatorError('AI_OPERATOR_STALE_REFERENCE')
        layout = observation.get('table_layout')
        fresh = self.page.evaluate(_OBSERVE_JS, layout is not None)
        index = element.evaluate('(el)=>window.__quotaOperatorNodes.indexOf(el)')
        if (index < 0 or index >= len(fresh['nodes'])
                or fresh['nodes'][index] != {k:v for k,v in node.items() if k != 'ref'}):
            raise WebOperatorError('AI_OPERATOR_STALE_REFERENCE')
        if layout is not None:
            old_index = next(i for i, old in enumerate(observation['nodes']) if old['ref'] == args['ref'])
            if _row_evidence(layout, old_index) != _row_evidence(fresh['table_layout'], index):
                raise WebOperatorError('AI_OPERATOR_STALE_REFERENCE')
        timeout = min(1500,int(_remaining(deadline)*1000))
        result = {'status':'completed'}
        if args['action'] == 'click':
            # Queue one click, so native confirm() can be observed and accepted
            # only by a subsequent model action instead of blocking click().
            activate(fresh.get('confirmation_text'))
            gate = self._delete_gate
            if gate is None:
                element.evaluate('(el)=>{setTimeout(()=>{if(el.isConnected)el.click()},0)}')
            else:
                if gate.confirmation_conflict and node['text'].strip().casefold() not in ('cancel','取消','关闭','關閉'):
                    raise WebOperatorError('AI_OPERATOR_WRITE_REJECTED')
                modal = fresh.get('confirmation_text')
                queued = element.evaluate(_QUEUE_DELETE_CLICK, {'node':fresh['nodes'][index],
                    'id':gate.prepared.tracking_id, 'name':gate.prepared.name, 'modal':modal,
                    'selected':gate.target_row_selected})
                if not queued:
                    raise WebOperatorError('AI_OPERATOR_SCOPE_REJECTED')
                if modal is None:
                    gate.target_row_selected = True
        elif args['action'] == 'scroll':
            before = element.bounding_box() if observation.get('batch_selection') else None
            element.scroll_into_view_if_needed(timeout=timeout)
            if before is not None:
                result['scrolled'] = before != element.bounding_box()
                if not result['scrolled']:
                    result['status'] = 'no_change'
        elif args['action'] in ('type','select'):
            before = element.input_value(timeout=timeout)
            if before != args['value']:
                activate(fresh.get('confirmation_text'))
                if args['action'] == 'type':element.fill(args['value'],timeout=timeout)
                else:element.select_option(args['value'],timeout=timeout)
            after = element.input_value(timeout=timeout)
            result = {'status':'completed' if before != after else 'no_change',
                      'value_before':_public_value(before),'value_after':_public_value(after),
                      'changed':before != after}
            return result, {k:node.get(k) for k in ('text','tag','role','context','input_type','value')}
        else:raise WebOperatorError('AI_OPERATOR_UNSUPPORTED')
        return result, {k:node[k] for k in ('text','tag','role','context','checked','expanded','has_popup')
                        if k in node}

    def _wait_ready(self, gate, deadline, *, include_tables=False):
        """Wait only for public page readiness, never for a chosen target row."""
        ready_deadline = min(deadline, time.monotonic() + 30)
        while True:
            _remaining(ready_deadline)
            if gate.violation:
                raise WebOperatorError(gate.violation,may_have_submitted=gate.sent)
            observation = self._observe(include_tables=include_tables)
            if public_ready(observation) or gate.response is not None or gate.response_error:
                return observation
            self.stage('正在等待页面加载完成', phase='operator_readiness')
            self.page.wait_for_timeout(min(100,int(_remaining(ready_deadline)*1000)))

    def run(self, task, gate, *, path, deadline, candidate_ids=()):
        steps = self._steps(task, gate, path=path, deadline=deadline, candidate_ids=candidate_ids)
        answer = None
        try:
            while True:
                decision = steps.send(answer)
                answer = decision() if decision is not None else None
        except StopIteration as done:
            return done.value
        finally:
            steps.close()

    def _steps(self, task, gate, *, path, deadline, candidate_ids=()):
        self._delete_gate = gate if isinstance(gate.prepared, DeleteTarget) else None
        self.page.on('dialog',self._dialog_callback)
        self.page.on('framenavigated',self._navigation_callback)
        self.history = []
        include_tables = task['kind'] == 'READ' and getattr(self.runtime, 'read_observation', 'flat') == 'table'
        offer_recovery = False
        reopened = False
        batch_command = None
        previous_form = previous_action = None
        repetitions = 0
        plans = getattr(self.runtime, 'layout_plans', None)
        batch = None
        demonstrated = {}
        visited = set()
        next_checkbox = None

        def complete(result):
            # Only publish observed steps after this stage achieved its scoped
            # response. A rejected request, stale page or failed demo teaches nothing.
            if batch is not None:
                batch.steps.update(demonstrated)
            return result

        try:
            with gate:
                self.stage('正在准备费用页面' if task['kind']=='READ' else '正在准备 Key 管理页面')
                self.emit('operator_stage_navigation',phase=task['kind'],action='navigate')
                self.page.goto(BASE+path,wait_until='domcontentloaded',timeout=int(_remaining(deadline,15)*1000))
                if self.page.url != BASE+path:raise WebOperatorError('AI_OPERATOR_PAGE_CHANGED')
                for step in range(MAX_ACTIONS):
                    _remaining(deadline)
                    self.page.wait_for_timeout(50)
                    gate.check_error()
                    if gate.response is not None:return complete(gate.response)
                    if gate.sent:
                        # Never infer again or repeat a click after possible
                        # dispatch. Pump only response/failed events until the
                        # bounded stage ends, then independent verification.
                        while not gate.write_completed:
                            _remaining(deadline)
                            self.page.wait_for_timeout(50)
                            if gate.violation:raise WebOperatorError(gate.violation,may_have_submitted=True)
                        return complete({'submitted':True})
                    observation = self._wait_ready(gate,deadline,include_tables=include_tables)
                    gate.check_error()
                    if gate.response is not None:return complete(gate.response)
                    self.stage('本地 4B 正在操作读取' if task['kind']=='READ' else '本地 4B 正在操作删除确认')
                    if offer_recovery and not reopened and self.page.url == BASE + '/usage' and not observation['dialog']:
                        observation['can_reopen_fee_page'] = True
                    if step == 0 and candidate_ids and not gate.model_action_started:
                        boxes = _batch_selection(observation, candidate_ids)
                        commands = _page_commands(observation, disabled=True)
                        if (boxes and len(commands) == 1 and not observation['dialog']
                                and all(n.get('checked') is False for n in observation['nodes'] if n['ref'] in boxes)):
                            batch_command = commands.pop()
                            gate.batch_read = True
                            dates = task['date_range']
                            gate.expected_cost = cost_url(dates['start_date'], dates['end_date'], tracking_ids=candidate_ids)
                            task = {**task, 'target_ids': list(candidate_ids)}
                    if batch_command:
                        boxes = _batch_selection(observation, task['target_ids'])
                        if not boxes:
                            raise WebOperatorError('AI_OPERATOR_SCOPE_REJECTED')
                        if (any(n.get('checked') is True for n in observation['nodes'] if n['ref'] in boxes)
                                and batch_command not in _page_commands(observation, disabled=False)):
                            # The disabled command may belong to a different
                            # form. Retry this page with individual controls.
                            raise WebOperatorError('AI_OPERATOR_UNSUPPORTED')
                    model_view = _focus_inventory(observation, task)
                    if task['kind'] == 'DELETE' and not gate.inflight:
                        model_view['settled_list'] = observation['settled_list'] = _settled_actionable_list(model_view)
                    if task['kind'] == 'READ':
                        model_view = _mark_completed_date_fields(model_view, task['date_range'])
                        checkboxes = _scoped_checkboxes(model_view, task['target_ids'])
                        if batch_command:
                            model_view = _batch_view(model_view, checkboxes, batch_command)
                            form = _batch_form_state(model_view)
                            if form != previous_form or gate.inflight:
                                repetitions = 0
                            elif repetitions >= 3:
                                self.emit('operator_batch_no_progress', phase='READ', count=repetitions)
                                raise WebOperatorError('AI_OPERATOR_UNSUPPORTED')
                            elif repetitions >= 2 and not reopened and self.page.url == BASE + path:
                                observation['can_reopen_fee_page'] = model_view['can_reopen_fee_page'] = True
                        else:
                            model_view = _preserve_read_selection(model_view, checkboxes, self.history)
                    action = None
                    layout_step = None
                    if plans is not None and not getattr(self.runtime, 'needs_replacement', False):
                        if batch is None:
                            batch = plans.begin(self.page.context, task['kind'], len(task.get('target_ids', ())) or 1)
                        layout_step = ObservedStep(task, model_view, name=getattr(gate.prepared, 'name', ''))
                        if layout_step.key not in visited:
                            action = layout_step.resolve(batch.steps.get(layout_step.key))
                        visited.add(layout_step.key)
                        if batch_command:
                            selected_ids = frozenset(checkboxes[n['ref']] for n in model_view['nodes']
                                                     if n['ref'] in checkboxes and n.get('checked') is True)
                            if next_checkbox and next_checkbox[:2] == (layout_step.checkbox_layout, selected_ids):
                                action = layout_step.resolve(next_checkbox[2]) or action
                        next_checkbox = None
                    reused = action is not None
                    if not reused:
                        action = yield partial(self.runtime.decide, task, model_view, list(self.history), deadline=deadline)
                        if gate.violation:
                            raise WebOperatorError(gate.violation, may_have_submitted=gate.sent)
                    _remaining(deadline)
                    intent = action.get('arguments',{}).get('action',action.get('tool'))
                    intent = intent if intent in {'click','scroll','type','select','accept','dismiss',
                                                  'poll_action','report_blocker','reopen_fee_page'} else 'invalid'
                    self.emit('operator_layout_action' if reused else 'operator_model_action',
                              phase=task['kind'],action=intent,step=step)
                    tool = action.get('tool')
                    if tool == 'reopen_fee_page':
                        if (task['kind'] != 'READ' or path != '/usage' or gate.sent or reopened
                                or self.page.url != BASE + path
                                or not validate_action(tool, action.get('arguments'), observation)[0]):
                            raise WebOperatorError('AI_OPERATOR_UNSUPPORTED')
                        reopened = True
                        repetitions = 0
                        self.page.goto(BASE + path, wait_until='domcontentloaded',
                                       timeout=int(_remaining(deadline, 15) * 1000))
                        if self.page.url != BASE + path:
                            raise WebOperatorError('AI_OPERATOR_PAGE_CHANGED')
                        self.last_action = {'status': 'completed'}
                        self.history.append({'action': action, 'result': self.last_action, 'phase': task['kind']})
                        self.emit('operator_read_view_reopened', phase='READ', count=1)
                        continue
                    if tool == 'report_blocker' and task['kind'] == 'READ' and not offer_recovery and not observation['dialog']:
                        offer_recovery = True
                        repetitions = 0
                        self.last_action = {'status': 'failed'}
                        self.history.append({'action': action, 'result': self.last_action, 'phase': 'READ'})
                        continue
                    try:
                        result, control = self._action(action,model_view,deadline,
                            activate=gate.activate)
                    except WebOperatorError as exc:
                        if exc.reason_code not in ('AI_OPERATOR_STALE_REFERENCE','AI_OPERATOR_ACTION_FAILED'):raise
                        if gate.sent:
                            raise WebOperatorError('AI_OPERATOR_RESULT_UNKNOWN',may_have_submitted=True) from None
                        stale = exc.reason_code == 'AI_OPERATOR_STALE_REFERENCE'
                        offer_recovery = task['kind'] == 'READ'
                        result={'status':'failed','tool_error':{
                            'code':'STALE_REFERENCE' if stale else 'ACTION_FAILED',
                            'phase':'browser_action','side_effect':'not_started' if stale else 'not_inferred'}}
                        control=None
                    if layout_step is not None:
                        if result.get('status') == 'completed' and not reused:
                            encoded = layout_step.encode(action)
                            if encoded is not None:
                                demonstrated[layout_step.key] = encoded
                        elif result.get('status') == 'failed':
                            batch.steps.pop(layout_step.key, None)
                            demonstrated.pop(layout_step.key, None)
                    self.last_action = result
                    if batch_command:
                        identity = _batch_action_identity(action, model_view)
                        if identity != previous_action:
                            repetitions = 0
                        repetitions = 0 if result.get('scrolled') or gate.inflight else repetitions + 1
                        previous_form, previous_action = form, identity
                    if (task['kind'] == 'READ' and control and intent == 'click'
                            and action['arguments']['ref'] in checkboxes):
                        control['row_tracking_id'] = checkboxes[action['arguments']['ref']]
                        control['document_epoch'] = model_view['document_epoch']
                        if control.get('checked') is False:
                            control['disabled_page_commands'] = sorted(_page_commands(model_view, disabled=True))
                            if layout_step and batch_command and layout_step.checkbox_layout:
                                # Generalize a demonstrated checkbox step only after its
                                # exact target changes from unselected to selected.
                                next_checkbox = (layout_step.checkbox_layout,
                                                 selected_ids | {control['row_tracking_id']},
                                                 layout_step.encode(action))
                    self.history.append({'action':action,'result':result,'phase':task['kind'],
                                         'observed_control':control,'poll_status':result.get('status')})
                    if gate.read_peer is not None:
                        yield None  # dispatch the other page while this page's request settles
                raise WebOperatorError('AI_OPERATOR_ACTION_LIMIT',may_have_submitted=gate.sent)
        except WebOperatorError as exc:
            if gate.sent:raise WebOperatorError('AI_OPERATOR_RESULT_UNKNOWN',may_have_submitted=True) from None
            raise
        except OperatorError:
            if gate.sent:raise WebOperatorError('AI_OPERATOR_RESULT_UNKNOWN',may_have_submitted=True) from None
            raise
        except CostReadError:raise
        except Exception:
            raise WebOperatorError('AI_OPERATOR_RESULT_UNKNOWN' if gate.sent else 'AI_OPERATOR_ACTION_FAILED',may_have_submitted=gate.sent) from None
        finally:
            self.page.remove_listener('dialog',self._dialog_callback)
            self.page.remove_listener('framenavigated',self._navigation_callback)
            if self.dialog is not None:
                try:self.dialog.dismiss()
                except Exception:pass
            self.dialog = self.dialog_ref = None
            self._delete_gate = None
            self._clear_nodes()

    def read_cost(self,start_date,end_date,tracking_ids,*,deadline=None,candidate_ids=()):
        task, gate = self._read_task(start_date, end_date, tracking_ids, deadline)
        if candidate_ids:
            candidates = normalize_cost_scope(candidate_ids)
            if (len(task['target_ids']) != 1 or task['target_ids'][0] not in candidates
                    or len(candidates) > MAX_ADAPTIVE_KEYS):
                raise WebOperatorError('AI_OPERATOR_SCOPE_REJECTED')
            try:
                return self.run(task,gate,path='/usage',deadline=gate.deadline,candidate_ids=candidates)
            finally:
                self.used_batch = gate.batch_read
        return self.run(task,gate,path='/usage',deadline=gate.deadline)

    def _read_task(self, start_date, end_date, tracking_ids, deadline):
        ids=normalize_cost_scope(tracking_ids)
        deadline=min(deadline or float('inf'),time.monotonic()+STAGE_SECONDS)
        url=cost_url(start_date,end_date,tracking_ids=ids)
        task={'kind':'READ','target_ids':list(ids),
              'date_range':{'start_date':start_date,'end_date':end_date,'timezone':'UTC+8'},
              'instruction':'Read costs only for the exact listed Tracking IDs and inclusive UTC+8 date range. '
                 'Use the page controls to choose the requested keys and dates, then apply or refresh. '
                 'Do not read other keys. Do not delete, create or rename anything.'}
        gate=OperatorRequestGate(self.page,expected_cost=url,deadline=deadline,emit=self.emit)
        return task, gate

    def delete(self,prepared,permit,inventory,*,deadline=None):
        deadline=min(deadline or float('inf'),time.monotonic()+STAGE_SECONDS)
        task={'kind':'DELETE','target_id':prepared.tracking_id,
              'instruction':'The program authorized deletion of this exact ordinary key. Find the target by complete Tracking ID, '
                 'open its deletion operation and finish the shown confirmations. Preserve all other keys. '
                 'Do not rename or create anything. If identity cannot be established, report the blocker.'}
        gate=OperatorRequestGate(self.page,prepared=prepared,permit=permit,inventory=inventory,deadline=deadline,emit=self.emit)
        return self.run(task,gate,path='/api_keys',deadline=deadline)


class AIConsoleCostReader:
    """Existing fee-parser interface, but all cost GETs originate in AI UI actions."""
    def __init__(self,context,*,page,runtime,emit=None,stage=None,deadline=None):
        self.context=context;self.page=page;self.runtime=runtime
        self.emit=emit;self.stage=stage;self.deadline=deadline
        self._prepared_scope = frozenset()
        self._prefer_single = False
        self._direct_read = False
        self._second_page = None

    def clear(self):
        self._prepared_scope = frozenset()
        self._direct_read = False
        if self._second_page is not None:
            try:
                self._second_page.close()
            except PlaywrightError:
                pass
            self._second_page = None

    def prepare(self,page,*,tracking_ids=None):
        self.clear()
        if page is not self.page or page.context is not self.context:
            raise CostReadError('AI 操作会话不匹配，请重新登录。',reason_code='AUTH_REQUIRED')
        self._prepared_scope = frozenset(normalize_cost_scope(tracking_ids, max_keys=MAX_INVENTORY_KEYS))

    def read(self,start_date,end_date,*,tracking_ids=None):
        try:
            return WebOperator(self.page,self.runtime,emit=self.emit,stage=self.stage).read_cost(
                start_date,end_date,tracking_ids,deadline=self.deadline)
        except (WebOperatorError, OperatorError) as exc:
            raise CostReadError(str(exc),reason_code=exc.reason_code,retryable=True) from None

    def read_available(self, start_date, end_date, *, tracking_ids):
        """Start with the queue head. Only widen before the first real action
        if this page exposes all of the authorized rows as a common filter.
        """
        scope = normalize_cost_scope(tracking_ids, max_keys=MAX_ADAPTIVE_KEYS)
        if not self._prepared_scope.issuperset(scope):
            raise CostReadError('费用筛选范围尚未经当前会话核验。', reason_code='INVALID_KEY_SCOPE')
        if self._prefer_single:
            return self.read(start_date, end_date, tracking_ids=tracking_ids[:1])
        operator = WebOperator(self.page, self.runtime, emit=self.emit, stage=self.stage)
        try:
            result = operator.read_cost(start_date, end_date, tracking_ids[:1],
                                        deadline=self.deadline, candidate_ids=tracking_ids)
            self._direct_read = len(tracking_ids) > 1 and not operator.used_batch
            return result
        except (WebOperatorError, OperatorError, CostReadError) as exc:
            if operator.used_batch and (not isinstance(exc, CostReadError) or exc.reason_code == 'AI_OPERATOR_UNSUPPORTED'):
                self._prefer_single = True
            if isinstance(exc, CostReadError):
                raise
            raise CostReadError(str(exc), reason_code=exc.reason_code, retryable=True) from None

    @property
    def can_read_pair(self):
        return self._direct_read

    def read_pair(self, windows):
        """Two explicit single-row reads. Chromium stays on the calling owner.

        Only the local model sees concurrent work, and only as public snapshots.
        A caller either obtains both scoped receipts or sees the original error.
        """
        if (len(windows) != 2 or not self.can_read_pair
                or len({key for _, _, key in windows}) != 2
                or any(key not in self._prepared_scope for _, _, key in windows)):
            raise CostReadError('双页读取目标超出当前已核验范围。', reason_code='INVALID_KEY_SCOPE')
        if self._second_page is None or self._second_page.is_closed():
            self._second_page = self.context.new_page()
        pages = (self.page, self._second_page)
        gates = []
        generators = []
        observed = []
        answers = {}
        futures = {}
        # Even on a one-slot CPU, navigation and fee responses on one page can
        # make progress while the other is waiting for its model decision.
        pool = ThreadPoolExecutor(max_workers=getattr(self.runtime, 'parallel_slots', 1),
                                  thread_name_prefix='fee-layout')
        try:
            for index, (start, end, key) in enumerate(windows):
                operator = WebOperator(pages[index], self.runtime, emit=self.emit, stage=self.stage)
                task, gate = operator._read_task(start, end, [key], self.deadline)
                gate.read_peer = pages[1-index]
                gates.append(gate)
                generators.append(operator._steps(task, gate, path='/usage', deadline=gate.deadline))
                observed.append(None)
            while len(answers) < 2:
                for index, steps in enumerate(generators):
                    for gate in gates:
                        gate.check_error()
                    if index in answers:
                        continue
                    future = futures.get(index)
                    if future is not None and not future.done():
                        continue
                    answer = futures.pop(index).result() if future is not None else None
                    if observed[index] is None:
                        observed[index] = (time.time(), time.monotonic())
                    try:
                        decision = steps.send(answer)
                    except StopIteration as done:
                        answers[index] = (*done.value, observed[index])
                    else:
                        if decision is not None:
                            futures[index] = pool.submit(decision)
                if futures and len(futures) + len(answers) == 2:
                    # Chromium can still deliver scope violations or finish
                    # network I/O while local inference is in progress.
                    self.page.wait_for_timeout(10)
                    wait(futures.values(), timeout=.025, return_when=FIRST_COMPLETED)
            return [answers[0], answers[1]]
        except (WebOperatorError, OperatorError) as exc:
            raise CostReadError(str(exc), reason_code=exc.reason_code, retryable=True) from None
        finally:
            for steps in generators:
                steps.close()
            pool.shutdown(wait=True, cancel_futures=True)
            if len(answers) != 2:
                self._direct_read = False
                if self._second_page is not None:
                    try:
                        self._second_page.close()
                    except PlaywrightError:
                        pass
                    self._second_page = None
