"""Independent management, recovery, activity and preference views for one running ledger."""
import tkinter as tk
from tkinter import ttk

from .activity_report import event_operation, event_title
from .fee_review import amount_text


def card(parent, caption):
    panel = ttk.Frame(parent, padding=(14, 10), style='Workspace.Card.TFrame')
    panel.pack(fill='x', pady=(0, 9))
    ttk.Label(panel, text=caption, style='Workspace.Caption.TLabel').pack(anchor='w')
    return panel


def note(parent, *, text=None, variable=None):
    label = ttk.Label(parent, text=text, textvariable=variable, style='Workspace.Caption.TLabel',
                      justify='left', wraplength=540)
    label.pack(anchor='w', fill='x', pady=(4, 2))
    label.bind('<Configure>', lambda e: label.configure(wraplength=max(130, e.width - 5))
               if int(label.cget('wraplength')) != max(130, e.width - 5) else None)
    return label


def toolbar(parent):
    bar = ttk.Frame(parent, style='Workspace.Card.TFrame')
    bar.pack(fill='x', pady=(8, 2))
    return bar


class OperationViews:
    def __init__(self, home, pages):
        self.home = home
        self.app = home.app
        self.snapshot = None
        self.records = {}
        home._build_reports(pages['activity'])
        self._manage(pages['manage'])
        self._recovery(pages['recovery'])
        self._settings(pages['settings'])

    def _manage(self, pane):
        app = self.app
        monitor = card(pane, '巡检状态')
        self.mode = tk.StringVar(monitor)
        ttk.Label(monitor, textvariable=self.mode, style='Workspace.Value.TLabel').pack(anchor='w')
        self.last_read = tk.StringVar(monitor)
        note(monitor, variable=self.last_read)
        checkpoints = ttk.Frame(monitor, style='Workspace.Card.TFrame')
        checkpoints.pack(fill='x', pady=(8, 2))
        self.checkpoints = []
        for index, title in enumerate(('账户核验', '费用核对', '自动巡检')):
            checkpoints.columnconfigure(index, weight=1, uniform='checkpoint')
            cell = ttk.Frame(checkpoints, style='Workspace.Card.TFrame')
            cell.grid(row=0, column=index, sticky='ew', padx=(0, 6))
            ttk.Label(cell, text=title, style='Workspace.Caption.TLabel').pack(anchor='w')
            indicator = ttk.Label(cell, style='Workspace.State.TLabel', padding=(6, 2))
            indicator.pack(anchor='w', pady=(2, 0))
            self.checkpoints.append(indicator)
        buttons = toolbar(monitor)
        self.start = ttk.Button(buttons, text='启动全自动管理', style='Workspace.Primary.TButton',
                                command=lambda: app.buttons['start'].invoke())
        self.start.pack(side='left', padx=(0, 6))
        self.stop = ttk.Button(buttons, text='停止管理', command=lambda: app.buttons['stop'].invoke())
        self.stop.pack(side='left')
        access = card(pane, '账户与用量')
        note(access, variable=app.collection_summary_var)
        bar = toolbar(access)
        login = '连接示例控制台' if app.is_demo else '登录 / 重新登录'
        self.home.button(bar, 'login', login, app.login).pack(side='left', padx=(0, 6))
        self.home.button(bar, 'collect', '读取费用', app.collect).pack(side='left')
        interval = card(pane, '巡检间隔')
        app.poll_interval_var = tk.StringVar(interval, str(app.poll_interval_seconds))
        app.poll_feedback_var = tk.StringVar(interval, app.poll_preference_notice or '每轮完成后等待，可设为 1～3600 秒。')
        bar = toolbar(interval)
        app.poll_interval_entry = ttk.Entry(bar, width=8, textvariable=app.poll_interval_var)
        app.poll_interval_entry.pack(side='left')
        app.poll_interval_entry.bind('<Return>', lambda _e: app.apply_poll_interval())
        ttk.Label(bar, text='秒', style='Workspace.Caption.TLabel').pack(side='left', padx=(5, 12))
        self.home.button(bar, 'poll_interval', '保存间隔', app.apply_poll_interval).pack(side='left')
        note(interval, variable=app.poll_feedback_var)
        queue = card(pane, '执行队列')
        note(queue, variable=app.queue_summary_var)
        note(queue, variable=app.forecast_summary_var)

    def _recovery(self, pane):
        app = self.app
        evidence = card(pane, '账本恢复')
        self.recovery_state = tk.StringVar(evidence)
        note(evidence, variable=self.recovery_state)
        bar = toolbar(evidence)
        self.home.button(bar, 'responsibility', '管理准备 / 恢复', app.initialize_responsibility).pack(side='left', padx=(0, 6))
        self.audit_button = self.home.button(bar, 'save_audit', '保存处理记录', app.retry_audit)
        self.account_button = self.home.button(evidence, 'account_ledger', '为当前账户建账本', app.resolve_account_mismatch)

        queue = ttk.Frame(pane, style='Workspace.Card.TFrame', padding=(14, 10))
        queue.pack(fill='both', expand=True)
        self.pending_count = tk.StringVar(queue)
        ttk.Label(queue, textvariable=self.pending_count, style='Workspace.Value.TLabel').pack(anchor='w')
        table = ttk.Frame(queue)
        table.pack(fill='both', expand=True, pady=(8, 4))
        self.pending = ttk.Treeview(table, columns=('name', 'status', 'operation'), show='headings',
                                    selectmode='browse', height=5)
        for column, title, width in [('name', '人员 / Key', 110), ('status', '最近进展', 180), ('operation', '原操作编号', 182)]:
            self.pending.heading(column, text=title)
            self.pending.column(column, width=width, minwidth=55, anchor='w')
        scroll = ttk.Scrollbar(table, orient='vertical', command=self.pending.yview)
        self.pending.configure(yscrollcommand=scroll.set)
        scroll.pack(side='right', fill='y')
        self.pending.pack(fill='both', expand=True)
        self.pending.bind('<<TreeviewSelect>>', self._selection)
        self.empty = ttk.Label(table, style='Workspace.Empty.TLabel')
        self.locate = ttk.Button(queue, text='定位原操作对应的人员', command=self._locate)
        self.locate.pack(anchor='w', pady=(4, 0))

    def _selection(self, _event=None):
        selected = self.pending.selection()
        record = self.records.get(selected[0]) if selected else None
        valid = record and event_operation(record) and record.get('tracking_id')
        self.locate.configure(state='normal' if valid else 'disabled')

    def _locate(self):
        selected = self.pending.selection()
        record = self.records.get(selected[0]) if selected else None
        if record:
            self.app._locate_report_operation(event_operation(record), record.get('tracking_id'))

    def _settings(self, pane):
        app = self.app
        ledger = card(pane, '当前账本')
        note(ledger, variable=app.path_var)
        actions = toolbar(ledger)
        self.home.button(actions, 'folder', '选择数据文件夹', app.choose_folder).pack(side='left', padx=(0, 6))
        self.home.button(actions, 'setup', '新建列表', app.setup).pack(side='left', padx=(0, 6))
        self.home.button(actions, 'date', '统计方式', app.change_statistics_mode).pack(side='left')
        templates = card(pane, '新表默认个人额度')
        inputs = toolbar(templates)
        ttk.Label(inputs, text='斩杀线（元）', style='Workspace.Caption.TLabel').pack(side='left')
        app.kill_line_var = tk.StringVar(inputs, amount_text(app.table_defaults.kill_line))
        ttk.Entry(inputs, width=10, textvariable=app.kill_line_var).pack(side='left', padx=(4, 12))
        app.table_fill_var = tk.StringVar(inputs, '-1（跳过管理）' if app.table_defaults.fill_mode == 'skip' else '斩杀线')
        ttk.Combobox(inputs, textvariable=app.table_fill_var, values=('-1（跳过管理）', '斩杀线'),
                     width=13, state='readonly').pack(side='left')
        self.home.button(templates, 'table_defaults', '保存新表默认', app.apply_table_defaults).pack(anchor='w', pady=(6, 0))
        app.defaults_feedback_var = tk.StringVar(templates, app.table_defaults_notice or '用于新建表格，已有人员沿用原额度。')
        note(templates, variable=app.defaults_feedback_var)
        view = card(pane, '窗口外观')
        app.theme_button = ttk.Button(view, command=app.cycle_theme)
        app.theme_button.pack(anchor='w', pady=(6, 0))
        export = card(pane, '官方账单文件')
        self.home.button(export, 'import', '检查官方导出', app.import_billing).pack(anchor='w', pady=(6, 0))

    def refresh(self):
        app = self.app
        if app.pending_start is not None:
            mode = '正在准备启动'
        elif app.observing:
            mode = '自动巡检中' if app.automatic else '等待读取与核实'
        else:
            mode = '已停止' if app.action_states.get('start') == '已停止' else '未开启'
        self.mode.set(mode)
        self.last_read.set('最近成功读取　' + (str(app.last_fee_read_at) if app.last_fee_read_at else '尚无记录'))
        review = app.fee_review.data
        stages = [(bool(app.session_ready), '已核验', '待登录'),
                  (bool(review and review.fees_current), '已核对', '待读取'),
                  (app.automatic, '运行中', '待开启' if not app.observing else '只读复查')]
        for indicator, (complete, done, pending) in zip(self.checkpoints, stages):
            indicator.configure(text=done if complete else pending,
                                style='Workspace.Active.TLabel' if complete else 'Workspace.State.TLabel')
        for mirror, name in ((self.start, 'start'), (self.stop, 'stop')):
            original = app.buttons[name]
            mirror.configure(text=original.cget('text'), state=original.cget('state'))
        if app.audit_failed:
            state = '有处理证据等待保存。请先保存原记录。'
        elif app.recovery_mode or app.needs_scope_recovery:
            state = '当前账本需要恢复。请沿用原登记与操作编号核验。'
        elif app.config:
            state = '当前账本已打开。待核实操作列在下方。'
        else:
            state = '打开已有账本后可查看待核实的撤销。'
        self.recovery_state.set(state)
        if app.audit_failed:
            self.audit_button.pack(side='left')
        else:
            self.audit_button.pack_forget()
        if app.account_mismatch:
            self.account_button.pack(anchor='w', pady=(6, 0))
        else:
            self.account_button.pack_forget()

        snapshot = app.activity_report.pending_snapshot
        if self.snapshot is snapshot:
            return
        previous = self.pending.selection() if self.snapshot and self.snapshot[0] == snapshot[0] else ()
        self.snapshot = snapshot
        self.records = {str(event['id']): event for event in snapshot[1]}
        self.pending.delete(*self.pending.get_children())
        for key, event in self.records.items():
            self.pending.insert('', 'end', iid=key,
                                values=(event.get('name') or '账本', event_title(event), event_operation(event) or '未知'))
        if previous and previous[0] in self.records:
            self.pending.selection_set(previous[0])
        self.pending_count.set(f'待核实操作　{len(self.records)} 项' if app.config else '待核实操作')
        if self.records:
            self.empty.place_forget()
        else:
            self.empty.configure(text='当前没有待核实记录' if app.config else '打开账本后显示原撤销记录')
            self.empty.place(in_=self.pending, relx=.5, rely=.6, anchor='center')
        self._selection()


def build_operations(home, pages):
    return OperationViews(home, pages)
