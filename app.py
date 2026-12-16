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

from single_instance import SingleInstance
from recycle_restore import restore_from_recycle_bin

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
        self._rows: dict[str, object] = {}
        self.restore_queue: queue.Queue[tuple[str, str]] = queue.Queue(maxsize=1)
        self.restore_in_progress = False
        self.search_var = tk.StringVar(master=root)
        self.extension_var = tk.StringVar(master=root, value='全部后缀 (0)')
        self._selected_extension: str | None = None
        self._extension_filter_map: dict[str, str | None] = {}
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
        self.root.geometry('1180x720')
        self.root.minsize(900, 540)
        self.root.configure(background='#f3f6fa')

        style = ttk.Style(self.root)
        if 'clam' in style.theme_names():
            style.theme_use('clam')
        self.root.option_add('*Font', ('Microsoft YaHei UI', 10))
        style.configure('App.TFrame', background='#f3f6fa')
        style.configure('Card.TFrame', background='#ffffff', relief='flat', borderwidth=0)
        style.configure('Title.TLabel', background='#f3f6fa', foreground='#172b4d',
                        font=('Microsoft YaHei UI', 19, 'bold'))
        style.configure('Sub.TLabel', background='#f3f6fa', foreground='#52627a',
                        font=('Microsoft YaHei UI', 10))
        style.configure('CardTitle.TLabel', background='#ffffff', foreground='#203653',
                        font=('Microsoft YaHei UI', 11, 'bold'))
        style.configure('Hint.TLabel', background='#ffffff', foreground='#607089',
                        font=('Microsoft YaHei UI', 9))
        style.configure('TButton', padding=(10, 6), font=('Microsoft YaHei UI', 9))
        style.configure('Accent.TButton', padding=(16, 9), font=('Microsoft YaHei UI', 10, 'bold'),
                        background='#2563eb', foreground='#ffffff', borderwidth=0)
        style.map('Accent.TButton', background=[('pressed', '#1e40af'), ('active', '#1d4ed8')],
                  foreground=[('disabled', '#dbeafe')])
        style.configure('App.TCheckbutton', background='#f3f6fa', foreground='#34445e', padding=4)
        style.map('Treeview', background=[('selected', '#dceaff')],
                  foreground=[('selected', '#172b4d')])
        style.configure('Treeview', rowheight=29, font=('Microsoft YaHei UI', 9),
                        background='#ffffff', fieldbackground='#ffffff')
        style.configure('Treeview.Heading', font=('Microsoft YaHei UI', 9, 'bold'), padding=(7, 8))

        shell = ttk.Frame(self.root, style='App.TFrame', padding=(22, 18, 22, 14))
        shell.pack(fill='both', expand=True)
        header = ttk.Frame(shell, style='App.TFrame')
        header.pack(fill='x', pady=(0, 14))
        heading = ttk.Frame(header, style='App.TFrame')
        heading.pack(side='left', fill='x', expand=True)
        ttk.Label(heading, text='短时删除记录', style='Title.TLabel').pack(anchor='w')
        ttk.Label(heading, text='仅监听你选定的目录；删除记录仅驻留内存，20 分钟后过期。',
                  style='Sub.TLabel').pack(anchor='w', pady=(4, 0))
        self.autostart_var = tk.BooleanVar(value=self.settings['autostart'])
        ttk.Checkbutton(header, text='登录 Windows 时启动', variable=self.autostart_var,
                        command=self._toggle_autostart, style='App.TCheckbutton').pack(
                            side='right', anchor='n', pady=6)

        body = ttk.Panedwindow(shell, orient='horizontal')
        body.pack(fill='both', expand=True)
        left = ttk.Frame(body, style='Card.TFrame', padding=14)
        right = ttk.Frame(body, style='Card.TFrame', padding=14)
        body.add(left, weight=1)
        body.add(right, weight=3)

        ttk.Label(left, text='监控目录', style='CardTitle.TLabel').pack(anchor='w')
        ttk.Label(left, text=f'最多选择 {MAX_WATCHED_DIRECTORIES} 个目录',
                  style='Hint.TLabel').pack(anchor='w', pady=(3, 9))
        list_frame = ttk.Frame(left, style='Card.TFrame')
        list_frame.pack(fill='both', expand=True)
        self.dir_list = tk.Listbox(
            list_frame, width=26, height=12, exportselection=False, activestyle='dotbox',
            font=('Microsoft YaHei UI', 9), bg='#ffffff', fg='#26364d',
            selectbackground='#dceaff', selectforeground='#172b4d',
            highlightthickness=1, highlightbackground='#d6deea',
            highlightcolor='#4387d8', relief='flat', borderwidth=0,
        )
        dir_scroll = ttk.Scrollbar(list_frame, orient='vertical', command=self.dir_list.yview)
        self.dir_list.configure(yscrollcommand=dir_scroll.set)
        dir_horizontal = ttk.Scrollbar(list_frame, orient='horizontal', command=self.dir_list.xview)
        self.dir_list.configure(xscrollcommand=dir_horizontal.set)
        self.dir_list.grid(row=0, column=0, sticky='nsew')
        dir_scroll.grid(row=0, column=1, sticky='ns')
        dir_horizontal.grid(row=1, column=0, sticky='ew')
        list_frame.rowconfigure(0, weight=1)
        list_frame.columnconfigure(0, weight=1)
        self.dir_list.bind('<Up>', lambda event: self._navigate_directory(-1))
        self.dir_list.bind('<Down>', lambda event: self._navigate_directory(1))
        self.dir_list.bind('<Alt-Up>', lambda event: self._move_directory(-1))
        self.dir_list.bind('<Alt-Down>', lambda event: self._move_directory(1))

        dir_buttons = ttk.Frame(left, style='Card.TFrame')
        dir_buttons.pack(fill='x', pady=(10, 0))
        ttk.Button(dir_buttons, text='添加目录', command=self._add_directory).grid(
            row=0, column=0, sticky='ew', padx=(0, 5), pady=(0, 6))
        ttk.Button(dir_buttons, text='移除所选', command=self._remove_directory).grid(
            row=0, column=1, sticky='ew', pady=(0, 6))
        ttk.Button(dir_buttons, text='上移', command=lambda: self._move_directory(-1)).grid(
            row=1, column=0, sticky='ew', padx=(0, 5))
        ttk.Button(dir_buttons, text='下移', command=lambda: self._move_directory(1)).grid(
            row=1, column=1, sticky='ew')
        dir_buttons.columnconfigure(0, weight=1)
        dir_buttons.columnconfigure(1, weight=1)

        ttk.Label(left, text='↑ ↓ 选择目录 · Alt + ↑ ↓ 调整顺序',
                  style='Hint.TLabel').pack(anchor='w', pady=(10, 0))

        ttk.Label(right, text='观察到的删除项', style='CardTitle.TLabel').pack(anchor='w')
        ttk.Label(right, text='系统通知可能漏记；目录删除也会显示为“删除项”。',
                  style='Hint.TLabel').pack(anchor='w', pady=(3, 9))
        filters = ttk.Frame(right, style='Card.TFrame')
        filters.pack(fill='x', pady=(0, 9))
        ttk.Label(filters, text='搜索', style='Hint.TLabel').pack(side='left', padx=(0, 6))
        self.search_entry = ttk.Entry(filters, textvariable=self.search_var)
        self.search_entry.pack(side='left', fill='x', expand=True)
        self.search_entry.bind('<Escape>', self._clear_search)
        ttk.Label(filters, text='后缀分类', style='Hint.TLabel').pack(side='left', padx=(12, 6))
        self.extension_filter = ttk.Combobox(
            filters, textvariable=self.extension_var, state='readonly', width=14,
            values=('全部后缀',))
        self.extension_filter.pack(side='left')
        self.clear_filters_button = ttk.Button(
            filters, text='清空筛选', command=self._clear_filters)
        self.clear_filters_button.pack(side='left', padx=(6, 0))

        cols = ('name', 'extension', 'path', 'time', 'expires')
        table_frame = ttk.Frame(right, style='Card.TFrame')
        table_frame.pack(fill='both', expand=True)
        self.table = ttk.Treeview(table_frame, columns=cols, show='headings', height=15, selectmode='browse')
        for key, label, width in [('name', '名称', 140), ('extension', '后缀分类', 100),
                                  ('path', '原路径', 240),
                                  ('time', '删除时间', 156), ('expires', '剩余时间', 85)]:
            self.table.heading(key, text=label)
            self.table.column(key, width=width, minwidth=80, stretch=(key == 'path'), anchor='w')
        table_scroll = ttk.Scrollbar(table_frame, orient='vertical', command=self.table.yview)
        self.table.configure(yscrollcommand=table_scroll.set)
        table_horizontal = ttk.Scrollbar(table_frame, orient='horizontal', command=self.table.xview)
        self.table.configure(xscrollcommand=table_horizontal.set)
        self.table.grid(row=0, column=0, sticky='nsew')
        table_scroll.grid(row=0, column=1, sticky='ns')
        table_horizontal.grid(row=1, column=0, sticky='ew')
        table_frame.rowconfigure(0, weight=1)
        table_frame.columnconfigure(0, weight=1)
        self.table.bind('<Up>', lambda event: self._navigate_records(-1))
        self.table.bind('<Down>', lambda event: self._navigate_records(1))
        self.table.bind('<<TreeviewSelect>>', self._sync_restore_button)

        self.search_var.trace_add('write', self._on_record_filter_changed)
        self.extension_filter.bind('<<ComboboxSelected>>', self._on_extension_selected)
        self.root.bind_all('<Control-f>', self._on_search_shortcut)
        self.root.bind_all('<Control-F>', self._on_search_shortcut)

        footer = ttk.Frame(shell, style='App.TFrame')
        footer.pack(fill='x', pady=(12, 0))
        self.status = tk.StringVar(value='就绪')
        ttk.Label(footer, textvariable=self.status, style='Sub.TLabel', anchor='w').pack(
            side='left', fill='x', expand=True, padx=(0, 12))
        self.ack_button = ttk.Button(footer, text='我知道了', command=self._acknowledge_warning,
                                     state='disabled')
        self.ack_button.pack(side='right', padx=(6, 0))
        self.restore_button = ttk.Button(
            footer, text='从回收站恢复所选', command=self._restore_selected, state='disabled')
        self.restore_button.pack(side='right', padx=(0, 6))
        ttk.Button(footer, text='保存设置', style='Accent.TButton',
                   command=self._save_current_settings).pack(side='right')
        ttk.Label(shell, text='Ctrl+F 搜索 · Esc 清除搜索 · Ctrl+S 保存设置 · 删除记录不写入磁盘 · 关闭软件或重启后记录立即清空。',
                  style='Sub.TLabel').pack(anchor='w', pady=(8, 0))
        self.root.bind_all('<Control-s>', self._on_save_shortcut)
        self.root.bind_all('<Control-S>', self._on_save_shortcut)
        self.root.after_idle(self.dir_list.focus_set)

    def _on_save_shortcut(self, _event=None):
        self._save_current_settings()
        return 'break'

    def _on_search_shortcut(self, _event=None):
        self.search_entry.focus_set()
        self.search_entry.selection_range(0, tk.END)
        return 'break'

    def _clear_search(self, _event=None):
        self.search_var.set('')
        self.table.focus_set()
        return 'break'

    def _clear_filters(self):
        self._selected_extension = None
        self.search_var.set('')  # The trace refreshes both controls and the rows.

    @staticmethod
    def _record_name(path: str) -> str:
        return os.path.basename(path.rstrip('\\/')) or path

    @classmethod
    def _record_extension(cls, path: str) -> str:
        # Notifications cannot distinguish directories; classify by the final
        # component only, without querying an already deleted filesystem item.
        return Path(cls._record_name(path)).suffix.casefold() or '无后缀'

    def _on_record_filter_changed(self, *_args):
        if not self._closing:
            self._render_records(self.store.records())

    def _on_extension_selected(self, _event=None):
        self._selected_extension = self._extension_filter_map.get(self.extension_var.get())
        self._render_records(self.store.records())

    def _render_records(self, records):
        live_ids = {str(id(record)) for record in records}
        for iid in list(self._rows):
            if iid not in live_ids:
                if self.table.exists(iid):
                    self.table.delete(iid)
                del self._rows[iid]

        counts: dict[str, int] = {}
        for record in records:
            extension = self._record_extension(record.path)
            counts[extension] = counts.get(extension, 0) + 1
        if self._selected_extension is not None:
            counts.setdefault(self._selected_extension, 0)
        labels = {f'全部后缀 ({len(records)})': None}
        labels.update({f'{extension} ({count})': extension
                       for extension, count in sorted(counts.items())})
        self._extension_filter_map = labels
        self.extension_filter.configure(values=tuple(labels))
        selected_label = next((label for label, extension in labels.items()
                               if extension == self._selected_extension), '全部后缀')
        self.extension_var.set(selected_label)
        chosen_extension = self._selected_extension
        query = self.search_var.get().strip().casefold()
        now = time.monotonic()
        visible_ids = set()
        visible_order = []
        for record in records:
            iid = str(id(record))
            self._rows[iid] = record  # Pin live records while filters hide them.
            name = self._record_name(record.path)
            extension = self._record_extension(record.path)
            if chosen_extension is not None and extension != chosen_extension:
                continue
            if query and query not in record.path.casefold():
                continue
            visible_ids.add(iid)
            visible_order.append(iid)
            if not self.table.exists(iid):
                self.table.insert('', 'end', iid=iid, values=(
                    name, extension, record.path,
                    record.occurred_at.astimezone().strftime('%Y-%m-%d %H:%M:%S'), ''))
            remaining = max(0, int(record.expires_at_monotonic - now + 0.999))
            self.table.set(iid, 'expires', f'{remaining // 60:02d}:{remaining % 60:02d}')
        for iid in self.table.get_children():
            if iid not in visible_ids:
                self.table.delete(iid)
        # Reorder only when the visible set changes; repeated 500 ms timer
        # ticks should not move every row or disturb keyboard selection.
        if self.table.get_children() != tuple(visible_order):
            for position, iid in enumerate(visible_order):
                self.table.move(iid, '', position)
        self._sync_restore_button()

    def _sync_restore_button(self, _event=None):
        if not hasattr(self, 'restore_button'):
            return
        selected = self.table.selection()
        record = self._rows.get(selected[0]) if selected else None
        can_restore = (record is not None and
                       record.expires_at_monotonic > time.monotonic() and
                       not self.restore_in_progress)
        self.restore_button.configure(state='normal' if can_restore else 'disabled')

    def _restore_selected(self):
        selected = self.table.selection()
        if not selected:
            self.status.set('请先选择一条删除记录。')
            return 'break'
        iid = selected[0]
        record = self._rows.get(iid)
        if record is None or record.expires_at_monotonic <= time.monotonic():
            self.status.set('这条记录已过期；请从列表中重新选择。')
            self._render_records(self.store.records())
            return 'break'
        if self.restore_in_progress:
            return 'break'

        self.restore_in_progress = True
        self._sync_restore_button()
        self.status.set('正在检查 Windows 回收站；匹配时将还原到原位置……')

        def restore_worker(path: str, row_id: str):
            try:
                result = restore_from_recycle_bin(path)
            except Exception:
                result = 'error'
            try:
                self.restore_queue.put_nowait((row_id, result))
            except queue.Full:
                pass

        threading.Thread(target=restore_worker, args=(record.path, iid),
                         name='recycle-restore', daemon=True).start()
        return 'break'

    def _drain_restore_result(self):
        try:
            _row_id, result = self.restore_queue.get_nowait()
        except queue.Empty:
            return
        self.restore_in_progress = False
        messages = {
            'restored': '已从 Windows 回收站还原到原位置。',
            'started': 'Windows 已发起还原，请检查原位置。',
            'not_found': '回收站中没有该项目；永久删除的文件无法由记录重建。',
            'already_exists': '原位置已有同名项目；为避免覆盖，本次没有还原。',
            'ambiguous': '回收站中有多个相同原路径版本；为避免选错，请在资源管理器中手动选择。',
            'unavailable': '当前无法通过 Windows 回收站还原。',
            'invalid_path': '原路径无效，已取消还原。',
            'error': '调用 Windows 回收站失败；请检查原位置和回收站。',
        }
        message = messages.get(result, messages['error'])
        if self.persistent_warning:
            message = f'{message} {self.persistent_warning}'
        self.status.set(message)
        self._sync_restore_button()

    def _save_current_settings(self):
        self.settings['autostart'] = self.autostart_var.get()
        return self._save()

    def _navigate_directory(self, direction: int):
        count = self.dir_list.size()
        if not count:
            return 'break'
        current = self.dir_list.curselection()
        index = current[0] if current else (0 if direction > 0 else count - 1)
        index = max(0, min(count - 1, index + (direction if current else 0)))
        self.dir_list.selection_clear(0, tk.END)
        self.dir_list.selection_set(index)
        self.dir_list.activate(index)
        self.dir_list.see(index)
        self.dir_list.focus_set()
        return 'break'

    def _navigate_records(self, direction: int):
        rows = self.table.get_children()
        if not rows:
            return 'break'
        selected = self.table.selection()
        if selected and selected[0] in rows:
            index = max(0, min(len(rows) - 1, rows.index(selected[0]) + direction))
        else:
            index = 0 if direction > 0 else len(rows) - 1
        self.table.selection_set(rows[index])
        self.table.focus(rows[index])
        self.table.see(rows[index])
        return 'break'

    def _move_directory(self, direction: int):
        selected = self.dir_list.curselection()
        if not selected:
            self.status.set('请先选择一个监控目录。')
            return 'break'
        old_index = selected[0]
        new_index = old_index + direction
        if not 0 <= new_index < len(self.settings['directories']):
            return 'break'
        directories = self.settings['directories']
        directories[old_index], directories[new_index] = directories[new_index], directories[old_index]
        self._refresh_directory_list(new_index)
        self.dir_list.focus_set()
        self._save()
        return 'break'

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
        except (OSError, TypeError, ValueError):
            self.status.set('保存失败：设置未写入磁盘。请检查权限和可用空间后重试。')
            return False
        self.status.set('设置已保存。删除记录仍只保存在内存中。')
        return True

    def _refresh_directory_list(self, selected_index: int | None = None):
        self.dir_list.delete(0, tk.END)
        for directory in self.settings['directories']:
            self.dir_list.insert(tk.END, directory)
        if selected_index is not None and self.dir_list.size():
            selected_index = max(0, min(selected_index, self.dir_list.size() - 1))
            self.dir_list.selection_set(selected_index)
            self.dir_list.activate(selected_index)
            self.dir_list.see(selected_index)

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
        self._refresh_directory_list(len(self.settings['directories']) - 1)
        self.dir_list.focus_set()
        self._restart_watchers()
        self._save()

    def _remove_directory(self):
        selected = self.dir_list.curselection()
        if not selected:
            return
        del self.settings['directories'][selected[0]]
        self._refresh_directory_list(selected[0])
        self.dir_list.focus_set()
        self._restart_watchers()
        self._save()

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
        if self._save():
            self.status.set('开机启动设置已更新并保存。')
        else:
            self.status.set('启动项已更新，但设置文件保存失败；请按 Ctrl+S 重试。')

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
        # Render one live snapshot after draining the queue. An old queued event
        # may already have expired, so never assume add() leaves a visible row.
        records = self.store.records()
        self._render_records(records)
        if self.paused_for_capacity and self.store.has_room:
            self.paused_for_capacity = False
            self._restart_watchers()
        elif self.paused_for_queue and self.incoming.empty() and self.store.has_room:
            self.paused_for_queue = False
            self._restart_watchers()
        if self.persistent_warning:
            self.status.set(self.persistent_warning)
        self._drain_restore_result()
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
    with SingleInstance() as instance:
        if not instance.is_primary:
            instance.activate_existing(APP_NAME)
            return
        root = tk.Tk()
        App(root)
        root.mainloop()

if __name__ == '__main__':
    main()
