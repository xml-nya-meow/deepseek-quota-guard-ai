"""Join ledger evidence to the shared registry; no browser or remote actions.

The period identity is immutable and copied with a ledger. Paths only locate it.
An explicit initial inventory establishes the supported scope, not a claim to
discover every ledger on this computer. Credentials never enter the registry.
"""
from hashlib import sha256
import json
from pathlib import Path

from .account_principal import is_principal
from .core import DataStore, GuardError
from .responsibility_registry import (
    ResponsibilityRegistry, RegistryError, account_scope_for, shares_write_scope,
    validate_account_scope, validate_receipt,
)

ANCHOR_KEY = 'responsibility_anchor_v1'


def ledger_id(store):
    return sha256(store.load(require_workbook=False).period_id.encode('utf-8')).hexdigest()[:32]


def target_hash(tracking_id):
    return sha256(tracking_id.encode('utf-8')).hexdigest()


def account_hold_message(folder, owners):
    other = [path for path in owners if Path(path) != Path(folder)]
    if other:
        return ('同一账户或身份尚未区分的账户在其他账本有待核实的撤销。继续读费，暂停新删除。'
                '请正常关闭当前窗口以释放本机目标锁，在原账本点击“核实平台状态”。结清后即可返回当前账本。'
                '原账本：' + '、'.join(other))
    return '此账户已有撤销待核实。继续读取费用，原操作结清后自动恢复新删除。'


def ledger_anchor(store):
    with store._connect() as db:
        row = db.execute('SELECT value FROM meta WHERE key=?', (ANCHOR_KEY,)).fetchone()
    if row is None:
        return None
    try:
        value = json.loads(row[0])
        if (set(value) != {'epoch', 'checkpoint', 'roster_hash'} or not isinstance(value['epoch'], str)
                or not isinstance(value['roster_hash'], str) or len(value['roster_hash']) != 64
                or type(value['checkpoint']) is not int or value['checkpoint'] < 0):
            raise ValueError()
        return value
    except (TypeError, ValueError):
        raise RegistryError('REGISTRY_LEDGER_MISMATCH') from None


def _save_anchor(store, epoch, checkpoint, roster_hash=None):
    if roster_hash is None:
        old = ledger_anchor(store)
        if old is None:
            raise RegistryError('REGISTRY_LEDGER_MISMATCH')
        roster_hash = old['roster_hash']
    with store._connect() as db:
        db.execute('INSERT OR REPLACE INTO meta VALUES (?,?)',
                   (ANCHOR_KEY, json.dumps({'epoch': epoch, 'checkpoint': checkpoint,
                                            'roster_hash': roster_hash})))


def _roster_hash(members):
    # Witness membership in every declared ledger, so restoring an old registry
    # cannot silently erase a later-added member while these ledgers survive.
    identities = sorted(item['ledger_id'] for item in members)
    return sha256(json.dumps(identities, separators=(',', ':')).encode('ascii')).hexdigest()


def action_history(store):
    with store._connect() as db:
        return store._action_history(db)


