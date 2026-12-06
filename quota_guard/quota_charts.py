"""Read-only comparison of the current bill with the two existing quota limits."""
from dataclasses import dataclass
from decimal import Decimal, ROUND_DOWN, localcontext
from math import cos, radians, sin
import tkinter as tk
from tkinter import font as tkfont, ttk


@dataclass(frozen=True)
class UsagePoint:
    name: str
    tracking_id: str
    ratio: Decimal | None
    label: str
    status: str
    group: int


def _percent(ratio, places):
    percent = ratio * 100
    unit = Decimal(1).scaleb(-places)
    if not percent:
        return "0%"
    if 0 < percent < unit:
        return f"<{unit}%"
    if 100 < percent < 100 + unit:
        return ">100%"
    if percent > 9999:
        return ">9,999%"
    value = percent.quantize(unit, rounding=ROUND_DOWN)
    return format(value, ",f").rstrip("0").rstrip(".") + "%"


def _usage_point(review, row, places=1):
    name = row.get("name") or ""
    key = row.get("tracking_id") or ""
    status = row.get("status")
    ratio, label = None, "—"
    if status in {"skipped", "unassigned"} or not review.managed(row):
        group, state = 4, "跳过管理"
    elif status in {"retired", "absent_verified"}:
        group, state = 4, "已核实缺席"
    elif status in {"recovery_pending", "present_unresolved"}:
        group, state = 2, "待核实原操作"
    else:
        candidate = review.candidate(row)
        limit = min(row["amount"], row["share"])
        if not key:
            group, state = 2, "待核对绑定"
        elif not review.identity_current:
            group, state = 2, "待核验账户"
        elif limit == 0:
            group, state = (0, "已达线") if candidate else (2, "待核实")
            label = "零额度"
        elif not review.fees_current:
            group, state = 2, "历史金额" if row.get("spent") is not None else "待查费用"
        elif row.get("spent") is None:
            group, state = 2, "待查费用"
        elif row.get("complete") is True or row.get("spent_is_lower_bound"):
            with localcontext() as ctx:
                # The ledger permits up to 12 integer and 18 fractional places.
                ctx.prec = 50
                ratio = Decimal(row["spent"]) / Decimal(limit)
                label = _percent(ratio, places)
            group, state = (0, "已达线") if candidate else (1, "本轮账单")
            if row.get("complete") is not True:
                group, state = 2, "费用下界"
            if state == "费用下界":
                # A positive lower bound below the display precision does not imply a ceiling.
                if label.startswith("<"):
                    label = ">0%"
                elif not label.startswith(">"):
                    label = "≥" + label
        else:
            group, state = 2, "费用待补全"
    return UsagePoint(name, key, ratio, label, state, group)


def usage_points(review):
    """Show eligible rows first, then current usage, unresolved evidence and skipped names."""
    if review is None:
        return ()
    points = [_usage_point(review, row) for row in review.rows if row.get("name")]
    points.sort(key=lambda p: (p.group, p.ratio.copy_negate() if p.ratio is not None else 0,
                               p.name.casefold(), p.tracking_id))
    return tuple(points[:5])


def _chart_colors(widget):
    style = ttk.Style(widget)
    bg = style.lookup("Workspace.Card.TFrame", "background") or "#ffffff"
    ink = style.lookup("Workspace.Value.TLabel", "foreground") or "#21283b"
    muted = style.lookup("Workspace.Caption.TLabel", "foreground") or "#596477"
    dark = sum(widget.winfo_rgb(bg)) < 3 * 32768
    accents = (("#364459", "#bea9ff", "#67dcca", "#ff9c93") if dark else
               ("#dbe2ee", "#7650ab", "#087568", "#ae413d"))
    return bg, ink, muted, *accents


