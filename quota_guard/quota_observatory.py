"""The desktop overview. All numbers and selectable nodes refer to the current ledger."""
from collections import Counter
from decimal import Decimal, localcontext
import tkinter as tk
from tkinter import ttk

from .fee_review import amount_text
from .quota_charts import QuotaDial, QuotaUsageChart
from .metric_strip import MetricStrip
from .mascot_mesh import MascotMesh


INK = '#071523'
EDGE = '#244556'
CYAN = '#83eee5'
WHITE = '#ecfaff'
MUTED = '#9cb9ca'


def node_state(review, row):
    if row.get('status') in {'recovery_pending', 'present_unresolved'}:
        return 'pending'
    if review.candidate(row):
        return 'crossed'
    if review.identity_current and review.fees_current and row.get('complete') and row.get('status') == 'ok':
        return 'within'
    return 'unknown'


def metric_text(amount):
    value = amount_text(amount)
    if '.' in value:
        whole, fraction = value.split('.')
        value = whole + '.' + fraction.rstrip('0').ljust(2, '0')
    return value


class QuotaObservatory(ttk.Frame):
    def __init__(self, parent, home):
        super().__init__(parent)
        self.home = home
        self.rows = {}
        self.review = None
        self.ledger = None
        self.selected = None
        self.explicit_selection = False
        self.selected_name = tk.StringVar(self)
        self.selected_state = tk.StringVar(self)
        self.selected_fee = tk.StringVar(self)
        self.selected_quota = tk.StringVar(self)
        self.coverage = tk.StringVar(self)
        self.total = tk.StringVar(self)
        self.latest = tk.StringVar(self)
        self.recovery = tk.StringVar(self)
        self._compact = None
        self._welcome = True

        self.hero = tk.Frame(self, class_='QuotaObservatoryHero', bg=INK, highlightthickness=1, highlightbackground=EDGE)
        self.hero.pack(fill='x')
        self.controls = tk.Frame(self.hero, bg=INK, padx=17, pady=12)
        self.eyebrow = tk.Label(self.controls, text='本轮已核对费用', fg=CYAN, bg=INK,
                                font=('Microsoft YaHei UI', 10, 'bold'), anchor='w')
        self.eyebrow.pack(fill='x')
        self.amount_label = tk.Label(self.controls, textvariable=self.total, bg=INK, fg=WHITE,
                                     font=('Consolas', 32, 'bold'), anchor='w')
        self.amount_label.pack(fill='x', pady=(1, 0))
        self.coverage_label = tk.Label(self.controls, textvariable=self.coverage, bg=INK, fg=MUTED,
                                       font=('Microsoft YaHei UI', 9), anchor='w')
        self.coverage_label.pack(fill='x')
        self.time_label = tk.Label(self.controls, textvariable=self.latest, fg=MUTED, bg=INK,
                                   font=('Microsoft YaHei UI', 9), anchor='w')
        self.time_label.pack(fill='x')
        self.rule = tk.Frame(self.controls, bg=EDGE, height=1)
        self.rule.pack(fill='x', pady=8)
        self.next = tk.Label(self.controls, textvariable=home.title, bg=INK, fg=WHITE,
                             font=('Microsoft YaHei UI', 12, 'bold'), anchor='w')
        self.next.pack(fill='x')
        self.hint = tk.Label(self.controls, textvariable=home.hint, bg=INK, fg=MUTED, justify='left',
                             font=('Microsoft YaHei UI', 9), anchor='w', wraplength=225)
        self.hint.pack(fill='x', pady=(2, 4))
        self.action_bar = tk.Frame(self.controls, bg=INK)
        self.action_bar.pack(fill='x', pady=(3, 0))
        self.primary = ttk.Button(self.action_bar, style='Workspace.Primary.TButton', command=home._primary)
        self.primary.pack(side='left')
        self.demo = None
        if home.app.on_demo:
            self.demo = ttk.Button(self.action_bar, text='示例账本', style='Workspace.Ghost.TButton', command=home.app.on_demo)
            self.demo.pack(side='left', padx=(5, 0))
        self.controls.bind('<Configure>', lambda event: self.hint.configure(wraplength=max(100, event.width - 38)))

        self.viewport = tk.Frame(self.hero, bg=INK)
        self.mesh = MascotMesh(self.viewport, on_select=self.select, height=273)
        self.mesh.pack(fill='both', expand=True)
        tools = tk.Frame(self.viewport, bg=INK)
        tools.pack(fill='x', padx=8, pady=(0, 5))
        self.motion = ttk.Button(tools, text='暂停动效', style='Workspace.Ghost.TButton', command=self.toggle_motion)
        self.motion.pack(side='right')
        self.mesh.bind('<<MascotMotionChanged>>', self._motion_label)
        ttk.Button(tools, text='复位视角', style='Workspace.Ghost.TButton', command=self.mesh.reset_view).pack(side='right', padx=4)
        self.gesture = tk.Label(tools, fg=MUTED, bg=INK, font=('Microsoft YaHei UI', 9))
        self.gesture.pack(side='left')

        self.metrics = MetricStrip(self, self._metric_page)
        self.panels = ttk.Frame(self)
        self.panels.pack(fill='both', expand=True, pady=(9, 0))
        self.chart = QuotaUsageChart(self.panels, on_select=self.select_person,
                                    on_all=lambda: home.go('fees'))
        self.inspector = ttk.Frame(self.panels, style='Workspace.Card.TFrame', padding=(14, 8))
        bar = ttk.Frame(self.inspector, style='Workspace.Card.TFrame')
        bar.pack(fill='x')
        self.dial = QuotaDial(bar)
        self.dial.pack(side='right')
        identity = ttk.Frame(bar, style='Workspace.Card.TFrame')
        identity.pack(side='left', fill='x', expand=True)
        ttk.Label(identity, text='选中人员', style='Workspace.Caption.TLabel').pack(anchor='w')
        ttk.Label(identity, textvariable=self.selected_name, style='Workspace.Value.TLabel',
                  font=('Microsoft YaHei UI', 15, 'bold'), wraplength=160).pack(anchor='w', pady=(3, 0))
        self.state_caption = ttk.Label(identity, textvariable=self.selected_state, style='Workspace.Caption.TLabel',
                                      wraplength=150)
        self.state_caption.pack(anchor='w')
        self.remaining_title = tk.StringVar(self, value='可用额度')
        self.remaining = tk.StringVar(self, value='—')
        balance = ttk.Frame(self.inspector, style='Workspace.Card.TFrame')
        balance.pack(fill='x', pady=(8, 3))
        self.balance_title = ttk.Label(balance, textvariable=self.remaining_title, style='Workspace.Caption.TLabel')
        self.balance_title.pack(side='left')
        self.balance_value = ttk.Label(balance, textvariable=self.remaining, style='Workspace.Balance.TLabel')
        self.balance_value.pack(side='right')
        ttk.Separator(self.inspector).pack(fill='x', pady=3)
        for title, var in (('累计费用', self.selected_fee), ('生效额度', self.selected_quota)):
            line = ttk.Frame(self.inspector, style='Workspace.Card.TFrame')
            line.pack(fill='x', pady=(4, 0))
            ttk.Label(line, text=title, style='Workspace.Caption.TLabel').pack(side='left')
            ttk.Label(line, textvariable=var, style='Workspace.Value.TLabel').pack(side='right')
        self.details = ttk.Button(self.inspector, text='查看核对依据  ›', style='Workspace.Metric.TButton',
                                  command=self.open_evidence)
        self.details.pack(anchor='w', pady=(6, 2))
        ttk.Separator(self.inspector).pack(fill='x', pady=4)
        self.pending_button = ttk.Button(self.inspector, textvariable=self.recovery,
                                        style='Workspace.Metric.TButton', command=lambda: home.go('recovery'))
        self.pending_button.pack(anchor='w')
        self.entry_points = ttk.Frame(self)
        for col, (title, hint, action, command) in enumerate((
                ('原有账本', '沿用已保存的名单、费用和待核实记录。', '选择数据文件夹',
                 lambda: home.app.buttons['folder'].invoke()),
                ('团队网关', '连接自己的网关，集中管理成员的虚拟 Key。', '进入团队网关',
                 lambda: home.go('gateway')))):
            self.entry_points.columnconfigure(col, weight=1, uniform='entry')
            tile = ttk.Frame(self.entry_points, style='Workspace.Card.TFrame', padding=(12, 10))
            tile.grid(row=0, column=col, sticky='nsew', padx=(0, 4) if col == 0 else (4, 0))
            ttk.Label(tile, text=title, style='Workspace.Section.TLabel').pack(anchor='w')
            text = ttk.Label(tile, text=hint, style='Workspace.Caption.TLabel', wraplength=220)
            text.pack(fill='x', pady=4)
            tile.bind('<Configure>', lambda e, label=text: label.configure(wraplength=max(80, e.width-28))
                      if int(label.cget('wraplength')) != max(80, e.width-28) else None)
            ttk.Button(tile, text=action, command=command).pack(anchor='w')
        self.bind('<Configure>', self._resize)
        self._arrange(False)

    def _resize(self, event):
        if event.width > 1 and self.controls.winfo_exists() and self.viewport.winfo_exists():
            self._arrange(event.width < self.winfo_pixels('530p'))
            # Long, sub-cent balances remain exact in the fee review. Shrink
            # the headline font before shortening the display.
            self._fit_amount()

    def _fit_amount(self):
        space = max(150, self.controls.winfo_width() - 38)
        size = max(11, min(31, int(space / (max(1, len(self.total.get())) * .90))))
        self.amount_label.configure(font=('Consolas', size, 'bold'))

    def _arrange(self, compact):
        if compact == self._compact:
            return
        self._compact = compact
        self.controls.grid_forget()
        self.viewport.grid_forget()
        self.chart.grid_forget()
        self.inspector.grid_forget()
        self.hero.columnconfigure(0, weight=1 if compact else 2, uniform='hero')
        self.hero.columnconfigure(1, weight=0 if compact else 4, uniform='' if compact else 'hero')
        self.panels.columnconfigure(0, weight=1 if compact else 3, uniform='views')
        self.panels.columnconfigure(1, weight=0 if compact else 2, uniform='' if compact else 'views')
        self.panels.rowconfigure(0, weight=1)
        if compact:
            self.viewport.grid(row=0, column=0, sticky='nsew')
            self.controls.grid(row=1, column=0, sticky='ew')
            self.chart.grid(row=0, column=0, sticky='nsew')
            self.inspector.grid(row=1, column=0, sticky='ew', pady=(8, 0))
        else:
            self.controls.grid(row=0, column=0, sticky='ew')
            self.viewport.grid(row=0, column=1, sticky='nsew')
            self.chart.grid(row=0, column=0, sticky='nsew', padx=(0, 6))
            self.inspector.grid(row=0, column=1, sticky='nsew', padx=(3, 0))
        self._size_mascot()

    def _size_mascot(self):
        height = (220 if self._welcome else 200) if self._compact else (365 if self._welcome else 273)
        if int(self.mesh.cget('height')) != height:
            self.mesh.configure(height=height)

    def toggle_motion(self):
        self.mesh.set_animated(not self.mesh.animated)

    def _motion_label(self, _event):
        self.motion.configure(text='暂停动效' if self.mesh.animated else '继续动效')

    def _metric_page(self, destination):
        route, _, subset = destination.partition('.')
        self.home.go(route)
        if route == 'fees':
            view = self.home.app.fee_review
            view.search.set('')
            view.filter.set({'triggered': '已达线', 'managed': '纳入管理', '': '全部'}[subset])

    def show(self, app):
        review = app.fee_review.data
        ledger = (app.store.folder, app.config.period_id) if app.config else None
        if self.ledger != ledger:
            self.selected = None
            self.explicit_selection = False
        self.ledger = ledger
        self.review = review
        items, rows = [], {}
        covered, total = 0, Decimal(0)
        counts = Counter()
        managed = []
        if review:
            managed = [r for r in review.rows if review.managed(r) and r.get('status') not in {'retired', 'absent_verified'}]
            for row in managed:
                identity = row.get('tracking_id')
                key = 'id/' + identity if identity else 'name/' + row['name']
                counts[key] += 1
                state = node_state(review, row)
                rows[key] = (row, state)
            with localcontext() as ctx:
                ctx.prec = 55
                for key, (row, state) in rows.items():
                    if counts[key] != 1:
                        continue
                    if (review.identity_current and review.fees_current and row.get('complete') is True
                            and row.get('tracking_id') and row.get('spent') is not None
                            and not row.get('spent_is_lower_bound')):
                        covered += 1
                        total += row['spent']
                    display = review.expense(row)
                    items.append(dict(key=key, name=row['name'], state=state,
                                      amount='¥' + display if row.get('spent') is not None else display))
        self.rows = {k: r for k, (r, _) in rows.items() if counts[k] == 1}
        if not self.explicit_selection or self.selected not in self.rows:
            self.explicit_selection = False
            priorities = {'crossed': 0, 'pending': 1, 'unknown': 2, 'within': 3}
            default = min(items, key=lambda i: (priorities[i['state']], i['name']), default=None)
            self.selected = default['key'] if default else None
        self.total.set('¥' + metric_text(total) if covered else '—')
        self.coverage.set(f'已核对 {covered} / {len(managed)} 人' if managed else '等待受管人员的本轮账单')
        self.latest.set(f'最近读费 {app.last_fee_read_at}（UTC+8）' if app.last_fee_read_at else '尚无成功读费记录')
        self.recovery.set(f"待核实撤销　{sum(r.get('status') in {'recovery_pending', 'present_unresolved'} for r in app.rows)} 项　›")
        welcome = not bool(app.config)
        if welcome != self._welcome:
            self._welcome = welcome
            self._size_mascot()
        self.gesture.configure(text='拖动旋转 · 点选人员' if items else '拖动人物可调整视角')
        if app.config:
            self.entry_points.pack_forget()
            if not self.panels.winfo_manager():
                self.panels.pack(fill='both', expand=True, pady=(9, 0))
            if not self.amount_label.winfo_manager():
                for widget in (self.amount_label, self.coverage_label, self.time_label):
                    widget.pack(fill='x', before=self.rule)
            self.eyebrow.configure(text='本轮已核对费用')
            self.next.configure(font=('Microsoft YaHei UI', 12, 'bold'), wraplength=0)
            count = sum(bool(r.get('name')) and r.get('amount') is not None and r['amount'] >= 0 for r in app.rows)
            values = (f'¥{amount_text(app.config.total_budget)}', f'¥{amount_text(app.config.share)}', f'{count} 人',
                      str(sum(review.candidate(r) for r in managed)) if review and review.identity_current else '—')
            self.metrics.show(values)
            if not self.metrics.winfo_manager():
                self.metrics.pack(fill='x', before=self.panels, pady=(2, 0))
        else:
            self.metrics.pack_forget()
            self.panels.pack_forget()
            for widget in (self.amount_label, self.coverage_label, self.time_label):
                widget.pack_forget()
            self.eyebrow.configure(text='DeepSeek 额度管理')
            self.next.configure(font=('Microsoft YaHei UI', 16, 'bold'), wraplength=235, justify='left')
            if not self.entry_points.winfo_manager():
                self.entry_points.pack(fill='x', pady=(9, 0))
        self.mesh.set_members(items, selected=self.selected)
        self.chart.show(review)
        self._inspect()
        self._fit_amount()

    def select(self, key):
        if key in self.rows:
            self.explicit_selection = True
            self.selected = key
            self.mesh.select_member(key)
            self._inspect()

    def select_person(self, name, tracking):
        key = 'id/' + tracking if tracking else 'name/' + name
        if key in self.rows and self.rows[key]['name'] == name:
            self.select(key)
        elif self.review:
            matches = [r for r in self.review.rows if (r['name'], r.get('tracking_id') or '') == (name, tracking)]
            if len(matches) == 1:
                self._show_evidence(matches[0])

    def _inspect(self):
        row = self.rows.get(self.selected)
        self.dial.show(self.review, row)
        self.remaining_title.set('可用额度')
        self.remaining.set('—')
        self.balance_value.configure(style='Workspace.Balance.TLabel')
        if row is None:
            self.selected_name.set('待选择')
            self.selected_state.set('读取后可点选图中人员')
            self.selected_fee.set('—')
            self.selected_quota.set('—')
            self.details.state(['disabled'])
            return
        self.selected_name.set(row['name'])
        self.selected_state.set(self.review.state(row))
        self.selected_fee.set(self.review.expense(row) + (' 元' if row.get('spent') is not None else ''))
        self.selected_quota.set('¥' + metric_text(min(row['amount'], self.review.share)))
        if (row.get('spent') is not None and row.get('tracking_id') and self.review.identity_current
                and self.review.fees_current and row.get('complete') is True and not row.get('spent_is_lower_bound')):
            with localcontext() as ctx:
                ctx.prec = 55
                remaining = min(row['amount'], self.review.share) - row['spent']
            if remaining < 0:
                self.remaining_title.set('已超出额度')
                self.balance_value.configure(style='Workspace.Over.TLabel')
            self.remaining.set('¥' + metric_text(remaining.copy_abs()))
        self.details.state(['!disabled'])

    def open_evidence(self):
        row = self.rows.get(self.selected)
        if not row:
            return
        self._show_evidence(row)

    def _show_evidence(self, row):
        self.home.go('fees')
        view = self.home.app.fee_review
        view.filter.set(view.FILTERS[0])
        view.search.set(row.get('tracking_id') or row['name'])
        for item in view.tree.get_children():
            candidate = view.data.rows[int(item)]
            if (candidate['name'], candidate.get('tracking_id')) == (row['name'], row.get('tracking_id')):
                view.tree.selection_set(item)
                view.tree.see(item)
                view._select()
                break
