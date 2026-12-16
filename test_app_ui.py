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

    def _add_records(self, *paths):
        for path in paths:
            self.app.incoming.put(DeleteEvent(path, datetime.now(timezone.utc)))
        self.app._tick()

    def _visible_names(self):
        return [self.app.table.set(iid, 'name') for iid in self.app.table.get_children()]

    def _select_extension(self, label):
        self.app.extension_filter.set(label)
        self.app.extension_filter.event_generate('<<ComboboxSelected>>')
        self.root.update_idletasks()

    def test_ctrl_f_focuses_search_and_selects_text(self):
        self.root.deiconify()
        self.root.update()
        self.app.search_var.set('invoice')
        self.app.dir_list.focus_force()
        self.root.update()
        self.app.dir_list.event_generate('<Control-f>')
        self.root.update()
        self.assertEqual(self.root.focus_get(), self.app.search_entry)
        self.assertTrue(self.app.search_entry.selection_present())
        self.assertEqual(self.app.search_entry.index(tk.SEL_FIRST), 0)
        self.assertEqual(self.app.search_entry.index(tk.SEL_LAST), len('invoice'))

    def test_keyword_and_extension_filters_combine_case_insensitively(self):
        self._add_records(r'C:\work\Invoices\January.PDF',
                          r'C:\work\Invoices\February.txt',
                          r'C:\work\notes.pdf', r'C:\work\README')
        self.assertEqual(self.app.table.set(self.app.table.get_children()[0], 'extension'), '.pdf')
        self.assertEqual(tuple(self.app.table['columns']),
                         ('name', 'extension', 'path', 'time', 'expires'))
        self._select_extension('.pdf (2)')
        self.assertEqual(self._visible_names(), ['January.PDF', 'notes.pdf'])
        self.app.search_var.set('  INVOICES  ')
        self.assertEqual(self._visible_names(), ['January.PDF'])
        self.app.search_var.set('no match')
        self.assertEqual(self._visible_names(), [])
        # Searches must not change the global live-category counts.
        self.assertIn('.pdf (2)', self.app.extension_filter['values'])
        self.app.search_var.set('')
        self.assertEqual(self._visible_names(), ['January.PDF', 'notes.pdf'])
        self._select_extension('无后缀 (1)')
        self.assertEqual(self._visible_names(), ['README'])

    def test_clear_filters_restores_order_without_dropping_hidden_records(self):
        self._add_records('first.txt', 'second.pdf', 'third.txt')
        original_ids = self.app.table.get_children()
        self._select_extension('.pdf (1)')
        self.app.search_var.set('second')
        self.assertEqual(self._visible_names(), ['second.pdf'])
        self.assertEqual(self.app.store.count, 3)
        self.app.clear_filters_button.invoke()
        self.assertEqual(self.app.search_var.get(), '')
        self.assertEqual(self.app.extension_var.get(), '全部后缀 (3)')
        self.assertEqual(self.app.table.get_children(), original_ids)
        self.assertEqual(self._visible_names(), ['first.txt', 'second.pdf', 'third.txt'])

    def test_expiration_updates_category_counts_and_releases_hidden_rows(self):
        self._add_records('first.pdf', 'second.PDF', 'third.txt')
        records = self.app.store.records()
        self._select_extension('.pdf (2)')
        self.app.search_var.set('never displayed')
        self.assertEqual(self.app.table.get_children(), ())
        records[0].expires_at_monotonic = time.monotonic() - 1
        self.app._tick()
        self.assertIn('.pdf (1)', self.app.extension_filter['values'])
        self.assertEqual(self.app.extension_var.get(), '.pdf (1)')
        self.assertNotIn(str(id(records[0])), self.app._rows)
        records[1].expires_at_monotonic = time.monotonic() - 1
        self.app._tick()
        self.assertEqual(self.app.extension_var.get(), '.pdf (0)')
        self.assertEqual(self.app.store.count, 1)
        self.assertEqual(len(self.app._rows), 1)
        self.app.clear_filters_button.invoke()
        self.assertNotIn('.pdf (0)', self.app.extension_filter['values'])
        self.assertEqual(self._visible_names(), ['third.txt'])
        records[2].expires_at_monotonic = time.monotonic() - 1
        self.app._tick()
        self.assertEqual(self.app.extension_filter['values'], ('全部后缀 (0)',))
        self.assertEqual(self.app._rows, {})

    def test_filter_changes_preserve_ttl_and_do_not_persist_filters_or_history(self):
        self._add_records('secret.pdf', 'ordinary.txt')
        record = self.app.store.records()[0]
        original_expiry = record.expires_at_monotonic
        self.app.search_var.set('secret')
        self._select_extension('.pdf (1)')
        self.app._tick()
        self.assertEqual(record.expires_at_monotonic, original_expiry)
        self.assertAlmostEqual(record.expires_at_monotonic - TTL_SECONDS,
                               time.monotonic(), delta=2)
        self.app._save_current_settings()
        self.assertEqual(json.loads(self.settings_path.read_text(encoding='utf-8')),
                         {'directories': ['one', 'two', 'three'], 'autostart': False})

    def test_arrow_keys_navigate_only_filtered_rows_and_escape_clears_search(self):
        self._add_records('first.txt', 'skip.pdf', 'last.txt')
        self._select_extension('.txt (2)')
        self.root.deiconify()
        self.root.update()
        self.app.table.focus_force()
        self.root.update()
        for key, expected in [('<Down>', 'first.txt'), ('<Down>', 'last.txt'),
                              ('<Down>', 'last.txt'), ('<Up>', 'first.txt')]:
            self.app.table.event_generate(key)
            self.root.update()
            self.assertEqual(self.app.table.set(self.app.table.selection()[0], 'name'), expected)
        selected = self.app.table.selection()
        self.app._tick()
        self.assertEqual(self.app.table.selection(), selected)
        self.app.search_var.set('first')
        self.app.search_entry.focus_force()
        self.root.update()
        self.app.search_entry.event_generate('<Escape>')
        self.root.update()
        self.assertEqual(self.app.search_var.get(), '')
        self.assertEqual(self._visible_names(), ['first.txt', 'last.txt'])
        self.assertEqual(self.root.focus_get(), self.app.table)
    def test_restore_action_uses_only_the_selected_live_path_and_reports_result(self):
        original_path = str(Path(self.temp.name) / '回收站测试.pdf')
        self.app.incoming.put(DeleteEvent(original_path, datetime.now(timezone.utc)))
        self.app._tick()
        iid = self.app.table.get_children()[0]
        self.app.table.selection_set(iid)
        self.app._sync_restore_button()
        self.assertTrue(self.app.restore_button.instate(['!disabled']))

        class InlineThread:
            def __init__(self, *, target, args, **_kwargs):
                self.target, self.args = target, args

            def start(self):
                self.target(*self.args)

        with patch('app.restore_from_recycle_bin', return_value='restored') as restore, \
             patch('app.threading.Thread', InlineThread):
            self.assertEqual(self.app._restore_selected(), 'break')
            restore.assert_called_once_with(original_path)
            self.assertTrue(self.app.restore_button.instate(['disabled']))
            self.app._tick()
        self.assertIn('已从 Windows 回收站还原', self.app.status.get())
        self.assertTrue(self.app.restore_button.instate(['!disabled']))

    def test_restore_reports_permanent_deletion_without_reconstructing_content(self):
        original_path = str(Path(self.temp.name) / 'permanently-deleted.txt')
        self.app.incoming.put(DeleteEvent(original_path, datetime.now(timezone.utc)))
        self.app._tick()
        self.app.table.selection_set(self.app.table.get_children()[0])
        self.app._sync_restore_button()

        class InlineThread:
            def __init__(self, *, target, args, **_kwargs):
                self.target, self.args = target, args

            def start(self):
                self.target(*self.args)

        with patch('app.restore_from_recycle_bin', return_value='not_found'), \
             patch('app.threading.Thread', InlineThread):
            self.app._restore_selected()
            self.app._tick()
        self.assertIn('永久删除的文件无法由记录重建', self.app.status.get())
        saved_text = self.settings_path.read_text(encoding='utf-8')
        self.assertNotIn('permanently-deleted', saved_text)
