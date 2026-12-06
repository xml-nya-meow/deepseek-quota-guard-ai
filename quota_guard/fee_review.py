"""Read-only first review of a ledger's fee and quota evidence."""
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import tkinter as tk
from tkinter import ttk

from .core import eligible_for_automatic_action
from .window_layout import watch_writes


def amount_text(value) -> str:
    """Keep the full supplied precision, including tiny quota crossings."""
    try:
        number = Decimal(str(value))
        return format(number, "f") if number.is_finite() else "未知"
    except (ValueError, InvalidOperation):
        return "未知"


@dataclass(frozen=True)
class FeeReviewData:
    rows: tuple
    total_budget: Decimal
    people_count: int
    share: Decimal
    basis_text: str
    account_text: str
    observed_text: str
    identity_current: bool
    fees_current: bool
    coverage_text: str = ""
    management_running: bool = False

    def candidate(self, row):
        return self.identity_current and eligible_for_automatic_action(row, fees_current=self.fees_current)

    def state(self, row):
        status = row.get("status")
        if status == "unassigned":
            return "待填写姓名 · 不参与管理"
        if status == "skipped":
            return "跳过管理"
        if status in {"retired", "absent_verified"}:
            return "已核实平台列表中无此 Key"
        if status == "present_unresolved":
            return "核实时仍在 · 原操作待核实"
        if status == "recovery_pending":
            if row.get("original_status") == "requested":
                return "许可可能已发出 · 原操作待核实"
            return "原操作待核实"
        if self.candidate(row):
            state = "已达线 · 管理运行中" if self.management_running else "已达线 · 管理未开启"
        elif not row.get("tracking_id"):
            state = "待核对绑定"
        elif not self.identity_current:
            state = "待重新核验"
        elif not self.fees_current or row.get("complete") is not True:
            state = "费用待补全"
        else:
            state = "额度内" if status == "ok" else "待核实"
        if row.get("last_not_submitted"):
            state += " · 上次未提交"
        return state

    def tag(self, row):
        if self.candidate(row):
            return "triggered"
        if row.get("status") in {"skipped", "unassigned", "retired", "absent_verified"}:
            return "skipped"
        return "" if self.state(row) == "额度内" else "unknown"

    def managed(self, row):
        return bool(row.get("name")) and row.get("amount") is not None and row["amount"] >= 0

    def needs_fees(self, row):
        return (self.managed(row) and row.get("status") != "retired"
                and (not self.fees_current or row.get("complete") is not True))

    def counts(self):
        return (sum(self.managed(row) for row in self.rows),
                sum(row.get("status") in {"skipped", "unassigned"} for row in self.rows),
                sum(self.needs_fees(row) for row in self.rows),
                sum(self.candidate(row) for row in self.rows))

    @property
    def budget_text(self):
        return (f"公共人均额度  ¥{amount_text(self.share)}"
                f"  （总预算 ¥{amount_text(self.total_budget)} ÷ {self.people_count} 人，向下取整到元）")

    def expense(self, row):
        if row.get("spent") is None:
            return "未查询" if row.get("status") in {"skipped", "unassigned"} else "未知"
        amount = amount_text(row["spent"])
        historical = self.historical(row)
        if row.get("spent_is_lower_bound"):
            return f"≥ {amount}（历史下界）" if historical else f"≥ {amount}（下界）"
        if historical:
            return f"{amount}（历史）"
        return amount

    def historical(self, row):
        return not self.fees_current or row.get("status") in {"retired", "skipped", "unassigned"}

    def source(self, row):
        if row.get("spent") is None:
            return self.expense(row)
        historical = self.historical(row)
        label = "历史记录" if historical else "本轮账单"
        if row.get("spent_is_lower_bound"):
            return label + " · 已知下界"
        if not historical and row.get("complete") is not True:
            return label + " · 覆盖待补全"
        return label

    def detail(self, row):
        facts = [self.state(row), *(row.get("reasons") or ())]
        if row.get("spent_is_lower_bound"):
            facts.append("表内累计费用是已知下界")
        if row.get("status") in {"recovery_pending", "present_unresolved"}:
            facts.append("原操作编号：" + (row.get("operation_id") or "旧记录未保存"))
            evidence = row.get("original_evidence")
            if isinstance(evidence, dict):
                facts.append(f"原个人额度 ¥{amount_text(evidence.get('amount'))}，"
                             f"原公共额度 ¥{amount_text(evidence.get('share'))}，"
                             f"原已知费用 ¥{amount_text(evidence.get('spent'))}")
            else:
                facts.append("旧记录没有保存完整规则依据")
        if row.get("start_date") and row.get("end_date"):
            facts.append(f"账单查询期间为 {row['start_date']} 至 {row['end_date']}（UTC+8）")
        return "。".join(facts)


