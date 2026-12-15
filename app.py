from __future__ import annotations

import json
import os
from pathlib import Path
import queue
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from delete_watch import (
    DeleteEvent, EventStore, MAX_WATCHED_DIRECTORIES, TTL_SECONDS, WatchManager,
)

APP_NAME = '短时删除记录'
POLL_MS = 500

def config_path() -> Path:
    base = os.environ.get('APPDATA') or str(Path.home() / 'AppData' / 'Roaming')
    return Path(base) / 'ShortDeleteHistory' / 'settings.json'

def load_settings() -> dict:
    try:
        data = json.loads(config_path().read_text(encoding='utf-8'))
        if not isinstance(data, dict):
            return {'directories': [], 'autostart': True}
        dirs = data.get('directories', [])
        if not isinstance(dirs, list):
            dirs = []
        dirs = [p for p in dirs if isinstance(p, str)][:MAX_WATCHED_DIRECTORIES]
        return {'directories': dirs, 'autostart': bool(data.get('autostart', True))}
    except (OSError, ValueError, TypeError):
        return {'directories': [], 'autostart': True}

def save_settings(settings: dict) -> None:
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(settings, ensure_ascii=False, indent=2), encoding='utf-8')
    os.replace(temp, path)

def pythonw_path() -> str:
    candidate = Path(sys.executable).with_name('pythonw.exe')
    return str(candidate if candidate.exists() else Path(sys.executable))

def run_command(script: str, interpreter: str) -> str:
    import subprocess
    return subprocess.list2cmdline([interpreter, script])

def set_autostart(enabled: bool, *, registry=None, script: str | None = None, interpreter: str | None = None) -> None:
    if os.name != 'nt' and registry is None:
        raise OSError('Windows is required')
    if registry is None:
        import winreg as registry
    key_path = r'Software\Microsoft\Windows\CurrentVersion\Run'
    with registry.CreateKeyEx(registry.HKEY_CURRENT_USER, key_path, 0, registry.KEY_SET_VALUE) as key:
        if enabled:
            script_path = str(Path(script or __file__).resolve())
            registry.SetValueEx(key, 'ShortDeleteHistory', 0, registry.REG_SZ,
                                run_command(script_path, interpreter or pythonw_path()))
        else:
            try:
                registry.DeleteValue(key, 'ShortDeleteHistory')
            except FileNotFoundError:
                pass

