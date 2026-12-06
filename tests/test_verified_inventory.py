"""Sequential revocations and single-use inventory hints on loopback Chromium."""
from dataclasses import replace
import threading
import json
import unittest
from unittest.mock import Mock, patch
from uuid import UUID

from playwright.sync_api import BrowserContext

import test_web_operator as browser
from quota_guard.browser_service import BrowserService
from quota_guard import operator_fixture
from quota_guard.operator_fixture import synthetic_mask
from quota_guard.revocation_permit import DeletePermit, RevocationNotSubmitted
from quota_guard.platform_keys import DeleteTarget
from quota_guard.web_operator import WebOperator, WebOperatorError


class VerifiedInventoryTests(unittest.TestCase):
    setUpClass = classmethod(browser.OperatorBrowserTests.setUpClass.__func__)
    tearDownClass = classmethod(browser.OperatorBrowserTests.tearDownClass.__func__)
    tearDown = browser.OperatorBrowserTests.tearDown

    def setUp(self):
        browser.OperatorBrowserTests.setUp(self)
        self.platform.account_subject = str(UUID(int=2101))
        original = next(row for row in self.platform.keys if row['tracking_id'] == self.platform.target_id)
        self.other = next(row for row in self.platform.keys if row['tracking_id'] == self.platform.control_id)
        survivor_id = str(UUID(int=9091))
        self.platform.keys.append({**original, 'tracking_id':survivor_id, 'name':'Control',
                                   'sensitive_id':synthetic_mask(survivor_id)})
        self.first = original
        transport = self.proxy.request
        request = patch.object(BrowserContext, 'request', property(lambda ctx: transport))
        request.start()
        self.addCleanup(request.stop)
        self.service = object.__new__(BrowserService)
        self.service.page, self.service.context = self.page, self.context
        self.service.key_table_stable_seconds = .001
        self.service.key_table_timeout = 4
        self.service._get_operator_runtime = lambda **kwargs: self.runtime
        self.service._log = Mock()
        self.service._read_keys()

    def delete(self, row):
        permit = DeletePermit(target_tracking_id=row['tracking_id'])
        def allow():
            if permit.ready.wait(6):
                permit.decide(True)
        worker = threading.Thread(target=allow, daemon=True)
        worker.start()
        try:
            return self.service._revoke(row['name'], row['tracking_id'], permit)
        finally:
            worker.join(7)

    def count(self, kind):
        return sum(e['kind'] == kind for e in self.platform.events)

    def test_verified_absence_then_reordered_rows_use_one_less_navigation(self):
        before = self.count('page')
        self.assertTrue(self.delete(self.first)['absent'])
        first_pages = self.count('page') - before
        hint = self.service._verified_inventory
        self.assertIsNotNone(hint)
        self.assertNotIn('sensitive_id', repr(hint))
        self.platform.keys.reverse()
        before = self.count('page')
        self.assertTrue(self.delete(self.other)['absent'])
        self.assertEqual(self.count('page') - before, first_pages - 1)
        self.service._log.assert_any_call('verified_inventory_reused', key_count=3)
        self.assertEqual(self.count('post_arrival'), 2)
        self.assertEqual([e['target_id'] for e in self.platform.events if e['kind']=='delete_applied'],
                         [self.first['tracking_id'], self.other['tracking_id']])

    def test_stale_partial_page_and_other_session_consume_hint_without_authority(self):
        self.delete(self.first)
        hint = self.service._verified_inventory
        args = (self.other['name'], self.other['tracking_id'])
        for changed in (replace(hint, observed=hint.observed-31), replace(hint, context=object()),
                        replace(hint, principal=None), replace(hint, anchor='old')):
            self.service._verified_inventory = changed
            self.assertIsNone(self.service._take_inventory_hint(*args))
            self.assertIsNone(self.service._verified_inventory)
        self.service._verified_inventory = hint
        self.page.evaluate("""() => {
            const nav = document.createElement('nav');
            nav.setAttribute('aria-label','pagination');
            nav.innerHTML = '<b aria-current="page">1</b><button aria-label="Next page">Next page</button>';
            document.body.append(nav);
        }""")
        self.assertIsNone(self.service._take_inventory_hint(*args))
        self.page.evaluate("document.querySelector('nav[aria-label=pagination]').remove()")
        self.service._verified_inventory = hint
        self.page.evaluate("document.querySelector('tbody tr').remove()")
        self.assertIsNone(self.service._take_inventory_hint(*args))
        self.service._verified_inventory = hint
        self.service.reuse_inventory_receipts = False
        self.assertIsNone(self.service._take_inventory_hint(*args))
        self.assertEqual(self.count('post_arrival'), 1)

    def test_same_name_new_id_refuses_before_any_browser_write(self):
        self.delete(self.first)
        original = self.other['tracking_id']
        self.other['tracking_id'] = str(UUID(int=8301))
        with self.assertRaises(RevocationNotSubmitted):
            with self.service._prepared_http_target(self.other['name'], original):
                self.fail('Replaced target reached the write phase')
        self.assertIsNone(self.service._verified_inventory)
        self.assertEqual(self.count('post_arrival'), 1)

    def test_subject_switch_refuses_even_if_inventory_looks_identical(self):
        self.delete(self.first)
        self.platform.account_subject = str(UUID(int=2102))
        with self.assertRaises(RevocationNotSubmitted):
            with self.service._prepared_http_target(self.other['name'], self.other['tracking_id']):
                self.fail('Different subject reached the write phase')
        self.assertEqual(self.count('post_arrival'), 1)

    def test_selected_duplicate_blocks_both_ids_while_other_duplicate_names_do_not_block(self):
        self.other['name'] = self.first['name']
        self.service._read_keys()
        for row in (self.first, self.other):
            with self.assertRaises(RevocationNotSubmitted) as failed:
                with self.service._prepared_http_target(row['name'], row['tracking_id']):
                    self.fail('Ambiguous name reached the write phase')
            self.assertEqual(failed.exception.reason_code, 'KEY_TARGET_NAME_AMBIGUOUS')
        self.assertEqual(self.count('post_arrival'), 0)
        unique = next(row for row in self.platform.keys if row['name'] == 'Control')
        self.assertTrue(self.delete(unique)['absent'])
        self.assertEqual(self.count('post_arrival'), 1)
        # Even a just-confirmed snapshot cannot disambiguate the selected name.
        self.assertIsNone(self.service._take_inventory_hint(self.other['name'], self.other['tracking_id']))

    def test_recovery_verification_observes_absence_without_seeding_another_delete(self):
        current = self.service.known_keys.copy()
        self.platform.keys.remove(self.first)
        response = self.service._verify_revoke(self.first['name'], self.first['tracking_id'], current,
                                               account_principal=self.service._bound_principal)
        self.assertTrue(response['absent'])
        self.assertIsNone(self.service._verified_inventory)
        self.assertFalse(self.count('post_arrival'))

    def test_unknown_layout_or_hostile_foreign_row_choice_delivers_zero_click_events(self):
        self.context.add_init_script("""document.addEventListener('click', () => {
            window.__deliveredClicks = (window.__deliveredClicks || 0) + 1;
        }, true)""")
        target = DeleteTarget(self.first['tracking_id'], self.first['name'],
                              self.first['sensitive_id'], self.first['created_at'])
        before = self.runtime.decide
        def select_foreign(task, view, history, **kwargs):
            return before({**task, 'target_id': self.other['tracking_id']}, view, history, **kwargs)
        # The second case deliberately hands the model all rows to exercise the
        # independent click boundary even if model-facing filtering is broken.
        for unknown in (True, False):
            html = operator_fixture.HTML
            if unknown:
                self.assertIn('Tracking ID', html)
                html = html.replace('Tracking ID', 'Unrecognized ID')
            with (patch.object(operator_fixture, 'HTML', html),
                  patch('quota_guard.web_operator._focus_inventory', side_effect=lambda obs, task: obs),
                  patch.object(self.runtime, 'decide', side_effect=before if unknown else select_foreign),
                  self.assertRaises(WebOperatorError) as failed):
                WebOperator(self.page, self.runtime).delete(target, DeletePermit(), self.service.known_keys)
            self.assertEqual(failed.exception.reason_code, 'AI_OPERATOR_SCOPE_REJECTED')
            self.assertEqual(self.page.evaluate('window.__deliveredClicks || 0'), 0)
        self.assertEqual(self.count('post_arrival'), 0)

    def test_reordered_menu_and_truncated_id_with_title_or_copy_label(self):
        self.platform.variant = 'heldout_review'
        def decide(task, view, history, **kwargs):
            for label in ('Remove permanently', 'Remove key', 'Manage key'):
                for node in view['nodes']:
                    if node['text'] == label:
                        return {'tool':'act_on_node', 'arguments':{'action':'click', 'ref':node['ref']}}
            raise AssertionError('Expected a current visible menu or confirmation action')
        for row, source in ((self.first, 'title'), (self.other, 'copy')):
            display = "identity.textContent=key.tracking_id.slice(0,8)+'…'+key.tracking_id.slice(-12);"
            reference = ('identity.title=key.tracking_id;' if source == 'title' else
                         """let copy=document.createElement('button');
                            copy.setAttribute('aria-label','点击复制：'+key.tracking_id);identity.append(copy);""")
            html = operator_fixture.HTML.replace('identity.title=key.tracking_id;', display + reference)
            with patch.object(operator_fixture, 'HTML', html), patch.object(self.runtime, 'decide', side_effect=decide):
                self.assertTrue(self.delete(row)['absent'])
        self.assertEqual([e['target_id'] for e in self.platform.events if e['kind']=='delete_applied'],
                         [self.first['tracking_id'], self.other['tracking_id']])

    def test_explicit_foreign_name_without_id_stops_before_confirm_even_with_shared_prefix(self):
        self.context.add_init_script("""document.addEventListener('click', event => {
            if (event.target.id === 'confirm') window.__confirmClicked = true;
        }, true)""")
        self.first['name'] = 'Lab'
        self.other['name'] = 'Lab 2'
        for row, wrong in ((self.first, self.other), (self.other, self.first)):
            html = operator_fixture.HTML.replace("key.name+' '+key.tracking_id",
                                                 json.dumps('Key name: '+wrong['name']))
            target = DeleteTarget(row['tracking_id'], row['name'], row['sensitive_id'], row['created_at'])
            with patch.object(operator_fixture, 'HTML', html), self.assertRaises(WebOperatorError) as failed:
                self.operator.delete(target, DeletePermit(), self.service.known_keys)
            self.assertEqual(failed.exception.reason_code, 'AI_OPERATOR_WRITE_REJECTED')
            self.assertFalse(self.page.evaluate('!!window.__confirmClicked'))
        self.assertEqual(self.count('post_arrival'), 0)

    def test_row_rebound_between_queuing_and_actual_click_never_receives_the_event(self):
        key = json.dumps(self.first['tracking_id'])
        self.context.add_init_script("""(() => {
            document.addEventListener('click', () => { window.__clicked = true; }, true);
            const schedule = window.setTimeout;
            window.setTimeout = (callback, delay, ...args) => {
                if (typeof callback !== 'function' || !callback.toString().includes('permitted()'))
                    return schedule(callback, delay, ...args);
                return schedule(() => {
                    const row = Array.from(document.querySelectorAll('tbody tr')).find(
                        tr => tr.cells[1].title === """ + key + """);
                    if (row) row.cells[0].textContent = 'Rebound';
                    callback(...args);
                }, delay);
            };
        })()""")
        target = DeleteTarget(self.first['tracking_id'], self.first['name'],
                              self.first['sensitive_id'], self.first['created_at'])
        with self.assertRaises(WebOperatorError) as failed:
            self.operator.delete(target, DeletePermit(), self.service.known_keys)
        self.assertEqual(failed.exception.reason_code, 'AI_OPERATOR_SCOPE_REJECTED')
        self.assertFalse(self.page.evaluate('!!window.__clicked'))
        self.assertEqual(self.count('post_arrival'), 0)
