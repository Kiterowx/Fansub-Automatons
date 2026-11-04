import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import shutil
import stat
import time

_job = None
MARKER = '.chrono-audio-work'


def contain_children():
    global _job
    if os.name != 'nt' or _job is not None:
        return
    class Basic(ctypes.Structure):
        _fields_ = [('process_time', ctypes.c_int64), ('job_time', ctypes.c_int64),
                    ('flags', wintypes.DWORD), ('min_ws', ctypes.c_size_t), ('max_ws', ctypes.c_size_t),
                    ('processes', wintypes.DWORD), ('affinity', ctypes.c_size_t),
                    ('priority', wintypes.DWORD), ('scheduling', wintypes.DWORD)]
    class Limits(ctypes.Structure):
        _fields_ = [('basic', Basic), ('io', ctypes.c_uint64 * 6),
                    ('process_memory', ctypes.c_size_t), ('job_memory', ctypes.c_size_t),
                    ('peak_process', ctypes.c_size_t), ('peak_job', ctypes.c_size_t)]
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    job = kernel.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    limits = Limits()
    limits.basic.flags = 0x2000
    if not kernel.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)) or not kernel.AssignProcessToJobObject(job, kernel.GetCurrentProcess()):
        error = ctypes.get_last_error()
        kernel.CloseHandle(job)
        raise ctypes.WinError(error)
    _job = job


def reject_links(path):
    for part in (path, *path.parents):
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError('Refusing a linked Chrono Audio work path.')


def initialize(folder):
    folder = Path(folder).absolute()
    reject_links(folder)
    folder = folder.resolve()
    folder.mkdir(parents=True, exist_ok=False)
    with (folder / MARKER).open('x', encoding='utf-8') as stream:
        json.dump({'path': str(folder), 'version': 1}, stream)
    return folder


def cleanup(folder):
    folder = Path(folder).absolute()
    reject_links(folder)
    if not folder.exists():
        return
    folder = folder.resolve()
    reject_links(folder / MARKER)
    marker = json.loads((folder / MARKER).read_text(encoding='utf-8'))
    if marker != {'path': str(folder), 'version': 1} or folder == folder.parent:
        raise ValueError('Not a Chrono Audio work directory.')
    if os.path.lexists(folder / 'recovery-needed.json'):
        raise ValueError(f'Recovery is required before cleanup. Preserved backups: {folder}. See recovery-needed.json.')
    for attempt in range(20):
        try:
            shutil.rmtree(folder)
            return
        except PermissionError:
            if attempt == 19:
                raise
            time.sleep(0.1)
