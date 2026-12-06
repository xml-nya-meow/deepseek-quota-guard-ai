from types import SimpleNamespace
import gc
import tkinter as tk
import unittest

from quota_guard.mascot_mesh import MascotMesh, load_mesh


class MascotMeshTests(unittest.TestCase):
    def setUp(self):
        self.root = tk.Tk()
        self.root.attributes('-alpha', 0)
        self.root.geometry('640x290')
        self.calls = []
        self.mesh = MascotMesh(self.root, on_select=self.calls.append, animated=False)
        self.mesh.pack(fill='both', expand=True)
        self.root.update()
        self.addCleanup(self.close)

    def close(self):
        self.root.update_idletasks()
        self.root.destroy()
        self.mesh = self.root = None
        gc.collect()

    def texts(self):
        return [self.mesh.itemcget(item, 'text') for item in self.mesh.find_withtag('members')
                if self.mesh.type(item) == 'text']

    def test_original_character_is_rendered_as_geometry_and_fits_narrow_view(self):
        data = load_mesh()
        self.assertGreater(len(data['wire']), 200)
        self.assertGreater(len(data['points']), 100)
        self.assertGreater(len({round(v[2]*12) for v in data['vertices']}), 2)
        self.assertFalse(self.mesh._hits)
        for width, height in ((520, 205), (780, 316)):
            self.root.geometry(f'{width}x{height}')
            self.root.update()
            self.assertEqual({self.mesh.type(i) for i in self.mesh.find_withtag('figure')},
                             {'line','polygon','oval','image'})
            self.assertEqual(set(self.mesh._detail_items), {'face','headband','left-fin','right-fin','rice'})
            x0,y0,x1,y1 = self.mesh.bbox('figure')
            self.assertGreater(x0, 0)
            self.assertGreater(y0, 0)
            self.assertLess(x1, width)
            self.assertLess(y1, height)

    def test_direct_cost_update_and_stable_identity_even_after_reorder(self):
        row = {'key':'stable-13','name':'蓝莓三号','amount':'¥2.50','state':'within'}
        self.mesh.set_members([row])
        self.assertIn('¥2.50', self.texts())
        position = self.mesh.anchors[row['key']]
        self.mesh.set_members([{'key':'untouched','name':'蓝莓三号'}, {**row,'amount':'¥8.50'}])
        self.assertIn('¥8.50', self.texts())  # No Tk idle queue flushing.
        self.assertNotIn('¥2.50', self.texts())
        self.assertEqual(self.mesh.anchors[row['key']], position)
        self.mesh.set_members([])
        self.assertFalse(self.texts())
        self.assertFalse(self.mesh._hits)

    def test_100_members_bound_labels_and_clicks_use_exact_id(self):
        members = [{'key':f'x{i}','name':'同名' if i%2 else '很长的合成人员名称'*4,
                    'state':'within','amount':'¥0.00'} for i in range(100)]
        self.mesh.set_members(members, selected='x66')
        self.assertLessEqual(len(self.texts()), 8)
        self.assertEqual({hit[-1] for hit in self.mesh._hits}, {r['key'] for r in members})
        labels = [h for h in self.mesh._hits if h[2]-h[0] > 10]
        for i,(x0,y0,x1,y1,_) in enumerate(labels):
            for a,b,c,d,_ in labels[:i]:
                self.assertFalse(x1>a and x0<c and y1>b and y0<d)
        x0,y0,x1,y1,_ = next(h for h in labels if h[-1]=='x66')
        click = SimpleNamespace(x=(x0+x1)/2, y=(y0+y1)/2)
        self.mesh._press(click)
        self.mesh._release(click)
        self.assertEqual(self.calls, ['x66'])

    def test_rotate_reset_and_motion_lifecycle(self):
        start = (self.mesh.yaw, self.mesh.pitch)
        self.mesh._press(SimpleNamespace(x=50,y=80))
        self.mesh._move(SimpleNamespace(x=1300,y=940))
        self.mesh._release(SimpleNamespace(x=1300,y=940))
        self.assertGreater(self.mesh.yaw, start[0])
        self.assertLess(self.mesh.yaw, .25)  # Pose keeps both eyes visible.
        self.assertEqual(self.calls, [])
        self.mesh.reset_view()
        self.assertEqual(start, (self.mesh.yaw,self.mesh.pitch))
        self.mesh.set_animated(True)
        self.root.update()
        self.assertIsNotNone(self.mesh._timer)
        self.mesh.pack_forget()
        self.root.update()
        self.assertIsNone(self.mesh._timer)

        self.mesh.set_members([{'key':'fresh','amount':'¥13.07'}])
        self.mesh.pack(fill='both',expand=True)
        self.root.update()
        self.assertIn('¥13.07', self.texts())
        self.assertIsNotNone(self.mesh._timer)
        self.root.iconify()
        self.root.update()
        self.assertIsNone(self.mesh._timer)
        self.root.deiconify()
        self.root.update()
        self.mesh.set_animated(False)
        self.root.update()
        self.assertIsNone(self.mesh._timer)

    def test_idle_animation_only_updates_the_small_pulse_surface(self):
        model = self.mesh
        static = model.find_all()
        coordinates = [model.coords(i) for i in model.find_withtag('figure')]
        model.set_animated(True)
        self.root.update()
        self.assertEqual(model.find_all(), static)
        self.assertEqual([model.coords(i) for i in model.find_withtag('figure')], coordinates)
        self.assertGreater(len(model._pulse.coords(model._pulse_path)), 4)
        model.set_animated(False)
        self.root.update()
        self.assertIsNone(model._timer)

    def test_expired_pulse_stays_asleep_across_readings_and_reopens_on_input(self):
        model = self.mesh
        model.set_animated(True)
        self.root.update()
        model._stop()
        model._active_until = 0
        model._frame()
        self.assertIsNone(model._timer)
        model.set_members([{'key':'member','name':'当前人员','amount':'¥0.01'}])
        self.assertIn('¥0.01', self.texts())
        self.assertIsNone(model._timer)
        model._press(SimpleNamespace(x=3,y=3))
        self.assertIsNotNone(model._timer)
        model._release(SimpleNamespace(x=3,y=3))
        model.set_animated(False)
        self.root.update()
        model._rotate(.1,0)
        self.assertAlmostEqual(model.yaw,model.INITIAL_YAW+.1)
        model._stop()
        model._frame()
        self.assertIsNone(model._timer)
