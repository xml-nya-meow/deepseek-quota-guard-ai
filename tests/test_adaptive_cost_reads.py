"""Exact-scope batch selection, HTTP receipts and rotating read queues."""
from decimal import Decimal
import json
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from quota_guard.cost_parser import parse_cost_response
from quota_guard.batch_acceptance import _setup_case
from quota_guard.lifetime_costs import creation_periods, read_lifetime_round, read_scoped_period_round
from quota_guard.operator_contract import validate_action
from quota_guard.operator_fixture import COST, HTML, ORIGIN
from quota_guard.platform_http import CostReadError
from quota_guard.web_operator import AIConsoleCostReader
import test_lifetime_collection as examples
import test_web_operator as browser_tests


class PublicFilterModel:
    def __init__(self):
        self.scopes = []
        self.views = []

    def decide(self, task, view, history, *, deadline):
        self.scopes.append(tuple(task['target_ids']))
        self.views.append(view)
        nodes = view['nodes']
        node = next((n for n in nodes if n.get('role') == 'checkbox' and n.get('checked') is False), None)
        if node is None:
            node = next(n for n in nodes if n['text'] in ('Read selected', 'Read cost', 'Apply selected filters'))
        return {'tool': 'act_on_node', 'arguments': {'action': 'click', 'ref': node['ref']}}


