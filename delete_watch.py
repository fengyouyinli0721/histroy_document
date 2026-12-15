from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
import os
import queue
import sys
import threading
import time
from typing import Callable, Iterable

TTL_SECONDS = 20 * 60
MAX_RECORDS = 1000
MAX_RECORD_BYTES = 2 * 1024 * 1024
MAX_WATCHED_DIRECTORIES = 10
MAX_EVENT_PATH_CHARS = 32760

@dataclass(frozen=True)
class DeleteEvent:
    path: str
    occurred_at: datetime
    observed_at_monotonic: float = field(default_factory=time.monotonic)

@dataclass
class _StoredRecord:
    path: str
    occurred_at: datetime
    expires_at_monotonic: float
    estimated_bytes: int

class EventStore:
    """Bounded in-memory-only event store; no persistence or logging."""
    def __init__(self, max_records: int = MAX_RECORDS, max_bytes: int = MAX_RECORD_BYTES):
        self.max_records = max_records
        self.max_bytes = max_bytes
        self._records: list[_StoredRecord] = []
        self._bytes = 0

    def expire(self, now_monotonic: float | None = None) -> list[_StoredRecord]:
        now = time.monotonic() if now_monotonic is None else now_monotonic
        kept: list[_StoredRecord] = []
        expired: list[_StoredRecord] = []
        for record in self._records:
            if record.expires_at_monotonic <= now:
                expired.append(record)
                self._bytes -= record.estimated_bytes
            else:
                kept.append(record)
        self._records = kept
        return expired

    def add(self, event: DeleteEvent, now_monotonic: float | None = None) -> bool:
        now = time.monotonic() if now_monotonic is None else now_monotonic
        self.expire(now)
        if len(event.path) > MAX_EVENT_PATH_CHARS:
            return False
        estimate = len(event.path.encode('utf-16-le', errors='surrogatepass')) + 256
        if len(self._records) >= self.max_records or self._bytes + estimate > self.max_bytes:
            return False
        self._records.append(_StoredRecord(event.path, event.occurred_at, event.observed_at_monotonic + TTL_SECONDS, estimate))
        self._bytes += estimate
        return True

    def records(self, now_monotonic: float | None = None) -> tuple[_StoredRecord, ...]:
        self.expire(now_monotonic)
        return tuple(self._records)

    @property
    def at_capacity(self) -> bool:
        return not self.has_room

    @property
    def has_room(self) -> bool:
        reserve = min(64 * 1024, max(258, self.max_bytes // 16))
        return len(self._records) < self.max_records and self._bytes <= self.max_bytes - reserve

    @property
    def count(self) -> int:
        return len(self._records)

# FILE_NOTIFY_INFORMATION actions. Only FILE_ACTION_REMOVED is a deletion.
FILE_ACTION_REMOVED = 2
ERROR_NOTIFY_ENUM_DIR = 1022
ERROR_IO_PENDING = 997

def parse_notify_buffer(data: bytes, root: str) -> tuple[list[DeleteEvent], bool]:
    """Parse a ReadDirectoryChangesW buffer. Rename actions are intentionally ignored."""
    events: list[DeleteEvent] = []
    offset = 0
    malformed = False
    now = datetime.now(timezone.utc)
    observed = time.monotonic()
    while offset < len(data):
        if len(data) - offset < 12:
            malformed = True
            break
        next_offset = int.from_bytes(data[offset:offset + 4], 'little')
        action = int.from_bytes(data[offset + 4:offset + 8], 'little')
        name_length = int.from_bytes(data[offset + 8:offset + 12], 'little')
        entry_length = 12 + name_length
        end = offset + entry_length
        if name_length % 2 or end > len(data):
            malformed = True
            break
        if next_offset and (next_offset < entry_length or offset + next_offset > len(data)):
            malformed = True
            break
        try:
            relative = data[offset + 12:end].decode('utf-16-le', errors='strict')
        except UnicodeDecodeError:
            malformed = True
            break
        if action == FILE_ACTION_REMOVED and relative and len(relative) <= MAX_EVENT_PATH_CHARS:
            # The OS notification does not reliably identify file versus directory.
            events.append(DeleteEvent(os.path.join(root, relative), now, observed))
        if next_offset == 0:
            break

        offset += next_offset
    return events, malformed

class WindowsDirectoryWatcher:
    """Overlapped ReadDirectoryChangesW watcher with confirmed cancellation."""
    def __init__(self, directory: str, on_event: Callable[[DeleteEvent], None], on_error: Callable[[str], None]):
        self.directory = directory
        self.on_event = on_event
        self.on_error = on_error
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._native = None
        self._stop_handle = None
        self._handle_lock = threading.Lock()

    def start(self) -> None:
        if os.name != 'nt':
            raise OSError('Windows is required')
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name='directory-notify', daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 3.0) -> bool:
        self._stop.set()
        with self._handle_lock:
            native, stop_handle = self._native, self._stop_handle
            if native is not None and stop_handle:
                native.SetEvent(stop_handle)
        thread = self._thread
        if thread and thread is not threading.current_thread():
            thread.join(max(0.0, timeout))
        return thread is None or not thread.is_alive()

    def _run(self) -> None:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
        self._native = kernel32
        HANDLE = wintypes.HANDLE
        DWORD = wintypes.DWORD
        class OVERLAPPED(ctypes.Structure):
            _fields_ = [('Internal', ctypes.c_size_t), ('InternalHigh', ctypes.c_size_t),
                        ('Offset', DWORD), ('OffsetHigh', DWORD), ('hEvent', HANDLE)]
        create_file = kernel32.CreateFileW
        create_file.argtypes = [wintypes.LPCWSTR, DWORD, DWORD, ctypes.c_void_p, DWORD, DWORD, HANDLE]
        create_file.restype = HANDLE
        handle = create_file(self.directory, 0x0001, 0x00000001 | 0x00000002 | 0x00000004,
                             None, 3, 0x02000000 | 0x40000000, None)
        invalid = ctypes.c_void_p(-1).value
        if handle in (None, invalid):
            self.on_error('无法访问监控目录；请检查目录是否仍存在以及访问权限。')
            self._native = None
            return
        create_event = kernel32.CreateEventW
        create_event.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
        create_event.restype = HANDLE
        kernel32.SetEvent.argtypes = [HANDLE]
        kernel32.SetEvent.restype = wintypes.BOOL
        kernel32.ResetEvent.argtypes = [HANDLE]
        kernel32.ResetEvent.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        ov_event = create_event(None, True, False, None)
        stop_handle = create_event(None, True, False, None)
        if not ov_event or not stop_handle:
            self.on_error('无法启动目录通知。')
            if ov_event:
                kernel32.CloseHandle(ov_event)
            if stop_handle:
                kernel32.CloseHandle(stop_handle)
            kernel32.CloseHandle(handle)
            with self._handle_lock:
                self._stop_handle = self._native = None
            return
        with self._handle_lock:
            self._stop_handle = stop_handle
        buffer = ctypes.create_string_buffer(64 * 1024)
        overlapped = OVERLAPPED()
        overlapped.hEvent = ov_event
        wait_handles = (HANDLE * 2)(stop_handle, ov_event)
        read_changes = kernel32.ReadDirectoryChangesW
        read_changes.argtypes = [HANDLE, ctypes.c_void_p, DWORD, wintypes.BOOL, DWORD,
                                 ctypes.POINTER(DWORD), ctypes.POINTER(OVERLAPPED), ctypes.c_void_p]
        read_changes.restype = wintypes.BOOL
        get_result = kernel32.GetOverlappedResult
        get_result.argtypes = [HANDLE, ctypes.POINTER(OVERLAPPED), ctypes.POINTER(DWORD), wintypes.BOOL]
        get_result.restype = wintypes.BOOL
        wait_many = kernel32.WaitForMultipleObjects
        wait_many.argtypes = [DWORD, ctypes.POINTER(HANDLE), wintypes.BOOL, DWORD]
        wait_many.restype = DWORD
        wait_one = kernel32.WaitForSingleObject
        wait_one.argtypes = [HANDLE, DWORD]
        wait_one.restype = DWORD
        cancel_io = kernel32.CancelIoEx
        cancel_io.argtypes = [HANDLE, ctypes.POINTER(OVERLAPPED)]
        cancel_io.restype = wintypes.BOOL
        bytes_read = DWORD()
        io_pending = False
        try:
            while not self._stop.is_set():
                kernel32.ResetEvent(ov_event)
                overlapped.Internal = 0
                overlapped.InternalHigh = 0
                ok = read_changes(handle, buffer, len(buffer), True,
                                  0x00000001 | 0x00000002, None,
                                  ctypes.byref(overlapped), None)
                if not ok:
                    err = ctypes.get_last_error()
                    if err == ERROR_IO_PENDING:
                        io_pending = True
                    elif err == ERROR_NOTIFY_ENUM_DIR:
                        self.on_error('通知缓冲区溢出，期间可能漏记。')
                        continue
                    else:
                        if not self._stop.is_set():
                            self.on_error('目录通知中断，期间可能漏记。')
                        break
                else:
                    io_pending = True
                result = wait_many(2, wait_handles, False, 0xFFFFFFFF)
                if result == 0:
                    break
                if result != 1:
                    self.on_error('目录通知中断，期间可能漏记。')
                    break
                completed = get_result(handle, ctypes.byref(overlapped), ctypes.byref(bytes_read), False)
                io_pending = False
                if not completed:
                    err = ctypes.get_last_error()
                    if err == ERROR_NOTIFY_ENUM_DIR or bytes_read.value == 0:
                        self.on_error('通知缓冲区溢出，期间可能漏记。')
                        continue
                    if not self._stop.is_set():
                        self.on_error('目录通知中断，期间可能漏记。')
                    break
                if bytes_read.value == 0:
                    self.on_error('通知缓冲区溢出，期间可能漏记。')
                    continue
                parsed, malformed = parse_notify_buffer(buffer.raw[:bytes_read.value], self.directory)
                if malformed:
                    self.on_error('收到无法解析的目录通知，期间可能漏记。')
                for event in parsed:
                    if self._stop.is_set():
                        break
                    self.on_event(event)
        except Exception:
            self.on_error('目录通知发生错误，期间可能漏记。')
        finally:
            if io_pending:
                cancel_io(handle, ctypes.byref(overlapped))
                # Keep OVERLAPPED and its buffer alive until cancellation is completed.
                while wait_one(ov_event, 0xFFFFFFFF) != 0:
                    time.sleep(0.05)
                get_result(handle, ctypes.byref(overlapped), ctypes.byref(bytes_read), False)
            with self._handle_lock:
                kernel32.CloseHandle(ov_event)
                kernel32.CloseHandle(stop_handle)
                kernel32.CloseHandle(handle)
                self._stop_handle = None
                self._native = None
            self._thread = None

class WatchManager:
    def __init__(self, on_event: Callable[[DeleteEvent], None], on_error: Callable[[str], None]):
        self.on_event = on_event
        self.on_error = on_error
        self._watchers: list[WindowsDirectoryWatcher] = []

    def start(self, directories: Iterable[str]) -> bool:
        if not self.stop():
            return False
        self._watchers = []
        for directory in list(directories)[:MAX_WATCHED_DIRECTORIES]:
            watcher = WindowsDirectoryWatcher(directory, self.on_event, self.on_error)
            self._watchers.append(watcher)
            watcher.start()
        return True

    def stop(self, timeout: float = 3.0) -> bool:
        deadline = time.monotonic() + max(0.0, timeout)
        still_running: list[WindowsDirectoryWatcher] = []
        for watcher in self._watchers:
            remaining = max(0.0, deadline - time.monotonic())
            if not watcher.stop(remaining):
                still_running.append(watcher)
        self._watchers = still_running
        return not still_running
