"""Cross-target replay uses fresh controls and ends at the next eight-key batch."""
from decimal import Decimal
import threading
import time
import unittest
from uuid import NAMESPACE_URL, uuid5

from quota_guard.cost_parser import parse_cost_response
from quota_guard.operator_fixture import synthetic_mask
from quota_guard.operator_layout import LayoutPlans, ObservedStep
from quota_guard.platform_keys import DeleteTarget
from quota_guard.revocation_permit import DeletePermit
from quota_guard.web_operator import WebOperator
import test_web_operator as browser
from test_adaptive_cost_reads import PublicFilterModel


class LayoutBrowserTests(unittest.TestCase):
    setUpClass = classmethod(browser.OperatorBrowserTests.setUpClass.__func__)
    tearDownClass = classmethod(browser.OperatorBrowserTests.tearDownClass.__func__)
    setUp = browser.OperatorBrowserTests.setUp
    tearDown = browser.OperatorBrowserTests.tearDown

    def targets(self, count):
        template = next(k for k in self.platform.keys if k['key_type'] == 'NORMAL')
        rows = []
        for i in range(count):
            identity = str(uuid5(NAMESPACE_URL, 'layout-test-' + str(i)))
            rows.append({**template, 'tracking_id': identity, 'sensitive_id': synthetic_mask(identity),
                         'name': f'Willow {10+i}'})
            self.platform.cost_by_id[identity] = f'{i+1}.12'
        self.platform.keys.extend(reversed(rows))
        return rows

    def test_fresh_exact_read_rows_and_new_eight_key_demonstration(self):
        rows = self.targets(9)
        self.runtime.layout_plans = LayoutPlans()
        day = self.platform.today
        for i, row in enumerate(rows):
            ids = [row['tracking_id']]
            url, data = self.operator.read_cost(day, day, ids)
            self.assertEqual(parse_cost_response(data, url, day, day, tracking_ids=ids),
                             {ids[0]: Decimal(f'{i+1}.12')})
            self.platform.keys.reverse()
        self.assertEqual(len(self.runtime.actions), 2)
        self.assertEqual(sum(e=='operator_layout_action' for e,_ in self.events), 7)
        self.assertEqual(len([e for e in self.platform.events if e['kind']=='post_arrival']), 0)

    def test_eight_exact_checkboxes_and_one_scoped_request(self):
        rows = self.targets(8)
        ids = [r['tracking_id'] for r in rows]
        self.platform.variant = 'heldout_review'
        model = PublicFilterModel()
        model.layout_plans = LayoutPlans()
        op = WebOperator(self.page, model)
        day = self.platform.today
        url, data = op.read_cost(day, day, ids[:1], candidate_ids=ids)
        self.assertEqual(set(parse_cost_response(data, url, day, day, tracking_ids=ids)), set(ids))
        self.assertEqual(len(model.views), 2)  # one checkbox, then the distinct apply command
        self.assertEqual(sum(e['kind']=='cost_read' for e in self.platform.events), 1)

    def test_exact_delete_after_reorder_and_changed_confirmation(self):
        rows = self.targets(3)
        self.runtime.layout_plans = LayoutPlans()
        counts = []
        for i, r in enumerate(rows):
            if i == 2:
                self.platform.variant = 'confirm2'
            permit = DeletePermit(target_tracking_id=r['tracking_id'])
            def approve(current=permit):
                if current.ready.wait(10):
                    current.decide(True)
            thread = threading.Thread(target=approve, daemon=True)
            thread.start()
            target = DeleteTarget(r['tracking_id'], r['name'], r['sensitive_id'], r['created_at'])
            self.operator.delete(target, permit, [k['tracking_id'] for k in self.platform.keys],
                                 deadline=time.monotonic()+12)
            thread.join(1)
            self.platform.keys.reverse()
            counts.append(len(self.runtime.actions))
        self.assertEqual(counts, [2,2,4])
        self.assertEqual(sum(e['kind']=='post_arrival' for e in self.platform.events), len(rows))
        self.assertCountEqual([e['target_id'] for e in self.platform.events if e['kind']=='delete_applied'],
                              [r['tracking_id'] for r in rows])


class LayoutIdentityTests(unittest.TestCase):
    def test_conflicting_or_missing_confirmation_identity_cannot_reuse_step(self):
        key = str(uuid5(NAMESPACE_URL, 'test A'))
        other = str(uuid5(NAMESPACE_URL, 'test B'))
        task = {'kind':'DELETE', 'target_id':key}
        for msg in ('Confirm?', 'Delete '+other, 'Delete '+key+' '+other):
            view = {'dialog':{'message':msg, 'ref':'dialog-1', 'type':'confirm'},'nodes':[]}
            step = ObservedStep(task, view)
            self.assertIsNone(step.key)
            self.assertIsNone(step.resolve((b'old', 'handle_dialog','accept',None)))

    def test_relogin_discards_session_steps(self):
        plans = LayoutPlans()
        before = plans.begin(object(), 'DELETE', 1)
        before.steps[b'sample'] = True
        self.assertFalse(plans.begin(object(), 'DELETE', 1).steps)