class ResponsibilityGate:
    def __init__(self, directory=None):
        self.registry = ResponsibilityRegistry(directory)

    def initialize(self, stores):
        """Explicitly declare all supplied ledgers, including old uncertainty.

        Persist the full original plan before the first local witness changes.
        Interrupted initialization can only continue that exact durable plan.
        """
        from .membership_recovery import prepare_initial_plan, preflight
        plan = prepare_initial_plan(list(stores))
        self.registry.initialize(expected_ledger_ids=[m['ledger_id'] for m in plan['members']],
                                 membership_plan=plan, before_plan=preflight)
        self._execute_membership(plan['plan_id'])

    def _execute_membership(self, plan_id):
        from .membership_recovery import preflight, apply, verify
        return self.registry.execute_membership_plan(
            plan_id, preflight=preflight, apply=apply, verify=verify)

    def _resume_membership(self, store, state):
        """Only a member at its original declared location may resume a plan.

        The registry serializes plan execution and checks its current identity
        before any callback. No path discovery, replacement roster or send is
        involved; an old initializing registry without a plan remains blocked.
        """
        if state['phase'] == 'ready':
            return False
        record = self.registry.membership_plan()
        if record is None or record['state'] != 'pending':
            raise RegistryError('REGISTRY_INITIALIZING')
        identity = ledger_id(store)
        original = next((m for m in record['payload']['members'] if m['ledger_id'] == identity), None)
        if original is None or Path(store.folder).resolve() != Path(original['path']).resolve():
            raise RegistryError('REGISTRY_LEDGER_MISMATCH')
        return self._execute_membership(record['plan_id'])

    def _enroll(self, store):
        identity = ledger_id(store)
        anchor = ledger_anchor(store)
        registered = self.registry.registered_ledgers()
        known = next((item for item in registered if item['ledger_id'] == identity), None)
        if known is not None:
            if anchor is None:
                raise RegistryError('REGISTRY_LEDGER_MISMATCH')
            return self.registry.check_ledger(identity, store.folder,
                                               epoch=anchor['epoch'], checkpoint=anchor['checkpoint'])
        if anchor is not None:
            raise RegistryError('REGISTRY_LEDGER_MISMATCH')
        # An ordinary new list can join an already established scope. Existing
        # action history needs an explicit, audited migration, not auto-enrolment.
        if action_history(store) and not self._trusted_successor(store, registered):
            raise GuardError('此历史账本尚未纳入共享责任登记；保持只读，请先在原账本核实或完成迁移。')
        state = self.registry.snapshot()
        if state['phase'] != 'ready':
            raise RegistryError('REGISTRY_INITIALIZING')
        from .membership_recovery import prepare_enrollment_plan, preflight
        plan = prepare_enrollment_plan(state, store)
        self.registry.begin_membership_plan(plan, before_plan=preflight)
        self._execute_membership(plan['plan_id'])
        anchor = ledger_anchor(store)
        return self.registry.check_ledger(identity, store.folder,
                                          epoch=anchor['epoch'], checkpoint=anchor['checkpoint'])

    def _trusted_successor(self, store, members):
        """An inherited operation remains owned and resolved by its origin.

        Only exact history references to already registered sources can join.
        Refresh inherited outcomes after the source has durably settled, never
        copy responsibility into a second registry operation.
        """
        by_identity = {m['ledger_id']: m for m in members}
        history = action_history(store)
        groups = {}
        for event in history:
            groups.setdefault(event.get('operation_id'), []).append(event)
        resolutions = []
        for operation, records in groups.items():
            first = records[0]
            parent_period = first.get('inherited_from_period')
            if not operation or not parent_period:
                return False
            parent_id = sha256(parent_period.encode('utf-8')).hexdigest()[:32]
            parent = by_identity.get(parent_id)
            if parent is None:
                return False
            original = DataStore(parent['path'])
            if ledger_id(original) != parent_id or original.load(require_workbook=False).account_id != store.load(require_workbook=False).account_id:
                return False
            source = [event for event in action_history(original) if event.get('operation_id') == operation]
            matching = next((event for event in source if event['id'] == first.get('original_event_id')), None)
            if matching is None:
                return False
            for field in ('tracking_id', 'name', 'status', 'evidence', 'recovery_evidence', 'responsibility'):
                if matching.get(field) != first.get(field):
                    return False
            if source[-1]['status'] == 'absent_verified' and records[-1]['status'] != 'absent_verified':
                resolutions.append((records[-1], source[-1]))
        for current, resolved in resolutions:
            store.record_action(current['name'], current['tracking_id'], 'absent_verified',
                '已核对登记原账本同一 operation 的持久缺席结论；继承引用更新，不产生新撤销。',
                operation_id=current['operation_id'], continuation=True)
        return True

    def _check_members(self):
        """Do not trust an idle registry after losing/replacing a member ledger."""
        state = self.registry.snapshot()
        open_receipts = {a['receipt']['operation_id']: a['receipt'] for a in state['open_obligations']}
        members = state['ledgers']
        roster = _roster_hash(members)
        for member in members:
            store = DataStore(member['path'])
            if ledger_id(store) != member['ledger_id']:
                raise RegistryError('REGISTRY_LEDGER_MISMATCH')
            anchor = ledger_anchor(store)
            if anchor is None or anchor['roster_hash'] != roster:
                raise RegistryError('REGISTRY_LEDGER_MISMATCH')
            self.registry.check_ledger(member['ledger_id'], store.folder,
                                       epoch=anchor['epoch'], checkpoint=anchor['checkpoint'])
            unresolved = store.unresolved_actions()
            inherited = any(a.get('responsibility', {}).get('ledger_id') not in {None, member['ledger_id']}
                            for a in unresolved)
            if inherited and not self._trusted_successor(store, members):
                raise RegistryError('REGISTRY_LEDGER_MISMATCH')
            for action in (store.unresolved_actions() if inherited else unresolved):
                if action.get('read_only'):
                    continue
                # A successor must not turn an inherited operation into its own.
                owner = action.get('responsibility', {}).get('ledger_id', member['ledger_id'])
                receipt = open_receipts.get(action.get('operation_id'))
                if (receipt is None or receipt['ledger_id'] != owner or receipt['target_hash'] != target_hash(action['tracking_id'])
                        or action.get('responsibility', receipt) != receipt):
                    raise GuardError('发现尚未登记的旧操作责任；共享范围暂停新写，请保留原账本核查。')
            scoped = [a for a in state['open_obligations']
                      if a['account_scope'] is not None and a['receipt']['ledger_id'] == member['ledger_id']]
            if scoped:
                # Each active claim needs its own persisted owner-side evidence,
                # even when a newer claim already advanced this ledger's anchor.
                from .declared_recovery import SEND_PREFIX, _json_row
                owner_account = store.load(require_workbook=False).account_id
                with store._connect() as db:
                    records = {a.get('operation_id'): a for a in store._action_history(db)}
                    for obligation in scoped:
                        receipt = obligation['receipt']
                        operation = receipt['operation_id']
                        local = records.get(operation)
                        scope = obligation['account_scope']
                        if ((is_principal(scope) and scope != owner_account)
                                or local is None or local.get('responsibility') != receipt or local.get('inherited_from_period')
                                or local.get('read_only') or target_hash(local['tracking_id']) != receipt['target_hash']):
                            raise RegistryError('REGISTRY_LEDGER_MISMATCH')
                        witness = _json_row(db, SEND_PREFIX + operation)
                        expected = {'schema': 1, 'receipt': receipt} if obligation['phase'] == 'possible_send' else None
                        if witness != expected:
                            raise RegistryError('REGISTRY_LEDGER_MISMATCH')

    def check(self, store):
        self.check_available(store, account_scope=None)

    def check_available(self, store, *, account_scope):
        occupied, account_pending = self.deletion_status(store, account_scope=account_scope)
        if account_pending:
            raise RegistryError('REGISTRY_ACCOUNT_PENDING')
        return occupied

    def deletion_status(self, store, *, account_scope):
        """Return occupied target digests and original ledger paths holding this account."""
        validate_account_scope(account_scope)
        if is_principal(account_scope) and account_scope != account_scope_for(store.load(require_workbook=False).account_id):
            raise RegistryError('REGISTRY_LEDGER_MISMATCH')
        state = self.registry.snapshot()
        if state['phase'] != 'ready':
            self._resume_membership(store, state)
        self._check_members()
        self._enroll(store)
        obligations = self.registry.open_obligations()
        blocked = set()
        owners = set()
        for obligation in obligations:
            scope = obligation['account_scope']
            if scope is None or account_scope is None:
                raise GuardError('共享范围仍有待核实操作，自动和强制删除均已暂停。请打开原账本并核实：'
                                 + obligation['ledger_path'] + '；操作 ' + obligation['receipt']['operation_id'])
            blocked.add(obligation['receipt']['target_hash'])
            if shares_write_scope(account_scope, scope):
                owners.add(obligation['ledger_path'])
        return frozenset(blocked), tuple(sorted(owners))

    def claim(self, store, operation_id, tracking_id, *, allow_declared_recovery=True, account_scope=None):
        if not allow_declared_recovery and account_scope is not None:
            raise RegistryError('REGISTRY_TRANSITION_REJECTED')
        if target_hash(tracking_id) in self.check_available(store, account_scope=account_scope):
            raise RegistryError('REGISTRY_OCCUPIED')
        return self.registry.claim(ledger_id(store), operation_id, target_hash(tracking_id),
                                   expected_checkpoint=ledger_anchor(store)['checkpoint'],
                                   allow_declared_recovery=allow_declared_recovery, account_scope=account_scope)

    def possible_send(self, store, receipt, *, write_requested, context_valid=lambda: True):
        receipt = validate_receipt(receipt)
        anchor = ledger_anchor(store)
        if anchor is None or ledger_id(store) != receipt.ledger_id:
            raise RegistryError('REGISTRY_LEDGER_MISMATCH')
        self.registry.check_ledger(receipt.ledger_id, store.folder,
                                   epoch=anchor['epoch'], checkpoint=anchor['checkpoint'])
        records = [a for a in action_history(store) if a.get('operation_id') == receipt.operation_id]
        if (not records or records[-1]['status'] != 'pending'
                or records[-1].get('responsibility') != receipt.to_dict()):
            raise RegistryError('REGISTRY_TRANSITION_REJECTED')
        # Only this synchronous transition may cross the export boundary.
        # A saved requested event from a failed or interrupted attempt cannot
        # later be used to resume a send, even if somebody re-exports the logs.
        write_requested()
        if not context_valid():
            return False
        records = [a for a in action_history(store) if a.get('operation_id') == receipt.operation_id]
        if (not records or records[-1]['status'] != 'requested'
                or records[-1].get('responsibility') != receipt.to_dict()
                or target_hash(records[-1]['tracking_id']) != receipt.target_hash):
            raise RegistryError('REGISTRY_RECEIPT_MISMATCH')
        from .declared_recovery import mark_local_send_boundary
        self.registry.mark_possible_send(receipt, require_new=True,
            before_mark=lambda: mark_local_send_boundary(store, receipt, expected_checkpoint=anchor['checkpoint']))
        return True

    def settle(self, store, receipt):
        """A terminal local fact must precede release of this exact old slot."""
        receipt = validate_receipt(receipt)
        if ledger_id(store) != receipt.ledger_id:
            raise RegistryError('REGISTRY_LEDGER_MISMATCH')
        anchor = ledger_anchor(store)
        if anchor is None:
            raise RegistryError('REGISTRY_LEDGER_MISMATCH')
        self.registry.check_ledger(receipt.ledger_id, store.folder,
                                   epoch=anchor['epoch'], checkpoint=anchor['checkpoint'])
        records = [a for a in action_history(store) if a.get('operation_id') == receipt.operation_id]
        if not records or any(target_hash(a['tracking_id']) != receipt.target_hash for a in records):
            raise RegistryError('REGISTRY_RECEIPT_MISMATCH')
        terminal = records[-1]['status']
        if terminal == 'absent_verified':
            resolution = terminal
        elif terminal in {'cancelled', 'not_submitted'}:
            # Registry independently rejects this release if possible_send was
            # ever recorded, including a stop after permit handoff.
            resolution = 'not_submitted'
            from .declared_recovery import SEND_PREFIX
            with store._connect() as db:
                if db.execute('SELECT 1 FROM meta WHERE key=?', (SEND_PREFIX + receipt.operation_id,)).fetchone():
                    raise GuardError('原操作已有可能提交边界见证；不能以取消结论释放责任，请只读核实。')
        else:
            return False
        store.export_logs()
        return self.registry.release(receipt, resolution=resolution)

    def _check_recovery_members(self, store, context):
        """Only the original location may recover its exact predecessor gap."""
        receipt = validate_receipt(context['receipt'])
        members = self.registry.registered_ledgers()
        roster = _roster_hash(members)
        owner = next((m for m in members if m['ledger_id'] == receipt.ledger_id), None)
        if (owner is None or ledger_id(store) != receipt.ledger_id
                or Path(store.folder).resolve() != Path(owner['path']).resolve()):
            raise RegistryError('REGISTRY_LEDGER_MISMATCH')
        for member in members:
            current = DataStore(member['path'])
            anchor = ledger_anchor(current)
            allowed = {member['checkpoint']}
            if member['ledger_id'] == receipt.ledger_id:
                if member['checkpoint'] < receipt.generation:
                    raise RegistryError('REGISTRY_LEDGER_MISMATCH')
                if member['checkpoint'] == receipt.generation:
                    allowed.add(context['prior_checkpoint'])
            if (ledger_id(current) != member['ledger_id'] or not anchor
                    or anchor['epoch'] != receipt.epoch or anchor['roster_hash'] != roster
                    or anchor['checkpoint'] not in allowed):
                raise RegistryError('REGISTRY_LEDGER_MISMATCH')
            # Check the canonical registered path independently of the local
            # predecessor gap; recovery never moves ownership to a copy.
            self.registry.check_ledger(member['ledger_id'], current.folder,
                epoch=receipt.epoch, checkpoint=member['checkpoint'])

    def recover_declared(self, store, receipt=None):
        """Recover only a schema-2 pre-authorization claim; never send/retry.

        Freeze keeps the original slot occupied. A local transaction seals the
        old operation, then successful export precedes exact shared release.
        A send-boundary witness forbids recovery even after a paired registry
        rollback. Existing possible_send responsibilities remain read-only.
        """
        from .declared_recovery import check_local_recoverable, recover_local_declared
        identity = ledger_id(store)
        requested = None if receipt is None else validate_receipt(receipt).to_dict()
        recovered = 0
        for obligation in reversed(self.registry.open_obligations()):
            current = validate_receipt(obligation['receipt'])
            if current.ledger_id != identity or requested is not None and current.to_dict() != requested:
                continue
            if obligation['phase'] != 'declared' or obligation['origin'] != 'claim':
                if requested is not None:
                    raise RegistryError('REGISTRY_TRANSITION_REJECTED')
                continue
            context = self.registry.recovery_for(current)
            self._check_recovery_members(store, context)
            # The callback holds the same shared exclusive lock as promotion.
            # It only reads this ledger; do not nest another registry call.
            fence = self.registry.freeze_declared(current,
                before_freeze=lambda proposed: check_local_recoverable(store, proposed))
            recover_local_declared(store, fence)
            # Export is a separate failure boundary. Recheck the original
            # location and exact persisted audit before releasing its slot.
            self._check_recovery_members(store, fence)
            check_local_recoverable(store, fence)
            self.registry.finish_declared_recovery(current, fence['recovery_id'])
            recovered += 1
        return recovered

    def reconcile(self, store):
        """Resume local recovery or a saved terminal, never a remote request."""
        try:
            state = self.registry.snapshot()
        except RegistryError as exc:
            if exc.reason_code != 'REGISTRY_UPGRADE_REQUIRED':
                raise
            # Explicit lifecycle entry, not constructor or a background reset.
            # Old obligations keep unknown predecessor context and cannot use
            # the new pre-authorization recovery shortcut.
            self.registry.upgrade_schema()
            state = self.registry.snapshot()
        self._resume_membership(store, state)
        identity = ledger_id(store)
        recovered = 0
        # The latest claim may have crashed between its registry and local
        # commits. Repair that predecessor gap before examining older claims.
        for obligation in reversed(self.registry.open_obligations()):
            receipt = validate_receipt(obligation['receipt'])
            if receipt.ledger_id == identity:
                records = [a for a in action_history(store) if a.get('operation_id') == receipt.operation_id]
                if (obligation['phase'] == 'declared' and obligation['origin'] == 'claim'
                        and not (records and records[-1]['status'] == 'absent_verified')):
                    recovered += self.recover_declared(store, receipt)
                else:
                    self.settle(store, receipt)
        # A newly created successor may contain the final historical record of
        # a registered source. Adopt that reference before fees/bindings reload.
        if ledger_anchor(store) is None and action_history(store):
            self._check_members()
            if self._trusted_successor(store, self.registry.registered_ledgers()):
                self._enroll(store)
        return recovered

    def settle_operation(self, store, operation_id):
        receipt = self.registry.receipt_for(ledger_id(store), operation_id)
        return False if receipt is None else self.settle(store, receipt)
