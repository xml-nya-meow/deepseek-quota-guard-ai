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
        self.number = font.Font(self, family='Consolas', size=18, weight='bold')
        height = max(64, self.winfo_pixels('53p'))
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
        x, y = width - 42, height / 2
        c.create_polygon(width-92, height, width-41, 0, width, 0, width, height,
                         fill='#102b40', outline='')
        c.create_line(0, height-2, width-10, height-2, width-2, height-10, fill='#365166')
        c.create_line(1, 1, width*.30, 1, fill=accent, width=2)
        value = self.values[i] or '—'
        if width > max(145, self.number.measure(value)+96):
            if i in (0, 1):
                for layer in range(3 if i == 0 else 2):
                    top = y+5-layer*8
                    c.create_polygon(x,top-8, x+24,top+1, x,top+10, x-24,top+1,
                                     fill='#214455', outline=accent)
                    c.create_polygon(x-24,top+1,x,top+10,x,top+15,x-24,top+6,
                                     fill='#1a3b53',outline='#4b7390')
                    c.create_polygon(x,top+10,x+24,top+1,x+24,top+6,x,top+15,
                                     fill='#102736',outline='#3d637c')
            elif i == 2:
                points=[(x,y-19),(x-23,y+11),(x+23,y+11),(x,y+2)]
                c.create_polygon(*points[0],*points[1],*points[3], fill='#514770', outline='')
                c.create_polygon(*points[0],*points[3],*points[2], fill='#353957', outline='')
                for a,b in ((0,1),(0,2),(1,2),(1,3),(2,3),(0,3)):
                    c.create_line(*points[a],*points[b],fill='#7478b0')
                for px,py in points:
                    c.create_oval(px-3,py-3,px+3,py+3,fill=accent,outline='')
            else:
                for r in (14,21,28):
                    c.create_oval(x-r, y+4-r*.32, x+r, y+4+r*.32, outline='#694e57')
                c.create_polygon(x,y-19,x-11,y+4,x,y+11,fill='#844f50',outline=accent)
                c.create_polygon(x,y-19,x,y+11,x+11,y+4,fill='#503946',outline=accent)
        c.create_text(10,7,text=title,anchor='nw',font=self.small,fill='#a7bfce')
        # Currency precision remains available in the destination view, including tiny thresholds.
        label=value if self.number.measure(value)<width-20 else value[:max(3,int((width-28)/self.number.measure('0')))]+'…'
        c.create_text(10,height-6,text=label,anchor='sw',font=self.number,fill=accent)
