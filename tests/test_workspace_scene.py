import tkinter as tk
import unittest
from unittest.mock import Mock

from quota_guard.workspace_scene import AQUA, CORAL, MUTED, ROUTES, WorkspaceScene, station_status
from tk_cleanup import release_tk_fixture


class WorkspaceSceneTests(unittest.TestCase):
    def test_missing_facts_are_distinct_from_measured_zero_and_local_status(self):
        self.assertEqual(station_status('fees', {})[0], ('待核对', MUTED))
        self.assertEqual(station_status('fees', {'managed': 4, 'complete': 4, 'candidates': 0})[1:],
                         (('0 人', MUTED), ('0 人', MUTED)))
        self.assertEqual(station_status('fees', {'candidates': 2})[2], ('2 人', CORAL))
        self.assertEqual(station_status('people', {'managed': 2, 'bound': 3})[2], ('待核对', MUTED))
        self.assertEqual(station_status('manage', {'automatic': False, 'observing': True})[2], ('只读巡检', AQUA))
        self.assertEqual(station_status('gateway', {})[1], ('待检查', MUTED))
        self.assertEqual(station_status('gateway', {'gateway_online': True})[1:], (('端口在线', AQUA), ('未核验', MUTED)))
        self.assertEqual(station_status('settings', {'interval': 10})[2], ('10 秒', AQUA))

    def test_cost_shelves_change_with_verified_counts_without_changing_canvas_height(self):
        root = tk.Tk()
        root.attributes("-alpha", 0)
        self.addCleanup(release_tk_fixture, self)
        self.addCleanup(root.destroy)
        self.addCleanup(root.update_idletasks)
        root.geometry("950x190")
        scene = WorkspaceScene(root, 'fees', Mock())
        scene.pack(fill='x')
        scene.show(dict(managed=7, complete=0))
        root.update()
        empty = len(scene.find_withtag('station0'))
        height = scene.winfo_height()
        scene.show(dict(managed=7, complete=4))
        self.assertGreater(len(scene.find_withtag('station0')), empty)
        self.assertEqual(len(scene.find_withtag('topology')), 2)
        self.assertEqual(scene.itemcget('topology','width'), '5.0')
        self.assertEqual(scene.winfo_height(), height)

    def test_each_scene_renders_its_own_geometry_and_navigates_only_on_activation(self):
        root = tk.Tk()
        root.attributes('-alpha', 0)
        self.addCleanup(release_tk_fixture, self)
        self.addCleanup(root.destroy)
        self.addCleanup(root.update_idletasks)
        geometries = set()
        actions = set()
        for route, stations in ROUTES.items():
            with self.subTest(route=route):
                action = Mock()
                scene = WorkspaceScene(root, route, action)
                scene.pack(fill='x')
                scene.show(dict(managed=11, complete=9, candidates=2, bound=10,
                                pending=3, events=21, interval=10, session_ready=True))
                for width in (320, 620, 980):
                    root.geometry(f'{width}x160')
                    root.update()
                    self.assertEqual(len(scene.find_withtag('station_title')), 3)
                    titles = [scene.bbox(iid) for iid in scene.find_withtag('station_title')]
                    self.assertTrue(all(box[0]>=0 and box[2]<=width for box in titles))
                    self.assertTrue(all(a[2] < b[0] for a,b in zip(titles, titles[1:])))
                    profiles = {tag for item in scene.find_all() for tag in scene.gettags(item)
                                if tag.startswith('mount_') and tag != 'mount_bevel'}
                    self.assertGreaterEqual(len(profiles),2)
                    for idx, box in enumerate(scene._boxes):
                        x, y = round((box[0]+box[2])/2), round((box[1]+box[3])/2)
                        action.reset_mock()
                        scene.event_generate('<Motion>', x=x, y=y)
                        action.assert_not_called()
                        scene.event_generate('<Button-1>', x=x, y=y)
                        action.assert_called_once_with(stations[idx][1])
                geometries.add(tuple((scene.type(i), tuple(scene.coords(i))) for i in scene.find_withtag('station0')))
                actions.update(node[1] for node in stations)
                action.reset_mock()
                scene._focus_at(0)
                scene._step(1)
                scene._activate()
                action.assert_called_once_with(stations[1][1])
                scene.destroy()
        self.assertEqual(len(geometries), 7)
        self.assertEqual(len(actions), 21)
