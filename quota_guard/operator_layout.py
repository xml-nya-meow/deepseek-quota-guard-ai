"""Session-local reuse of 4B choices on freshly observed public controls."""
from __future__ import annotations

from dataclasses import dataclass, field
from hashlib import sha256
import json
import re
from threading import Lock

from .operator_contract import validate_action
from .platform_http import MAX_ADAPTIVE_KEYS


_ID = re.compile(r'(?<![\w-])[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}(?![\w-])')


def _digest(value):
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).digest()


@dataclass
class _Batch:
    steps: dict = field(default_factory=dict)
    count: int = 0


class LayoutPlans:
    """One READ and one DELETE demonstration per group, reset on session change."""

    def __init__(self):
        self.context = None
        self.batches = {}
        self._lock = Lock()

    def begin(self, context, kind, width):
        with self._lock:
            if self.context is not context:
                self.context = context
                self.batches.clear()
            batch = self.batches.get(kind)
            if batch is None or batch.count + width > MAX_ADAPTIVE_KEYS:
                batch = self.batches[kind] = _Batch()
            batch.count += width
            return batch


class ObservedStep:
    """Bind a demonstrated action to current controls. Stored choices are digests,
    roles and task parameter names only. Element references live for one step.
    """

    def __init__(self, task, view, *, name=''):
        self.view = view
        self.task = task
        self.key = None
        self.checkbox_layout = None
        self.controls = {}
        ids = task.get('target_ids') or [task['target_id']]
        dialog = view.get('dialog')
        confirmation = dialog['message'] if dialog else view.get('confirmation_text')
        if confirmation is not None:
            if task['kind'] != 'DELETE' or set(_ID.findall(confirmation)) != {ids[0]}:
                return
            # Preserve all surrounding instructions. Replace only the identity
            # that appears in this confirmation, never other account identifiers.
            identity = re.escape(ids[0])
            if name:
                identity = '(?:' + re.escape(name) + r'[\s|]*' + identity + '|' + identity + ')'
            confirmation = re.split(identity, confirmation)
        layout = view.get('table_layout') or {}
        rows = {}
        headers = []
        seen = set()
        for table in layout.get('tables', []):
            headings = table['headers'][-1] if table['headers'] else []
            headers.append(headings)
            cols = [i for i,h in enumerate(headings) if h.strip().casefold() == 'tracking id']
            names = [i for i,h in enumerate(headings) if h.strip().casefold() in ('name','key name','名称','名稱')]
            if len(cols) != 1:
                return
            for row in table['rows']:
                cells = row['cells']
                if cols[0] >= len(cells):
                    return
                tokens = set(_ID.findall(cells[cols[0]]))
                if len(tokens) != 1 or not tokens.issubset(ids) or seen.intersection(tokens):
                    return
                row_id = tokens.pop()
                seen.add(row_id)
                row_name = cells[names[0]] if len(names) == 1 and names[0] < len(cells) else ''
                for index in row['control_indices']:
                    rows[index] = (row_id, row_name)
        if confirmation is None and (seen != set(ids) or not seen):
            return
        if dialog:
            self.controls[dialog['ref']] = (_digest(('dialog', dialog['type'])), None)
        signatures = []
        form = []
        for i, node in enumerate(view['nodes']):
            row_id, row_name = rows.get(i, (None, ''))
            label = node.get('text', '')
            if row_id and node['role'] == 'checkbox' and row_name and label.endswith(' ' + row_name):
                label = (label[:-len(row_name)], 'row_name')
            # Values/options and enabled flags are part of the layout state.
            # Match date fields by endpoint and target value rather than learning a date.
            details = {k:v for k,v in node.items() if k not in ('ref','context','text')}
            signature = _digest([bool(row_id),label,details])
            signatures.append(signature.hex())
            if view.get('batch_selection'):
                fixed = {k:v for k,v in details.items() if k not in
                         ('checked','selection_already_set','selection_incomplete','would_reset_selection','disabled')}
                form.append(_digest([row_id,label,fixed]).hex())
            self.controls[node['ref']] = (signature,row_id)
        self.key = _digest([task['kind'], view['url'], headers, confirmation,
                            dialog['type'] if dialog else None, sorted(signatures),
                            # Outside text exposes changed instructions even when
                            # the visible buttons have kept their previous labels.
                            layout.get('page_text','') if confirmation is None else ''])
        if form:
            self.checkbox_layout = _digest([view['url'],view['document_epoch'],headers,sorted(form)])

    def encode(self, action):
        if self.key is None:
            return None
        args = action.get('arguments', {})
        entry = self.controls.get(args.get('ref'))
        if entry is None:
            return None
        tool, verb = action.get('tool'), args.get('action')
        if tool == 'handle_dialog':
            if verb != 'accept' or 'text' in args:
                return None
        elif tool == 'act_on_node':
            node = next(n for n in self.view['nodes'] if n['ref'] == args['ref'])
            if verb == 'type' and self.task['kind'] == 'READ':
                labels = {'start date':'start_date','开始日期':'start_date','起始日期':'start_date',
                          'end date':'end_date','结束日期':'end_date','截止日期':'end_date'}
                endpoint = labels.get(node['text'].strip().casefold())
                if endpoint and args.get('value') == self.task['date_range'][endpoint]:
                    return (entry[0], tool, verb, endpoint)
                return None
            if verb != 'click' or node['role'] not in ('button','menuitem','checkbox'):
                return None
            if self.task['kind'] == 'DELETE' and entry[1] is None and 'confirmation_text' not in self.view:
                return None
        else:
            return None
        return (entry[0], tool, verb, None)

    def resolve(self, step):
        if self.key is None or step is None:
            return None
        signature, tool, verb, endpoint = step
        matches = [(ref, identity) for ref,(s,identity) in self.controls.items() if s == signature]
        if len(matches) > 1:
            # Interchangeable unchecked boxes are all inside the precise authorized
            # multi-key scope. Tie-break by full ID, independently of row order.
            ids = [identity for _,identity in matches]
            if (self.task['kind'] != 'READ' or not self.view.get('batch_selection')
                    or None in ids or len(ids) != len(set(ids))
                    or any(n['role'] != 'checkbox' or n.get('checked') is not False
                           for n in self.view['nodes'] if n['ref'] in {r for r,_ in matches})):
                return None
            matches = [min(matches,key=lambda item:item[1])]
        if len(matches) != 1:
            return None
        args = {'action':verb,'ref':matches[0][0]}
        if endpoint:
            args['value'] = self.task['date_range'][endpoint]
        return {'tool':tool,'arguments':args} if validate_action(tool,args,self.view)[0] else None
