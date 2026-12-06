"""Team gateway controls. No network work is scheduled when the tab opens."""
import os
from pathlib import Path
from queue import Empty, Queue
from threading import Thread
import tkinter as tk
from tkinter import filedialog, ttk
import webbrowser

from .gateway import GatewayConfig, UPSTREAM_URL, check_health, export_deployment, web_address
from .window_layout import watch_writes


class GatewayPanel(ttk.Frame):
    def __init__(self, parent, *, home_folder):
        super().__init__(parent, padding=(18, 14))
        self.home = Path(home_folder)
        self._timer = None
        self.online = None
        self.on_health_change = None
        self.columnconfigure(0, weight=1)
        try:
            config = GatewayConfig.load(self.home)
            notice = '连接状态尚未检查。'
        except (ValueError, OSError):
            config = GatewayConfig()
            notice = '已保存的地址无法读取。当前显示本机默认值，请核对后重新保存。'
        self.proxy = tk.StringVar(self, config.proxy)
        self.admin = tk.StringVar(self, config.admin)
        self.status = tk.StringVar(self, notice)
        self._result = Queue()
        self.views = ttk.Notebook(self)
        self.views.grid(row=0, column=0, sticky='nsew')
        self.rowconfigure(0, weight=1)
        connect = ttk.Frame(self.views, padding=(14, 12))
        deploy = ttk.Frame(self.views, padding=(14, 12))
        self.views.add(connect, text='连接已有网关')
        self.views.add(deploy, text='本机部署')
        for panel in (connect, deploy):
            panel.columnconfigure(0, weight=1)

        intro = ttk.Label(connect, text='已有网关的成员、虚拟 Key 和余额由管理面板维护。'
                          '平台 Key 的到线撤销在“自动管理”中设置。', style='Muted.TLabel', justify='left')
        intro.grid(row=0, sticky='ew', pady=(0, 12))
        endpoints = ttk.Frame(connect)
        endpoints.grid(row=1, sticky='ew')
        endpoints.columnconfigure(1, weight=1)
        for row, (label, variable) in enumerate((('业务 API 地址', self.proxy), ('管理面板地址', self.admin))):
            ttk.Label(endpoints, text=label).grid(row=row, column=0, sticky='w', padx=(0, 14), pady=3)
            ttk.Entry(endpoints, textvariable=variable, width=24).grid(row=row, column=1, sticky='ew', pady=3)
        actions = ttk.Frame(connect)
        actions.grid(row=2, pady=(12, 4), sticky='ew')
        self.open = ttk.Button(actions, text='打开管理面板', style='Workspace.Primary.TButton', command=self.open_admin)
        self.open.grid(row=0, column=0, padx=(0, 6), pady=3, sticky='w')
        self.health = ttk.Button(actions, text='检查连接', command=self.probe)
        self.health.grid(row=0, column=1, padx=4, pady=3, sticky='w')
        self.copy = ttk.Button(actions, text='复制 API 地址', command=self.copy_api)
        self.copy.grid(row=1, column=0, padx=(0, 6), pady=3, sticky='w')
        self.save = ttk.Button(actions, text='保存地址', command=self.save_config)
        self.save.grid(row=1, column=1, padx=4, pady=3, sticky='w')
        self.result_label = ttk.Label(connect, textvariable=self.status, justify='left')
        self.result_label.grid(row=3, sticky='ew', pady=(6, 0))

        ttk.Label(deploy, text='TesterNaN / deepseek-gateway', style='Title.TLabel').grid(row=0, sticky='w')
        setup = ttk.Label(deploy, text='随包附带固定版本的 MIT 源码。准备 Windows Python 3.12，'
                          '导出后双击“启动本机网关.cmd”。首次运行会从 PyPI 下载依赖到导出的目录。',
                          justify='left', style='Muted.TLabel')
        setup.grid(row=1, sticky='ew', pady=(4, 12))
        deploy_actions = ttk.Frame(deploy)
        deploy_actions.grid(row=2, sticky='w')
        ttk.Button(deploy_actions, text='导出本机部署套件', style='Workspace.Primary.TButton',
                   command=self.export).pack(side='left')
        ttk.Button(deploy_actions, text='查看上游项目', command=lambda: self._browse(UPSTREAM_URL)).pack(side='left', padx=6)
        self.deployment_status = tk.StringVar(self, '启动后可切到“连接已有网关”，用本机默认地址打开面板。')
        self.deploy_label = ttk.Label(deploy, textvariable=self.deployment_status, justify='left')
        self.deploy_label.grid(row=3, sticky='ew', pady=(8, 0))

        def fit(event):
            for label in (intro, setup, self.result_label, self.deploy_label):
                label.configure(wraplength=max(120, event.width - 80))
        self.bind('<Configure>', fit, add='+')
        self.bind('<Destroy>', self._destroy, add='+')
        watch_writes(self, self.proxy, self._edited)

    def _edited(self, *_):
        self.online = None
        if self.on_health_change:
            self.on_health_change()
        self.status.set('业务地址已编辑，请重新检查连接。')

    def _destroy(self, event):
        if event.widget == self and self._timer is not None:
            self.after_cancel(self._timer)
            self._timer = None

    def _browse(self, address):
        try:
            if not webbrowser.open_new_tab(address):
                self.status.set('系统浏览器未能打开页面。请复制地址到浏览器。')
        except (OSError, webbrowser.Error):
            self.status.set('系统浏览器未能打开页面。请复制地址到浏览器。')

    def open_admin(self):
        try:
            self._browse(web_address(self.admin.get()))
        except ValueError as exc:
            self.status.set(str(exc))

    def copy_api(self):
        try:
            address = web_address(self.proxy.get())
            self.clipboard_clear()
            self.clipboard_append(address)
            self.status.set('已复制业务 API 地址。客户端使用网关签发的虚拟 Key。')
        except ValueError as exc:
            self.status.set(str(exc))
        except tk.TclError:
            self.status.set('剪贴板暂不可用。可从输入框复制业务地址。')

    def save_config(self):
        try:
            config = GatewayConfig(self.proxy.get(), self.admin.get())
            config.save(self.home)
            self.proxy.set(config.proxy)
            self.admin.set(config.admin)
            self.status.set('已保存业务地址和管理面板地址。')
        except ValueError as exc:
            self.status.set(str(exc))
        except OSError:
            self.status.set('地址未保存。请检查当前用户数据目录是否可写。')

    def probe(self):
        if self._timer is not None:
            return
        try:
            address = web_address(self.proxy.get())
        except ValueError as exc:
            self.status.set(str(exc))
            return
        self.health.state(['disabled'])
        self.status.set('正在检查业务端口…')
        results = self._result

        def work():
            # Communicate via the queue only. The tab may have been closed.
            try:
                success, message = check_health(address)
            except Exception:
                success = False
                message = '健康检查未完成，请核对业务地址后重试。'
            results.put((success, message))

        def collect():
            self._timer = None
            try:
                success, message = results.get_nowait()
            except Empty:
                self._timer = self.after(100, collect)
                return
            self.health.state(['!disabled'])
            if self.proxy.get().strip().rstrip('/') == address:
                self.online = success
                if self.on_health_change:
                    self.on_health_change()
                self.status.set(message)
        Thread(target=work, name='gateway-health', daemon=True).start()
        self._timer = self.after(100, collect)

    def export(self):
        parent = filedialog.askdirectory(parent=self, title='选择用于存放独立网关套件的文件夹')
        if not parent:
            return
        try:
            folder = export_deployment(Path(parent))
        except FileExistsError:
            self.deployment_status.set('所选位置已有同名网关，原目录已保留。可以换个位置导出。')
            return
        except (OSError, ValueError):
            self.deployment_status.set('导出失败。请检查安装文件完整性和目标目录写入权限。')
            return
        self.deployment_status.set('已导出到 ' + str(folder) + '。双击目录内的“启动本机网关.cmd”即可准备运行。')
        if os.name == 'nt':
            try:
                os.startfile(folder)
            except OSError:
                pass
