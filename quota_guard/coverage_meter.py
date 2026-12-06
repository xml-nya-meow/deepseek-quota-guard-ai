"""A persistent, read-only view of bill coverage for the current roster."""
from math import cos, radians, sin
import tkinter as tk
from tkinter import font


class RouteIcon(tk.Canvas):
    """Small wire drawings on a continuous rail, with a visible active stop."""
    def __init__(self, parent, route, open_page):
        super().__init__(parent, width=32, height=1, takefocus=False, highlightthickness=0,
                         borderwidth=0, background='#0d1b2e', cursor='hand2')
        self.route = route
        self.chosen = False
        self.bind('<Configure>', self._draw)
        self.bind('<Button-1>', lambda _: open_page(route))

    def choose(self, active):
        if active != self.chosen:
            self.chosen = active
            self.configure(background='#16536b' if active else '#0d1b2e')
            self._draw()

    def _draw(self, _event=None):
        self.delete('all')
        cx, cy = self.winfo_width()/2, self.winfo_height()/2
        ink = '#a0fff0' if self.chosen else '#8fb5cf'
        shade = '#6d8fc7' if self.chosen else '#496986'
        def line(points, *, bright=True):
            self.create_line(*(v+origin for pair in points for v, origin in zip(pair, (cx,cy))),
                             fill=ink if bright else shade, width=1.5)
        def dot(x,y,r=2):
            self.create_oval(cx+x-r,cy+y-r,cx+x+r,cy+y+r,outline=ink,fill=self.cget('background'))
        if self.chosen:
            self.create_rectangle(0,cy-9,2,cy+9,fill='#87fbdd',outline='')
        if self.route in ('overview','manage'):
            if self.route == 'overview':
                self.create_oval(cx-10,cy-4,cx+10,cy+4,outline=shade)
                self.create_oval(cx-5,cy-8,cx+5,cy+8,outline=ink)
                dot(7,-3,2)
            else:
                line([(-9,0),(-5,0),(-3,-6),(1,6),(4,-2),(9,-2)])
                line([(-9,6),(-9,9),(9,9)],bright=False)
        elif self.route in ('people','gateway'):
            p = [(0,-7),(-7,5),(7,5)] if self.route == 'people' else [(-8,-5),(0,0),(8,-6),(8,7)]
            line([p[0],p[1],p[2]],bright=False)
            line([p[1], p[-1]],bright=False)
            if self.route == 'people':
                line([p[2],p[0]],bright=False)
            for x,y in p: dot(x,y,2.4)
        elif self.route in ('fees','recovery'):
            line([(-9,-4),(0,-8),(9,-4),(0,0),(-9,-4)])
            line([(-9,0),(0,4),(9,0)],bright=False)
            line([(-9,4),(0,8),(9,4)])
            if self.route == 'recovery': line([(0,0),(0,8)])
        elif self.route == 'activity':
            for y,length in ((-5,9),(0,6),(5,8)):
                dot(-7,y,1)
                line([(-3,y),(length,y)],bright=y==0)
        else:
            for y,x in ((-5,-2),(1,4),(7,-4)):
                line([(-9,y),(9,y)],bright=False)
                dot(x,y,2)


class CoverageMeter(tk.Canvas):
    def __init__(self, parent, on_open):
        super().__init__(parent, width=1, height=136, borderwidth=0, highlightthickness=1,
                         highlightbackground='#223954', highlightcolor='#7eeadf', takefocus=True,
                         background='#0b1930', cursor='hand2')
        self.counts = None
        self.label = font.Font(self, family='Microsoft YaHei UI', size=9)
        self.number = font.Font(self, family='Consolas', size=16, weight='bold')
        self.bind('<Configure>', self._draw)
        for event in ('<Button-1>', '<Return>', '<space>'):
            self.bind(event, lambda _e: on_open())

    def show(self, counts):
        if counts != self.counts:
            self.counts = counts
            self._draw()

    def _draw(self, _event=None):
        w, h = self.winfo_width(), self.winfo_height()
        if min(w, h) < 20:
            return
        self.delete('all')
        self.create_text(9, 8, text='本轮费用覆盖', anchor='nw', font=self.label, fill='#c4d9e4')
        self.create_text(w-9, 8, text='›', anchor='ne', font=self.label, fill='#8be6dd')
        current, total = self.counts or (0, 0)
        unit = min(w/2.8, h*.41)
        cx, cy = w/2, h*.64
        def pos(r, a):
            t = radians(a)
            return (cx+r*cos(t), cy-r*sin(t)*.77)
        # Marks show fractions of bill coverage. A blank gauge denotes an empty ledger.
        for i in range(32):
            angle = 220-i*260/32
            a, b = pos(unit, angle), pos(unit, angle-5.8)
            c, d = pos(unit*.84, angle-5.8), pos(unit*.84, angle)
            self.create_polygon(*a, *b, *c, *d, fill='#68ddd3' if total and (i+1)*total <= 32*current else '#283b53', outline='')
        self.create_text(cx, cy, text=f'{current}/{total}' if total else '—',
                         fill='#eef8fd', font=self.number)
        self.create_text(cx, h-12, text='已核对人数' if total else '等待读费', fill='#99b6cb', font=self.label)
