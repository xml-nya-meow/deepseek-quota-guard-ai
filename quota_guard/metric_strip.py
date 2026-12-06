"""Four keyboard-accessible ledger readings on a projected instrument strip."""
import tkinter as tk
from tkinter import font


class MetricStrip(tk.Frame):
    READINGS = (('总预算', 'settings', '#8aafff'), ('公共人均额度', 'fees', '#8ae7d7'),
                ('纳入管理', 'fees.managed', '#c2a9ff'), ('当前达线', 'fees.triggered', '#ffa48b'))

    def __init__(self, parent, on_open):
        super().__init__(parent, bg='#0a1b2a', borderwidth=0)
        self.values = (None,) * len(self.READINGS)
        self.cells = []
        self.small = font.Font(self, family='Microsoft YaHei UI', size=9)
        self.number = font.Font(self, family='Consolas', size=15, weight='bold')
        height = max(62, self.winfo_pixels('49p'))
        for index, (_, key, _) in enumerate(self.READINGS):
            self.columnconfigure(index, weight=1, uniform='instrument')
            canvas = tk.Canvas(self, width=1, height=height, takefocus=True, cursor='hand2',
                               highlightthickness=1, highlightbackground='#223a4e', highlightcolor='#84eee7',
                               background='#0c2031', borderwidth=0)
            canvas.grid(row=0, column=index, sticky='ew', padx=(0, 1))
            self.cells.append(canvas)
            canvas.bind('<Configure>', lambda e, i=index: self._draw(i))
            for event in ('<Button-1>', '<Return>', '<space>'):
                canvas.bind(event, lambda e, k=key: on_open(k))

    def show(self, values):
        if tuple(values) != self.values:
            self.values = tuple(values)
            for i in range(len(self.cells)):
                self._draw(i)

    def _draw(self, i):
        c = self.cells[i]
        width, height = c.winfo_width(), c.winfo_height()
        if width < 10:
            return
        c.delete('all')
        title, _, accent = self.READINGS[i]
        x, y = width - 31, height / 2
        c.create_line(0, height-2, width-10, height-2, width-2, height-10, fill='#365166')
        c.create_line(1, 1, width*.30, 1, fill=accent, width=2)
        value = self.values[i] or '—'
        if width > max(135, self.number.measure(value)+85):
            if i in (0, 1):
                for layer in range(3 if i == 0 else 2):
                    top = y-11+layer*7
                    c.create_polygon(x,top-6, x+17,top+1, x,top+8, x-17,top+1,
                                     fill='#183344', outline=accent if layer==0 else '#52758b')
                    c.create_line(x-17,top+1, x-17,top+5, x,top+12, x+17,top+5, x+17,top+1, fill='#4c7284')
            elif i == 2:
                points=[(x,y-12),(x-15,y+9),(x+15,y+9),(x,y+1)]
                for a,b in ((0,1),(0,2),(1,2),(1,3),(2,3),(0,3)):
                    c.create_line(*points[a],*points[b],fill='#7478b0')
                for px,py in points:
                    c.create_oval(px-2,py-2,px+2,py+2,fill=accent,outline='')
            else:
                for r in (12,18):
                    c.create_oval(x-r, y+4-r*.32, x+r, y+4+r*.32, outline='#694e57')
                c.create_line(x,y-14,x-8,y+3,x,y+8,x+8,y+3,x,y-14,fill=accent)
                c.create_line(x,y-14,x,y+8,fill='#a57c7a')
        c.create_text(10,7,text=title,anchor='nw',font=self.small,fill='#a7bfce')
        # Currency precision remains available in the destination view, including tiny thresholds.
        label=value if self.number.measure(value)<width-20 else value[:max(3,int((width-28)/self.number.measure('0')))]+'…'
        c.create_text(10,height-6,text=label,anchor='sw',font=self.number,fill=accent)