class FeeReviewFrame(ttk.Frame):
    """A passive view. All amounts, IDs and evidence originate in the caller."""

    FILTERS = ("全部", "纳入管理", "已达线", "费用待补全", "历史金额", "待核实原操作", "跳过")

    def __init__(self, parent, *, on_start=None, integrated=False):
        super().__init__(parent, padding=(14, 10))
        self.data = None
        self.integrated = integrated
        self.columnconfigure(0, weight=1)
        self.rowconfigure(5, weight=1)
        self.context = tk.StringVar(self)
        self.observation = tk.StringVar(self)
        self.budget = tk.StringVar(self)
        self.coverage = tk.StringVar(self)
        self.search = tk.StringVar(self)
        self.filter = tk.StringVar(self, self.FILTERS[0])
        self.detail = tk.StringVar(self)
        self.target_id = tk.StringVar(self)
        self.shown = tk.StringVar(self)
        self.values = [tk.StringVar(self, "—") for _ in range(4)]
        heading = ttk.Frame(self)
        heading.grid(row=0, column=0, sticky="ew")
        heading.columnconfigure(0, weight=1)
        if integrated:
            summary = ttk.Label(heading, textvariable=self.observation, style="Muted.TLabel", wraplength=480)
            summary.grid(row=0, column=0, sticky="w")
            self.reveal = tk.BooleanVar(self, False)
            self.evidence_toggle = ttk.Checkbutton(heading, text="核对依据", variable=self.reveal,
                                                   command=self._toggle_basis)
            self.evidence_toggle.grid(row=0, column=1, padx=6)
        else:
            ttk.Label(heading, text="费用核对", style="Title.TLabel").grid(row=0, column=0, sticky="w")
        self.start_button = None
        if on_start is not None:
            self.start_button = ttk.Button(heading, text="启动全自动管理", command=on_start,
                                          style="Workspace.Primary.TButton")
            self.start_button.grid(row=0, column=2, sticky="e")
        info = self.basis_panel = ttk.Frame(self)
        info.grid(row=3, column=0, sticky="ew")
        context = ttk.Label(info if integrated else self, textvariable=self.context,
                            style="Muted.TLabel", wraplength=650, justify="left")
        cards = []
        if integrated:
            context.pack(anchor="w", pady=(4, 2))
            info.grid_remove()
        else:
            context.grid(row=1, column=0, sticky="w", pady=(3, 4))
            body = ttk.Frame(self)
            body.grid(row=2, column=0, sticky="ew", pady=(2, 6))
            for index, label in enumerate(("纳入管理", "跳过", "费用待补全", "已达线")):
                body.columnconfigure(index, weight=1, uniform="metric")
                group = ttk.Frame(body, style="Workspace.Card.TFrame", padding=(12, 7))
                group.grid(row=0, column=index, sticky="ew", padx=(0, 4))
                ttk.Label(group, text=label, style="Workspace.Caption.TLabel").pack(anchor="w")
                ttk.Label(group, textvariable=self.values[index], style="Workspace.Value.TLabel").pack(anchor="w")
                cards.append(group)
        budget = ttk.Label(info, textvariable=self.budget, wraplength=650, justify="left")
        budget.pack(anchor="w")
        coverage = ttk.Label(info, textvariable=self.coverage, style="Muted.TLabel", wraplength=850, justify="left")
        coverage.pack(anchor="w")
        tools = ttk.Frame(self)
        tools.grid(row=4, column=0, sticky="ew", pady=(8, 5))
        tools.columnconfigure(2, weight=1)
        ttk.Combobox(tools, textvariable=self.filter, values=self.FILTERS, state="readonly",
                     width=13).grid(row=0, column=0, sticky="w", padx=(0, 8))
        ttk.Label(tools, text="名称 / Tracking ID").grid(row=0, column=1, sticky="w")
        ttk.Entry(tools, textvariable=self.search, width=12).grid(row=0, column=2, sticky="ew", padx=(5, 8))
        ttk.Label(tools, textvariable=self.shown, style="Muted.TLabel").grid(row=0, column=3)
        table = ttk.Frame(self)
        table.grid(row=5, column=0, sticky="nsew")
        table.columnconfigure(0, weight=1)
        table.rowconfigure(0, weight=1)
        columns = ("name", "spent", "personal", "public", "state", "source")
        self.tree = ttk.Treeview(table, columns=columns, show="headings", selectmode="browse", height=7)
        for col, title, width in zip(columns, ("Key 名称", "累计费用（元）", "个人额度", "公共额度", "核对结果", "金额来源"),
                                     (150, 145, 90, 90, 185, 145)):
            self.tree.heading(col, text=title)
            self.tree.column(col, width=width, minwidth=75, anchor="w" if col in {"name", "state", "source"} else "e")
        self.tree.grid(row=0, column=0, sticky="nsew")
        vertical = ttk.Scrollbar(table, orient="vertical", command=self.tree.yview)
        horizontal = ttk.Scrollbar(table, orient="horizontal", command=self.tree.xview)
        vertical.grid(row=0, column=1, sticky="ns")
        horizontal.grid(row=1, column=0, sticky="ew")
        self.tree.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        self.tree.bind("<<TreeviewSelect>>", self._select)
        evidence = ttk.LabelFrame(self, text="选中 Key 的核对依据", padding=(8, 5))
        evidence.grid(row=6, column=0, sticky="ew", pady=(8, 0))
        evidence.columnconfigure(1, weight=1)
        detail = ttk.Label(evidence, textvariable=self.detail, wraplength=650, justify="left")
        detail.grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 4))
        ttk.Label(evidence, text="Tracking ID", style="Muted.TLabel").grid(row=1, column=0, sticky="w")
        ttk.Entry(evidence, textvariable=self.target_id, state="readonly").grid(row=1, column=1, sticky="ew", padx=(8, 0))
        self._card_columns = 4

        def wrap(event):
            width = max(180, event.width - 32)
            if integrated:
                controls = self.evidence_toggle.winfo_reqwidth() + 16
                if self.start_button is not None:
                    controls += self.start_button.winfo_reqwidth()
                remaining = max(100, width - controls)
                if int(summary.cget("wraplength")) != remaining:
                    summary.configure(wraplength=remaining)
            cols = 2 if width < self.winfo_pixels("350p") else 4
            if cols != self._card_columns:
                self._card_columns = cols
                for index, card in enumerate(cards):
                    card.grid_configure(row=index // cols, column=(index % cols) * (4 // cols),
                                        columnspan=4 // cols, pady=2)
            for label in (context, budget, coverage, detail):
                if int(label.cget("wraplength")) != width:
                    label.configure(wraplength=width)
        self.bind("<Configure>", wrap)
        watch_writes(self, self.search, self._render_rows)
        watch_writes(self, self.filter, self._render_rows)
        self.clear()

    def _toggle_basis(self):
        if self.reveal.get():
            self.basis_panel.grid()
        else:
            self.basis_panel.grid_remove()

    def clear(self):
        self.data = None
        self.context.set("新建或打开账本，登录后读取费用。")
        self.observation.set(self.context.get())
        self.budget.set("")
        self.coverage.set("")
        for variable in self.values:
            variable.set("—")
        self._render_rows()

    def show(self, data: FeeReviewData):
        if self.data == data:
            return
        previous_id = self._selected_id()
        self.data = data
        basis = f"{data.account_text}   ·   {data.basis_text}"
        self.context.set(basis if self.integrated else f"{basis}\n{data.observed_text}")
        observation = [data.observed_text] if data.observed_text else []
        if not data.identity_current:
            observation.append("身份待核验")
        elif not data.fees_current:
            observation.append("费用待更新")
        self.observation.set(" · ".join(observation))
        self.budget.set(data.budget_text + "。达到个人或公共额度时，开启全自动管理会复核并永久撤销对应 Key。")
        coverage = data.coverage_text
        if any(data.needs_fees(row) and data.candidate(row) for row in data.rows):
            coverage += " 零额度且身份已核验的行可以同时计入待补全和达线待处理。"
        self.coverage.set(coverage.strip())
        for variable, count in zip(self.values, data.counts()):
            variable.set(str(count))
        self._render_rows(previous_id=previous_id)

    def _render_rows(self, *_event, previous_id=None):
        previous_id = self._selected_id() if previous_id is None else previous_id
        view = self.tree.yview()
        self.tree.delete(*self.tree.get_children())
        self.target_id.set("")
        self.detail.set("选中一行可核对完整标识、达线依据和费用覆盖。")
        if self.data is None:
            self.shown.set("")
            return
        query = self.search.get().strip().casefold()
        selected_filter = self.filter.get()
        count = 0
        for index, row in enumerate(self.data.rows):
            name, key = row.get("name") or "", row.get("tracking_id") or ""
            if query and query not in name.casefold() and query not in key.casefold():
                continue
            state = self.data.state(row)
            if ((selected_filter == "纳入管理" and not self.data.managed(row))
                    or (selected_filter == "历史金额" and (row.get("spent") is None or not self.data.historical(row)))
                    or (selected_filter == "已达线" and not self.data.candidate(row))
                    or (selected_filter == "费用待补全" and not self.data.needs_fees(row))
                    or (selected_filter == "跳过" and row.get("status") not in {"skipped", "unassigned"})
                    or (selected_filter == "待核实原操作" and row.get("status") not in {"recovery_pending", "present_unresolved"})):
                continue
            self.tree.insert("", "end", iid=str(index), values=(name or "（待填写）", self.data.expense(row) + " ",
                amount_text(row.get("amount")) + " ", amount_text(row.get("share")) + " ", state,
                self.data.source(row)), tags=(self.data.tag(row),))
            count += 1
            if previous_id and key == previous_id:
                self.tree.selection_set(str(index))
        if view:
            self.tree.yview_moveto(view[0])
        self._select()
        shown = f"显示 {count} / {len(self.data.rows)} 行"
        if self.integrated and self.values[1].get() != "0":
            shown += f" · 跳过 {self.values[1].get()}"
        self.shown.set(shown)

    def _selected_id(self):
        selection = self.tree.selection()
        if self.data is None or not selection:
            return ""
        return self.data.rows[int(selection[0])].get("tracking_id") or ""

    def _select(self, _event=None):
        selection = self.tree.selection()
        if self.data is None or not selection:
            self.target_id.set("")
            self.detail.set("选中一行可核对完整标识、达线依据和费用覆盖。")
            return
        row = self.data.rows[int(selection[0])]
        self.target_id.set(row.get("tracking_id") or "")
        self.detail.set(f"{row.get('name') or '待填写行'}　{self.data.detail(row)}")
