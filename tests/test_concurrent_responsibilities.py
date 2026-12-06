"""Offline target-scoped claims using production ledger and registry transactions."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from uuid import uuid4

from quota_guard.core import DataStore, GuardError, Person
from quota_guard.declared_recovery import SEND_PREFIX
from quota_guard.responsibility_gate import ResponsibilityGate, ledger_anchor, target_hash
from quota_guard.responsibility_registry import RegistryError, VERIFIED_TARGETS


class TargetResponsibilityTests(unittest.TestCase):
    keys = [{'name': name, 'tracking_id': 'synthetic-id-' + name} for name in ('Alpha', 'Beta', 'Gamma')]

    def setUp(self):
        base = Path(__file__).resolve().parents[2] / 'TEMP'
        base.mkdir(exist_ok=True)
        temp = tempfile.TemporaryDirectory(dir=base)
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.store = self.ledger('A')
        self.other = self.ledger('B')
        self.registry_dir = self.folder / 'shared' / 'registry'
        self.gate = ResponsibilityGate(self.registry_dir)
        self.gate.initialize([self.store, self.other])

    def ledger(self, name):
        store = DataStore(self.folder / name)
        store.initialize(len(self.keys), '20', date.today().isoformat())
        store.save_people([Person(key['name'], Decimal('1')) for key in self.keys])
        store.bind_keys(self.keys, 'synthetic-account')
        return store

    def claim(self, index, store=None, *, scope=VERIFIED_TARGETS, pending=True):
        store = store or self.store
        key = self.keys[index]
        receipt = self.gate.claim(store, uuid4().hex, key['tracking_id'], account_scope=scope)
        if pending:
            store.record_action(key['name'], key['tracking_id'], 'pending', 'test',
                                operation_id=receipt.operation_id, responsibility=receipt.to_dict())
        return receipt

    def send(self, index, receipt):
        key = self.keys[index]
        return self.gate.possible_send(self.store, receipt, write_requested=lambda: self.store.record_action(
            key['name'], key['tracking_id'], 'requested', 'test', operation_id=receipt.operation_id,
            recovery_evidence={'schema': 1, 'account_id': 'synthetic-account',
            'target_tracking_id': key['tracking_id'], 'known_tracking_ids': [k['tracking_id'] for k in self.keys],
            'source': 'prepared_http_inventory_v1'}))

    def outcome(self, index, receipt, status):
        key = self.keys[index]
        self.store.record_action(key['name'], key['tracking_id'], status, 'test',
                                 operation_id=receipt.operation_id, continuation=True)

    def test_unknown_blocks_same_target_across_ledgers_and_other_target_settles_first(self):
        a = self.claim(0)
        self.assertTrue(self.send(0, a))
        self.outcome(0, a, 'unknown_result')
        self.gate = ResponsibilityGate(self.registry_dir)
        self.assertEqual(self.gate.check_available(self.other, account_scope=VERIFIED_TARGETS), {a.target_hash})
        with self.assertRaises(RegistryError):
            self.claim(0, self.other)
        b = self.claim(1)
        self.assertTrue(self.send(1, b))
        self.outcome(1, b, 'absent_verified')
        self.assertTrue(self.gate.settle(self.store, b))
        self.assertFalse(self.gate.settle(self.store, a))
        self.assertEqual(self.gate.reconcile(self.store), 0)
        self.assertEqual(self.gate.check_available(self.store, account_scope=VERIFIED_TARGETS), {a.target_hash})
        self.outcome(0, a, 'absent_verified')
        self.assertTrue(self.gate.settle(self.store, a))
        self.assertEqual(ledger_anchor(self.store)['checkpoint'], b.generation)
        self.assertFalse(self.gate.registry.open_obligations())

    def test_older_preparation_can_send_after_newer_checkpoint_and_recover_older_unsent(self):
        a = self.claim(0)
        b = self.claim(1)
        self.assertTrue(self.send(0, a))
        c = self.claim(2)
        self.assertTrue(self.send(2, c))
        self.assertEqual(self.gate.reconcile(self.store), 1)
        self.assertEqual(ledger_anchor(self.store)['checkpoint'], c.generation)
        self.assertEqual(self.store.latest_action_record(self.keys[1]['tracking_id'])['status'], 'cancelled')
        with self.assertRaises(GuardError):
            self.send(1, b)
        self.assertEqual(self.gate.check_available(self.other, account_scope=VERIFIED_TARGETS),
                         {a.target_hash, c.target_hash})

    def test_reopen_repairs_latest_claim_gap_first_without_erasing_other_unknown(self):
        a = self.claim(0)
        self.send(0, a)
        self.outcome(0, a, 'unknown_result')
        b = self.claim(1)
        c = self.claim(2, pending=False)
        with self.assertRaises(GuardError):
            self.gate.check_available(self.other, account_scope=VERIFIED_TARGETS)
        self.gate = ResponsibilityGate(self.registry_dir)
        self.assertEqual(self.gate.reconcile(self.store), 2)
        self.assertEqual(ledger_anchor(self.store)['checkpoint'], c.generation)
        self.assertEqual(self.gate.check_available(self.store, account_scope=VERIFIED_TARGETS), {a.target_hash})
        with self.assertRaises(GuardError):
            self.send(1, b)

    def test_single_target_claim_race_across_two_ledgers(self):
        barrier = threading.Barrier(2)
        def contender(store):
            barrier.wait()
            try:
                return self.claim(0, store)
            except GuardError:
                return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(contender, (self.store, self.other)))
        self.assertEqual(sum(result is not None for result in outcomes), 1)
        self.assertEqual(len(self.gate.registry.open_obligations()), 1)

    def test_missing_local_send_witness_cannot_unlock_another_target(self):
        a = self.claim(0)
        self.send(0, a)
        with self.store._connect() as db:
            db.execute('DELETE FROM meta WHERE key=?', (SEND_PREFIX + a.operation_id,))
        with self.assertRaises(RegistryError):
            self.claim(1, self.other)

    def test_v3_unresolved_stays_global_after_upgrade(self):
        legacy = self.claim(0, scope=None)
        self.send(0, legacy)
        registry = self.gate.registry
        with closing(sqlite3.connect(registry.db_path)) as db, db:
            db.execute('DROP TABLE target_slots')
            db.execute('PRAGMA user_version=3')
            db.execute('UPDATE metadata SET schema=3')
        anchor = json.loads(registry.anchor_path.read_text(encoding='utf-8'))
        anchor['schema'] = 3
        registry.anchor_path.write_text(json.dumps(anchor), encoding='utf-8')
        self.assertEqual(self.gate.reconcile(self.store), 0)
        self.assertIsNone(registry.open_obligations()[0]['account_scope'])
        with self.assertRaises(GuardError):
            self.claim(1, self.other)
        self.outcome(0, legacy, 'absent_verified')
        self.assertTrue(self.gate.settle(self.store, legacy))
        self.assertEqual(self.claim(1, self.other).target_hash, target_hash(self.keys[1]['tracking_id']))
