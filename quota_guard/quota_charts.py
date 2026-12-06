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


def _usage_point(review, row, places=2):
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

    def _beam(self, x1, x2, y, dx, dy, thickness, faces, tag):
        if x2 <= x1:
            return
        top, front, side, rim = faces
        self.canvas.create_polygon(x1, y, x2, y, x2, y+thickness, x1, y+thickness,
                                   fill=front, outline="", tags=(tag, "beam_front"))
        self.canvas.create_polygon(x2, y, x2+dx, y-dy, x2+dx, y-dy+thickness, x2, y+thickness,
                                   fill=side, outline="", tags=(tag, "beam_side"))
        self.canvas.create_polygon(x1, y, x1+dx, y-dy, x2+dx, y-dy, x2, y,
                                   fill=top, outline="", tags=(tag, "beam_top"))
        self.canvas.create_line(x1, y, x2, y, x2+dx, y-dy, fill=rim, tags=tag)

    def _draw(self, _event=None):
        c = self.canvas
        width = c.winfo_width()
        bg, ink, muted, rail, lavender, aqua, coral = _chart_colors(self)
        c.configure(background=bg)
        c.delete("all")
        if not self._points:
            empty = "暂无已填写的人员" if self._current else "打开账本后可查看人员额度"
            c.create_text(2, self._row / 2, text=empty, fill=muted, font=self._small_font, anchor="w")
            return
        dark = sum(self.winfo_rgb(bg)) < 3 * 32768
        bed = ("#304963", "#1f3449", "#40596e", "#678094") if dark else (
               "#dce7ef", "#bdcedd", "#a8bdcf", "#748c9b")
        water = ("#73ded1", "#29898b", "#42aba7", "#bef8ec") if dark else (
                 "#56bac0", "#23767c", "#398b91", "#155d63")
        excess = ("#ffb2a0", "#ae554e", "#d87e6d", "#ffe2d9") if dark else (
                  "#ef9984", "#ac4c44", "#bf6854", "#79362e")
        estimate = ("#aa9cdd", "#655d8a", "#867da5", "#d2c7ee") if dark else (
                    "#ac9cd3", "#8674ab", "#9685b7", "#6a538f")
        dx = max(6, round(self._row * .23))
        dy = max(4, round(self._row * .14))
        thickness = max(5, round(self._row * .2))
        right = width - self._num_font.measure("≥9,999.99%") - dx - 5
        left = min(self._name_font.measure("额度管理示例人员名称") + 8, int(width * .33))
        span = right - left
        plot = span >= self._small_font.measure("100%") * 2
        threshold = left + span * .8
        bottom = self._axis + len(self._points) * self._row - 1
        if plot:
            field = "#122b3b" if dark else "#eff5f8"
            c.create_polygon(left-3, self._axis, left+dx, self._axis-dy, right+dx, self._axis-dy,
                             right+dx, bottom-dy, right, bottom, left-3, bottom, fill=field, outline="")
            # The far surface and the over-limit fifth are part of the coordinate
            # system. Neither is a balance or a statistical estimate.
            c.create_polygon(left, self._axis, left+dx, self._axis-dy, right+dx, self._axis-dy,
                             right, self._axis, fill="#1e394a" if dark else "#dae8ef", outline="")
            c.create_polygon(threshold, self._axis, threshold+dx,self._axis-dy,right+dx,self._axis-dy,
                             right+dx,bottom-dy,right,bottom,threshold,bottom,
                             fill="#262c41" if dark else "#f0ecf5",outline="",tags="over_limit_zone")
            for i in range(6):
                x = left + span * i/5
                if i != 4:
                    c.create_line(x, self._axis, x, bottom, fill=rail, dash=(1, 5))
            c.create_text(left, 0, text="0%", anchor="nw", fill=muted, font=self._small_font)
            c.create_text(threshold, 0, text="100%", anchor="n", fill=lavender, font=self._small_font)
            if span > self._small_font.measure("100%") * 6:
                c.create_text(left+span*.4, 0, text="50%", anchor="n", fill=muted, font=self._small_font)
                c.create_text(right+dx, 0, text="125%", anchor="ne", fill=muted, font=self._small_font)

        markers = []
        for index, point in enumerate(self._points):
            top = self._axis + index * self._row
            y = top + self._row / 2 - thickness/3
            color = coral if point.group == 0 else aqua if point.group == 1 else muted
            name_space = left - 8 if plot else max(20, right - 6)
            c.create_text(2, top + 2, text=self._short_name(point.name, name_space),
                          fill=ink, font=self._name_font, anchor="nw")
            c.create_text(2, top + self._name_font.metrics("linespace") + 2, text=point.status,
                          fill=color, font=self._small_font, anchor="nw")
            c.create_text(width - 2, y, text=point.label, fill=color, font=self._num_font, anchor="e")
            if plot:
                c.create_polygon(left+2,y+thickness+4, right,y+thickness+4,
                                 right+dx,y+thickness-dy+4, right+dx,y+thickness-dy+6,
                                 right,y+thickness+7,left+2,y+thickness+7,
                                 fill="#0e2232" if dark else "#d5e1e8",outline="")
                self._beam(left, right, y, dx, dy, thickness, bed, "channel")
                if point.ratio is not None:
                    clipped = min(point.ratio, Decimal("1.25"))
                    end = left + span * float(clipped / Decimal("1.25"))
                    measured = point.group in {0, 1}
                    self._beam(left, min(end, threshold), y, dx, dy, thickness,
                               water if measured else estimate, "measured" if measured else "lower_bound")
                    if point.ratio > 1:
                        self._beam(threshold, end, y, dx, dy, thickness, excess if measured else estimate, "excess")
                    markers.append((end, y, color if measured else lavender, point.ratio > clipped,
                                    point.ratio > 1 and measured))
                # Tick cuts cross the real top face without lengthening the filled segment.
                for i in (1, 2, 3):
                    x = left + span * i/5
                    c.create_line(x, y, x+dx, y-dy, fill=rail, tags="division")
            if self._key == (point.name, point.tracking_id) and str(c.tk.call("focus")) == str(c):
                c.create_rectangle(1, top, width-1, top+self._row-1, outline=lavender, dash=(2, 2))

        if plot:
            # This translucent cross section intersects every beam precisely at 100%.
            cap_top = self._axis + 1
            c.create_polygon(threshold, cap_top, threshold+dx, cap_top-dy,
                             threshold+dx, bottom-dy, threshold, bottom,
                             fill=lavender, stipple="gray25", outline="", tags="threshold_plane")
            c.create_line(threshold+dx, cap_top-dy, threshold+dx, bottom-dy,
                          fill=lavender, dash=(2, 4), tags="threshold_back")
            c.create_line(threshold, cap_top, threshold, bottom, fill=lavender, dash=(4, 3), tags="threshold")
            c.create_line(threshold, cap_top, threshold+dx, cap_top-dy, fill=lavender)
            c.create_line(threshold, bottom, threshold+dx, bottom-dy, fill=lavender)
        for x, y, color, overflow, crossed in markers:
            if crossed:
                # This flag has a fixed-size glyph; its stem still marks the exact cap.
                c.create_line(x, y-1, x, y-dy-7, fill=color, width=2, tags="crossing_flag")
                c.create_polygon(x, y-dy-7, x+7, y-dy-7, x, y-dy-2, fill=color, outline="", tags="crossing_flag")
            if overflow:
                c.create_line(x-4, y-3, x+2, y+2, x-4, y+7, fill=color, width=2, tags="overflow")
            else:
                c.create_oval(x-6, y-5, x+6, y+7, fill=color, stipple="gray25", outline="", tags="value_halo")
                c.create_oval(x-3, y-2, x+3, y+4, fill=color, outline=bg, tags="value_point")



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
