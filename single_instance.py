"""Keep one desktop instance per Windows logon session, without polling."""
from __future__ import annotations

import os


class SingleInstance:
    def __init__(self, name: str = r"Local\ShortDeleteHistory.Desktop.v1"):
        self.is_primary = True
        self._handle = None
        self._kernel = None
        if os.name != 'nt':
            return
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
        kernel.CreateMutexW.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle.restype = wintypes.BOOL
        ctypes.set_last_error(0)
        handle = kernel.CreateMutexW(None, False, name)
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        self._kernel = kernel
        self._handle = handle
        self.is_primary = ctypes.get_last_error() != 183  # ERROR_ALREADY_EXISTS

    def activate_existing(self, title: str) -> bool:
        if os.name != 'nt':
            return False
        import ctypes
        from ctypes import wintypes

        user = ctypes.WinDLL('user32', use_last_error=True)
        user.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
        user.FindWindowW.restype = wintypes.HWND
        user.IsIconic.argtypes = [wintypes.HWND]
        user.IsIconic.restype = wintypes.BOOL
        user.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        user.ShowWindow.restype = wintypes.BOOL
        user.SetForegroundWindow.argtypes = [wintypes.HWND]
        user.SetForegroundWindow.restype = wintypes.BOOL
        window = user.FindWindowW(None, title)
        if not window:
            return False
        user.ShowWindow(window, 9 if user.IsIconic(window) else 5)
        return bool(user.SetForegroundWindow(window))

    def close(self):
        if self._handle is not None:
            self._kernel.CloseHandle(self._handle)
            self._handle = None

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()
