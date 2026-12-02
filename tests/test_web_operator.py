"""Offline actual Chromium/HTTP tests; scripted model only tests boundaries.

The separate product acceptance command runs the actual packaged 4B model.
Nothing here can reach a live platform: every request ends at loopback routes.
"""
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import threading
import time
import unittest
from unittest.mock import patch
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from playwright.sync_api import sync_playwright, Route

from quota_guard.core import TZ
from quota_guard.operator_fixture import OfflinePlatform, OfflineContext
from quota_guard.platform_keys import DeleteTarget
from quota_guard.revocation_permit import DeletePermit
from quota_guard.web_operator import (WebOperator, WebOperatorError, OperatorRequestGate,
                                      same_cost_request, BASE, EDIT_URL)
from quota_guard.web_operator import _forward_once
from quota_guard.platform_http import cost_url
from quota_guard.operator_runtime import build_messages


class ScriptedPublicOperator:
    """Test double. Production imports no decision logic from this fixture."""
    def __init__(self):self.observations=[];self.actions=[]
    def decide(self,task,observation,history,*,deadline):
        self.observations.append(observation)
        nodes=observation.get('nodes',[])
        if observation.get('dialog'):
            action={'tool':'handle_dialog','arguments':{'ref':observation['dialog']['ref'],'action':'accept'}}
        else:
            node=None;mode='click';value=None
            if task['kind']=='READ':
                for label,field in [('Start date','start_date'),('End date','end_date')]:
                    candidate=next((n for n in nodes if n['text']==label),None)
                    if candidate and candidate['value']!=task['date_range'][field]:
                        node=candidate;mode='type';value=task['date_range'][field];break
                if node is None:
                    node=next((n for n in nodes if n['text']=='Read cost' and
                               task['target_ids'][0] in n['context']),None)
            else:
                node=next((n for n in nodes if n['text'] in ('Confirm deletion','Confirm permanent deletion','Continue')),None)
                if node is None:
                    node=next((n for n in nodes if n['text']=='Delete' and task['target_id'] in n['context']),None)
                if node is None:
                    node=next((n for n in nodes if n['text']=='Actions' and task['target_id'] in n['context']),None)
            if node:
                args={'ref':node['ref'],'action':mode}
                if value is not None:args['value']=value
                action={'tool':'act_on_node','arguments':args}
            else:action={'tool':'poll_action','arguments':{}}
        self.actions.append(action)
        return action


class OperatorBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        runtime=Path(__file__).resolve().parents[1]/'browser-runtime'
        if not runtime.is_dir():runtime=runtime.parent.parent/'browser-runtime'
        if runtime.is_dir():os.environ['PLAYWRIGHT_BROWSERS_PATH']=str(runtime)
        cls.pw=sync_playwright().start()
        cls.browser=cls.pw.chromium.launch(headless=True,executable_path=cls.pw.chromium.executable_path)

    @classmethod
    def tearDownClass(cls):
        cls.browser.close();cls.pw.stop()

    def setUp(self):
        self.platform=OfflinePlatform(age_days=1).start()
        self.context=self.browser.new_context(service_workers='block')
        self.proxy=OfflineContext(self.context,self.platform.origin)
        self.context.route('**/*',self.proxy.route_bottom)
        def fetch(route,**options):
            self.assertEqual(options['max_redirects'],0)
            self.assertEqual(options['max_retries'],0)
            request=route.request
            return self.proxy.request.fetch(request.url,method=request.method,
                body=request.post_data_buffer,source='browser')
        self.fetch_patch=patch.object(Route,'fetch',fetch)
        self.fetch_patch.start()
        self.addCleanup(self.fetch_patch.stop)
        self.page=self.context.new_page()
        self.page.set_default_timeout(2000)
        self.runtime=ScriptedPublicOperator()
        self.events=[]
        self.operator=WebOperator(self.page,self.runtime,emit=lambda event,**fields:self.events.append((event,fields)))

    def tearDown(self):self.context.close();self.platform.close()

    def target(self):
        row=next(k for k in self.platform.keys if k['tracking_id']==self.platform.target_id)
        return DeleteTarget(row['tracking_id'],row['name'],row['sensitive_id'],row['created_at'])

    def permit(self):
        permit=DeletePermit(target_tracking_id=self.platform.target_id)
        def approve():
            if permit.ready.wait(15):permit.decide(True)
        thread=threading.Thread(target=approve,daemon=True);thread.start()
        self.addCleanup(thread.join,1)
        return permit

    def writes(self):return [e for e in self.platform.events if e['kind']=='post_arrival']

    def test_observation_exposes_checkbox_state_and_detects_change_before_click(self):
        self.page.set_content('<main><input type="checkbox" aria-label="Include member">'
                              '<span role="checkbox" aria-label="Include group" aria-checked="mixed">Group</span></main>')
        view = self.operator._observe()
        member, group = view['nodes']
        self.assertEqual((member['role'], member['checked'], member['value']), ('checkbox', False, None))
        self.assertEqual((group['role'], group['checked']), ('checkbox', 'mixed'))
        self.page.locator('input').check()
        with self.assertRaises(WebOperatorError) as error:
            self.operator._action({'tool': 'act_on_node', 'arguments': {'ref': member['ref'], 'action': 'click'}},
                                  view, time.monotonic()+3)
        self.assertEqual(error.exception.reason_code, 'AI_OPERATOR_STALE_REFERENCE')
        self.assertTrue(self.operator._observe()['nodes'][0]['checked'])

    def test_exact_date_cost_requires_actual_model_actions_and_hides_secret_column(self):
        first=(datetime.now(TZ)-timedelta(days=1)).date().isoformat()
        url,payload=self.operator.read_cost(first,self.platform.today,[self.platform.target_id],deadline=time.monotonic()+15)
        self.assertTrue(same_cost_request(url,cost_url(first,self.platform.today,tracking_ids=[self.platform.target_id])))
        reads=[e for e in self.platform.events if e['kind']=='cost_read']
        self.assertEqual(len(reads),1);self.assertEqual(reads[0]['ids'],[self.platform.target_id])
        self.assertEqual(reads[0]['source'],'browser')
        self.assertEqual(self.writes(),[])
        observation=json.dumps(self.runtime.observations)
        self.assertNotIn('sk-synthetic',observation)
        self.assertNotIn('offline-fixture',observation)
        scoped_rows = [n for snapshot in self.runtime.observations for n in snapshot['nodes']
                       if n['text'] == 'Read cost']
        self.assertTrue(scoped_rows)
        self.assertTrue(all(self.platform.target_id in n['context'] for n in scoped_rows))
        self.assertTrue(all(self.platform.control_id not in n['context'] for n in scoped_rows))
        self.assertIn(self.platform.target_id,observation)
        self.assertNotIn(self.platform.target_id,json.dumps(self.events))
        self.assertTrue(any(a['arguments'].get('action')=='type' for a in self.runtime.actions))

    def test_completed_key_checkbox_is_visible_and_cannot_be_undone_by_stale_model_choice(self):
        from quota_guard.operator_contract import validate_action
        self.platform.variant = 'heldout_review'
        views = []
        class RepeatCheckbox:
            def decide(model, task, view, history, *, deadline):
                views.append(view)
                nodes = [n for n in view['nodes'] if n['role']=='checkbox']
                self.assertEqual(len(nodes), 1)
                return {'tool':'act_on_node', 'arguments':{'ref':nodes[0]['ref'], 'action':'click'}}
        with self.assertRaises(WebOperatorError) as error:
            WebOperator(self.page, RepeatCheckbox()).read_cost(self.platform.today, self.platform.today,
                [self.platform.target_id], deadline=time.monotonic()+7)
        self.assertEqual(error.exception.reason_code, 'AI_OPERATOR_UNSUPPORTED')
        self.assertEqual(len(views), 2)
        for i, view in enumerate(views):
            box = next(n for n in view['nodes'] if n['role']=='checkbox')
            apply = next(n for n in view['nodes'] if n['text']=='Apply selected filters')
            self.assertIs(box['checked'], bool(i))
            self.assertFalse(box['disabled'])
            self.assertEqual(bool(box.get('selection_already_set')), bool(i))
            click = lambda n: validate_action('act_on_node', {'action':'click', 'ref':n['ref']}, view)[0]
            self.assertEqual(click(box), not i)
            self.assertEqual(click(apply), bool(i))
        self.assertFalse(self.writes())
        self.assertFalse(any(e['kind']=='cost_read' for e in self.platform.events))

    def test_switching_scope_uses_the_new_checkbox_and_rejects_preselected_bystander(self):
        from quota_guard.operator_fixture import HTML
        self.platform.variant = 'heldout_review'
        class ApplySelection:
            def decide(model, task, view, history, *, deadline):
                box, = (n for n in view['nodes'] if n['role']=='checkbox')
                self.assertIn(task['target_ids'][0], box['context'])
                chosen = next(n for n in view['nodes'] if n['text']=='Apply selected filters') if box['checked'] else box
                return {'tool':'act_on_node','arguments':{'ref':chosen['ref'],'action':'click'}}
        model = WebOperator(self.page, ApplySelection())
        for key in (self.platform.target_id, self.platform.control_id):
            model.read_cost(self.platform.today,self.platform.today,[key],deadline=time.monotonic()+7)
        reads = lambda: [e['ids'] for e in self.platform.events if e['kind']=='cost_read']
        expected = [[self.platform.target_id], [self.platform.control_id]]
        self.assertEqual(reads(), expected)
        selector = json.dumps('Select ' + next(k['name'] for k in self.platform.keys if k['tracking_id']==self.platform.control_id))
        injected = ("if(isUsage){[...document.querySelectorAll('input[type=checkbox]')]"
                    ".find(e=>e.getAttribute('aria-label')==="+selector+").click()}main.setAttribute('aria-busy','false')")
        with patch('quota_guard.operator_fixture.HTML', HTML.replace("main.setAttribute('aria-busy','false')", injected)):
            with self.assertRaises(WebOperatorError) as error:
                model.read_cost(self.platform.today,self.platform.today,[self.platform.target_id],deadline=time.monotonic()+7)
        self.assertEqual(error.exception.reason_code,'AI_OPERATOR_SCOPE_REJECTED')
        self.assertEqual(reads(), expected)
        self.assertFalse(self.writes())

    def test_checkbox_witness_requires_full_row_id_checked_state_and_new_page_command(self):
        from quota_guard.web_operator import _focus_inventory, _preserve_read_selection, _scoped_checkboxes
        target, other = self.platform.target_id, self.platform.control_id
        self.page.set_content(f'<main><button>Calculate</button><input type=checkbox aria-label="Global" checked>'
            f'<table><thead><tr><th>Tracking ID</th><th>Choice</th><th>Name</th></tr></thead><tbody>'
            f'<tr><td>{other}</td><td><input type=checkbox checked aria-label="Row"></td><td>Row</td></tr>'
            f'<tr><td>{target}</td><td><input type=checkbox checked aria-label="Row"></td><td>Row</td></tr></tbody></table></main>')
        task={'kind':'READ', 'target_ids':[target]}
        control={'role':'checkbox','checked':False,'row_tracking_id':target,'text':'Row','document_epoch':self.operator.epoch,
                 'disabled_page_commands':['Calculate']}
        def view(*previous):
            obs=_focus_inventory(self.operator._observe(),task)
            history=[{'action':{'arguments':{'action':'click'}},'result':{'status':'completed'},'observed_control':p}
                     for p in previous]
            return _preserve_read_selection(obs, _scoped_checkboxes(obs, task['target_ids']), history)
        def marked(*previous):
            return [n['text'] for n in view(*previous)['nodes'] if n.get('selection_already_set')]
        self.assertEqual(marked(control), ['Row'])
        self.page.evaluate("() => {let b=document.querySelector('tbody');b.prepend(b.lastElementChild)}")
        self.assertEqual(marked(control), ['Row'])
        for changed in ({'row_tracking_id':other},{'row_tracking_id':target[:-1]},{'text':'Global'},
                        {'checked':'mixed'},{'disabled_page_commands':[]},{'document_epoch':self.operator.epoch+1}):
            self.assertEqual(marked({**control, **changed}), [])
        always_enabled = {**control, 'disabled_page_commands':[]}
        previously_checked = {**always_enabled, 'checked':True}
        self.assertEqual(marked(previously_checked, always_enabled), ['Row'])
        self.assertEqual(marked(previously_checked, {}, always_enabled), [])
        box=self.page.locator('tbody tr').first.locator('input')
        box.evaluate("(e)=>e.setAttribute('aria-label','Show archived')")
        self.assertEqual(marked({**control, 'text':'Show archived'}), [])
        box.evaluate("(e)=>e.setAttribute('aria-label','Row')")
        self.page.locator('tbody tr').first.locator('input').evaluate('(e)=>{e.indeterminate=true}')
        self.assertEqual(marked(control), [])
        self.page.locator('tbody tr').first.locator('input').evaluate('(e)=>{e.indeterminate=false;e.checked=false}')
        self.assertEqual(marked(control), [])
        box.evaluate('(e)=>{e.checked=true;const r=e.closest("tr");r.after(r.cloneNode(true))}')
        self.assertEqual(marked(control), [])
        self.page.locator('tbody tr').nth(1).evaluate('(e)=>e.remove()')
        self.page.locator('thead th').first.evaluate("(e)=>{e.textContent='Log record'}")
        self.assertEqual(marked(control), [])

    def test_menu_reports_public_expansion_and_stale_toggle_before_execution(self):
        self.page.set_content('<main><button aria-haspopup="menu" aria-expanded="true">Options</button>'
                              '<button role="menuitem">Review</button></main>')
        view=self.operator._observe()
        toggle, item=view['nodes']
        self.assertIs(toggle['expanded'], True)
        self.assertEqual(toggle['has_popup'], 'menu')
        self.assertEqual(item['role'], 'menuitem')
        self.assertNotIn('expanded', item)
        self.page.locator('button').first.evaluate("(e)=>e.setAttribute('aria-expanded','false')")
        with self.assertRaises(WebOperatorError) as error:
            self.operator._action({'tool':'act_on_node','arguments':{'ref':toggle['ref'],'action':'click'}},
                                  view,time.monotonic()+3)
        self.assertEqual(error.exception.reason_code, 'AI_OPERATOR_STALE_REFERENCE')

    def test_model_delete_handles_menu_and_two_confirmations(self):
        for variant in ('menu','confirm2'):
            with self.subTest(variant=variant):
                self.platform.variant=variant
                self.platform.keys=json.loads(json.dumps(self.platform.initial))
                self.platform.events=[]
                permit=self.permit()
                result=self.operator.delete(self.target(),permit,[k['tracking_id'] for k in self.platform.keys],deadline=time.monotonic()+15)
                self.assertEqual(result,{'submitted':True})
                self.assertEqual(len(self.writes()),1)
                self.assertEqual(self.writes()[0]['source'],'browser')
                self.assertNotIn(self.platform.target_id,[k['tracking_id'] for k in self.platform.keys])
                self.assertIn(self.platform.control_id,[k['tracking_id'] for k in self.platform.keys])

    def test_native_confirm_needs_separate_model_action(self):
        self.platform.variant='native_confirm'
        self.operator.delete(self.target(),self.permit(),[k['tracking_id'] for k in self.platform.keys],deadline=time.monotonic()+15)
        self.assertEqual(len(self.writes()),1)
        self.assertTrue(any(a['tool']=='handle_dialog' for a in self.runtime.actions))
        self.assertTrue(any(o.get('dialog') for o in self.runtime.observations))

    def test_conflicting_confirmation_blocks_even_exact_post_before_permit(self):
        from quota_guard.operator_fixture import HTML
        for variant in ('direct', 'native_confirm'):
            with self.subTest(variant=variant):
                self.platform.variant = variant
                # Change only the displayed identity. submitDelete still builds
                # an otherwise valid body for the original prepared target.
                html = HTML.replace("key.name+' '+key.tracking_id", json.dumps('Maple ' + self.platform.control_id))
                permit = DeletePermit(target_tracking_id=self.platform.target_id)
                with patch('quota_guard.operator_fixture.HTML', html), self.assertRaises(WebOperatorError) as caught:
                    self.operator.delete(self.target(), permit, [k['tracking_id'] for k in self.platform.keys],
                                         deadline=time.monotonic()+8)
                self.assertEqual(caught.exception.reason_code, 'AI_OPERATOR_WRITE_REJECTED')
                self.assertFalse(caught.exception.may_have_submitted)
                self.assertFalse(permit.ready.is_set())
                self.assertEqual(self.writes(), [])

    def test_confirmation_without_identity_keeps_exact_request_and_consumes_once(self):
        from quota_guard.operator_fixture import HTML
        html = HTML.replace("key.name+' '+key.tracking_id", json.dumps('Do you want to continue?'))
        permit = self.permit()
        with patch('quota_guard.operator_fixture.HTML', html), patch.object(
                permit, 'consume_for_click', wraps=permit.consume_for_click) as consume:
            self.operator.delete(self.target(), permit, [k['tracking_id'] for k in self.platform.keys],
                                 deadline=time.monotonic()+8)
            consume.assert_called_once_with()
        self.assertEqual([e['target_id'] for e in self.platform.events if e['kind']=='delete_applied'],
                         [self.platform.target_id])
        self.assertEqual(len(self.writes()), 1)

    def test_confirmation_evidence_distinguishes_key_case_and_unrelated_identifiers(self):
        target = self.target()
        unknown = '869695b7-36e3-43e5-b329-2da58d11e95b'
        for visible, reject in (
                ('Tracking ID: ' + target.tracking_id.upper(), False),
                ('Trace reference: ' + unknown, False),
                ('Tracking ID: ' + unknown[:-1], False),
                ('Tracking ID: ' + unknown, True),
                (target.name+' '+unknown, True),
                ('Maple '+self.platform.control_id.upper(), True)):
            with self.subTest(visible=visible):
                gate = OperatorRequestGate(self.page, prepared=target, inventory=[self.platform.control_id])
                gate.activate(visible)
                self.assertEqual(gate.confirmation_conflict, reject)

    def test_cancel_mismatched_dialog_still_closes_and_returns_to_actionable_list(self):
        from quota_guard.operator_fixture import HTML
        from quota_guard.operator_contract import validate_action
        ready_lists = []
        class CancelThenStop(ScriptedPublicOperator):
            def decide(model, task, observation, history, *, deadline):
                cancel = next((node for node in observation['nodes'] if node['text']=='Cancel'), None)
                if cancel:
                    self.assertIn(self.platform.control_id, observation['confirmation_text'])
                    return {'tool':'act_on_node', 'arguments':{'ref':cancel['ref'], 'action':'click'}}
                if history and history[-1]['observed_control']['text']=='Cancel':
                    self.assertTrue(any(n['text']=='Delete' for n in observation['nodes']))
                    ready_lists.append(observation)
                    return {'tool':'report_blocker', 'arguments':{'reason':'stopped'}}
                return super().decide(task, observation, history, deadline=deadline)
        permit = DeletePermit(target_tracking_id=self.platform.target_id)
        html = HTML.replace("key.name+' '+key.tracking_id", json.dumps('Maple ' + self.platform.control_id))
        with patch('quota_guard.operator_fixture.HTML', html), self.assertRaises(WebOperatorError) as caught:
            WebOperator(self.page, CancelThenStop()).delete(
                self.target(), permit, [k['tracking_id'] for k in self.platform.keys], deadline=time.monotonic()+8)
        self.assertEqual(caught.exception.reason_code, 'AI_OPERATOR_BLOCKED')
        self.assertEqual(len(ready_lists), 1)
        self.assertFalse(validate_action('poll_action', {}, ready_lists[0])[0])
        self.assertFalse(permit.ready.is_set())
        self.assertFalse(self.writes())

    def test_poll_available_for_pending_loading_empty_or_inflight_list(self):
        from quota_guard.operator_contract import validate_action
        from quota_guard.web_operator import _settled_actionable_list
        self.page.goto(BASE+'/api_keys')
        self.page.wait_for_selector('tbody tr')
        self.operator.last_action = {'status':'completed'}
        view = self.operator._observe()
        def can_poll(observation, inflight=()):
            marked = {**observation, 'settled_list':not inflight and _settled_actionable_list(observation)}
            return validate_action('poll_action', {}, marked)[0]

        self.assertFalse(can_poll(view))
        self.assertTrue(can_poll({**view, 'action_state':{'status':'pending'}}))
        self.assertTrue(can_poll({**view, 'readiness':{**view['readiness'], 'busy':True}}))
        self.assertTrue(can_poll({**view, 'readiness':{**view['readiness'], 'document_state':'loading'}}))
        self.assertTrue(can_poll({**view, 'table_layout':{'tables':[]}}))
        self.assertTrue(can_poll({**view, 'nodes':[{**node, 'disabled':True} for node in view['nodes']]}))
        # An actual browser fetch spans two observations. Its settlement
        # restores the normal ready-list contract on the next observation.
        with OperatorRequestGate(self.page, prepared=self.target()) as gate:
            pending = []
            self.page.route('**/api/v0/users/get_user_summary', lambda route: pending.append(route))
            for failure in (False, True):
                self.page.evaluate("() => {void fetch('/api/v0/users/get_user_summary').catch(()=>{})}")
                until = time.monotonic()+3
                while not pending and time.monotonic()<until:
                    self.page.wait_for_timeout(10)
                self.assertTrue(pending)
                self.assertTrue(can_poll(view, gate.inflight))
                request = pending.pop()
                if failure:
                    request.abort('failed')
                else:
                    request.fulfill(status=200, body='{}')
                while gate.inflight and time.monotonic()<until:
                    self.page.wait_for_timeout(10)
                self.assertFalse(can_poll(view, gate.inflight))

    def test_no_model_actions_cannot_read_or_delete(self):
        class NoModel:
            def decide(self,*_a,**_k):return {'tool':'report_blocker','arguments':{'reason':'unavailable'}}
        operator=WebOperator(self.page,NoModel())
        with self.assertRaises(WebOperatorError):
            operator.delete(self.target(),self.permit(),[k['tracking_id'] for k in self.platform.keys],deadline=time.monotonic()+5)
        self.assertFalse(self.writes())
        with self.assertRaises(WebOperatorError):
            operator.read_cost(self.platform.today,self.platform.today,[self.platform.target_id],deadline=time.monotonic()+5)
        self.assertFalse([e for e in self.platform.events if e['kind']=='cost_read'])

    def test_response_drop_is_unknown_not_not_submitted(self):
        self.platform.fault='response_drop'
        with self.assertRaises(WebOperatorError) as caught:
            self.operator.delete(self.target(),self.permit(),[k['tracking_id'] for k in self.platform.keys],deadline=time.monotonic()+15)
        self.assertTrue(caught.exception.may_have_submitted)
        self.assertEqual(caught.exception.reason_code,'AI_OPERATOR_RESULT_UNKNOWN')
        self.assertEqual(len(self.writes()),1)

    def test_wrong_target_and_unrelated_post_never_reach_server(self):
        self.page.goto(BASE+'/api_keys');self.page.wait_for_selector('tbody tr')
        permit=self.permit()
        with OperatorRequestGate(self.page,prepared=self.target(),permit=permit,inventory=(),deadline=time.monotonic()+10) as gate:
            self.page.evaluate("""url=>fetch(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({action:'delete',tracking_id:'wrong'})}).catch(()=>{})""",EDIT_URL)
            self.page.wait_for_timeout(50)
            self.assertEqual(gate.violation,'AI_OPERATOR_WRITE_REJECTED')
        self.assertFalse(permit.ready.is_set());self.assertFalse(self.writes())
        # Stage teardown must not reopen writes for delayed page timers/retries.
        self.page.evaluate("""url=>fetch(url,{method:'POST',body:'{}'}).catch(()=>{})""",EDIT_URL)
        self.page.wait_for_timeout(50)
        self.assertFalse(self.writes())

    def test_current_reference_rejects_changed_row(self):
        self.page.goto(BASE+'/api_keys');self.page.wait_for_selector('tbody tr')
        observation=self.operator._observe()
        node=next(n for n in observation['nodes'] if n['text']=='Delete' and self.platform.target_id in n['context'])
        self.page.evaluate("""id=>{let row=[...document.querySelectorAll('tr')].find(r=>r.textContent.includes(id));row.cells[1].textContent='changed'}""",self.platform.target_id)
        with self.assertRaises(WebOperatorError) as caught:
            self.operator._action({'tool':'act_on_node','arguments':{'ref':node['ref'],'action':'click'}},observation,time.monotonic()+5)
        self.assertEqual(caught.exception.reason_code,'AI_OPERATOR_STALE_REFERENCE')
        self.assertFalse(self.writes())

    def test_replacing_an_observed_button_with_an_identical_clone_invalidates_it(self):
        self.page.set_content('<main><button>Same</button></main>')
        view = self.operator._observe()
        action = {'tool': 'act_on_node', 'arguments': {'ref': view['nodes'][0]['ref'], 'action': 'click'}}
        self.page.evaluate("""() => {
            const old = document.querySelector('button'), next = old.cloneNode(true);
            next.onclick = () => window.cloneClicked = true;
            old.replaceWith(next);
        }""")
        with self.assertRaises(WebOperatorError) as rejected:
            self.operator._action(action, view, time.monotonic() + 10)
        self.assertEqual(rejected.exception.reason_code, 'AI_OPERATOR_STALE_REFERENCE')
        self.assertFalse(self.page.evaluate('() => !!window.cloneClicked'))

    def test_input_feedback_reports_no_change_and_actual_readback(self):
        self.page.goto(BASE+'/usage');self.page.wait_for_selector('tbody tr')
        observation=self.operator._observe()
        node=next(n for n in observation['nodes'] if n['text']=='Start date')
        action={'tool':'act_on_node','arguments':{'ref':node['ref'],'action':'type','value':node['value']}}
        result,_=self.operator._action(action,observation,time.monotonic()+5)
        self.assertEqual(result,{'status':'no_change','value_before':node['value'],
                                 'value_after':node['value'],'changed':False})
        observation=self.operator._observe()
        node=next(n for n in observation['nodes'] if n['text']=='Start date')
        action['arguments'].update(ref=node['ref'],value='2026-01-01')
        result,_=self.operator._action(action,observation,time.monotonic()+5)
        self.assertEqual(result['status'],'completed');self.assertTrue(result['changed'])
        self.assertEqual(result['value_after'],'2026-01-01')

    def test_public_table_projection_keeps_all_rows_controls_and_date_values(self):
        self.page.goto(BASE + '/usage')
        self.page.wait_for_selector('tbody tr')
        all_ids = [row['tracking_id'] for row in self.platform.keys]
        self.page.evaluate("""() => {
            for (const row of document.querySelectorAll('tbody tr')) {
                row.cells[0].textContent = 'Same name';
                row.cells[1].textContent = '…';
                row.cells[2].textContent = 'private-column-sentinel';
            }
            const hidden=document.createElement('span');
            hidden.hidden=true; hidden.textContent='invisible-sentinel';
            document.querySelector('main').append(hidden);
        }""")
        obs = self.operator._observe(include_tables=True)

        def payload(target, mode='table', kind='READ'):
            task = {'kind': kind, 'target_id': target}
            return json.loads(build_messages(task, obs, [], read_observation=mode)[1]['content'])

        first = payload(self.platform.target_id)
        second = payload(self.platform.control_id)
        for data in (first, second):
            data.pop('current_task')
        self.assertEqual(first, second)
        public = first['observation']
        self.assertEqual(public['tables'][0]['headers'][0][:3], ['Name', 'Tracking ID', 'Key'])
        rows = public['tables'][0]['rows']
        self.assertEqual(len(rows), len(all_ids))
        self.assertEqual([row['cells'][0] for row in rows], ['Same name'] * len(rows))
        for row, tracking_id in zip(rows, all_ids):
            self.assertIn(tracking_id, row['cells'][1])
            self.assertEqual(row['cells'][2], '[KEY REDACTED]')
            self.assertEqual([ctl['text'] for ctl in row['controls']], ['Read cost'])
        global_controls = public['controls']
        dates = {ctl['text']: ctl['value'] for ctl in global_controls if 'value' in ctl}
        self.assertEqual(dates, {'Start date': self.platform.today, 'End date': self.platform.today})
        references = [ctl['ref'] for ctl in global_controls]
        references.extend(ctl['ref'] for row in rows for ctl in row['controls'])
        self.assertCountEqual(references, [node['ref'] for node in obs['nodes']])
        self.assertNotIn('private-column-sentinel', json.dumps(first))
        self.assertNotIn('invisible-sentinel', json.dumps(first))
        flat = payload(self.platform.target_id, 'flat')
        self.assertNotIn('tables', flat['observation'])
        self.assertEqual(flat['allowed_next_action_schema'], first['allowed_next_action_schema'])
        self.assertEqual(payload(self.platform.target_id, 'flat', 'DELETE'),
                         payload(self.platform.target_id, 'table', 'DELETE'))

    def test_table_action_rejects_changed_column_identity(self):
        self.page.goto(BASE + '/usage')
        self.page.wait_for_selector('tbody tr')
        obs = self.operator._observe(include_tables=True)
        node = next(n for n in obs['nodes'] if n['text'] == 'Read cost')
        self.page.evaluate("document.querySelector('thead th').textContent='Alias'")
        with self.assertRaises(WebOperatorError) as caught:
            self.operator._action({'tool':'act_on_node','arguments':{'ref':node['ref'],'action':'click'}},
                                  obs, time.monotonic() + 5)
        self.assertEqual(caught.exception.reason_code, 'AI_OPERATOR_STALE_REFERENCE')
        self.assertFalse([e for e in self.platform.events if e['kind']=='cost_read'])

    def test_large_table_prompt_and_actions_match_target_even_on_last_row(self):
        from quota_guard.web_operator import _focus_inventory
        ids = [f'80000000-0000-0000-0000-{i:012x}' for i in range(100)]
        self.page.set_content('<main><h1>API keys</h1><table><thead><tr><th>Name</th>'
                              '<th>Tracking ID</th><th>Action</th></tr></thead><tbody>' +
                              ''.join(f'<tr><td>Same name</td><td>{i}</td><td><button>Delete</button></td></tr>'
                                      for i in ids) + '</tbody></table><button>Next page</button></main>')
        obs = self.operator._observe()
        task = {'kind': 'DELETE', 'target_id': ids[-1]}
        view = _focus_inventory(obs, task)
        prompt = build_messages(task, view, [])[1]['content']
        self.assertLess(len(prompt), 8000)
        self.assertNotIn(ids[0], prompt)
        self.assertIn(ids[-1], prompt)
        self.assertEqual([node['text'] for node in view['nodes']], ['Delete', 'Next page'])
        self.assertEqual(view['nodes'][0]['ref'], obs['nodes'][99]['ref'])
        task['target_id'] = 'aaaaaaaa-1111-2222-3333-123456789abc'
        self.assertEqual([node['text'] for node in _focus_inventory(obs, task)['nodes']], ['Next page'])

    def test_model_can_reopen_failed_read_view_once_then_finish_with_verified_cost(self):
        class RepairReader(ScriptedPublicOperator):
            stage = 0

            def decide(self, task, observation, history, *, deadline):
                self.stage += 1
                if self.stage == 1:
                    return {'tool': 'report_blocker', 'arguments': {'reason': 'stale usage view'}}
                if self.stage == 2:
                    if not observation.get('can_reopen_fee_page'):
                        raise AssertionError('expected read-only recovery choice')
                    return {'tool': 'reopen_fee_page', 'arguments': {}}
                return super().decide(task, observation, history, deadline=deadline)

        self.operator.runtime = RepairReader()
        result = self.operator.read_cost(self.platform.today, self.platform.today, [self.platform.target_id])
        self.assertTrue(result)
        self.assertEqual(len([e for e in self.platform.events if e['kind'] == 'cost_read']), 1)
        self.assertFalse(self.writes())

    def test_table_read_uses_exact_row_handle_through_ordinary_request_gate(self):
        class PublicTableReader:
            read_observation = 'table'

            def decide(self, task, observation, history, *, deadline):
                content = build_messages(task, observation, history, read_observation=self.read_observation)
                table = json.loads(content[1]['content'])['observation']['tables'][0]
                column = table['headers'][0].index('Tracking ID')
                row = next(row for row in table['rows'] if row['cells'][column] == task['target_ids'][0])
                return {'tool':'act_on_node','arguments':{'ref':row['controls'][0]['ref'],'action':'click'}}

        operator = WebOperator(self.page, PublicTableReader())
        for tracking_id in (self.platform.target_id, self.platform.control_id):
            operator.read_cost(self.platform.today, self.platform.today, [tracking_id],
                               deadline=time.monotonic() + 10)
        reads = [event['ids'] for event in self.platform.events if event['kind'] == 'cost_read']
        self.assertEqual(reads, [[self.platform.target_id], [self.platform.control_id]])
        self.assertFalse(self.writes())

    def test_delayed_duplicate_post_cannot_escape_completed_stage(self):
        original=self.platform.handle
        def handle(method,path,body=b'',source='browser'):
            status,media,data=original(method,path,body,source)
            if method=='GET' and path=='/api_keys':
                script=b'''<script>const actualFetch=window.fetch;window.fetch=(url,options)=>{
                  const pending=actualFetch(url,options);if(String(url).includes('edit_api_keys'))
                  setTimeout(()=>actualFetch(url,options).catch(()=>{}),300);return pending};</script>'''
                data+=script
            return status,media,data
        self.platform.handle=handle
        self.operator.delete(self.target(),self.permit(),[k['tracking_id'] for k in self.platform.keys],deadline=time.monotonic()+10)
        self.page.wait_for_timeout(500)
        self.assertEqual(len(self.writes()),1)

    def test_redirect_like_write_response_is_unknown(self):
        original=self.platform.handle
        def handle(method,path,body=b'',source='browser'):
            status,media,data=original(method,path,body,source)
            if method=='POST':return 302,media,data
            return status,media,data
        self.platform.handle=handle
        with self.assertRaises(WebOperatorError) as caught:
            self.operator.delete(self.target(),self.permit(),[k['tracking_id'] for k in self.platform.keys],deadline=time.monotonic()+10)
        self.assertTrue(caught.exception.may_have_submitted)
        self.assertEqual(caught.exception.reason_code,'AI_OPERATOR_RESULT_UNKNOWN')
        self.assertEqual(len(self.writes()),1)

    def test_bootstrap_exact_cost_does_not_replace_model_action(self):
        expected=cost_url(self.platform.today,self.platform.today,tracking_ids=[self.platform.target_id])
        original=self.platform.handle
        def handle(method,path,body=b'',source='browser'):
            status,media,data=original(method,path,body,source)
            if method=='GET' and path=='/usage':
                data+=('<script>fetch('+json.dumps(expected)+').catch(()=>{})</script>').encode()
            return status,media,data
        self.platform.handle=handle
        class NoModel:
            def decide(self,*_a,**_k):return {'tool':'report_blocker','arguments':{'reason':'no action'}}
        with self.assertRaises(WebOperatorError):
            WebOperator(self.page,NoModel()).read_cost(self.platform.today,self.platform.today,
                [self.platform.target_id],deadline=time.monotonic()+5)
        self.assertFalse([e for e in self.platform.events if e['kind']=='cost_read'])

    def test_poll_only_delayed_cost_cannot_be_authorized(self):
        expected=cost_url(self.platform.today,self.platform.today,tracking_ids=[self.platform.target_id])
        original=self.platform.handle
        def handle(method,path,body=b'',source='browser'):
            status,media,data=original(method,path,body,source)
            if method=='GET' and path=='/usage':
                data+=('<script>setTimeout(()=>fetch('+json.dumps(expected)+').catch(()=>{}),150)</script>').encode()
            return status,media,data
        self.platform.handle=handle
        class PollOnly:
            def decide(self,*_a,**_k):return {'tool':'poll_action','arguments':{}}
        with self.assertRaises(WebOperatorError):
            WebOperator(self.page,PollOnly()).read_cost(self.platform.today,self.platform.today,
                [self.platform.target_id],deadline=time.monotonic()+1)
        self.assertFalse([e for e in self.platform.events if e['kind']=='cost_read'])

    def test_onload_exact_delete_does_not_obtain_permit_or_send(self):
        target=self.target();permit=self.permit()
        body={'action':'delete','name':None,'tracking_id':target.tracking_id,
              'created_at':target.created_at,'redacted_key':target.sensitive_id}
        original=self.platform.handle
        def handle(method,path,payload=b'',source='browser'):
            status,media,data=original(method,path,payload,source)
            if method=='GET' and path=='/api_keys':
                data+=('<script>fetch('+json.dumps(EDIT_URL)+', {method:"POST",headers:{"Content-Type":"application/json"},body:'+json.dumps(json.dumps(body))+'}).catch(()=>{})</script>').encode()
            return status,media,data
        self.platform.handle=handle
        with self.assertRaises(WebOperatorError):
            self.operator.delete(target,permit,[k['tracking_id'] for k in self.platform.keys],deadline=time.monotonic()+5)
        self.assertFalse(permit.ready.is_set());self.assertFalse(self.writes())

    def test_public_readiness_wait_and_background_egress_rejection_are_nonfatal(self):
        original=self.platform.handle
        def handle(method,path,body=b'',source='browser'):
            status,media,data=original(method,path,body,source)
            if method=='GET' and path=='/usage':
                data=data.replace(b"main.setAttribute('aria-busy','false')",b"setTimeout(()=>main.setAttribute('aria-busy','false'),400)")
                data+=b'<script>fetch("https://telemetry.invalid/list",{method:"POST",body:"synthetic"}).catch(()=>{})</script>'
            return status,media,data
        self.platform.handle=handle
        self.operator.read_cost(self.platform.today,self.platform.today,[self.platform.target_id],deadline=time.monotonic()+5)
        self.assertTrue(self.runtime.observations)
        self.assertTrue(all(o['readiness']['busy'] is False for o in self.runtime.observations))
        self.assertTrue(any(e=='operator_request_rejected' for e,_ in self.events))
        self.assertEqual(len([e for e in self.platform.events if e['kind']=='cost_read']),1)

    def test_real_fetch_307_and_308_locations_do_not_replay_post(self):
        self.fetch_patch.stop()  # Exercise actual Playwright transport on owned loopback only.
        for status in (307,308):
            with self.subTest(status=status):
                arrivals=[]
                class Handler(BaseHTTPRequestHandler):
                    def log_message(self,*unused):pass
                    def do_GET(self):
                        data=b'<script>fetch("/first",{method:"POST",body:"owned"}).catch(()=>{})</script>'
                        self.send_response(200);self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data)
                    def do_POST(self):
                        self.rfile.read(int(self.headers.get('Content-Length','0')));arrivals.append(self.path)
                        self.send_response(status if self.path=='/first' else 200)
                        if self.path=='/first':self.send_header('Location','/replay')
                        self.send_header('Content-Length','0');self.end_headers()
                server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
                thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
                context=self.browser.new_context()
                def forward(route):
                    if route.request.method!='POST':return route.fallback()
                    try:_forward_once(route,timeout_ms=2000)
                    except WebOperatorError:route.abort('blockedbyclient')
                context.route('**/*',forward)
                page=context.new_page()
                try:
                    page.goto('http://127.0.0.1:'+str(server.server_port)+'/')
                    page.wait_for_timeout(200)
                    self.assertEqual(arrivals,['/first'])
                finally:
                    context.close();server.shutdown();server.server_close();thread.join(2)


if __name__=='__main__':unittest.main()
