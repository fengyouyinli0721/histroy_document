"""Real Tk widgets with isolated settings and no user-directory watchers."""
import json
import time
import tkinter as tk
import unittest
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from app import App
from delete_watch import DeleteEvent, TTL_SECONDS


class IdleManager:
    def __init__(self, *_args):
        pass

    def start(self, _directories):
        return True

    def stop(self):
        return True


class AppWidgetTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory(prefix='ui-test-', dir=Path(__file__).parent)
        self.settings_path = Path(self.temp.name) / 'settings.json'
        self.settings_path.write_text(
            json.dumps({'directories': ['one', 'two', 'three'], 'autostart': False}),
            encoding='utf-8')
        self.patches = [
            patch('app.config_path', return_value=self.settings_path),
            patch('app.WatchManager', IdleManager),
            patch('app.set_autostart', side_effect=AssertionError('Real startup change forbidden in tests')),
        ]
        for item in self.patches:
            item.start()
        self.root = tk.Tk()
        self.root.withdraw()
        self.app = App(self.root)
        self.root.update_idletasks()

    def tearDown(self):
        for timer in self.root.tk.call('after', 'info'):
            self.root.after_cancel(timer)
        self.app.close()
        for item in reversed(self.patches):
            item.stop()
        self.temp.cleanup()

    def test_save_shortcut_persists_settings_but_no_deletion_records(self):
        self.app.incoming.put(DeleteEvent('private-event-only.txt', datetime.now(timezone.utc)))
        self.app._tick()
        self.assertEqual(len(self.app.table.get_children()), 1)
        self.assertEqual(self.app._on_save_shortcut(), 'break')
        saved = json.loads(self.settings_path.read_text(encoding='utf-8'))
        self.assertEqual(saved, {'directories': ['one', 'two', 'three'], 'autostart': False})
        self.assertNotIn('private-event-only', self.settings_path.read_text(encoding='utf-8'))
        self.assertIn('已保存', self.app.status.get())

    def test_save_failure_is_reported_without_success(self):
        with patch('app.save_settings', side_effect=OSError('test failure')):
            self.assertFalse(self.app._save_current_settings())
        self.assertIn('保存失败', self.app.status.get())
        self.assertNotIn('已保存', self.app.status.get())

    def test_arrow_controls_navigate_real_directory_and_record_widgets(self):
        self.assertTrue(self.app.dir_list.bind('<Down>'))
        self.assertTrue(self.app.table.bind('<Down>'))
        self.app._navigate_directory(1)
        self.app._navigate_directory(1)
        self.assertEqual(self.app.dir_list.curselection(), (1,))
        self.app._navigate_directory(-1)
        self.assertEqual(self.app.dir_list.curselection(), (0,))
        self.app.table.insert('', 'end', iid='a')
        self.app.table.insert('', 'end', iid='b')
        self.app._navigate_records(1)
        self.app._navigate_records(1)
        self.assertEqual(self.app.table.selection(), ('b',))
        self.app._navigate_records(-1)
        self.assertEqual(self.app.table.selection(), ('a',))

    def test_already_expired_queued_event_is_ignored_without_crashing(self):
        self.app.incoming.put(DeleteEvent('stale.txt', datetime.now(timezone.utc),
                                          time.monotonic() - TTL_SECONDS - 1))
        self.app._tick()
        self.assertEqual(self.app.table.get_children(), ())
        self.assertEqual(self.app.store.count, 0)
        self.assertFalse(self.app.paused_for_capacity)
