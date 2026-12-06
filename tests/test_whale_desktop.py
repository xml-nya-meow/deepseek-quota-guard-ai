from datetime import date
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
import tempfile
import tkinter as tk
from tkinter import ttk
import unittest
from tk_cleanup import release_tk_fixture

from quota_guard import appearance
from quota_guard.core import Person
from quota_guard.fee_review import FeeReviewData
from quota_guard.ui import App


class WhaleDesktopTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(release_tk_fixture, self, 'root', 'app', 'home')
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        base = Path(scratch.name)
        self.root = tk.Tk()
        self.root.withdraw()
        self.app = App(self.root, base / 'ledger', home_folder=base,
                       responsibility_directory=base / 'registry', on_demo=lambda: None)
        self.addCleanup(self.close)
        self.app.load_folder()
        self.home = self.app.desktop

    def close(self):
        self.app._pause_lifecycle_timers()
        self.app.folder_lock.close()
        self.root.update_idletasks()
        self.root.destroy()

    def test_workflow_uses_bundled_art_and_keeps_gateway_separate_from_management(self):
        self.assertIsNotNone(self.home.mark)
        self.assertTrue(self.home.observatory.mesh.winfo_exists())
        self.root.deiconify()
        self.root.update()
        self.assertTrue(self.home.observatory.mesh.winfo_ismapped())
        self.assertFalse(self.home.observatory.metrics.winfo_ismapped())
        self.assertTrue(self.home.observatory.entry_points.winfo_ismapped())
        self.assertFalse(self.home.observatory.panels.winfo_ismapped())
        self.assertEqual(self.home.primary_key, 'setup')
        self.assertEqual(self.app.review_tabs.tab(self.home.gateway_tab, 'text'), '团队网关')
        self.app.review_tabs.select(self.home.gateway_tab)
        self.root.update()
        self.assertIsNone(self.app.browser)
        self.assertFalse(self.app.observing)
        self.assertEqual(self.home.primary_key, 'setup')

    def test_detached_fees_keep_filters_and_return_without_taking_over_another_page(self):
        self.root.deiconify()
        deck = self.home.deck
        self.home.go('fees')
        review = self.app.fee_review
        review.search.set('测试用筛选')
        start = review.start_button
        deck.toggle_window()
        self.root.update()
        self.assertEqual(deck.frames['fees'].winfo_manager(), 'wm')
        self.home.go('gateway')
        self.root.update()
        # Invoke exactly the protocol used by the detached window's close button.
        self.root.tk.call(self.root.tk.call('wm', 'protocol', deck.frames['fees'], 'WM_DELETE_WINDOW'))
        self.assertEqual(deck.current, 'gateway')
        self.assertNotIn('fees', deck.detached)
        self.home.go('fees')
        self.assertEqual(review.search.get(), '测试用筛选')
        self.assertIs(self.app.buttons['start'], start)
        self.assertFalse(self.app.observing)

    def test_spatial_navigation_filters_the_actual_tables_and_only_focuses_actions(self):
        store = self.app.store
        store.initialize(3, '90', date.today().isoformat())
        first = Person('合成甲', Decimal('2'))
        store.save_people([first])
        store.bind_keys([{'name': '合成甲', 'tracking_id': 'fixture-bound'}], 'fixture-account')
        store.save_people([first, Person('合成乙', Decimal('2')), Person('合成对照', Decimal('-1'))])
        self.app.load_folder()
        self.home.go('people')
        self.home._scene_action('people.unbound')
        self.assertEqual([self.app.tree.set(i, 'name') for i in self.app.tree.get_children()], ['合成乙'])
        self.home._scene_action('people.bound')
        self.assertEqual([self.app.tree.set(i, 'name') for i in self.app.tree.get_children()], ['合成甲'])
        self.home.observatory._metric_page('fees.triggered')
        self.assertEqual(self.home.deck.current, 'fees')
        self.assertEqual(self.app.fee_review.filter.get(), '已达线')
        for action in ('manage.account', 'manage.fees', 'manage.monitor', 'gateway.connection', 'gateway.upstream',
                       'recovery.pending', 'recovery.history', 'settings.interval'):
            self.home.go(action.split('.')[0])
            self.home._scene_action(action)
        self.assertEqual(self.home.deck.current, 'manage')
        self.assertIsNone(self.home.gateway_tab.online)
        self.assertIsNone(self.app.browser)
        self.assertFalse(self.app.observing)
        self.assertEqual(self.app.store.unresolved_actions(), [])

    def test_selected_balance_distinguishes_exact_spend_from_historical_or_partial_evidence(self):
        row = dict(name='合成甲', tracking_id='fixture-bound', amount=Decimal('25'), share=Decimal('80'),
                   spent=Decimal('25.12'), complete=True, status='pending')
        screen = self.home.observatory
        screen.review = FeeReviewData((row,), Decimal('160'), 2, Decimal('80'), '', '', '', True, True)
        screen.rows = {'fixture-bound': row}
        screen.selected = 'fixture-bound'
        screen._inspect()
        self.assertEqual((screen.remaining_title.get(), screen.remaining.get()), ('已超出额度', '¥0.12'))
        row['spent'] = Decimal('24.75')
        screen._inspect()
        self.assertEqual((screen.remaining_title.get(), screen.remaining.get()), ('可用额度', '¥0.25'))
        screen.review = replace(screen.review, fees_current=False)
        screen._inspect()
        self.assertEqual(screen.remaining.get(), '—')
        screen.review = replace(screen.review, fees_current=True)
        row['spent_is_lower_bound'] = True
        screen._inspect()
        self.assertEqual(screen.remaining.get(), '—')

    def test_all_pages_detach_and_a_wheel_event_scrolls_only_its_owner(self):
        self.root.deiconify()
        deck = self.home.deck
        for key, frame in deck.frames.items():
            self.home.go(key)
            deck.toggle_window()
            self.root.update()
            self.assertEqual(frame.winfo_manager(), 'wm')
            deck.dock(key)
            self.assertEqual(frame.winfo_manager(), 'pack')
        self.home.go('fees')
        deck.toggle_window()
        self.home.go('settings')
        self.root.geometry('680x420')
        detached = deck.frames['fees']
        self.root.tk.call('wm', 'geometry', detached, '650x310')
        self.root.update()
        fees, settings = (deck.scrollers[key] for key in ('fees', 'settings'))
        previous = settings.canvas.yview()
        fees.content.event_generate('<MouseWheel>', delta=-120)
        self.root.update()
        self.assertGreater(fees.canvas.yview()[0], 0)
        self.assertEqual(settings.canvas.yview(), previous)
        position = fees.canvas.yview()
        settings.content.event_generate('<MouseWheel>', delta=-120)
        self.root.update()
        self.assertEqual(fees.canvas.yview(), position)
        self.assertGreater(settings.canvas.yview()[0], previous[0])

    def test_theme_and_window_resize_keep_actions_metrics_and_row_identity(self):
        store = self.app.store
        store.initialize(4, '100', date.today().isoformat())
        store.save_people([Person('合成目标', Decimal('12.5')), Person('跳过目标', Decimal('-1'))])
        store.bind_keys([{'name': '合成目标', 'tracking_id': 'offline-whale-1'}], 'offline-whale')
        self.app.load_folder()
        self.root.deiconify()
        self.root.update()
        self.app.tree.selection_set('0')
        for width, theme in ((1040, 'dark'), (640, 'light')):
            self.root.geometry(f'{width}x640')
            appearance.apply_theme(self.root, theme)
            self.root.update()
            self.assertEqual(list(self.home.observatory.metrics.values[:3]), ['¥100', '¥25', '1 人'])
            self.assertTrue(self.home.observatory.metrics.winfo_ismapped())
            self.assertEqual(self.app.tree.selection(), ('0',))
            self.assertTrue(self.home.primary.winfo_ismapped())
            self.assertTrue(self.home.demo.winfo_ismapped())
            right = self.home.observatory.action_bar.winfo_rootx() + self.home.observatory.action_bar.winfo_width()
            self.assertLessEqual(self.home.demo.winfo_rootx() + self.home.demo.winfo_width(), right)
            tabs = self.app.review_tabs
            self.assertLessEqual(tabs.winfo_rootx() + tabs.winfo_width(),
                                 self.root.winfo_rootx() + self.root.winfo_width())
            self.assertEqual(str(ttk.Style(self.root).lookup('Workspace.Heading.TLabel', 'foreground')), '#f5fbff')
        self.home.go('people')
        self.home.people_query.set('offline-whale-1')
        self.assertEqual(self.app.tree.get_children(), ('0',))
        self.home.people_query.set('并无此人')
        self.assertFalse(self.app.tree.get_children())
        self.assertIsNone(self.app.selected())
        self.home.people_query.set('')
        self.assertEqual(self.app.tree.get_children(), ('0', '1'))
