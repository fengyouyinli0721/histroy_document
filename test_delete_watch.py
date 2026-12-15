import os
import struct
import threading
import time
import uuid
import unittest
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from delete_watch import (
    DeleteEvent, EventStore, TTL_SECONDS, WatchManager,
    WindowsDirectoryWatcher, parse_notify_buffer,
)
from app import App, run_command, set_autostart
from single_instance import SingleInstance

def notify_many(items) -> bytes:
    records = []
    for action, name in items:
        encoded = name.encode('utf-16-le')
        records.append(bytearray(struct.pack('<III', 0, action, len(encoded)) + encoded))
    for record in records[:-1]:
        while len(record) % 4:
            record.append(0)
        struct.pack_into('<I', record, 0, len(record))
    return b''.join(records)

class StoreTests(unittest.TestCase):
    def test_ttl_expires_at_twenty_minutes(self):
        store = EventStore()
        event = DeleteEvent(r'C:\sandbox\gone.txt', datetime.now(timezone.utc), observed_at_monotonic=100.0)
        self.assertTrue(store.add(event, now_monotonic=109.0))
        self.assertEqual(store.count, 1)
        self.assertEqual(len(store.records(now_monotonic=100.0 + TTL_SECONDS - 0.01)), 1)
        self.assertEqual(len(store.records(now_monotonic=100.0 + TTL_SECONDS)), 0)

    def test_count_limit_rejects_without_growth(self):
        store = EventStore(max_records=1, max_bytes=10000)
        stamp = datetime.now(timezone.utc)
        self.assertTrue(store.add(DeleteEvent(r'C:\sandbox\one', stamp), 1.0))
        self.assertFalse(store.add(DeleteEvent(r'C:\sandbox\two', stamp), 2.0))
        self.assertEqual(store.count, 1)

    def test_byte_limit_rejects_without_growth(self):
        store = EventStore(max_records=10, max_bytes=260)
        stamp = datetime.now(timezone.utc)
        self.assertTrue(store.add(DeleteEvent('a', stamp), 1.0))
        self.assertFalse(store.add(DeleteEvent('b', stamp), 2.0))
        self.assertEqual(store.count, 1)

class ParserTests(unittest.TestCase):
    def test_only_removed_action_is_recorded(self):
        data = notify_many([(4, 'old.txt'), (5, 'new.txt'), (2, 'gone.txt')])
        events, malformed = parse_notify_buffer(data, r'C:\sandbox')
        self.assertFalse(malformed)
        self.assertEqual([event.path for event in events], [r'C:\sandbox\gone.txt'])

    def test_next_offset_must_cover_full_name(self):
        data = struct.pack('<III', 12, 2, 4) + b'a\x00b\x00'
        events, malformed = parse_notify_buffer(data, r'C:\sandbox')
        self.assertEqual(events, [])
        self.assertTrue(malformed)
    def test_malformed_buffer_is_reported(self):
        events, malformed = parse_notify_buffer(b'\x01', r'C:\sandbox')
        self.assertEqual(events, [])
        self.assertTrue(malformed)

class FakeRegistry:
    HKEY_CURRENT_USER = 'HKCU'
    KEY_SET_VALUE = 2
    REG_SZ = 1
    values = {}
    @classmethod
    def CreateKeyEx(cls, root, path, reserved, access):
        return FakeKey()
    @classmethod
    def SetValueEx(cls, key, name, reserved, kind, value):
        cls.values[name] = value
    @classmethod
    def DeleteValue(cls, key, name):
        if name not in cls.values:
            raise FileNotFoundError
        del cls.values[name]

class FakeKey:
    def __enter__(self):
        return self
    def __exit__(self, *_args):
        return False

class StartupTests(unittest.TestCase):
    def setUp(self):
        FakeRegistry.values = {}

    def test_run_command_shows_window_without_hidden_mode_flag(self):
        command = run_command(r'C:\Program Files\Short Delete\app.py', r'C:\Python 3.12\pythonw.exe')
        self.assertIn('pythonw.exe', command)
        self.assertIn('app.py', command)
        self.assertNotIn('--background', command)

    def test_run_value_create_and_remove_use_only_mock_registry(self):
        set_autostart(True, registry=FakeRegistry, script=r'C:\sandbox\app.py',
                      interpreter=r'C:\Python\pythonw.exe')
        self.assertIn('ShortDeleteHistory', FakeRegistry.values)
        self.assertIn('pythonw.exe', FakeRegistry.values['ShortDeleteHistory'])
        set_autostart(False, registry=FakeRegistry)
        self.assertNotIn('ShortDeleteHistory', FakeRegistry.values)

