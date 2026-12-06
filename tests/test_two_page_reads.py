"""Paired direct-row fee reads through two real Chromium pages on loopback."""
from datetime import date, timedelta
from decimal import Decimal
import json
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from quota_guard import operator_fixture
from quota_guard.cost_parser import parse_cost_response
from quota_guard.lifetime_costs import creation_periods, read_lifetime_round
from quota_guard.platform_http import CostReadError
from quota_guard.web_operator import AIConsoleCostReader
import test_web_operator as browser
import test_lifetime_collection as examples
from test_adaptive_cost_reads import AdaptiveReader


class TwoPageReads(unittest.TestCase):
    setUpClass = classmethod(browser.OperatorBrowserTests.setUpClass.__func__)
    tearDownClass = classmethod(browser.OperatorBrowserTests.tearDownClass.__func__)
    tearDown = browser.OperatorBrowserTests.tearDown

    def setUp(self):
        browser.OperatorBrowserTests.setUp(self)
        self.a, self.b = self.platform.target_id, self.platform.control_id
        self.platform.cost_by_id.update({self.a:'1.15', self.b:'2.78'})
        self.day = self.platform.today
        self.prior = (date.fromisoformat(self.day) - timedelta(days=1)).isoformat()
        self.reader = AIConsoleCostReader(self.context, page=self.page, runtime=self.runtime)
        self.reader.prepare(self.page, tracking_ids=[self.a, self.b])
        self.reader.read_available(self.day, self.day, tracking_ids=[self.a,self.b])
        self.assertTrue(self.reader.can_read_pair)

    def test_page_preparation_overlaps_inference_and_each_receipt_keeps_its_window_and_clock(self):
        began = time.monotonic()
        owner = threading.get_ident()
        sibling_loading = threading.Event()
        started_model = threading.Event()
        def mark(request):
            if (request.url.endswith('/get_api_keys') and request.frame.page is not self.page
                    and started_model.is_set()):
                self.assertEqual(threading.get_ident(), owner)
                sibling_loading.set()
        self.context.on('request', mark)
        original = self.runtime.decide
        def decide(task, view, history, **kwargs):
            if task['target_ids'] == [self.a] and not started_model.is_set():
                self.assertNotEqual(threading.get_ident(), owner)
                started_model.set()
                self.assertTrue(sibling_loading.wait(4), 'sibling cannot navigate while first slot is busy')
            return original(task, view, history, **kwargs)
        windows = [(self.prior, self.day, self.a), (self.day, self.day, self.b)]
        with patch.object(self.runtime, 'decide', side_effect=decide):
            receipts = self.reader.read_pair(windows)
        self.context.remove_listener('request', mark)
        for (start, end, key), (url, payload, observed) in zip(windows, receipts):
            amount = Decimal(self.platform.cost_by_id[key])
            self.assertEqual(parse_cost_response(payload, url, start, end, tracking_ids=[key]), {key:amount})
            self.assertLessEqual(began, observed[1])
        self.assertLess(receipts[0][2][1], receipts[1][2][1])
        self.assertEqual(len(self.context.pages), 2)
        self.assertEqual(sum(e['kind']=='post_arrival' for e in self.platform.events), 0)
        self.reader.clear()
        self.assertEqual(self.context.pages, [self.page])

    def test_other_pages_scope_and_unsanctioned_write_never_reach_server(self):
        for injected, expected in [
                ('ids=['+json.dumps(self.a)+'];', 'AI_OPERATOR_SCOPE_REJECTED'),
                ("await fetch('__EDIT__',{method:'POST',headers,body:'{}'});return;",
                 'AI_OPERATOR_WRITE_REJECTED')]:
            self.reader.read_available(self.day, self.day, tracking_ids=[self.a, self.b])
            old = 'async function readCost(ids){'
            html = operator_fixture.HTML.replace(old, old+'if(ids[0]==='+json.dumps(self.b)+'){'+injected+'}')
            baseline = sum(e['kind']=='cost_read' for e in self.platform.events)
            with patch.object(operator_fixture, 'HTML', html), self.assertRaises(CostReadError) as failed:
                self.reader.read_pair([(self.day,self.day,self.a), (self.day,self.day,self.b)])
            self.assertEqual(failed.exception.reason_code, expected)
            self.assertEqual(self.context.pages, [self.page])
            self.assertFalse(self.reader.can_read_pair)
            events = [e for e in self.platform.events if e['kind']=='cost_read'][baseline:]
            self.assertLessEqual(len(events), 1)
            self.assertTrue(all(e['ids']==[self.a] for e in events))
            self.assertFalse(any(e['kind']=='post_arrival' for e in self.platform.events))

    def test_one_pages_429_preserves_retry_after_and_releases_both_gates(self):
        original = self.proxy.request.fetch
        def limited(url, **options):
            response = original(url, **options)
            if (urlsplit(url).path == operator_fixture.COST
                    and parse_qs(urlsplit(url).query)['api_key_tracking_id'] == [self.a]):
                response.status = 429
                response.headers['retry-after'] = '31'
            return response
        with patch.object(self.proxy.request, 'fetch', side_effect=limited), self.assertRaises(CostReadError) as failed:
            self.reader.read_pair([(self.day,self.day,self.a), (self.day,self.day,self.b)])
        self.assertEqual((failed.exception.reason_code, failed.exception.retry_after_seconds), ('HTTP_ERROR', 31))
        self.assertEqual(self.context.pages, [self.page])
        self.assertFalse(self.reader.can_read_pair)
        self.assertFalse(any(e['kind']=='post_arrival' for e in self.platform.events))


class PairSchedulingTests(unittest.TestCase):
    def test_two_distinct_receipts_consume_two_requests_and_preserve_observation_start(self):
        ids = [examples.A, examples.B, examples.C]
        day = '2026-11-10'
        clock = (time.time() - 1, time.monotonic() - 1)
        class Reader(AdaptiveReader):
            can_read_pair = True
            def read_pair(self, windows):
                return [(*self.read(start, end, tracking_ids=[key]),
                         (clock[0]+i/10, clock[1]+i/10)) for i, (start, end, key) in enumerate(windows)]
        reader = Reader()
        periods = creation_periods(dict.fromkeys(ids, examples.stamp(day)), day, examples.NOW)
        totals, _, saved, observed = read_lifetime_round(reader, periods, dict(zip(ids, 'abc')), 'sample', None,
            emit=lambda *a, **kw: None, started_monotonic=time.monotonic(), max_requests=2)
        self.assertEqual(totals, dict.fromkeys(ids[:2], Decimal('1.3')))
        self.assertEqual(saved['sequence'], 2)
        self.assertEqual(observed, clock)
        self.assertNotEqual(saved['records'][ids[0]]['cells'][day]['digest'],
                            saved['records'][ids[1]]['cells'][day]['digest'])
        self.assertEqual(reader.queries, [(day, day, (k,)) for k in ids[:2]])
