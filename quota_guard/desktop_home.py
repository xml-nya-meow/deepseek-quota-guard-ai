"""Desktop workspace layout and presentation of the next available user action."""
import tkinter as tk
from tkinter import ttk

from .fee_review import FeeReviewFrame, amount_text
from .gateway_ui import GatewayPanel
from .whale_art import window_icon
from .quota_observatory import QuotaObservatory
from .coverage_meter import CoverageMeter, RouteIcon
from .workspace_scene import WorkspaceScene
from .window_layout import watch_writes
ROUTES = (
    ("overview", "总览", "总览"),
    ("people", "人员与额度", "人员"),
    ("fees", "费用核对", "费用"),
    ("manage", "自动管理", "巡检"),
    ("recovery", "撤销与恢复", "恢复"),
    ("gateway", "团队网关", "网关"),
    ("activity", "运行日志", "日志"),
    ("settings", "设置", "设置"),
)


def next_step(app):
    """Use existing application facts for guidance. Buttons still invoke the guarded commands."""
    if app.cleanup_failed or app.interrupting:
        return "会话清理", "等待独立浏览器和本地模型完成清理。", "interrupt", "重试清理"
    if app.audit_failed:
        return "保存上次处理记录", "账本里已有原操作。恢复本地保存后可继续核对。", "save_audit", "恢复保存"
    if app.busy or app.pending_start is not None or app.pending_login:
        return "正在处理", "进度与用时显示在窗口底部，处理完成后可继续。", None, ""
    if app.observing and getattr(app, 'awaiting_login', False):
        return "等待核验原账户", app.queue_summary_var.get(), "login", "打开登录窗口"
    if app.observing and not app.automatic:
        return "等待只读复查", app.queue_summary_var.get(), "report_view", "查看处理记录"
    if app.observing:
        return "全自动管理已开启", app.queue_summary_var.get(), "report_view", "查看处理记录"
    if app.account_mismatch:
        return "当前登录账户与账本不同", "重新登录原账户。需要管理另一个账户时，可在工具中为它建立独立账本。", "login", "重新登录"
    if not app.config:
        if app.open_ledger_failed:
            return "打开已有账本", "选择正确的数据文件夹以恢复原有费用和处理记录。", "folder", "选择账本"
        return "建立第一份额度名单", "设置总预算和分配人数，填入要管理的 Key 名称及个人额度。", "setup", "新建列表"
    if app.recovery_mode:
        return "恢复当前人员表", "导入原人员表。已有费用、绑定和待核实操作仍在这个账本中。", "import_people", "恢复人员 Excel"
    if any(row.get("status") in {"recovery_pending", "present_unresolved"} for row in app.rows):
        return "核实上次操作", "从处理记录查看原操作及平台最后一次核实结果。", "report_view", "查看待核实记录"
    if not any(row.get("name") and row.get("amount") is not None and row["amount"] >= 0 for row in app.rows):
        return "填写要管理的 Key", "填平台上的 Key 名称和个人额度。空名称与额度 −1 会跳过；额度 0 可立即触发。", "edit", "填写人员表"
    if (app.browser is None or getattr(app.browser, "closed", False)
            or not app.session_ready and app.action_states.get("login") in {"待核验", "待重新登录"}):
        if app.is_demo:
            return "连接本机模拟控制台", "连接后可读取示例费用，查看各人距离额度还有多少。", "login", "连接示例控制台"
        return "登录平台账户", "在独立浏览器中完成官方登录，再回到这里读取费用。", "login", "打开登录窗口"
    review = app.fee_review.data
    if not review or not review.identity_current:
        return "读取并核对费用", "本次读取会核对账户、Key 绑定和累计费用。完成后自动打开费用核对页。", "collect", "读取示例费用" if app.is_demo else "立即读取费用"
    if not review.fees_current:
        return "本轮费用待补全", "可重新读取费用；已核验绑定的零额度人员仍可在核对页查看。", "collect", "重新读取费用"
    if app.needs_scope_recovery:
        return "准备或恢复管理记录", "费用已经核对。已有记录沿原账本恢复；首次使用可在向导中建立本机管理范围。", "responsibility", "管理准备 / 恢复"
    return "核对后开启管理", "查看已达线和待补全的人员；确认开启后，程序按设置间隔持续读取并处理达线 Key。", "review_view", "查看费用核对"


