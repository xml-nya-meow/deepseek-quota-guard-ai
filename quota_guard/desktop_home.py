"""Desktop workspace layout and presentation of the next available user action."""
import tkinter as tk
from tkinter import ttk

from .fee_review import FeeReviewFrame, amount_text
from .gateway_ui import GatewayPanel
from .whale_art import WhaleArtwork, window_icon
from .window_layout import watch_writes
ROUTES = (
    ("overview", "总览", "总览", "\ue80f"),
    ("people", "人员与额度", "人员", "\ue716"),
    ("fees", "费用核对", "费用", "\ue8c7"),
    ("manage", "自动管理", "巡检", "\ue9d9"),
    ("recovery", "撤销与恢复", "恢复", "\ue81c"),
    ("gateway", "团队网关", "网关", "\ue968"),
    ("activity", "运行日志", "日志", "\ue8fd"),
    ("settings", "设置", "设置", "\ue713"),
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
        self.prefer_compact = None
        self.rail = rail = ttk.Frame(app.root, style="Shell.Rail.TFrame", width=180)
        rail.pack(side="left", fill="y")
        rail.pack_propagate(False)
        brand = ttk.Frame(rail, style="Shell.Rail.TFrame", padding=(8, 14))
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
        self.collapse = ttk.Button(top, text="收起导航", command=self.toggle_sidebar, style="Shell.Tool.TButton")
        self.collapse.pack(side="left")
        self.caption = ttk.Label(top, textvariable=self.page_name, font=("Microsoft YaHei UI", 12, "bold"))
        self.caption.pack(side="left", padx=10)
        self.detach = ttk.Button(top, text="独立窗口", style="Shell.Tool.TButton", command=lambda: self.deck.toggle_window())
        self.detach.pack(side="right")
        self.state_badge = ttk.Label(top, textvariable=self.status, style="Workspace.State.TLabel", padding=(6, 3))
        self.state_badge.pack(side="right", padx=7)
        self.stop = self.button(top, "stop", "停止管理", app.stop)
        self.interrupt = self.button(top, "interrupt", "中断当前操作", app.interrupt_operation)

        self.deck = app.review_tabs = WorkspaceDeck(app.root, self._selected_page)
        self.deck.pack(fill="both", expand=True)
        pages = {}
        for key, title, short, glyph in ROUTES:
            if key == "fees":
                factory = lambda owner: FeeReviewFrame(owner, on_start=app._button_command("start", app.start))
            elif key == "gateway":
                factory = lambda owner: GatewayPanel(owner, home_folder=app.home_folder)
            else:
                factory = ttk.Frame
            pages[key] = self.deck.add_page(key, title, factory)
            row = ttk.Frame(rail, style="Shell.Rail.TFrame")
            row.pack(fill="x", padx=6, pady=1)
            icon = ttk.Label(row, text=glyph, style="Shell.Icon.TLabel", font=("Segoe MDL2 Assets", 13))
            icon.pack(side="left", fill="y", ipadx=5)
            button = ttk.Button(row, text=title, style="Shell.Nav.TButton", command=lambda k=key: self.go(k))
            button.pack(side="left", fill="x", expand=True)
            icon.bind("<Button-1>", lambda e, k=key: self.go(k))
            self.nav_items[key] = (row, icon, button, title, short)
        app.overview_tab = pages["overview"]
        app.people_tab = pages["people"]
        app.fee_review = pages["fees"]
        app.reports_tab = pages["activity"]
        self.gateway_tab = pages["gateway"]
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
        self.page_name.set(self.deck.titles[key])
        app.main_content = self.deck.scrollers[key]
        self.detach.configure(text="停靠到主窗口" if key in self.deck.detached else "独立窗口")
        for route, (row, icon, button, _, _) in self.nav_items.items():
            chosen = route == key
            row.configure(style="Shell.Selected.TFrame" if chosen else "Shell.Rail.TFrame")
            icon.configure(style="Shell.ChosenIcon.TLabel" if chosen else "Shell.Icon.TLabel")
            button.configure(style="Shell.Selected.TButton" if chosen else "Shell.Nav.TButton")
        if key in {"fees", "overview"} and hasattr(app, "desktop"):
            app._refresh_fee_review()
        if key in {"activity", "recovery"} and app.config:
            app.refresh_events()
        self.operation_views.refresh()

    def toggle_sidebar(self):
        self.prefer_compact = not self.compact
        self._size_rail(self.prefer_compact)

    def _fit_shell(self, event):
        if event.widget is self.app.root:
            narrow = event.width < self.app.root.winfo_pixels('620p')
            self._size_rail(narrow if self.prefer_compact is None else self.prefer_compact)

    def _size_rail(self, compact):
        if compact == self.compact:
            return
        self.compact = compact
        self.rail.configure(width=self.app.root.winfo_pixels('53p' if compact else '127p'))
        if compact:
            self.brand.pack_forget()
        else:
            self.brand.pack(side="left")
        self.collapse.configure(text="展开导航" if compact else "收起导航")
        for key, (row, icon, button, title, short) in self.nav_items.items():
            if compact:
                icon.pack_forget()
            elif not icon.winfo_manager():
                icon.pack(side="left", before=button, fill="y", ipadx=5)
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
        app = self.app
        hero = ttk.Frame(pane, style="Workspace.Hero.TFrame")
        hero.pack(fill="x", pady=(0, 12))
        hero.columnconfigure(0, weight=3, uniform="hero")
        hero.columnconfigure(1, weight=2, uniform="hero")
        self.artwork = WhaleArtwork(hero)
        self.artwork.grid(row=0, column=1, sticky="nsew")
        copy = ttk.Frame(hero, style="Workspace.Hero.TFrame", padding=(18, 14))
        copy.grid(row=0, column=0, sticky="nsew")
        self.stage = tk.StringVar(value="首次使用")
        ttk.Label(copy, textvariable=self.stage, style="Workspace.Stage.TLabel", font=("Microsoft YaHei UI", 9, "bold")).pack(anchor="w")
        heading = ttk.Label(copy, textvariable=self.title, style="Workspace.Heading.TLabel", wraplength=440,
                            font=("Microsoft YaHei UI", 19, "bold"))
        heading.pack(anchor="w", pady=(3, 2))
        hint = ttk.Label(copy, textvariable=self.hint, style="Workspace.Hint.TLabel", wraplength=440, justify="left")
        hint.pack(anchor="w")
        copy.bind("<Configure>", lambda e: self._wrap((heading, hint), e.width - 42))
        self.action_bar = ttk.Frame(copy, style="Workspace.Hero.TFrame")
        self.action_bar.pack(fill="x", pady=(10, 0))
        self.primary = ttk.Button(self.action_bar, style="Workspace.Primary.TButton", command=self._primary)
        self.primary.pack(side="left")
        if app.on_demo is not None:
            self.demo = ttk.Button(self.action_bar, text="体验示例账本", style="Workspace.Ghost.TButton", command=app.on_demo)
            self.demo.pack(side="left", padx=(8, 0))
        def size_banner(event):
            # Leave enough width for both native focusable actions at larger
            # Windows text scales. Very small windows keep the full workflow.
            text_width = self.action_bar.winfo_reqwidth() + 42
            show_art = event.width * .60 >= text_width
            if show_art and not self.artwork.winfo_manager():
                copy.grid_configure(columnspan=1)
                self.artwork.grid()
            elif not show_art and self.artwork.winfo_manager():
                self.artwork.grid_remove()
                copy.grid_configure(columnspan=2)
        hero.bind("<Configure>", size_banner)

        self.metrics = ttk.Frame(pane)
        self.metric_values = []
        for col, (label, target) in enumerate((("本期总预算", "settings"), ("公共人均额度", "fees"), ("纳入管理", "people"))):
            self.metrics.columnconfigure(col, weight=1, uniform="metric")
            card = ttk.Frame(self.metrics, style="Workspace.Card.TFrame", padding=(12, 6))
            card.grid(row=0, column=col, sticky="nsew", padx=(0 if col == 0 else 3, 0 if col == 2 else 3))
            ttk.Button(card, text=label + "  ›", style="Workspace.Metric.TButton", command=lambda t=target: self.go(t)).pack(anchor="w")
            value = tk.StringVar()
            self.metric_values.append(value)
            number = ttk.Label(card, textvariable=value, style="Workspace.Value.TLabel", wraplength=200,
                               font=("Microsoft YaHei UI", 18, "bold"))
            number.pack(anchor="w")
            card.bind("<Configure>", lambda e, field=number: field.configure(wraplength=max(40, e.width - 28)))

        self.overview_body = ttk.Frame(pane)
        self.overview_body.pack(fill='x')
        panel = ttk.Frame(self.overview_body, padding=(15, 10), style='Workspace.Card.TFrame')
        panel.pack(fill='x')
        self.health = tk.StringVar()
        self.health_note = tk.StringVar()
        bar = ttk.Frame(panel, style='Workspace.Card.TFrame')
        bar.pack(fill='x')
        ttk.Label(bar, text='额度分布', style='Workspace.Value.TLabel', font=('Microsoft YaHei UI', 14, 'bold')).pack(side='left')
        ttk.Button(bar, text='查看费用核对  ›', style='Workspace.Metric.TButton',
                   command=lambda: self.go('fees')).pack(side='right')
        self.bands = tk.Canvas(panel, height=8, highlightthickness=0, borderwidth=0, background='#35566a')
        self.bands.pack(fill='x', pady=(12, 7))
        self.band_counts = ()
        self.bands.bind('<Configure>', self._draw_bands)
        ttk.Label(panel, textvariable=self.health, style='Workspace.Caption.TLabel', wraplength=420).pack(anchor='w')
        headings = ttk.Frame(pane)
        headings.pack(fill='x', pady=(14, 2))
        ttk.Label(headings, text='巡检与待办', font=('Microsoft YaHei UI', 14, 'bold')).pack(side='left')
        ttk.Button(headings, text='查看运行日志  ›', style='Shell.Tool.TButton',
                   command=lambda: self.go('activity')).pack(side='right')
        tasks = ttk.Frame(pane, style='Workspace.Card.TFrame', padding=(15, 10))
        tasks.pack(fill='x')
        ttk.Label(tasks, textvariable=self.health_note, style='Workspace.Caption.TLabel', wraplength=430).pack(anchor='w')
        actions = ttk.Frame(tasks, style='Workspace.Card.TFrame')
        actions.pack(fill='x', pady=(7, 0))
        for name, key in (('管理巡检', 'manage'), ('核实撤销', 'recovery'), ('团队网关', 'gateway')):
            ttk.Button(actions, text=name, command=lambda k=key: self.go(k)).pack(side='left', padx=(0, 6))
        self.attention = ttk.Frame(pane, padding=(15, 8), style='Workspace.Card.TFrame')
        self.attention.columnconfigure(1, weight=1)
        ttk.Label(self.attention, text='需要核对的人员', style='Workspace.Value.TLabel',
                  font=('Microsoft YaHei UI', 12, 'bold')).grid(row=0, column=0, columnspan=2, sticky='w')
        self.attention_rows = []
        for idx in range(3):
            target = ttk.Button(self.attention, style='Workspace.Metric.TButton',
                                command=lambda n=idx: self._locate_attention(n))
            state = ttk.Label(self.attention, style='Workspace.Caption.TLabel')
            self.attention_rows.append((target, state))
        self.attention_targets = []

    def _locate_attention(self, index):
        if index >= len(self.attention_targets):
            return
        name, tracking = self.attention_targets[index]
        self.go('people')
        self.people_query.set(tracking or name)
        matches = [i for i, row in enumerate(self.app.rows)
                   if row.get('name') == name and row.get('tracking_id') == tracking]
        if len(matches) == 1:
            iid = str(matches[0])
            self.app.tree.selection_set(iid)
            self.app.tree.see(iid)
            self.app._selection()

    def _draw_bands(self, _event=None):
        self.bands.delete('band')
        total = sum(self.band_counts)
        if not total:
            return
        end = 0
        width = self.bands.winfo_width()
        for count, color in zip(self.band_counts, ('#46b6b0', '#ed9b66', '#889ab8')):
            left = end
            end += count
            if count:
                self.bands.create_rectangle(round(width * left / total), 0, round(width * end / total),
                                            self.bands.winfo_height(), fill=color, width=0, tags='band')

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
        ttk.Label(search, text='查找名称或 Tracking ID').pack(side='left')
        self.people_query = tk.StringVar()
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
            app.tree.heading(col, text=column_label)
            app.tree.column(col, width=width, minwidth=78, anchor="w" if col in {"name", "status"} else "e")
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

    def filter_people(self, *_args):
        app = self.app
        review = app.fee_review.data
        query = self.people_query.get().casefold().strip()
        ordered = []
        for i, row in enumerate(app.rows):
            iid = str(i)
            exists = app.tree.exists(iid)
            match = not query or any(query in str(row.get(field) or '').casefold() for field in ('name', 'tracking_id'))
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
        if self.people_query.get():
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
        self.stage.set("运行状态" if app.busy or app.observing or app.interrupting else "接下来")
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
            count = sum(bool(r.get("name")) and r.get("amount") is not None and r["amount"] >= 0 for r in app.rows)
            period = "各 Key 创建以来累计" if app.config.fee_basis == "key_lifetime" else f"自 {app.config.start_date} 起累计"
            latest = f"    ·    最近成功读费 {app.last_fee_read_at}（UTC+8）" if app.last_fee_read_at else ""
            recovery = app.recovery_status_text()
            attention = f"\n等待复查：{recovery}" if recovery else ""
            for value, text in zip(self.metric_values, (f"¥{amount_text(app.config.total_budget)}",
                                  f"¥{amount_text(app.config.share)}", f"{count} 人")):
                value.set(text)
            if not self.metrics.winfo_manager():
                self.metrics.pack(fill="x", before=self.overview_body, pady=(0, 10))
            self.roster_summary.set(f"{period}{latest}{attention}")
        else:
            self.metrics.pack_forget()
            self.roster_summary.set("新建名单后，这里会列出个人额度、公共额度、累计费用和当前状态。")
        if app.tree.get_children():
            self.empty.place_forget()
        else:
            self.empty.place(in_=app.tree, relx=.5, rely=.56, anchor="center")
        self.row_menu.configure(state="normal" if app.tree.selection() else "disabled")
        review = app.fee_review.data
        counts = [0, 0, 0]
        attention = []
        if review:
            for row in review.rows:
                if review.managed(row) and row.get('status') not in {'retired', 'absent_verified'}:
                    state = review.state(row)
                    band = 1 if review.candidate(row) else 0 if state == '额度内' else 2
                    counts[band] += 1
                    if band and len(attention) < len(self.attention_rows):
                        attention.append((row, state))
        self.attention_targets = [(row['name'], row.get('tracking_id')) for row, _ in attention]
        for i, (target, label) in enumerate(self.attention_rows):
            if i < len(attention):
                row, state = attention[i]
                name = row['name']
                target.configure(text=(name if len(name) <= 20 else name[:19] + '…') + '  ›')
                target.grid(row=i+1, column=0, sticky='w', pady=2, padx=(0, 12))
                label.configure(text=state)
                label.grid(row=i+1, column=1, sticky='e')
            else:
                target.grid_remove()
                label.grid_remove()
        if attention and not self.attention.winfo_manager():
            self.attention.pack(fill='x', pady=(8, 0))
        elif not attention:
            self.attention.pack_forget()
        self.band_counts = tuple(counts)
        self.health.set(f'额度内 {counts[0]}　·　已达线 {counts[1]}　·　待核对 {counts[2]}' if sum(counts) else '尚无可统计的人员')
        pending = sum(r.get('status') in {'recovery_pending', 'present_unresolved'} for r in app.rows)
        self.health_note.set(f'待核实撤销 {pending} 项　·　' + (f'最近成功读费 {app.last_fee_read_at}（UTC+8）' if app.last_fee_read_at else '尚无成功读取记录'))
        self._draw_bands()
        self.operation_views.refresh()