class QuotaUsageChart(ttk.Frame):
    def __init__(self, parent, *, on_select, on_all):
        super().__init__(parent, style="Workspace.Card.TFrame", padding=(14, 12))
        self.on_select = on_select
        self._points = ()
        self._current = None
        self._key = None
        header = ttk.Frame(self, style="Workspace.Card.TFrame")
        header.pack(fill="x")
        ttk.Label(header, text="额度使用率", style="Workspace.Value.TLabel",
                  font=("Microsoft YaHei UI", 14, "bold")).pack(side="left")
        ttk.Button(header, text="查看全部  ›", command=on_all, style="Workspace.Metric.TButton").pack(side="right")
        self.caption = ttk.Label(self, text="累计费用 ÷ 个人与公共额度中的较低值", style="Workspace.Caption.TLabel")
        self.caption.pack(anchor="w", pady=(2, 4))
        self.canvas = tk.Canvas(self, width=1, height=56, borderwidth=0, highlightthickness=0, takefocus=True)
        self.canvas.pack(fill="x")
        self._name_font = tkfont.Font(self, family="Microsoft YaHei UI", size=10, weight="bold")
        self._small_font = tkfont.Font(self, family="Microsoft YaHei UI", size=9)
        self._num_font = tkfont.Font(self, family="Segoe UI", size=11, weight="bold")
        self._row = self._name_font.metrics("linespace") + self._small_font.metrics("linespace") + 11
        self._axis = self._small_font.metrics("linespace") + 7
        self.canvas.bind("<Configure>", self._draw)
        self.bind("<<ThemeChanged>>", self._draw)
        self.canvas.bind("<Button-1>", self._click)
        self.canvas.bind("<Down>", lambda e: self._step(1))
        self.canvas.bind("<Up>", lambda e: self._step(-1))
        self.canvas.bind("<Return>", self._open_selected)
        self.canvas.bind("<space>", self._open_selected)
        self.canvas.bind("<FocusIn>", self._draw)
        self.canvas.bind("<FocusOut>", self._draw)
        self._height()

    def show(self, review):
        if review == self._current:
            return
        self._current = review
        self._points = usage_points(review)
        if self._key not in {(p.name, p.tracking_id) for p in self._points}:
            self._key = None
        self._height()
        self._draw()

    def _height(self):
        height = self._axis + len(self._points) * self._row if self._points else self._row + self._axis
        self.canvas.configure(height=height, cursor="hand2" if self._points else "")

    def _step(self, delta):
        if self._points:
            keys = [(p.name, p.tracking_id) for p in self._points]
            if self._key in keys:
                self._key = keys[(keys.index(self._key) + delta) % len(keys)]
            else:
                self._key = keys[0 if delta > 0 else -1]
            self._draw()
        return "break"

    def _open_selected(self, _event=None):
        if self._key is not None:
            self.on_select(*self._key)
        return "break"

    def _click(self, event):
        index = (event.y - self._axis) // self._row
        if 0 <= index < len(self._points):
            point = self._points[index]
            self._key = point.name, point.tracking_id
            self.canvas.focus_set()
            self._open_selected()

    def _short_name(self, name, width):
        if self._name_font.measure(name) <= width:
            return name
        left, right = 0, len(name)
        while left < right:
            mid = (left + right + 1) // 2
            if self._name_font.measure(name[:mid] + "…") <= width:
                left = mid
            else:
                right = mid - 1
        return name[:left] + "…"

    def _draw(self, _event=None):
        canvas = self.canvas
        width = canvas.winfo_width()
        bg, ink, muted, rail, lavender, aqua, coral = _chart_colors(self)
        canvas.configure(background=bg)
        canvas.delete("all")
        if not self._points:
            empty = "暂无已填写的人员" if self._current else "打开账本后可查看人员额度"
            canvas.create_text(2, self._row / 2, text=empty, fill=muted, font=self._small_font, anchor="w")
            return
        right = width - self._num_font.measure(">9,999%") - 12
        left = min(self._name_font.measure("额度管理示例人员名称") + 8, int(width * .33))
        # At tiny widths keep names and numbers accessible without overlapping the plot.
        plot = right - left >= self._small_font.measure("100%") * 2
        threshold = left + (right - left) * .8
        if plot:
            floor_top = self._axis - 2
            floor_bottom = self._axis + len(self._points) * self._row - 1
            # The front edge stays exactly at 100%. The oblique back edge
            # shows depth without shifting the data points or their scale.
            canvas.create_polygon(threshold, floor_top, threshold+6, floor_top-4,
                                  threshold+6, floor_bottom-4, threshold, floor_bottom,
                                  fill=lavender, stipple="gray12", outline="", tags="threshold_plane")
            canvas.create_line(threshold+6, floor_top-4, threshold+6, floor_bottom-4,
                               fill=rail, tags="threshold_back")
            canvas.create_text(left, 1, text="0%", anchor="nw", fill=muted, font=self._small_font)
            canvas.create_text(threshold, 1, text="100%", anchor="n", fill=lavender, font=self._small_font)
            canvas.create_line(threshold, self._axis - 2, threshold, self._axis + len(self._points) * self._row,
                               fill=lavender, dash=(2, 4), tags="threshold")
        for index, point in enumerate(self._points):
            top = self._axis + index * self._row
            y = top + self._row / 2
            color = coral if point.group == 0 else aqua if point.group == 1 else muted
            name_space = left - 8 if plot else max(20, right - 6)
            canvas.create_text(2, top + 2, text=self._short_name(point.name, name_space),
                               fill=ink, font=self._name_font, anchor="nw")
            canvas.create_text(2, top + self._name_font.metrics("linespace") + 2, text=point.status,
                               fill=color, font=self._small_font, anchor="nw")
            canvas.create_text(width - 2, y, text=point.label, fill=color, font=self._num_font, anchor="e")
            if plot:
                canvas.create_line(left, y, left+5, y-3, right+5, y-3, right, y,
                                   fill=rail, width=1)
                canvas.create_line(left, y, right, y, fill=rail, width=2)
                if point.ratio is not None:
                    clipped = min(point.ratio, Decimal("1.25"))
                    end = left + (right - left) * float(clipped / Decimal("1.25"))
                    canvas.create_line(left, y, end, y, fill=color, width=3)
                    if point.ratio > clipped:
                        canvas.create_line(end - 6, y - 4, end, y, end - 6, y + 4, fill=color, width=2, tags="overflow")
                    else:
                        canvas.create_oval(end-7, y-7, end+7, y+7, fill=color, stipple="gray25",
                                           outline="", tags="value_halo")
                        canvas.create_oval(end-4, y-4, end+4, y+4, fill=color, outline=bg, width=1, tags="value_point")
            if self._key == (point.name, point.tracking_id) and canvas.focus_get() is canvas:
                canvas.create_rectangle(1, top, width-1, top+self._row-1, outline=lavender, dash=(2, 2))



