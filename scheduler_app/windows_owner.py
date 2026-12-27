import ctypes
import json
import os
import subprocess
import time
import uuid
from ctypes import wintypes
from pathlib import Path


class UniqueProcess(ctypes.Structure):
    _fields_ = [('pid', wintypes.DWORD), ('started', wintypes.FILETIME)]


class ProcessInfo(ctypes.Structure):
    _fields_ = [('process', UniqueProcess), ('app_name', wintypes.WCHAR * 256),
                ('service_name', wintypes.WCHAR * 64), ('app_type', ctypes.c_int),
                ('app_status', wintypes.ULONG), ('session', wintypes.DWORD),
                ('restartable', wintypes.BOOL)]


def file_users(path):
    if not path.is_file():
        return set()
    restart = ctypes.WinDLL('Rstrtmgr.dll')
    restart.RmStartSession.argtypes = [ctypes.POINTER(wintypes.DWORD), wintypes.DWORD, wintypes.LPWSTR]
    restart.RmRegisterResources.argtypes = [wintypes.DWORD, wintypes.UINT,
                                          ctypes.POINTER(wintypes.LPCWSTR), wintypes.UINT,
                                          ctypes.c_void_p, wintypes.UINT, ctypes.c_void_p]
    restart.RmGetList.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.UINT), ctypes.POINTER(wintypes.UINT),
                                 ctypes.POINTER(ProcessInfo), ctypes.POINTER(wintypes.DWORD)]
    restart.RmEndSession.argtypes = [wintypes.DWORD]
    session = wintypes.DWORD()
    key = ctypes.create_unicode_buffer(33)
    result = restart.RmStartSession(ctypes.byref(session), 0, key)
    if result:
        raise ctypes.WinError(result)
    try:
        files = (wintypes.LPCWSTR * 1)(str(path))
        result = restart.RmRegisterResources(session, 1, files, 0, None, 0, None)
        if result:
            raise ctypes.WinError(result)
        needed = wintypes.UINT()
        count = wintypes.UINT(8)
        reason = wintypes.DWORD()
        processes = (ProcessInfo * count.value)()
        result = restart.RmGetList(session, ctypes.byref(needed), ctypes.byref(count), processes, ctypes.byref(reason))
        if result:
            raise ctypes.WinError(result)
        return {processes[index].process.pid for index in range(count.value)}
    finally:
        restart.RmEndSession(session)


def process_tree():
    result = subprocess.run(
        ['powershell.exe', '-NoProfile', '-NonInteractive', '-Command',
         "[Console]::OutputEncoding = [Text.Encoding]::UTF8; "
         "Get-CimInstance Win32_Process -ErrorAction Stop | Where-Object { $_.Name -in 'ChatGPT.exe','Codex.exe' } | "
         'Select-Object ProcessId,ParentProcessId,ExecutablePath | ConvertTo-Json -Compress'],
        capture_output=True, encoding='utf-8', errors='replace', timeout=10, check=True,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    rows = json.loads(result.stdout) if result.stdout.strip() else []
    if isinstance(rows, dict):
        rows = [rows]
    return {row['ProcessId']: row for row in rows}


def is_desktop_process(pid, processes):
    seen = set()
    while pid in processes and pid not in seen:
        seen.add(pid)
        row = processes[pid]
        executable = Path(row.get('ExecutablePath') or '')
        if (executable.name.lower() in ('chatgpt.exe', 'codex.exe') and
                executable.parent.name.lower() == 'app' and
                executable.parent.parent.name.lower().startswith('openai.codex_')):
            return True
        pid = row['ParentProcessId']
    return False


def require_desktop_owner(thread_id):
    if os.name != 'nt':
        raise RuntimeError('仅支持验证 Windows 上的 Codex 桌面会话。')
    try:
        uuid.UUID(thread_id)
    except ValueError as error:
        raise RuntimeError('目标会话缺少有效的本地 Codex 会话 ID。') from error
    codex_home = Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex')
    lock_path = codex_home / 'thread-writer-locks' / f'{thread_id}.lock'
    deadline = time.monotonic() + 35
    diagnostic = 'Codex 桌面端尚未加载目标会话。'
    while time.monotonic() < deadline:
        try:
            owners = file_users(lock_path)
            if owners:
                processes = process_tree()
                if len(owners) == 1 and all(is_desktop_process(pid, processes) for pid in owners):
                    return
                diagnostic = '目标会话由其他 Codex 进程占用，或桌面端归属无法确认。'
        except (OSError, ValueError, subprocess.SubprocessError):
            diagnostic = 'Windows 暂时无法验证目标会话由 Codex 桌面端持有。'
        time.sleep(2)
    raise RuntimeError(f'{diagnostic} 请在 Codex 桌面端打开原会话后重试。')
