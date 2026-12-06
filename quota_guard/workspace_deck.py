"""Dock or detach the original Tk page. Every window shares the same application."""
from functools import partial
import tkinter as tk
from tkinter import ttk

from .window_layout import ScrollableContent


class WorkspaceDeck(ttk.Frame):
    def __init__(self, parent, changed):
        super().__init__(parent)
        self.changed = changed
        self.pages = {}
        self.frames = {}
        self.scrollers = {}
        self.titles = {}
        self.dock_commands = {}
        self.detached = set()
        self.current = None
        self.notice = ttk.Frame(self, padding=20)
        self.notice_text = tk.StringVar(self)
        ttk.Label(self.notice, textvariable=self.notice_text, font=('Microsoft YaHei UI', 15, 'bold')).pack(pady=12)
        ttk.Button(self.notice, text='停靠到主窗口', command=lambda: self.dock(self.current)).pack()

    def add_page(self, key, title, factory):
        # Only a classic tk.Frame supports wm manage. The embedded controls,
        # selection, scroll positions and commands survive both transitions.
        frame = self.frames[key] = tk.Frame(self, borderwidth=0, highlightthickness=0)
        scroller = self.scrollers[key] = ScrollableContent(frame, fit_width=True, padding=(14, 10))
        # After wm manage, descendants dispatch their toplevel tag here.
        frame.bind('<MouseWheel>', scroller._wheel, add=True)
        scroller.pack(fill='both', expand=True)
        page = self.pages[key] = factory(scroller.content)
        page.pack(fill='both', expand=True)
        self.titles[key] = title
        self.dock_commands[key] = self.register(partial(self.dock, key))
        return page

    def select(self, page=None):
        if page is None:
            return str(self.pages[self.current]) if self.current else ''
        key = next(key for key, widget in self.pages.items() if widget is page or str(widget) == str(page))
        self.show(key)

    def tab(self, page, option):
        if option != 'text':
            raise ValueError(option)
        return self.titles[next(key for key, widget in self.pages.items() if str(widget) == str(page))]

    def show(self, key):
        if self.current and self.current not in self.detached:
            self.frames[self.current].pack_forget()
        self.notice.pack_forget()
        self.current = key
        if key in self.detached:
            self.notice_text.set(self.titles[key] + '已在独立窗口打开')
            self.notice.pack(expand=True)
            self.tk.call('wm', 'deiconify', self.frames[key])
            self.tk.call('raise', self.frames[key])
        else:
            self.frames[key].pack(fill='both', expand=True)
        self.changed(key)

    def toggle_window(self):
        key = self.current
        if key in self.detached:
            self.dock(key)
            return
        frame = self.frames[key]
        frame.pack_forget()
        self.tk.call('wm', 'manage', frame)
        self.detached.add(key)
        self.tk.call('wm', 'title', frame, self.titles[key] + ' · DeepSeek 额度管理')
        self.tk.call('wm', 'protocol', frame, 'WM_DELETE_WINDOW', self.dock_commands[key])
        width, height = min(1040, self.winfo_screenwidth()-40), min(730, self.winfo_screenheight()-90)
        self.tk.call('wm', 'geometry', frame, f'{width}x{height}')
        self.tk.call('wm', 'minsize', frame, min(420, width), min(300, height))
        self.show(key)

    def dock(self, key):
        if key in self.detached:
            self.tk.call('wm', 'forget', self.frames[key])
            self.detached.remove(key)
            if key == self.current:
                self.show(key)
