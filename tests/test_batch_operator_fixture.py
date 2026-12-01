"""Exercise the batch and held-out pages with Chromium on an owned loopback server."""
from datetime import date, timedelta
from decimal import Decimal
import unittest
from urllib.parse import urlsplit
from uuid import UUID

from playwright.sync_api import sync_playwright

from quota_guard.browser_service import _KEY_TABLE_JS, parse_key_table
from quota_guard.cost_parser import parse_cost_response
from quota_guard.operator_fixture import COST, EDIT, ORIGIN, OfflineContext, OfflinePlatform, synthetic_mask
from quota_guard.platform_http import cost_url
from quota_guard.web_operator import same_cost_request


class BatchFixtureBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        pw = sync_playwright().start()
        cls.addClassCleanup(pw.stop)
        cls.browser = pw.chromium.launch(headless=True, executable_path=pw.chromium.executable_path)
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        self.platform = OfflinePlatform(seed=5619, names=('Cedar', 'Maple')).start()
        self.addCleanup(self.platform.close)
        self.passive = str(UUID(int=998765))
        template = next(key for key in self.platform.keys if key['tracking_id'] == self.platform.control_id)
        self.platform.keys.append(dict(template, name='Passive key', tracking_id=self.passive,
                                       sensitive_id=synthetic_mask(self.passive)))
        self.platform.initial = [dict(row) for row in self.platform.keys]
        self.platform.cost_by_id.update({self.platform.target_id: '0.23', self.platform.control_id: '2.17',
                                         self.passive: '89.72'})
        self.context = self.browser.new_context(service_workers='block')
        self.addCleanup(self.context.close)
        self.context.route('**/*', OfflineContext(self.context, self.platform.origin).route_bottom)
        self.page = self.context.new_page()
        self.page.set_default_timeout(3000)

    def open(self, variant, path):
        self.platform.variant = variant
        self.page.goto(ORIGIN + path)
        self.page.locator('main[data-load-state="ready"]').wait_for()

    def reads(self):
        return [e for e in self.platform.snapshot()['events'] if e['kind'] == 'cost_read']

    def read_selected(self, apply, start, expected):
        with self.page.expect_response(lambda response: urlsplit(response.url).path == COST) as observed:
            apply.click()
        response = observed.value
        url = cost_url(start, self.platform.today, tracking_ids=list(expected))
        self.assertTrue(same_cost_request(response.url, url))
        amounts = parse_cost_response(response.json(), response.url, start, self.platform.today,
                                     tracking_ids=list(expected))
        self.assertEqual(amounts, expected)
        last = self.reads()[-1]
        self.assertEqual(last['source'], 'browser')
        self.assertCountEqual(last['ids'], expected)
        self.assertEqual(last['amounts'], {key: str(value) for key, value in expected.items()})

    def test_multiple_selection_submits_only_on_apply_and_never_includes_passive_keys(self):
        first, second = self.platform.target_id, self.platform.control_id
        start = (date.fromisoformat(self.platform.today) - timedelta(days=4)).isoformat()
        for variant, title in (('multi_select', 'Read selected'), ('heldout_review', 'Apply selected filters')):
            with self.subTest(variant=variant):
                count_before = len(self.reads())
                self.open(variant, '/usage')
                apply = self.page.get_by_role('button', name=title)
                self.assertTrue(apply.is_disabled())
                self.page.get_by_role('textbox', name='Start date').fill(start)
                cedar = self.page.get_by_role('checkbox', name='Select Cedar')
                maple = self.page.get_by_role('checkbox', name='Select Maple')
                cedar.check()
                self.assertEqual(len(self.reads()), count_before)
                self.read_selected(apply, start, {first: Decimal('0.23')})
                maple.check()
                self.read_selected(apply, start, {first: Decimal('0.23'), second: Decimal('2.17')})
                cedar.uncheck()
                self.read_selected(apply, start, {second: Decimal('2.17')})
                maple.uncheck()
                self.assertTrue(apply.is_disabled())
                self.assertEqual(len(self.reads()) - count_before, 3)
                self.assertFalse(self.page.get_by_role('checkbox', name='Select Passive key').is_checked())
                self.assertFalse(any(e['kind'] == 'post_arrival' for e in self.platform.events))
                self.assertEqual(self.platform.keys, self.platform.initial)

    def test_heldout_inventory_menu_and_confirmation_preserve_other_keys(self):
        self.open('heldout_review', '/api_keys')
        keys = parse_key_table(self.page.evaluate(_KEY_TABLE_JS))
        self.assertCountEqual([(key['name'], key['tracking_id']) for key in keys],
                              [(key['name'], key['tracking_id']) for key in self.platform.initial])
        row = self.page.get_by_role('row').filter(has_text=self.platform.target_id)
        for confirm in (False, True):
            row.get_by_role('button', name='Manage key').click()
            row.get_by_role('menuitem', name='Remove key').click()
            dialog = self.page.get_by_role('dialog')
            self.assertIn('Cedar ' + self.platform.target_id, dialog.inner_text())
            if confirm:
                with self.page.expect_response(lambda response: urlsplit(response.url).path == EDIT):
                    dialog.get_by_role('button', name='Remove permanently').click()
            else:
                dialog.get_by_role('button', name='Cancel').click()
                self.assertEqual(self.platform.keys, self.platform.initial)
                self.assertFalse(any(e['kind'] == 'post_arrival' for e in self.platform.events))
        self.assertEqual([e['target_id'] for e in self.platform.events if e['kind'] == 'delete_applied'],
                         [self.platform.target_id])
        self.assertEqual([k for k in self.platform.initial if k['tracking_id'] != self.platform.target_id],
                         self.platform.keys)

    def test_composed_similar_ids_have_distinct_redacted_masks(self):
        ids = [str(UUID(int=i)) for i in range(1, 1002)]
        masks = [synthetic_mask(identity) for identity in ids]
        self.assertEqual(len(set(masks)), len(ids))
        self.assertTrue(all('*****' in value for value in masks))
        ordinary = [key for key in self.platform.keys if key['key_type'] == 'NORMAL']
        self.assertTrue(all(key['sensitive_id'] == synthetic_mask(key['tracking_id']) for key in ordinary))


if __name__ == '__main__':
    unittest.main()