class ShutdownTests(unittest.TestCase):
    def test_manager_does_not_report_timeout_as_stopped(self):
        class StuckWatcher:
            def stop(self, _timeout):
                return False
        manager = WatchManager(lambda _event: None, lambda _message: None)
        manager._watchers = [StuckWatcher()]
        self.assertFalse(manager.stop(timeout=0))
        self.assertEqual(len(manager._watchers), 1)

    @unittest.skipUnless(os.name == 'nt', 'Windows directory notification API')
    def test_real_watcher_detects_delete_and_stops_cleanly_in_repo_temp(self):
        signal = threading.Event()
        found = []
        errors = []
        with TemporaryDirectory(prefix='.watch-test-', dir=Path(__file__).parent) as root:
            watcher = WindowsDirectoryWatcher(root,
                lambda event: (found.append(event), signal.set()), errors.append)
            watcher.start()
            try:
                time.sleep(0.2)
                target = Path(root) / 'delete-me.tmp'
                target.write_text('temporary test data', encoding='utf-8')
                target.unlink()
                self.assertTrue(signal.wait(5), f'no delete notification received; statuses={errors!r}')
                self.assertEqual(found[0].path, str(target))
            finally:
                self.assertTrue(watcher.stop(timeout=5), 'watcher did not finish cancellation before timeout')

class RestartStateTests(unittest.TestCase):
    def test_restart_failure_keeps_old_watcher_status_and_schedules_retry(self):
        class FakeManager:
            def start(self, _directories):
                return False
        class FakeStatus:
            value = ''
            def set(self, value):
                self.value = value
        class FakeRoot:
            scheduled = None
            def after(self, delay, callback):
                self.scheduled = (delay, callback)
        app = object.__new__(App)
        app._closing = False
        app.paused_for_capacity = False
        app.paused_for_queue = False
        app._restart_pending = False
        app.persistent_warning = ''
        app.settings = {'directories': ['D:\\Selected']}
        app.manager = FakeManager()
        app.status = FakeStatus()
        app.root = FakeRoot()
        app._restart_watchers()
        self.assertIn('尚未停止', app.status.value)
        self.assertEqual(app.root.scheduled[0], 250)
        self.assertTrue(app._restart_pending)

    def test_warning_stays_until_acknowledged(self):
        class FakeStatus:
            value = ''
            def set(self, value):
                self.value = value
        class FakeButton:
            state = ''
            def configure(self, state):
                self.state = state
        app = object.__new__(App)
        app.status = FakeStatus()
        app.ack_button = FakeButton()
        app.persistent_warning = ''
        app.settings = {'directories': ['D:\\Selected']}
        app.paused_for_capacity = False
        app.paused_for_queue = False
        app._set_warning('通知队列溢出，期间可能漏记。')
        app.status.set('被其他状态覆盖')
        self.assertEqual(app.persistent_warning, '通知队列溢出，期间可能漏记。')
        app._acknowledge_warning()
        self.assertEqual(app.persistent_warning, '')
        self.assertEqual(app.status.value, '正在监听所选目录。')
        self.assertEqual(app.ack_button.state, 'disabled')


class KeyboardControlTests(unittest.TestCase):
    class FakeListbox:
        def __init__(self, size, selection=()):
            self._size = size
            self._selection = tuple(selection)
            self.active = None
            self.visible = None
            self.focused = False

        def size(self):
            return self._size

        def curselection(self):
            return self._selection

        def selection_clear(self, _first, _last):
            self._selection = ()

        def selection_set(self, index):
            self._selection = (index,)

        def activate(self, index):
            self.active = index

        def see(self, index):
            self.visible = index

        def focus_set(self):
            self.focused = True

    def test_arrow_navigation_changes_selection_without_reordering(self):
        app = object.__new__(App)
        app.dir_list = self.FakeListbox(3, (1,))
        result = app._navigate_directory(1)
        self.assertEqual(result, 'break')
        self.assertEqual(app.dir_list.curselection(), (2,))
        self.assertTrue(app.dir_list.focused)

    def test_move_button_changes_only_list_order(self):
        app = object.__new__(App)
        app.settings = {'directories': ['A', 'B', 'C']}
        app.dir_list = self.FakeListbox(3, (0,))
        refreshed = []
        saved = []
        app._refresh_directory_list = lambda index: refreshed.append(index)
        app._save = lambda: saved.append(True) or True
        result = app._move_directory(1)
        self.assertEqual(result, 'break')
        self.assertEqual(app.settings['directories'], ['B', 'A', 'C'])
        self.assertEqual(set(app.settings['directories']), {'A', 'B', 'C'})
        self.assertEqual(refreshed, [1])
        self.assertEqual(saved, [True])


@unittest.skipUnless(os.name == 'nt', 'Windows named mutex')
class SingleInstanceTests(unittest.TestCase):
    def test_second_instance_is_detected_and_mutex_releases(self):
        name = rf'Local\ShortDeleteHistory.Test.{uuid.uuid4().hex}'
        first = SingleInstance(name)
        second = SingleInstance(name)
        self.assertTrue(first.is_primary)
        self.assertFalse(second.is_primary)
        second.close()
        first.close()
        third = SingleInstance(name)
        try:
            self.assertTrue(third.is_primary)
        finally:
            third.close()


if __name__ == '__main__':
    unittest.main()