class DesktopHome:
    def __init__(self, app):
        self.app = app
        app.buttons = {}
        app.path_var = tk.StringVar(value=f"数据文件夹：{app.folder}")
        app.summary_var = tk.StringVar(value="正在查找已有账本")
        app.collection_summary_var = tk.StringVar(value="费用核验：尚未读取。")
        app.queue_summary_var = tk.StringVar(value="候选队列尚未运行。")
        app.forecast_summary_var = tk.StringVar(value="预测记录尚未读取费用。")
        app.status_var = tk.StringVar(value="正在打开工作台")
        app.progress_var = tk.StringVar(value="当前操作：空闲")
        app.audit_var = tk.StringVar()
        app.detail_var = tk.StringVar(value="选中一行可查看完整 Tracking ID 和处理依据。")
        self.status = tk.StringVar(value="管理未开启")
        self.title = tk.StringVar()
        self.hint = tk.StringVar()
        self.roster_summary = tk.StringVar()
        self.primary_key = None

        from .workspace_deck import WorkspaceDeck
        from .workspace_operations import build_operations

        self.mark = window_icon(app.root)
        self.nav_items = {}
        self.compact = False
        self.room_for_meter = False
        self.prefer_compact = None
        self.rail = rail = ttk.Frame(app.root, style="Shell.Rail.TFrame", width=180)
        rail.pack(side="left", fill="y")
        rail.pack_propagate(False)
        brand = ttk.Frame(rail, style="Shell.Rail.TFrame", padding=(8, 10))
        brand.pack(fill="x")
        if self.mark is not None:
            ttk.Label(brand, image=self.mark, style="Shell.Rail.TLabel").pack(side="left", padx=(4, 6))
        self.brand = ttk.Label(brand, text="额度管理", style="Shell.Rail.TLabel", font=("Microsoft YaHei UI", 15, "bold"))
        self.brand.pack(side="left")
        footer = ttk.Frame(app.root, padding=(12, 4))
        footer.pack(side="bottom", fill="x")
        note = ttk.Label(footer, textvariable=app.status_var, justify="left", wraplength=850)
        note.pack(anchor="w")
        self.progress = ttk.Label(footer, textvariable=app.progress_var, style="Muted.TLabel", justify="left")
        self.audit = ttk.Label(footer, textvariable=app.audit_var, style="Warn.TLabel", justify="left")
        footer.bind("<Configure>", lambda e: self._wrap((note, self.progress, self.audit), e.width - 32))
        top = ttk.Frame(app.root, padding=(12, 8))
        top.pack(fill="x")
        self.page_name = tk.StringVar()
        self.collapse = ttk.Button(top, text="‹ 收起", width=6, command=self.toggle_sidebar, style="Shell.Tool.TButton")
        self.collapse.pack(side="left", padx=(0, 12))
        self.caption = ttk.Label(top, textvariable=self.page_name, font=("Microsoft YaHei UI", 16, "bold"))
        self.caption.pack(side="left")
        self.detach = ttk.Button(top, text="独立窗口", style="Shell.Tool.TButton", command=lambda: self.deck.toggle_window())
        self.detach.pack(side="right")
        self.state_badge = ttk.Label(top, textvariable=self.status, style="Workspace.State.TLabel", padding=(6, 3))
        self.state_badge.pack(side="right", padx=7)
        self.stop = self.button(top, "stop", "停止管理", app.stop)
        self.interrupt = self.button(top, "interrupt", "中断当前操作", app.interrupt_operation)

        self.deck = app.review_tabs = WorkspaceDeck(app.root, self._selected_page)
        self.deck.pack(fill="both", expand=True)
        pages = {}
        self.scenes = {}
        for key, title, short in ROUTES:
            if key == "fees":
                factory = lambda owner: FeeReviewFrame(owner, on_start=app._button_command("start", app.start),
                                                      integrated=True)
            elif key == "gateway":
                factory = lambda owner: GatewayPanel(owner, home_folder=app.home_folder)
            else:
                factory = ttk.Frame
            pages[key] = self.deck.add_page(key, title, factory)
            if key != 'overview':
                scene = WorkspaceScene(self.deck.scrollers[key].content, key, self._scene_action)
                scene.pack(fill='x', before=pages[key], pady=(0, 7))
                self.scenes[key] = scene
            row = ttk.Frame(rail, style="Shell.Rail.TFrame")
            row.pack(fill="x", padx=6, pady=1)
            icon = RouteIcon(row, key, self.go)
            icon.pack(side="left", fill="y")
            button = ttk.Button(row, text=title, style="Shell.Nav.TButton", command=lambda k=key: self.go(k))
            button.pack(side="left", fill="x", expand=True)
            self.nav_items[key] = (row, icon, button, title, short)
        self.coverage_meter = CoverageMeter(rail, lambda: self.go('fees'))
        app.overview_tab = pages["overview"]
        app.people_tab = pages["people"]
        app.fee_review = pages["fees"]
        app.reports_tab = pages["activity"]
        self.gateway_tab = pages["gateway"]
        self.gateway_tab.on_health_change = self._update_scenes
        self.tools_tab = pages["settings"]
        app.buttons["start"] = app.fee_review.start_button
        self._build_overview(app.overview_tab)
        self._build_people(app.people_tab)
        self.operation_views = build_operations(self, pages)
        watch_writes(footer, app.audit_var, self._audit_visibility)
        self.go("overview")
        app.root.bind("<Configure>", self._fit_shell, add=True)

    def go(self, key):
        self.deck.show(key)

    def _selected_page(self, key):
        app = self.app
        self.page_name.set('额度观测台' if key == 'overview' else self.deck.titles[key])
        app.main_content = self.deck.scrollers[key]
        self.detach.configure(text="停靠到主窗口" if key in self.deck.detached else "独立窗口")
        for route, (row, icon, button, _, _) in self.nav_items.items():
            chosen = route == key
            row.configure(style="Shell.Selected.TFrame" if chosen else "Shell.Rail.TFrame")
            icon.choose(chosen)
            button.configure(style="Shell.Selected.TButton" if chosen else "Shell.Nav.TButton")
        if key in {"fees", "overview"} and hasattr(app, "desktop"):
            app._refresh_fee_review()
        if key in {"activity", "recovery"} and app.config:
            app.refresh_events()
        self.operation_views.refresh()
        self._update_scenes()

    def _update_scenes(self):
        app = self.app
        visible = self.deck.detached | {self.deck.current}
        review = app.fee_review.data
        rows = [row for row in review.rows if review.managed(row) and row.get('status') not in
                {'retired', 'absent_verified'}] if review else []
        facts = dict(managed=len(rows), bound=sum(bool(r.get('tracking_id')) for r in rows),
                     candidates=sum(review.candidate(r) for r in rows),
                     complete=sum(bool(review.identity_current and review.fees_current and r.get('complete')) for r in rows),
                     pending=len(app.activity_report.pending_snapshot[1]), events=app.activity_report.event_count,
                     fee_events=app.activity_report.fee_event_count,
                     observing=app.observing, automatic=app.automatic, session_ready=app.session_ready,
                     fees_current=bool(review and review.identity_current and review.fees_current),
                     ledger_ready=bool(app.config), gateway_online=self.gateway_tab.online, interval=app.poll_interval_seconds)
        for route in visible:
            if route in self.scenes:
                self.scenes[route].show(facts)
        self.coverage_meter.show((facts['complete'], facts['managed']))

    def _scene_action(self, action):
        route, command = action.split('.')
        app = self.app
        if route == 'people':
            self.people_query.set('')
            self.people_filter.set({'list': '全部人员', 'bound': '受管已绑定', 'unbound': '受管待绑定'}[command])
            return
        if route == 'fees':
            app.fee_review.search.set('')
            app.fee_review.filter.set({'all':'全部', 'incomplete':'费用待补全', 'triggered':'已达线'}[command])
            return
        if route == 'activity' or action == 'recovery.history':
            if route != 'activity':
                self.go('activity')
            app.activity_report.search.set('')
            app.activity_report.view_filter.set({'all':'全部', 'history':'操作与恢复', 'fees':'费用与额度',
                                                 'pending':'待核实'}[command])
            return
        if route == 'gateway':
            gate = self.gateway_tab
            gate.views.select(1 if command == 'upstream' else 0)
            if command != 'upstream':
                (gate.copy if command == 'client' else gate.health).focus_set()
            return
        if action == 'settings.interval':
            self.go('manage')
        destinations = {
            'manage.account': app.buttons['login'], 'manage.fees': app.buttons['collect'],
            'manage.monitor': self.operation_views.start, 'settings.interval': app.poll_interval_entry,
            'settings.data': app.buttons['folder'], 'settings.defaults': app.buttons['table_defaults'],
            'recovery.original': app.buttons['responsibility'], 'recovery.pending': self.operation_views.pending,
        }
        target = destinations.get(action)
        if target is not None:
            scroller = self.deck.scrollers['manage' if action == 'settings.interval' else route]
            target.update_idletasks()
            offset = target.winfo_rooty() - scroller.content.winfo_rooty()
            if offset < scroller.canvas.canvasy(0) or offset+target.winfo_height() > scroller.canvas.canvasy(scroller.canvas.winfo_height()):
                scroller.canvas.yview_moveto(max(0, offset-24) / max(1, scroller.content.winfo_height()))
            target.focus_set()

    def toggle_sidebar(self):
        self.prefer_compact = not self.compact
        self._size_rail(self.prefer_compact)

    def _fit_shell(self, event):
        if event.widget is self.app.root:
            self.room_for_meter = event.height >= self.app.root.winfo_pixels('420p')
            narrow = event.width < self.app.root.winfo_pixels('620p')
            self._size_rail(narrow if self.prefer_compact is None else self.prefer_compact)

    def _size_rail(self, compact):
        if self.room_for_meter and not compact and self.app.config:
            if not self.coverage_meter.winfo_manager():
                self.coverage_meter.pack(side='bottom', fill='x', padx=10, pady=12)
        else:
            self.coverage_meter.pack_forget()
        if compact == self.compact:
            return
        self.compact = compact
        self.rail.configure(width=self.app.root.winfo_pixels('53p' if compact else '127p'))
        if compact:
            self.brand.pack_forget()
        else:
            self.brand.pack(side="left")
        self.collapse.configure(text="› 展开" if compact else "‹ 收起")
        for key, (row, icon, button, title, short) in self.nav_items.items():
            if compact:
                icon.pack_forget()
            elif not icon.winfo_manager():
                icon.pack(side="left", before=button, fill="y")
            button.configure(text=short if compact else title)

    @staticmethod
    def _wrap(labels, width):
        width = max(180, width)
        for label in labels:
            if int(label.cget("wraplength") or 0) != width:
                label.configure(wraplength=width)

    def button(self, parent, key, label, command):
        app = self.app
        button = ttk.Button(parent, text=label, command=app._button_command(key, command))
        app.buttons[key] = button
        return button

    def _build_overview(self, pane):
        self.observatory = QuotaObservatory(pane, self)
        self.observatory.pack(fill='both', expand=True)
        self.primary = self.observatory.primary
        self.demo = self.observatory.demo

    def _build_people(self, pane):
        app = self.app
        roster = self.roster_header = ttk.Frame(pane)
        roster.pack(fill="x", pady=(0, 4))
        ttk.Label(roster, text="人员与额度", font=("Microsoft YaHei UI", 13, "bold")).pack(side="left")
        self.edit = self.button(roster, "edit", "填写两列表格", app.edit_people)
        self.edit.pack(side="right")
        tools = ttk.Frame(pane)
        tools.pack(fill='x', pady=(0, 6))
        for i, (key, name, action) in enumerate((('excel', 'Excel / WPS', app.open_excel),
                    ('import_people', '导入人员', app.import_people), ('template', '保存模板', app.save_template),
                    ('check', '检查人员表', app.check_people))):
            self.button(tools, key, name, action).grid(row=0, column=i, sticky='ew', padx=(0, 3))
        search = ttk.Frame(pane)
        search.pack(fill='x', pady=(0, 5))
        self.people_query = tk.StringVar()
        self.people_filter = tk.StringVar(pane, '全部人员')
        ttk.Combobox(search, state='readonly', width=10, textvariable=self.people_filter,
                     values=('全部人员','受管已绑定','受管待绑定')).pack(side='left', padx=(0, 4))
        ttk.Label(search, text='查找名称或 Tracking ID').pack(side='left', padx=(7, 0))
        ttk.Entry(search, textvariable=self.people_query, width=18).pack(side='left', fill='x', expand=True, padx=6)
        ttk.Button(search, text='清除', command=lambda: self.people_query.set('')).pack(side='right')
        summary = ttk.Label(pane, textvariable=self.roster_summary, style="Muted.TLabel", wraplength=820)
        summary.pack(anchor="w", pady=(0, 7))
        pane.bind("<Configure>", lambda e: self._wrap((summary,), e.width - 30), add=True)
        grid = ttk.Frame(pane)
        grid.pack(fill="both", expand=True)
        grid.columnconfigure(0, weight=1)
        grid.rowconfigure(0, weight=1)
        cols = ("name", "amount", "share", "spent", "status")
        app.tree = ttk.Treeview(grid, columns=cols, show="headings", selectmode="browse", height=6)
        for col, column_label, width in zip(cols, ("Key 名称 / 人员", "个人额度（元）", "公共额度（元）",
                                              "累计费用（元）", "当前状态"), (174, 115, 115, 125, 225)):
            anchor = 'w' if col == 'name' else 'center' if col == 'status' else 'e'
            app.tree.heading(col, text=column_label, anchor=anchor)
            app.tree.column(col, width=width, minwidth=78, anchor=anchor)
        app.tree.grid(row=0, column=0, sticky="nsew")
        vertical = ttk.Scrollbar(grid, orient="vertical", command=app.tree.yview)
        vertical.grid(row=0, column=1, sticky="ns")
        horizontal = ttk.Scrollbar(grid, orient="horizontal", command=app.tree.xview)
        horizontal.grid(row=1, column=0, sticky="ew")
        app.tree.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        app.tree.bind("<<TreeviewSelect>>", app._selection)
        self.empty = ttk.Label(grid, text="尚未添加人员", style="Workspace.Empty.TLabel")
        self.row_bar = ttk.Frame(pane)
        self.row_bar.pack(side="bottom", before=grid, fill="x", pady=(7, 0))
        self.row_menu = ttk.Menubutton(self.row_bar, text="选中 Key 的操作 ▾")
        self.row_menu.pack(side="right")
        menu = tk.Menu(self.row_menu, tearoff=False)
        self.row_menu.configure(menu=menu)
        for key, text, cmd in (("inspect", "检查删除准备（只读）", app.inspect_revoke),
                               ("verify", "核实平台状态", app.verify_revoke),
                               ("revoke", "强制删除选中 Key…", app.revoke_selected_once)):
            button = self.button(self.row_bar, key, text.rstrip("…"), cmd)
            if key == "revoke":
                menu.add_separator()
            menu.add_command(label=text, command=button.invoke)
        def sync_menu():
            for index, key in ((0, "inspect"), (1, "verify"), (3, "revoke")):
                menu.entryconfigure(index, state=app.buttons[key].cget("state"))
        menu.configure(postcommand=sync_menu)
        detail = ttk.Label(self.row_bar, textvariable=app.detail_var, wraplength=640, justify="left")
        detail.pack(side="left", fill="x", expand=True)
        self.row_bar.bind("<Configure>", lambda e: self._wrap((detail,), e.width - self.row_menu.winfo_reqwidth() - 20))
        watch_writes(pane, self.people_query, self.filter_people)
        watch_writes(pane, self.people_filter, self.filter_people)

    def filter_people(self, *_args):
        app = self.app
        review = app.fee_review.data
        query = self.people_query.get().casefold().strip()
        selected_filter = self.people_filter.get()
        ordered = []
        for i, row in enumerate(app.rows):
            iid = str(i)
            exists = app.tree.exists(iid)
            match = not query or any(query in str(row.get(field) or '').casefold() for field in ('name', 'tracking_id'))
            if selected_filter != '全部人员':
                active = bool(row.get('name')) and row.get('amount') is not None and row['amount'] >= 0 and row.get('status') not in {'retired', 'absent_verified'}
                match = match and active and bool(row.get('tracking_id')) == (selected_filter == '受管已绑定')
            if match:
                ordered.append(iid)
            if not match and exists:
                app.tree.delete(iid)
            elif match and not exists:
                amount = '-1（跳过）' if row.get('amount') == -1 else amount_text(row.get('amount'))
                evidence = review.rows[i] if review and i < len(review.rows) else None
                cost, status = (review.expense(evidence), review.state(evidence)) if evidence is not None else ('', '')
                app.tree.insert('', 'end', iid=iid, values=(row.get('name') or '（待填写）', amount,
                    amount_text(row.get('share')), cost, status), tags=(review.tag(evidence),) if evidence is not None else ())
        if tuple(ordered) != app.tree.get_children():
            app.tree.set_children('', *ordered)
        if query or selected_filter != '全部人员':
            self.empty.configure(text='没有匹配的人员')
        else:
            self.empty.configure(text='尚未添加人员')
        if app.tree.get_children():
            self.empty.place_forget()
        else:
            self.empty.place(in_=app.tree, relx=.5, rely=.5, anchor='center')
        app._selection()

    def _build_reports(self, pane):
        from .activity_report import ActivityReportFrame
        app = self.app
        bar = ttk.Frame(pane)
        bar.pack(fill="x", pady=(0, 6))
        self.button(bar, "reports", "刷新汇报", lambda: app.refresh_events(show_status=True)).pack(side="left")
        self.button(bar, "diagnostics", "诊断日志 / 本地 AI 建议", app.open_diagnostics).pack(side="left", padx=6)
        self.button(bar, "logs", "打开日志文件夹", app.open_folder).pack(side="left")
        app.activity_report = ActivityReportFrame(pane, on_locate=app._locate_report_operation)
        app.activity_report.pack(fill="both", expand=True)
        app.report_text = app.activity_report.raw_text

    def _primary(self):
        app = self.app
        if self.primary_key == "review_view":
            app._refresh_fee_review(select=True)
        elif self.primary_key == "report_view":
            app.review_tabs.select(app.reports_tab)
        elif self.primary_key in app.buttons:
            app.buttons[self.primary_key].invoke()

    def _audit_visibility(self, *_args):
        if self.app.audit_var.get():
            self.audit.pack(anchor="w")
        else:
            self.audit.pack_forget()

    def update(self):
        app = self.app
        title, hint, action, label = next_step(app)
        self.title.set(title)
        self.hint.set(hint)
        self.primary_key = action
        mode = "已开启" if app.observing else "未开启"
        if app.is_demo:
            self.status.set(f"本机模拟控制台   ·   管理{mode}")
        else:
            self.status.set(f"全自动管理{mode}")
        self.state_badge.configure(style="Workspace.Active.TLabel" if app.observing else "Workspace.State.TLabel")
        if action:
            if not self.primary.winfo_manager():
                options = {"before": self.demo} if self.app.on_demo is not None else {}
                self.primary.pack(side="left", **options)
            state = app.buttons[action].cget("state") if action in app.buttons else "normal"
            self.primary.configure(text=label, state=state)
        else:
            self.primary.pack_forget()
        for button, show in ((self.stop, app.observing or app.pending_start is not None or app.single_revoke_id is not None),
                             (self.interrupt, app.busy or app.interrupting or app.cleanup_failed)):
            if show and not button.winfo_manager():
                button.pack(side="right", padx=6)
            elif not show:
                button.pack_forget()
        if app.busy or app.interrupting:
            self.progress.pack(anchor="w")
        else:
            self.progress.pack_forget()
        if app.config:
            self.edit.pack(side="right")
        else:
            self.edit.pack_forget()
        if app.config:
            period = "各 Key 创建以来累计" if app.config.fee_basis == "key_lifetime" else f"自 {app.config.start_date} 起累计"
            latest = f"    ·    最近成功读费 {app.last_fee_read_at}（UTC+8）" if app.last_fee_read_at else ""
            recovery = app.recovery_status_text()
            attention = f"\n等待复查：{recovery}" if recovery else ""
            self.roster_summary.set(f"{period}{latest}{attention}")
        else:
            self.roster_summary.set("新建名单后，这里会列出个人额度、公共额度、累计费用和当前状态。")
        if app.tree.get_children():
            self.empty.place_forget()
        else:
            self.empty.place(in_=app.tree, relx=.5, rely=.56, anchor="center")
        self.row_menu.configure(state="normal" if app.tree.selection() else "disabled")
        self.observatory.show(app)
        self._size_rail(self.compact)
        self.operation_views.refresh()
        self._update_scenes()