class QuotaDial(ttk.Frame):
    """Compact selected-person gauge. 100% is the same limit as the comparison chart."""
    def __init__(self, parent):
        super().__init__(parent, style="Workspace.Card.TFrame")
        self.canvas = tk.Canvas(self, width="87p", height="82.5p", highlightthickness=0, borderwidth=0)
        self.canvas.pack(fill="both", expand=True)
        self._point = None
        self._title_font = tkfont.Font(self, family="Microsoft YaHei UI", size=12, weight="bold")
        self._caption_font = tkfont.Font(self, family="Microsoft YaHei UI", size=8)
        self.canvas.bind("<Configure>", self._draw)
        self.bind("<<ThemeChanged>>", self._draw)

    def show(self, review, row_or_none):
        point = _usage_point(review, row_or_none, places=2) if review is not None and row_or_none is not None else None
        if point != self._point:
            self._point = point
            self._draw()

    def _draw(self, _event=None):
        canvas = self.canvas
        width, height = canvas.winfo_width(), canvas.winfo_height()
        bg, ink, muted, rail, lavender, aqua, coral = _chart_colors(self)
        canvas.configure(background=bg)
        canvas.delete("all")
        if min(width, height) < 20:
            return
        radius = min(width, height) * .41
        cx, cy = width / 2, height * .49
        bounds = (cx-radius, cy-radius, cx+radius, cy+radius)
        stroke = max(2, round(radius * .105))
        inset = stroke + 2
        inner = (bounds[0]+inset, bounds[1]+inset, bounds[2]-inset, bounds[3]-inset)
        canvas.create_arc(*bounds, start=225, extent=-270, style="arc", outline=rail, width=stroke)
        canvas.create_arc(*inner, start=225, extent=-270, style="arc", outline=rail)
        point = self._point
        active = point is not None and point.ratio is not None
        color = coral if point and point.group == 0 else aqua if point and point.group == 1 else muted

        def polar(angle, distance):
            angle = radians(angle)
            return cx + distance*cos(angle), cy - distance*sin(angle)

        for tick in range(6):
            angle = 225 - tick*54  # 0%, 25%, 50%, 75%, 100%, 125%
            line_color = lavender if active and tick == 4 else rail
            canvas.create_line(*polar(angle, radius + stroke/2 + 2), *polar(angle, radius + stroke/2 + 5),
                               fill=line_color, width=2 if tick == 4 else 1)
        if active:
            progress = float(min(point.ratio, Decimal("1.25"))) / 1.25
            if progress:
                canvas.create_arc(*bounds, start=225, extent=-270*progress, style="arc", outline=color,
                                  width=stroke, tags="dial_progress")
            x, y = polar(225 - 270*progress, radius)
            canvas.create_oval(x-3, y-3, x+3, y+3, fill=color, outline=bg, tags="dial_point")
            value, state = point.label, point.status
        elif point is None:
            value, state = "待选择", "额度使用率"
        elif not point.name:
            value, state = "待填写", "未参与管理"
        elif point.label == "零额度":
            value, state = point.label, point.status
        else:
            value, state = point.status, "使用率未知" if point.group != 4 else "未参与管理"

        # Use the available inner diameter even under Windows font scaling.
        size = min(24, max(9, round(radius * .46)))
        while size > 8:
            self._title_font.configure(size=-size)
            if self._title_font.measure(value) <= 1.58 * radius:
                break
            size -= 1
        self._caption_font.configure(size=-max(8, min(13, round(radius * .23))))
        canvas.create_text(cx, cy-2, text=value, fill=color if point and point.group == 0 else ink,
                           font=self._title_font, tags="dial_value")
        canvas.create_text(cx, cy + radius*.40, text=state, fill=muted, font=self._caption_font, tags="dial_state")
        if active:
            canvas.create_text(cx, cy+radius*.89, text="0 — 125%", fill=muted, font=self._caption_font)
