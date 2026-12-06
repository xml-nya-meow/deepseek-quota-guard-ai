"""Two-source account continuity with an empty inventory, using loopback only."""
from datetime import date
from decimal import Decimal
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from playwright.sync_api import BrowserContext, sync_playwright

from quota_guard.account_principal import PRINCIPAL_URLS, account_tag, matched_principal
from quota_guard.browser_process import _identity_read_result, _inspection_result
from quota_guard.browser_service import BrowserService
from quota_guard.core import AccountMismatch, DataStore, GuardError, Person
from quota_guard.operator_fixture import OfflineContext, OfflinePlatform
from quota_guard.recovery_evidence import prepared_evidence, validate_recovery_evidence
from quota_guard.revocation_permit import DeletePermit, KeyInspectionError, RevocationNotSubmitted


ACCOUNT = '10000000-0000-4000-8000-000000000001'
OTHER = '10000000-0000-4000-8000-000000000002'
KEY = '20000000-0000-4000-8000-000000000001'
TAG = account_tag({'account_id': ACCOUNT})
OTHER_TAG = account_tag({'account_id': OTHER})


class PrincipalTests(unittest.TestCase):
    def test_closed_schema_ignores_opaque_user_names_display_labels_and_key_ids(self):
        for obj in ({'id': ACCOUNT}, {'user_id': ACCOUNT}, {'tracking_id': ACCOUNT},
                    {'name': ACCOUNT}, {'account_id': 'Bearer fake'}, {'account_id': 123},
                    {'account_id': '00000000-0000-0000-0000-000000000000'}):
            self.assertIsNone(account_tag(obj))
        self.assertNotIn(ACCOUNT, TAG)
        self.assertIsNone(matched_principal((None, TAG)))
        with self.assertRaises(AccountMismatch):
            matched_principal((TAG, OTHER_TAG))

    def test_singleton_ipc_and_event_do_not_downgrade_or_accept_a_different_account(self):
        keys = [{'name': 'Cedar', 'tracking_id': KEY}]
        observations = {'current': TAG, 'summary': TAG}
        value = {'keys': keys, 'account_id': TAG, 'account_observations': observations}
        self.assertEqual(_identity_read_result(value, {}), value)
        for changed in ({'current': TAG}, {'current': TAG, 'summary': OTHER_TAG}):
            with self.assertRaises(GuardError):
                _identity_read_result(dict(value, account_observations=changed), {})
        result = {'preflight_passed': True, 'name': 'Cedar', 'tracking_id': KEY, 'key_count': 1}
        with self.assertRaises(KeyInspectionError):
            _inspection_result(result, keys[0])
        self.assertEqual(_inspection_result(dict(result, account_principal=TAG), keys[0])['account_principal'], TAG)
        permit = DeletePermit(target_tracking_id=KEY)
        with self.assertRaises(GuardError):
            permit.set_prepared_inventory(KEY, [KEY])
        permit.require_request_check(lambda _request: TAG)
        permit.prepare_browser_request(object(), KEY, [KEY])
        receipt = prepared_evidence(TAG, permit.prepared_inventory(KEY))
        self.assertEqual(validate_recovery_evidence(receipt, target_tracking_id=KEY, account_id=TAG), receipt)
        with self.assertRaises(GuardError):
            validate_recovery_evidence(dict(receipt, account_principal=OTHER_TAG), target_tracking_id=KEY, account_id=TAG)

    def test_reopened_ledger_retains_original_observation_for_last_target(self):
        with tempfile.TemporaryDirectory() as directory:
            store = DataStore(Path(directory))
            store.initialize(1, '10', date.today().isoformat())
            store.save_people([Person('Cedar', Decimal('0'))])
            keys = [{'name': 'Cedar', 'tracking_id': KEY}]
            pair = {'current': TAG, 'summary': TAG}
            store.bind_keys(keys, TAG, account_observations=pair)
            store.record_action('Cedar', KEY, 'pending', 'offline', operation_id='op-last',
                                evidence=store.action_evidence('Cedar', KEY))
            receipt = prepared_evidence(TAG, {'target_tracking_id': KEY, 'known_tracking_ids': [KEY],
                                             'account_principal': TAG})
            store.record_action('Cedar', KEY, 'requested', 'offline', operation_id='op-last',
                                recovery_evidence=receipt)
            store = DataStore(Path(directory))
            self.assertEqual(store.recovery_tracking_ids(KEY, 'op-last'), {KEY})
            self.assertEqual(store.unresolved_actions()[0]['recovery_evidence'], receipt)
            store.bind_keys([], TAG, account_observations=pair)
            with self.assertRaises(AccountMismatch):
                store.bind_keys([], TAG)
            with self.assertRaises(AccountMismatch):
                store.bind_keys([], OTHER_TAG, account_observations={'current': OTHER_TAG, 'summary': OTHER_TAG})


class LastKeyBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        pw = sync_playwright().start()
        cls.addClassCleanup(pw.stop)
        cls.browser = pw.chromium.launch(headless=True, executable_path=pw.chromium.executable_path)
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        self.platform = OfflinePlatform(account_subject=ACCOUNT).start()
        self.addCleanup(self.platform.close)
        transport = patch.object(BrowserContext, 'request', property(lambda ctx: ctx._loopback_transport))
        transport.start()
        self.addCleanup(transport.stop)
        self.target = next(key for key in self.platform.keys if key['tracking_id'] == self.platform.target_id)
        self.platform.keys[:] = [self.target]
        self.service = self.open_service()

    def open_service(self):
        context = self.browser.new_context(service_workers='block')
        self.addCleanup(context.close)
        offline = OfflineContext(context, self.platform.origin)
        context._loopback_transport = offline.request
        context.route('**/*', offline.route_bottom)
        service = object.__new__(BrowserService)
        service.context, service.page = context, context.new_page()
        service.key_table_stable_seconds = .01
        service.key_table_timeout = 4
        service.page.set_default_timeout(3000)
        return service

    def test_last_target_rechecks_original_session_at_write_and_after_restart(self):
        name, key = self.target['name'], self.target['tracking_id']
        self.assertEqual(self.service._read_keys()['account_id'], TAG)
        self.assertEqual(self.service._inspect_revoke(name, key)['account_principal'], TAG)
        with self.service._prepared_http_target(name, key) as (manager, _, known):
            self.assertEqual(known, {key})
            original = Mock()
            original.header_value.return_value = manager._headers['Authorization']
            manager.verify_request_session(original)
            self.assertEqual(manager.verify_session_principal(TAG), TAG)
            original.header_value.return_value = 'Bearer other-fixture'
            with self.assertRaises(GuardError):
                manager.verify_request_session(original)
        self.platform.keys.clear()
        reopened = self.open_service()
        self.assertEqual(reopened._verify_revoke(name, key, [key], account_principal=TAG),
                         {'present': False, 'absent': True})
        for source in ('browser', 'api-context'):
            paths = {e['path'] for e in self.platform.events if e['kind'] == 'principal_read' and e['source'] == source}
            self.assertEqual(paths, {url.split('.com')[1] for url in PRINCIPAL_URLS})
        self.platform.account_subject = OTHER
        with self.assertRaises(AccountMismatch):
            reopened._verify_revoke(name, key, [key], account_principal=TAG)
        self.assertFalse(any(e['kind'] == 'post_arrival' for e in self.platform.events))

    def test_automatic_retains_only_normal_even_with_nonordinary_controls_force_remains_separate(self):
        name, key = self.target['name'], self.target['tracking_id']
        dsh = next(k for k in self.platform.initial if k['key_type'] == 'DSH')
        other_kind = dict(dsh, key_type='FUTURE', name='Other', tracking_id=OTHER)
        self.platform.keys.extend([dsh, other_kind])
        self.service._read_keys()
        with self.assertRaises(RevocationNotSubmitted) as retained:
            self.service._revoke(name, key, DeletePermit(purpose='automatic'))
        self.assertEqual(retained.exception.reason_code, 'KEY_LAST_NORMAL_RETAINED')
        self.assertEqual(self.service._inspect_revoke(name, key)['key_count'], 3)
        self.assertFalse(any(event['kind'] == 'post_arrival' for event in self.platform.events))

    def test_two_normal_receipts_rechecked_if_other_key_disappears_before_grant(self):
        other = next(k for k in self.platform.initial if k['tracking_id'] == self.platform.control_id)
        self.platform.keys.append(other)
        self.service._read_keys()
        with self.service._prepared_http_target(self.target['name'], self.platform.target_id,
                                                purpose='automatic') as (manager, target, _):
            manager.verify_request_target(target, automatic=True)
            self.platform.keys.remove(other)
            with self.assertRaises(RevocationNotSubmitted) as retained:
                manager.verify_request_target(target, automatic=True)
        self.assertEqual(retained.exception.reason_code, 'KEY_LAST_NORMAL_RETAINED')
        self.assertFalse(any(event['kind'] == 'post_arrival' for event in self.platform.events))

    def test_late_duplicate_target_name_prevents_both_purposes(self):
        other = next(k for k in self.platform.initial if k['tracking_id'] == self.platform.control_id)
        self.platform.keys.append(other)
        self.service._read_keys()
        with self.service._prepared_http_target(self.target['name'], self.platform.target_id) as (manager, target, _):
            other['name'] = target.name
            for automatic in (True, False):
                with self.assertRaises(GuardError):
                    manager.verify_request_target(target, automatic=automatic)
        self.assertFalse(any(event['kind'] == 'post_arrival' for event in self.platform.events))

    def test_restarted_legacy_operation_fetches_http_even_without_actor_receipt(self):
        self.platform.account_subject = None
        other = next(k for k in self.platform.initial if k['tracking_id'] == self.platform.control_id)
        self.platform.keys.append(other)
        service = self.open_service()
        fresh_dom = service._keys
        # A stale/optimistic DOM omits the target while HTTP still contains it.
        service._keys = lambda: [row for row in fresh_dom() if row['tracking_id'] != self.platform.target_id]
        with self.assertRaisesRegex(GuardError, 'HTTP'):
            service._verify_revoke(self.target['name'], self.platform.target_id,
                                   [self.platform.target_id, self.platform.control_id], require_http=True)
        self.assertTrue(any(e['kind'] == 'identity_read' and e['source'] == 'api-context'
                            for e in self.platform.events))
        self.assertFalse(any(e['kind'] == 'post_arrival' for e in self.platform.events))

    def test_missing_evidence_renamed_target_and_changed_actor_are_distinct_failures(self):
        name, key = self.target['name'], self.target['tracking_id']
        self.service._read_keys()
        self.platform.account_subject = OTHER
        with self.assertRaises(KeyInspectionError):
            self.service._inspect_revoke(name, key)
        self.platform.account_subject = ACCOUNT
        self.target['name'] = 'Renamed'
        with self.assertRaises(GuardError):
            self.service._verify_revoke(name, key, [key], account_principal=TAG)
        self.target['name'] = name
        self.platform.account_subject = None
        self.assertNotEqual(self.service._read_keys()['account_id'], TAG)
        with self.assertRaises(KeyInspectionError) as caught:
            self.service._inspect_revoke(name, key)
        self.assertEqual(caught.exception.reason_code, 'KEY_LAST_TARGET')
        self.assertFalse(any(e['kind'] == 'post_arrival' for e in self.platform.events))