class AdaptiveBrowserTests(unittest.TestCase):
    # Use the same redirect/retry-disabled, localhost-only transport as the
    # product operator boundary tests. No platform credentials are involved.
    setUpClass = classmethod(browser_tests.OperatorBrowserTests.setUpClass.__func__)
    tearDownClass = classmethod(browser_tests.OperatorBrowserTests.tearDownClass.__func__)
    tearDown = browser_tests.OperatorBrowserTests.tearDown

    def setUp(self):
        browser_tests.OperatorBrowserTests.setUp(self)
        self.platform.variant = 'multi_select'
        self.keys = [self.platform.target_id, self.platform.control_id]
        self.platform.cost_by_id.update(dict(zip(self.keys, ('1.21', '3.89'))))
        self.model = PublicFilterModel()
        self.reader = AIConsoleCostReader(self.context, page=self.page, runtime=self.model)
        self.reader.prepare(self.page, tracking_ids=self.keys)

    def read(self, keys=None):
        return self.reader.read_available(self.platform.today, self.platform.today,
                                          tracking_ids=self.keys if keys is None else keys)

    def queries(self):
        self.assertFalse(any(e['kind'] == 'post_arrival' for e in self.platform.events))
        reads = [e for e in self.platform.events if e['kind'] == 'cost_read']
        self.assertTrue(all(e['source'] == 'browser' for e in reads))
        return [sorted(e['ids']) for e in reads]

    def test_shared_request_preserves_each_amount_and_waits_until_all_rows_checked(self):
        for variant in ('heldout_review', 'multi_select'):
            with self.subTest(variant=variant):
                self.platform.variant = variant
                url, payload = self.read()
                self.assertEqual(parse_cost_response(payload, url, self.platform.today, self.platform.today,
                                                     tracking_ids=self.keys),
                                 dict(zip(self.keys, (Decimal('1.21'), Decimal('3.89')))))
                views = self.model.views[-3:]
                self.assertEqual(len(views), 3)
                for index, view in enumerate(views):
                    boxes = [n for n in view['nodes'] if n['role'] == 'checkbox']
                    self.assertCountEqual([any(key in n['context'] for key in self.keys) for n in boxes], [True, True])
                    command, = [n for n in view['nodes'] if n['role'] == 'button']
                    click = lambda n: validate_action('act_on_node', {'action': 'click', 'ref': n['ref']}, view)[0]
                    self.assertEqual(click(command), index == 2)
                    self.assertEqual(sum(map(click, boxes)), 2 - index)
        self.assertEqual(self.queries(), [sorted(self.keys)] * 2)

    def test_auto_submitting_rows_stop_before_first_partial_get_then_keep_single_mode(self):
        auto_submit = HTML.replace('input.onchange=()=>{', 'input.onchange=()=>{readCost([key.tracking_id]);')
        with patch('quota_guard.operator_fixture.HTML', auto_submit):
            with self.assertRaises(CostReadError) as error:
                self.read()
            self.assertEqual(error.exception.reason_code, 'AI_OPERATOR_SCOPE_REJECTED')
            self.assertTrue(error.exception.retryable)
            self.assertEqual(self.queries(), [])
            self.assertEqual(len(self.model.views), 1)
            self.read(list(reversed(self.keys)))
            self.read()
        self.assertEqual(self.queries(), [[self.keys[1]], [self.keys[0]]])
        self.assertEqual([len(s) for s in self.model.scopes], [2, 1, 1])

    def test_same_page_navigation_cannot_loop_after_two_selections_in_the_33_row_layout(self):
        self.platform.variant = 'heldout_review'
        case = _setup_case(self.platform, 30, False)
        self.keys = sorted(case.names)[6:9]
        self.reader.prepare(self.page, tracking_ids=self.keys)
        renamed = HTML.replace('href="/usage">Usage', 'href="/usage">Account overview').replace('</nav>',
            '<a href="/usage?range=private-url-value">Date settings</a><a href="#dates">Dates</a></nav>')
        chosen = []
        views = []
        def decide(task, view, history, *, deadline):
            views.append(view)
            nodes = view['nodes']
            by_text = {n['text']: n for n in nodes}
            boxes = [n for n in nodes if n['role'] == 'checkbox']
            reload = by_text['Account overview']
            checked = sum(n['checked'] is True for n in boxes)
            can_click = lambda n: validate_action('act_on_node', {'action':'click', 'ref':n['ref']}, view)[0]
            self.assertEqual(can_click(reload), checked == 0)
            self.assertEqual(validate_action('act_on_node', {'action':'scroll', 'ref':reload['ref']}, view)[0], checked == 0)
            self.assertTrue(can_click(by_text['Date settings']) and can_click(by_text['Dates']))
            self.assertNotIn('private-url-value', json.dumps(view))
            # Replay the observed preference: after two checked rows, take the
            # current-page link if the model grammar permits it.
            if checked == 2 and can_click(reload):
                node = reload
            elif checked < 3:
                node = next(by_text['Select Cedar ' + label] for label in ('027', '016', '009')
                            if not by_text['Select Cedar ' + label]['checked'])
            else:
                node = by_text['Apply selected filters']
            chosen.append(node['text'])
            return {'tool':'act_on_node', 'arguments':{'action':'click', 'ref':node['ref']}}
        with patch('quota_guard.operator_fixture.HTML', renamed):
            self.page.goto(ORIGIN + '/usage')
            for label in ('027', '016'):
                self.page.get_by_role('checkbox', name='Select Cedar ' + label).check()
            self.assertEqual(self.page.locator('input:checked').count(), 2)
            self.page.get_by_role('link', name='Account overview').click()
            self.page.get_by_role('checkbox', name='Select Cedar 027').wait_for()
            self.assertEqual(self.page.locator('input:checked').count(), 0)
            self.assertFalse(self.queries())
            with patch.object(self.model, 'decide', side_effect=decide):
                url, payload = self.read()
        self.assertEqual(chosen, ['Select Cedar 027', 'Select Cedar 016', 'Select Cedar 009', 'Apply selected filters'])
        self.assertEqual(len(views), 4)
        self.assertEqual(self.queries(), [sorted(self.keys)])
        self.assertEqual(parse_cost_response(payload, url, self.platform.today, self.platform.today,
                                             tracking_ids=self.keys), dict.fromkeys(self.keys, Decimal('0.80')))

    def test_selected_batch_keeps_one_explicit_recovery_and_rejects_an_unavailable_navigation_click(self):
        normal = self.model.decide
        decisions = []
        def recover(task, view, history, *, deadline):
            decisions.append(view)
            if len(decisions) == 2:
                return {'tool':'report_blocker', 'arguments':{'reason':'stale view'}}
            if len(decisions) == 3:
                self.assertTrue(validate_action('reopen_fee_page', {}, view)[0])
                return {'tool':'reopen_fee_page', 'arguments':{}}
            if len(decisions) >= 4:
                self.assertFalse(validate_action('reopen_fee_page', {}, view)[0])
            return normal(task, view, history, deadline=deadline)
        with patch.object(self.model, 'decide', side_effect=recover):
            self.read()
        self.assertEqual(self.queries(), [sorted(self.keys)])
        self.assertEqual(len(decisions), 6)

        def force_reload(task, view, history, *, deadline):
            if history:
                link = next(n for n in view['nodes'] if n.get('would_reset_selection'))
                return {'tool':'act_on_node', 'arguments':{'action':'click', 'ref':link['ref']}}
            return normal(task, view, history, deadline=deadline)
        with patch.object(self.model, 'decide', side_effect=force_reload):
            with self.assertRaises(CostReadError) as error:
                self.read()
        self.assertEqual(error.exception.reason_code, 'AI_OPERATOR_UNSUPPORTED')
        self.assertEqual(self.queries(), [sorted(self.keys)])
        self.read()
        self.assertEqual(self.queries(), [sorted(self.keys), self.keys[:1]])
        final_view = self.model.views[-1]
        link = next(n for n in final_view['nodes'] if n['text'] == 'Usage')
        self.assertTrue(validate_action('act_on_node', {'action':'click', 'ref':link['ref']}, final_view)[0])

    def test_unprepared_key_initially_enabled_command_and_direct_page_stay_narrow(self):
        self.reader.prepare(self.page, tracking_ids=self.keys[:1])
        with self.assertRaises(CostReadError) as error:
            self.read()
        self.assertEqual(error.exception.reason_code, 'INVALID_KEY_SCOPE')
        self.assertFalse(self.model.views)
        self.reader.prepare(self.page, tracking_ids=self.keys)
        with patch('quota_guard.operator_fixture.HTML', HTML.replace('apply.disabled=selected.size===0;', 'apply.disabled=false;')):
            self.read()
        self.platform.variant = 'direct'
        self.read(list(reversed(self.keys)))
        self.assertEqual(self.queries(), [[self.keys[0]], [self.keys[1]]])
        self.assertTrue(all(len(scope) == 1 for scope in self.model.scopes))

    def check_scroll_loop(self, offscreen):
        style = 'position:absolute;top:3200px' if offscreen else 'position:fixed;top:8px'
        html = HTML.replace('</main>', f'<button style="{style}">Details</button></main>')
        decisions, feedback = [], []
        normal = self.model.decide
        def repeat_scroll(task, view, history, *, deadline):
            decisions.append(view)
            if not history:
                return normal(task, view, history, deadline=deadline)
            if history[-1]['action']['arguments'].get('action') == 'scroll':
                feedback.append(history[-1]['result']['status'])
            details = next(n for n in view['nodes'] if n['text'] == 'Details')
            return {'tool':'act_on_node', 'arguments':{'action':'scroll', 'ref':details['ref']}}
        with patch('quota_guard.operator_fixture.HTML', html), patch.object(self.model, 'decide', side_effect=repeat_scroll):
            with self.assertRaises(CostReadError) as error:
                self.read()
        self.assertEqual(error.exception.reason_code, 'AI_OPERATOR_UNSUPPORTED')
        self.assertEqual(len(decisions), 5 if offscreen else 4)
        self.assertEqual(feedback, (['completed'] if offscreen else []) + ['no_change'] * 2)
        self.assertTrue(validate_action('reopen_fee_page', {}, decisions[-1])[0])
        self.assertFalse(self.queries())
        self.platform.cost_by_id[self.keys[1]] = '7.77'
        url, payload = self.read(list(reversed(self.keys)))
        self.assertEqual(self.queries(), [[self.keys[1]]])
        self.assertEqual(parse_cost_response(payload, url, self.platform.today, self.platform.today,
                                             tracking_ids=self.keys[1:]), {self.keys[1]:Decimal('7.77')})

    def test_repeated_scroll_to_visible_control_stops_after_three_noops(self):
        self.check_scroll_loop(False)

    def test_scroll_that_moves_the_viewport_does_not_count_as_a_noop(self):
        self.check_scroll_loop(True)

    def test_repeated_control_that_changes_date_is_progress_and_other_row_clicks_finish(self):
        date_step = ("<button onclick=\"let s=document.querySelector('#start');"
                     "s.value=(s.value===config.today?'2026-01-01':config.today)\">Change start</button>")
        html = HTML.replace('</main>', date_step + '</main>')
        decision_dates = []
        normal = self.model.decide
        def change_date(task, view, history, *, deadline):
            decision_dates.append(next(n['value'] for n in view['nodes'] if n['text'] == 'Start date'))
            if len(history) < 4:
                control = next(n for n in view['nodes'] if n['text'] == 'Change start')
                return {'tool':'act_on_node', 'arguments':{'action':'click', 'ref':control['ref']}}
            return normal(task, view, history, deadline=deadline)
        with patch('quota_guard.operator_fixture.HTML', html), patch.object(self.model, 'decide', side_effect=change_date):
            self.read()
        self.assertEqual(decision_dates[:5], [self.platform.today, '2026-01-01'] * 2 + [self.platform.today])
        self.assertEqual(self.queries(), [sorted(self.keys)])

    def test_no_progress_offers_single_explicit_recovery_before_fallback(self):
        normal = self.model.decide
        actions = []
        def recover(task, view, history, *, deadline):
            if not actions or 'reopen' in actions:
                actions.append('row-or-apply')
                return normal(task, view, history, deadline=deadline)
            if validate_action('reopen_fee_page', {}, view)[0]:
                actions.append('reopen')
                return {'tool':'reopen_fee_page', 'arguments':{}}
            actions.append('poll')
            return {'tool':'poll_action', 'arguments':{}}
        with patch.object(self.model, 'decide', side_effect=recover):
            self.read()
        self.assertEqual(actions, ['row-or-apply', 'poll', 'poll', 'reopen'] + ['row-or-apply'] * 3)
        self.assertEqual(self.queries(), [sorted(self.keys)])

    def test_unrelated_disabled_toolbar_button_falls_back_without_retrying_batch_each_round(self):
        misleading = HTML.replace('apply.disabled=selected.size===0;', 'apply.disabled=false;')
        misleading = misleading.replace('toolbar.append(apply,selectionCount);',
            "const draft=button('Save draft',()=>{});draft.disabled=true;toolbar.append(draft,apply,selectionCount);")
        with patch('quota_guard.operator_fixture.HTML', misleading):
            with self.assertRaises(CostReadError) as error:
                self.read()
            self.assertEqual(error.exception.reason_code, 'AI_OPERATOR_UNSUPPORTED')
            self.assertFalse(self.queries())
            self.reader.prepare(self.page, tracking_ids=self.keys)
            self.read()
            self.read(list(reversed(self.keys)))
        self.assertEqual(self.queries(), [[self.keys[0]], [self.keys[1]]])
        self.assertEqual([len(s) for s in self.model.scopes], [2, 1, 1, 1, 1])

    def test_mid_selection_identity_replacement_stops_before_second_control(self):
        changed = HTML.replace('if(input.checked)selected.add(key.tracking_id);',
            "if(input.checked){const cell=input.closest('tr').cells[1];cell.textContent='different';"
            "cell.removeAttribute('title');selected.add(key.tracking_id);}")
        with patch('quota_guard.operator_fixture.HTML', changed):
            with self.assertRaises(CostReadError) as error:
                self.read()
        self.assertEqual(error.exception.reason_code, 'AI_OPERATOR_SCOPE_REJECTED')
        self.assertEqual(len(self.model.views), 1)
        self.assertFalse(self.queries())

    def test_prechecked_foreign_row_never_sends_mixed_scope(self):
        foreign = next(k['name'] for k in self.platform.keys if k['tracking_id'] not in self.keys)
        injected = ("if(isUsage){document.querySelector('[aria-label=\"Select " + foreign + "\"]').click()}"
                    "main.setAttribute('aria-busy','false')")
        with patch('quota_guard.operator_fixture.HTML', HTML.replace("main.setAttribute('aria-busy','false')", injected)):
            with self.assertRaises(CostReadError) as error:
                self.read()
        self.assertEqual(error.exception.reason_code, 'AI_OPERATOR_SCOPE_REJECTED')
        self.assertTrue(all(len(scope) == 1 for scope in self.model.scopes))
        self.assertFalse(self.queries())

    def test_rejected_multi_id_format_reverts_only_on_next_requested_read(self):
        transport = self.proxy.request.fetch
        def rejects_batch(url, **kwargs):
            response = transport(url, **kwargs)
            if urlsplit(url).path == COST and url.count('api_key_tracking_id=') > 1:
                response.status = 422
            return response
        with patch.object(self.proxy.request, 'fetch', side_effect=rejects_batch):
            with self.assertRaises(CostReadError) as error:
                self.read()
            self.assertTrue(error.exception.retryable)
            self.assertEqual(self.queries(), [sorted(self.keys)])
            self.read(list(reversed(self.keys)))
        self.assertEqual(self.queries(), [sorted(self.keys), [self.keys[1]]])

    def test_rate_limited_batch_does_not_retry_and_reports_wait(self):
        transport = self.proxy.request.fetch
        def limited(url, **kwargs):
            response = transport(url, **kwargs)
            if urlsplit(url).path == COST:
                response.status = 429
                response.headers['retry-after'] = '47'
            return response
        with patch.object(self.proxy.request, 'fetch', side_effect=limited):
            with self.assertRaises(CostReadError) as error:
                self.read()
        self.assertEqual((error.exception.reason_code, error.exception.retry_after_seconds), ('HTTP_ERROR', 47))
        self.assertEqual(self.queries(), [sorted(self.keys)])


