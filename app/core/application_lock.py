"""A process-lifetime Windows mutex prevents two writers of the same profiles."""

import ctypes
import hashlib
import os
from pathlib import Path

from app.core.storage import APPDATA_DIR


class ApplicationLock:
    def __init__(self, directory=None):
        self.handle = None
        self.name = "Local\\RiotSDA.Application." + hashlib.sha256(
            str(Path(directory or APPDATA_DIR).resolve()).casefold().encode()).hexdigest()

    def acquire(self):
        if os.name != "nt":
            return True
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
        kernel.CreateMutexW.restype = ctypes.c_void_p
        kernel.CloseHandle.argtypes = [ctypes.c_void_p]
        ctypes.set_last_error(0)
        handle = kernel.CreateMutexW(None, True, self.name)
        if not handle:
            raise OSError("Не удалось защитить список профилей от параллельного запуска.")
        if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS; this handle does not own it.
            kernel.CloseHandle(handle)
            return False
        self.handle = handle
        return True

    def close(self):
        if self.handle is not None:
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.ReleaseMutex.argtypes = [ctypes.c_void_p]
            kernel.CloseHandle.argtypes = [ctypes.c_void_p]
            kernel.ReleaseMutex(self.handle)
            kernel.CloseHandle(self.handle)
            self.handle = None
