import subprocess
import unittest
from unittest.mock import patch

import recycle_restore


class RecycleRestoreTests(unittest.TestCase):
    def test_non_windows_platform_reports_unavailable_without_launching_shell(self):
        with patch.object(recycle_restore.os, 'name', 'posix'), \
             patch.object(recycle_restore.subprocess, 'run') as run:
            self.assertEqual(recycle_restore.restore_from_recycle_bin(r'C:\\Temp\\x.txt'), 'unavailable')
        run.assert_not_called()

    def test_relative_path_is_refused(self):
        with patch.object(recycle_restore.os, 'name', 'nt'):
            self.assertEqual(recycle_restore.restore_from_recycle_bin('relative.txt'), 'invalid_path')

    def test_shell_receives_static_script_and_path_over_stdin(self):
        path = 'C:\\Temp\\我的 "文件".txt'
        completed = subprocess.CompletedProcess([], 0, stdout='{"status":"restored"}\n', stderr='')
        with patch.object(recycle_restore.os, 'name', 'nt'), \
             patch.object(recycle_restore.shutil, 'which', return_value='powershell.exe'), \
             patch.object(recycle_restore.subprocess, 'run', return_value=completed) as run:
            result = recycle_restore.restore_from_recycle_bin(path)
        self.assertEqual(result, 'restored')
        kwargs = run.call_args.kwargs
        self.assertEqual(kwargs['input'], recycle_restore.base64.b64encode(path.encode('utf-8')).decode('ascii'))
        self.assertEqual(run.call_args.args[0][-2], '-EncodedCommand')
        self.assertNotIn(path, ' '.join(run.call_args.args[0]))
        self.assertEqual(kwargs['timeout'], 20)

    def test_invalid_or_unexpected_shell_result_is_safe_failure(self):
        completed = subprocess.CompletedProcess([], 0, stdout='not json', stderr='')
        with patch.object(recycle_restore.os, 'name', 'nt'), \
             patch.object(recycle_restore.shutil, 'which', return_value='powershell.exe'), \
             patch.object(recycle_restore.subprocess, 'run', return_value=completed):
            self.assertEqual(recycle_restore.restore_from_recycle_bin(r'C:\\Temp\\x.txt'), 'error')

    def test_existing_destination_is_refused_without_launching_shell(self):
        with patch.object(recycle_restore.os, 'name', 'nt'), \
             patch.object(recycle_restore.os.path, 'lexists', return_value=True), \
             patch.object(recycle_restore.subprocess, 'run') as run:
            self.assertEqual(recycle_restore.restore_from_recycle_bin(r'C:\Temp\x.txt'),
                             'already_exists')
        run.assert_not_called()

    def test_shell_timeout_is_reported_as_failure(self):
        with patch.object(recycle_restore.shutil, 'which', return_value='powershell.exe'), \
             patch.object(recycle_restore.os.path, 'lexists', return_value=False), \
             patch.object(recycle_restore.subprocess, 'run',
                          side_effect=subprocess.TimeoutExpired('powershell', 20)):
            self.assertEqual(recycle_restore.restore_from_recycle_bin(r'C:\Temp\x.txt'), 'error')

    def test_ambiguous_result_is_preserved_for_the_ui(self):
        completed = subprocess.CompletedProcess([], 0, stdout='{"status":"ambiguous"}\n', stderr='')
        with patch.object(recycle_restore.shutil, 'which', return_value='powershell.exe'), \
             patch.object(recycle_restore.os.path, 'lexists', return_value=False), \
             patch.object(recycle_restore.subprocess, 'run', return_value=completed):
            self.assertEqual(recycle_restore.restore_from_recycle_bin(r'C:\Temp\x.txt'), 'ambiguous')


if __name__ == '__main__':
    unittest.main()