class AdaptiveReader:
    def __init__(self, *, single=False, missing=()):
        self.single = single
        self.missing = missing
        self.queries = []

    def read(self, start, end, *, tracking_ids):
        self.queries.append((start, end, tuple(tracking_ids)))
        return examples.payload(start, end, tracking_ids, missing=self.missing)

    def read_available(self, start, end, *, tracking_ids):
        return self.read(start, end, tracking_ids=tracking_ids[:1] if self.single else tracking_ids)


class AdaptiveSchedulingTests(unittest.TestCase):
    def test_period_wraparound_respects_fair_order_on_batched_and_single_ui(self):
        a, b, c = examples.A, examples.B, examples.C
        for single in (False, True):
            with self.subTest(single=single):
                reader = AdaptiveReader(single=single, missing=[c])
                rotation = {'last_key': b}
                actual, source, observed = read_scoped_period_round(reader, '2026-11-01', '2026-11-10',
                    [a, b, c], rotation, started_monotonic=time.monotonic())
                self.assertEqual(actual, {a: Decimal('1.3'), b: Decimal('1.3')})
                self.assertEqual(rotation['last_key'], b)
                self.assertTrue(source and observed)
                self.assertEqual([q[2] for q in reader.queries], [(c,), (a,), (b,)] if single else [(c, a, b)])

    def test_lifetime_groups_only_matching_dates_and_requires_current_per_key_evidence(self):
        a, b, c = examples.A, examples.B, examples.C
        day = '2026-11-10'
        periods = creation_periods({a: examples.stamp(day), b: examples.stamp('2026-11-09'),
                                    c: examples.stamp(day)}, day, examples.NOW)
        reader = AdaptiveReader()
        def advance(prior=None, max_requests=256):
            return read_lifetime_round(reader, periods, {a:'A', b:'B', c:'C'}, 'local', prior,
                emit=lambda *a, **k: None, started_monotonic=time.monotonic(), max_requests=max_requests)
        totals, source, saved, _ = advance()
        self.assertEqual(totals, dict.fromkeys((a, b, c), Decimal('1.3')))
        self.assertEqual(reader.queries, [(day, day, (a, c)), ('2026-11-09', day, (b,))])
        reader.missing = [c]
        totals, next_source, saved, _ = advance(saved)
        self.assertEqual(totals, dict.fromkeys((a, b), Decimal('1.3')))
        self.assertNotEqual(source, next_source)
        self.assertIsNone(saved['records'][c]['cells'][day]['amount'])
        reader.queries.clear()
        advance(saved, max_requests=1)
        self.assertEqual([len(q[2]) for q in reader.queries], [1])

    def test_wrong_subset_or_unrequested_id_is_rejected_before_publishing(self):
        keys = [examples.A, examples.B, examples.C]
        for scope in (keys[1:2], keys[:2], ['wrong-key-id']):
            reader = AdaptiveReader()
            with patch.object(reader, 'read_available', return_value=examples.payload('2026-11-01', '2026-11-10', scope)):
                with self.assertRaises(CostReadError) as error:
                    read_scoped_period_round(reader, '2026-11-01', '2026-11-10', keys, {}, started_monotonic=time.monotonic())
            self.assertEqual(error.exception.reason_code, 'COST_SCOPE_MISMATCH')