class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.first_run = not config_path().exists()
        self.settings = load_settings()
        self.store = EventStore()
        self.incoming: queue.Queue[DeleteEvent] = queue.Queue(maxsize=256)
        self.capture_paused = threading.Event()
        self.error_queue: queue.Queue[str] = queue.Queue(maxsize=32)
        self.manager = WatchManager(self._on_event, self._on_error)
        self._closing = False
        self.paused_for_capacity = False
        self.paused_for_queue = False
        self._restart_pending = False
        self.persistent_warning = ''
        self._rows: dict[str, str] = {}
        self._build_ui()
        if self.first_run:
            try:
                set_autostart(True)
            except OSError:
                self.settings['autostart'] = False
                self.autostart_var.set(False)
                self.status.set('首次启动时无法设置开机启动；应用仍可使用，请在设置中重试。')
            else:
                self.settings['autostart'] = True
                self._save()
        self._refresh_directory_list()
        self.manager.start(self.settings['directories'])
        self.root.protocol('WM_DELETE_WINDOW', self.close)
        if self.persistent_warning:
            self.status.set(self.persistent_warning)
        self.root.after(POLL_MS, self._tick)

    def _build_ui(self):
        self.root.title(APP_NAME)
        self.root.geometry('900x470')
        self.root.minsize(680, 350)
        top = ttk.Frame(self.root, padding=10)
        top.pack(fill='x')
        ttk.Label(top, text='仅监听你选择的目录；删除事件只保存在内存中，最长 20 分钟。').pack(side='left')
        self.autostart_var = tk.BooleanVar(value=self.settings['autostart'])
        ttk.Checkbutton(top, text='登录 Windows 时启动', variable=self.autostart_var,
                        command=self._toggle_autostart).pack(side='right')
        body = ttk.Panedwindow(self.root, orient='horizontal')
        body.pack(fill='both', expand=True, padx=10, pady=(0, 8))
        left = ttk.Frame(body, padding=6)
        right = ttk.Frame(body, padding=6)
        body.add(left, weight=1)
        body.add(right, weight=3)
        ttk.Label(left, text=f'监控目录（最多 {MAX_WATCHED_DIRECTORIES} 个）').pack(anchor='w')
        self.dir_list = tk.Listbox(left, height=12, exportselection=False)
        self.dir_list.pack(fill='both', expand=True, pady=6)
        buttons = ttk.Frame(left)
        buttons.pack(fill='x')
        ttk.Button(buttons, text='添加目录', command=self._add_directory).pack(side='left')
        ttk.Button(buttons, text='移除所选', command=self._remove_directory).pack(side='left', padx=5)
        ttk.Label(right, text='观察到的删除项（操作系统通知可能漏记；目录项也会显示为“删除项”）').pack(anchor='w')
        cols = ('name', 'path', 'time', 'expires')
        self.table = ttk.Treeview(right, columns=cols, show='headings', height=15)
        for key, label, width in [('name', '名称', 150), ('path', '原路径', 390), ('time', '删除时间', 150), ('expires', '剩余时间', 85)]:
            self.table.heading(key, text=label)
            self.table.column(key, width=width, stretch=(key == 'path'))
        self.table.pack(fill='both', expand=True, pady=6)
        self.status = tk.StringVar(value='就绪')
        status_bar = ttk.Frame(self.root, padding=(10, 4))
        status_bar.pack(fill='x')
        ttk.Label(status_bar, textvariable=self.status, anchor='w').pack(side='left', fill='x', expand=True)
        self.ack_button = ttk.Button(status_bar, text='我知道了', command=self._acknowledge_warning, state='disabled')
        self.ack_button.pack(side='right')
        ttk.Label(self.root, text='关闭软件或重启电脑后，内存中的记录会立即清空。', padding=(10, 2)).pack(anchor='w')

    def _set_warning(self, message: str):
        self.persistent_warning = message
        self.status.set(message)
        self.ack_button.configure(state='normal')

    def _acknowledge_warning(self):
        self.persistent_warning = ''
        self.ack_button.configure(state='disabled')
        if self.settings['directories'] and not self.paused_for_capacity and not self.paused_for_queue:
            self.status.set('正在监听所选目录。')
        else:
            self.status.set('就绪')

    def _on_event(self, event: DeleteEvent):
        if self.capture_paused.is_set():
            return
        try:
            self.incoming.put_nowait(event)
        except queue.Full:
            self.capture_paused.set()

    def _on_error(self, message: str):
        try:
            self.error_queue.put_nowait(message)
        except queue.Full:
            pass

    def _save(self):
        try:
            save_settings(self.settings)
        except OSError:
            self.status.set('设置无法保存；当前会话仍可继续。')

    def _refresh_directory_list(self):
        self.dir_list.delete(0, tk.END)
        for directory in self.settings['directories']:
            self.dir_list.insert(tk.END, directory)

    def _restart_watchers(self):
        if self._closing or self.paused_for_capacity or self.paused_for_queue:
            return
        started = self.manager.start(self.settings['directories'])
        if started:
            self._restart_pending = False
            if self.settings['directories'] and not self.persistent_warning:
                self.status.set('正在监听所选目录。')
        else:
            if not self._restart_pending:
                self._restart_pending = True
                self.status.set('旧的目录通知尚未停止；当前目录未切换，稍后会重试。')
                self.root.after(250, self._retry_restart)

    def _retry_restart(self):
        self._restart_pending = False
        self._restart_watchers()

    def _add_directory(self):
        if len(self.settings['directories']) >= MAX_WATCHED_DIRECTORIES:
            messagebox.showinfo(APP_NAME, f'最多选择 {MAX_WATCHED_DIRECTORIES} 个目录。')
            return
        selected = filedialog.askdirectory(title='选择要监听的目录', mustexist=True)
        if not selected:
            return
        selected = os.path.abspath(selected)
        if selected in self.settings['directories']:
            return
        self.settings['directories'].append(selected)
        self._save()
        self._refresh_directory_list()
        self._restart_watchers()

    def _remove_directory(self):
        selected = self.dir_list.curselection()
        if not selected:
            return
        del self.settings['directories'][selected[0]]
        self._save()
        self._refresh_directory_list()
        self._restart_watchers()

    def _toggle_autostart(self):
        enabled = self.autostart_var.get()
        try:
            set_autostart(enabled)
        except OSError:
            # Never surface exception text, which may contain local paths.
            self.autostart_var.set(not enabled)
            self.status.set('无法更新当前用户的开机启动设置。')
            return
        self.settings['autostart'] = enabled
        self._save()
        self.status.set('已更新开机启动设置。')

    def _tick(self):
        if self._closing:
            return
        error = None
        try:
            error = self.error_queue.get_nowait()
        except queue.Empty:
            pass
        if error:
            if '漏记' in error:
                self._set_warning(error)
            else:
                self.status.set(error)
        if self.capture_paused.is_set():
            self.paused_for_queue = True
            stopped = self.manager.stop()
            self._set_warning('事件队列曾达到上限，期间可能漏记；监听会在积压清空后恢复。' if stopped else '事件队列溢出；正在等待目录通知停止，期间可能漏记。')
            self.capture_paused.clear()
        while True:
            try:
                event = self.incoming.get_nowait()
            except queue.Empty:
                break
            if not self.store.add(event):
                self.paused_for_capacity = True
                stopped = self.manager.stop()
                self._set_warning('内存记录容量曾达到上限，新事件可能漏记；空间释放后会恢复监听。' if stopped else '内存记录容量已满；正在等待目录通知停止，可能漏记。')
                while True:
                    try:
                        self.incoming.get_nowait()
                    except queue.Empty:
                        break
                break
            record = self.store.records()[-1]
            name = os.path.basename(record.path.rstrip('\\/')) or record.path
            iid = str(id(record))
            self._rows[iid] = iid
            self.table.insert('', 'end', iid=iid, values=(name, record.path,
                              record.occurred_at.astimezone().strftime('%Y-%m-%d %H:%M:%S'), '20:00'))
        self.store.expire()
        # Store only holds live records; remove table rows by their stable insertion identifier.
        live_ids = {str(id(record)) for record in self.store.records()}
        for iid in list(self._rows):
            if iid not in live_ids:
                if self.table.exists(iid):
                    self.table.delete(iid)
                del self._rows[iid]
        now = time.monotonic()
        for record in self.store.records():
            iid = str(id(record))
            if self.table.exists(iid):
                remaining = max(0, int(record.expires_at_monotonic - now + 0.999))
                self.table.set(iid, 'expires', f'{remaining // 60:02d}:{remaining % 60:02d}')
        if self.paused_for_capacity and self.store.has_room:
            self.paused_for_capacity = False
            self._restart_watchers()
        elif self.paused_for_queue and self.incoming.empty() and self.store.has_room:
            self.paused_for_queue = False
            self._restart_watchers()
        if self.persistent_warning:
            self.status.set(self.persistent_warning)
        self.root.after(POLL_MS, self._tick)

    def close(self):
        self._closing = True
        if not self.manager.stop():
            self.status.set('等待目录通知完成取消后再退出……')
            self.root.after(250, self.close)
            return
        self.store.expire(float('inf'))
        self.root.destroy()

def main():
    root = tk.Tk()
    App(root)
    root.mainloop()

if __name__ == '__main__':
    main()
