from dataclasses import replace
from decimal import Decimal
import tkinter as tk
from tkinter import ttk
import unittest
from unittest.mock import Mock

from quota_guard.appearance import apply_theme
from quota_guard.quota_charts import QuotaDial, QuotaUsageChart, usage_points
from test_fee_review import ledger_row, review
from tk_cleanup import release_tk_fixture


class QuotaChartTests(unittest.TestCase):
    def test_selected_dial_can_read_a_row_outside_the_overview_without_inventing_values(self):
        root = tk.Tk()
        root.attributes("-alpha", 0)
        self.addCleanup(release_tk_fixture, self)
        self.addCleanup(root.destroy)
        self.addCleanup(root.update_idletasks)
        dial = QuotaDial(root)
        dial.pack()
        rows = [ledger_row(i, spent=9) for i in range(7)]
        selected = rows[-1]
        selected["spent"] = Decimal("1.234")
        data = review(rows)
        self.assertNotIn(selected["tracking_id"], [point.tracking_id for point in usage_points(data)])
        dial.show(data, selected)
        for theme in ("dark", "light"):
            apply_theme(root, theme)
            root.update()
            canvas = dial.canvas
            self.assertEqual(canvas.itemcget("dial_value", "text"), "12.34%")
            self.assertTrue(canvas.find_withtag("dial_point"))
            self.assertGreaterEqual(canvas.bbox("dial_value")[0], 0)
            self.assertLessEqual(canvas.bbox("dial_value")[2], canvas.winfo_width())
            self.assertNotEqual(canvas.itemcget("dial_value", "fill"), canvas.cget("background"))
        for display, row, label, caption in [
            (data, dict(selected, status="triggered", amount=Decimal(0)), "零额度", "已达线"),
            (data, dict(selected, status="skipped", amount=Decimal(-1)), "跳过管理", "未参与管理"),
            (replace(data, identity_current=False), selected, "待核验账户", "使用率未知"),
            (replace(data, fees_current=False), selected, "历史金额", "使用率未知"),
            (data, None, "待选择", "额度使用率"),
        ]:
            with self.subTest(label=label):
                dial.show(display, row)
                self.assertEqual(canvas.itemcget("dial_value", "text"), label)
                self.assertEqual(canvas.itemcget("dial_state", "text"), caption)
                self.assertFalse(canvas.find_withtag("dial_progress"))
                self.assertFalse(canvas.find_withtag("dial_point"))

    def test_priority_real_amounts_and_ties_survive_reorder(self):
        rows = [ledger_row(i) for i in range(8)]
        rows[7].update(status="triggered", spent=Decimal("30"), amount=Decimal("40"))
        rows[6].update(spent=Decimal("8"))
        rows[5].update(name="", status="unassigned")
        rows[2].update(name=rows[1]["name"])
        points = usage_points(review(rows))
        self.assertEqual(points, usage_points(review(reversed(rows))))
        self.assertEqual(len(points), 5)
        self.assertEqual([p.tracking_id for p in points[:2]], [rows[7]["tracking_id"], rows[6]["tracking_id"]])
        self.assertEqual((points[0].label, points[0].status), ("150%", "已达线"))
        self.assertEqual([p.tracking_id for p in points[2:]], [rows[i]["tracking_id"] for i in (0,1,2)])

    def test_unknown_historical_skipped_and_zero_never_invent_a_percentage(self):
        rows = [ledger_row(1, spent=None, complete=False), ledger_row(2, status="skipped", amount=-1),
                ledger_row(3, status="triggered", amount=0, spent=None),
                dict(ledger_row(4), tracking_id=""), ledger_row(5, status="retired")]
        points = {p.name:p for p in usage_points(review(rows))}
        self.assertTrue(all(p.ratio is None for p in points.values()))
        self.assertEqual((points[rows[2]["name"]].label, points[rows[2]["name"]].status), ("零额度", "已达线"))
        self.assertEqual(points[rows[0]["name"]].status, "待查费用")
        self.assertEqual(points[rows[1]["name"]].status, "跳过管理")
        self.assertEqual(points[rows[3]["name"]].status, "待核对绑定")
        stale = usage_points(replace(review([ledger_row(7)]), fees_current=False))
        self.assertEqual((stale[0].label, stale[0].status), ("—", "历史金额"))

    def test_precision_near_threshold_and_partial_bill(self):
        row = ledger_row(0, amount="999999999999.000000000000000000")
        row["share"] = Decimal("1000000000000")
        row["spent"] = Decimal("999999999998.999999999999999999")
        below = usage_points(review([row]))[0]
        self.assertEqual(below.label, "99.99%")
        row.update(spent=Decimal("999999999999.000000000000000001"), status="triggered")
        self.assertEqual(usage_points(review([row]))[0].label, ">100%")
        partial = usage_points(review([ledger_row(3, spent=12, status="triggered", complete=False)]))[0]
        self.assertEqual((partial.label, partial.status), ("≥120%", "费用下界"))
        tiny = usage_points(review([ledger_row(3, spent="0.0000000001", complete=False)]))[0]
        self.assertEqual(tiny.label, ">0%")

    def test_tiny_crossing_uses_real_endpoint_on_three_dimensional_threshold(self):
        root = tk.Tk()
        root.attributes("-alpha", 0)
        self.addCleanup(release_tk_fixture, self)
        self.addCleanup(root.destroy)
        self.addCleanup(root.update_idletasks)
        chart = QuotaUsageChart(root, on_select=lambda *_: None, on_all=lambda: None)
        chart.pack(fill="x")
        root.geometry("780x310")
        data = review([ledger_row(1, spent="10.0000001", status="triggered"), ledger_row(2, spent=None)])
        chart.show(data)
        root.update()
        c = chart.canvas
        x100 = c.coords("threshold")[0]
        self.assertTrue(c.find_withtag("threshold_plane"))
        self.assertTrue(c.find_withtag("beam_side"))
        self.assertEqual(len(c.find_withtag("channel")), 8)
        self.assertTrue(c.find_withtag("excess"))
        self.assertTrue(c.find_withtag("crossing_flag"))
        # Fixed-size alert glyphs must not stretch a 0.000001% excess into fake spend.
        marker_x = c.coords("crossing_flag")[0]
        self.assertGreater(marker_x, x100)
        self.assertLess(marker_x - x100, .01)
        self.assertEqual(len(c.find_withtag("value_point")), 1)

    def test_canvas_points_chosen_id_empty_state_and_navigation(self):
        root = tk.Tk()
        root.attributes("-alpha", 0)
        self.addCleanup(release_tk_fixture, self)
        self.addCleanup(root.destroy)
        self.addCleanup(root.update_idletasks)
        root.geometry("700x330")
        select, all_rows = Mock(), Mock()
        chart = QuotaUsageChart(root, on_select=select, on_all=all_rows)
        chart.pack(fill="x")
        data = review([dict(ledger_row(1), name="同名"), dict(ledger_row(2, spent=30, status="triggered"), name="同名"),
                       ledger_row(3, spent=None)])
        chart.show(data)
        for mode in ("light", "dark"):
            apply_theme(root, mode)
            root.update()
            self.assertEqual(len(chart.canvas.find_withtag("value_point")), 1)
            self.assertEqual(len(chart.canvas.find_withtag("overflow")), 1)
            self.assertEqual(len(chart.canvas.find_withtag("threshold")), 1)
        select.assert_not_called()
        chart.canvas.event_generate("<Button-1>", x=60, y=chart._axis + chart._row // 2)
        select.assert_called_once_with("同名", "synthetic-key-002")
        button = next(child for child in chart.winfo_children()[0].winfo_children() if isinstance(child, ttk.Button))
        button.invoke()
        all_rows.assert_called_once_with()
        chart.show(None)
        root.update()
        self.assertFalse(chart.canvas.find_withtag("value_point"))
        self.assertFalse(chart.canvas.find_withtag("threshold"))
        chart.canvas.event_generate("<Button-1>", x=40, y=chart._axis + 3)
        self.assertEqual(select.call_count, 1)
