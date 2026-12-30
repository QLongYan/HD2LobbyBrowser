# -*- coding: utf-8 -*-
"""Windows 内存优化（PCL2 同款机制，纯 ctypes，无第三方依赖）

实现原理（参考 PCL2 的“内存优化”，不改动 PCL2 本身）：
  1. 打开当前进程令牌，启用 SeProfileSingleProcessPrivilege（只有提升后的管理员令牌才有）；
  2. 依次调用 ntdll!NtSetSystemInformation(80, &cmd, 4)，cmd = 2 / 3 / 4：
       2 -> MemoryEmptyWorkingSets   清空各进程工作集
       3 -> MemoryFlushModifiedList  把修改页刷回磁盘（机械盘上卡顿主要来自这一步）
       4 -> MemoryPurgeStandbyList   清空备用列表（文件缓存）
  3. 当前进程不是管理员时，用 ShellExecuteExW("runas") 重新拉起自身并带
     --memory-optimize 参数（会弹 UAC）；子进程优化完把自己的“可用物理内存增量(KB)”
     当退出码返回，父进程 退出码*1024 得到字节数（与 PCL2 的 --memory 协议一致）。

入口脚本 hd2lobby_app.py 必须在 import webview 之前处理 --memory-optimize，
因此本模块只依赖标准库，import 很轻。
"""
import ctypes
import ctypes.wintypes as wt
import os
import sys
import threading
import time

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------
SE_PRIVILEGE_ENABLED = 0x00000002
TOKEN_ADJUST_PRIVILEGES = 0x00000020
TOKEN_QUERY = 0x00000008
ERROR_NOT_ALL_ASSIGNED = 1300          # AdjustTokenPrivileges 返回 TRUE 但权限没拿到
ERROR_CANCELLED = 1223                 # 用户在 UAC 弹窗点了「否」

SYSTEM_MEMORY_LIST_INFORMATION = 80    # SYSTEM_INFORMATION_CLASS = 0x50
MEMORY_COMMANDS = (
    (2, "MemoryEmptyWorkingSets"),
    (3, "MemoryFlushModifiedList"),
    (4, "MemoryPurgeStandbyList"),
)
PRIVILEGE_NAME = "SeProfileSingleProcessPrivilege"

HELPER_FLAG = "--memory-optimize"      # 提权子进程参数（对应 PCL2 的 --memory）
SHELL_SUCCESS = 32                     # ShellExecuteEx 成功时返回值 > 32

# 同一次只能跑一个优化流程（手动点「立即优化」与启动前的自动优化共用这把锁）
_OPT_LOCK = threading.RLock()


# ---------------------------------------------------------------------------
# Win32 结构体
# ---------------------------------------------------------------------------
class LUID(ctypes.Structure):
    _fields_ = [("LowPart", wt.DWORD), ("HighPart", wt.LONG)]


class LUID_AND_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("Luid", LUID), ("Attributes", wt.DWORD)]


class TOKEN_PRIVILEGES(ctypes.Structure):
    """对应 PCL2 里的 PrivilegeToken：4 字节计数 + 12 字节 LUID_AND_ATTRIBUTES = 16 字节。"""
    _fields_ = [("PrivilegeCount", wt.DWORD), ("Privileges", LUID_AND_ATTRIBUTES * 1)]


class SHELLEXECUTEINFOW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.DWORD), ("fMask", wt.ULONG), ("hwnd", wt.HWND),
        ("lpVerb", wt.LPCWSTR), ("lpFile", wt.LPCWSTR), ("lpParameters", wt.LPCWSTR),
        ("lpDirectory", wt.LPCWSTR), ("nShow", ctypes.c_int), ("hInstApp", wt.HINSTANCE),
        ("lpIDList", ctypes.c_void_p), ("lpClass", wt.LPCWSTR), ("hkeyClass", wt.HKEY),
        ("dwHotKey", wt.DWORD), ("hIcon", wt.HANDLE), ("hProcess", wt.HANDLE),
    ]


class MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [
        ("dwLength", wt.DWORD), ("dwMemoryLoad", wt.DWORD),
        ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
        ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
        ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
        ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
    ]


# ---------------------------------------------------------------------------
# Win32 API 绑定（use_last_error=True 才能用 ctypes.get_last_error 拿错误码）
# ---------------------------------------------------------------------------
ntdll = ctypes.WinDLL("ntdll", use_last_error=True)
advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
shell32 = ctypes.WinDLL("shell32", use_last_error=True)

# 签名对应 PCL2 的 P/Invoke：UInt32 NtSetSystemInformation(Int32, IntPtr, Int32)
ntdll.NtSetSystemInformation.argtypes = [wt.ULONG, ctypes.c_void_p, wt.ULONG]
ntdll.NtSetSystemInformation.restype = wt.ULONG

advapi32.OpenProcessToken.argtypes = [wt.HANDLE, wt.DWORD, ctypes.POINTER(wt.HANDLE)]
advapi32.OpenProcessToken.restype = wt.BOOL
advapi32.LookupPrivilegeValueW.argtypes = [wt.LPCWSTR, wt.LPCWSTR, ctypes.POINTER(LUID)]
advapi32.LookupPrivilegeValueW.restype = wt.BOOL
advapi32.AdjustTokenPrivileges.argtypes = [
    wt.HANDLE, wt.BOOL, ctypes.POINTER(TOKEN_PRIVILEGES), wt.DWORD, ctypes.c_void_p, ctypes.c_void_p]
advapi32.AdjustTokenPrivileges.restype = wt.BOOL

kernel32.GetCurrentProcess.restype = wt.HANDLE
kernel32.CloseHandle.argtypes = [wt.HANDLE]
kernel32.CloseHandle.restype = wt.BOOL
kernel32.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
kernel32.WaitForSingleObject.restype = wt.DWORD
kernel32.GetExitCodeProcess.argtypes = [wt.HANDLE, ctypes.POINTER(wt.DWORD)]
kernel32.GetExitCodeProcess.restype = wt.BOOL
kernel32.GlobalMemoryStatusEx.argtypes = [ctypes.POINTER(MEMORYSTATUSEX)]
kernel32.GlobalMemoryStatusEx.restype = wt.BOOL

shell32.IsUserAnAdmin.restype = wt.BOOL
shell32.ShellExecuteExW.argtypes = [ctypes.c_void_p]
shell32.ShellExecuteExW.restype = wt.BOOL

SEE_MASK_NOCLOSEPROCESS = 0x00000040
SEE_MASK_FLAG_NO_UI = 0x00000400
WAIT_OBJECT_0 = 0
INFINITE = 0xFFFFFFFF


# ---------------------------------------------------------------------------
# 基础查询
# ---------------------------------------------------------------------------
def is_admin():
    """当前令牌是否已提升（在管理员组里但没经过 UAC 提升不算）。"""
    try:
        return bool(shell32.IsUserAnAdmin())
    except Exception:
        return False


def available_bytes():
    """当前可用物理内存（字节），对应 PCL2 的 Computer.Info.AvailablePhysicalMemory。"""
    st = MEMORYSTATUSEX()
    st.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
    if not kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
        raise OSError("GlobalMemoryStatusEx 失败: %s" % ctypes.get_last_error())
    return int(st.ullAvailPhys)


def format_bytes(n):
    """把字节数格式化成 GB / MB 文本（给日志和兜底提示用）。"""
    try:
        n = float(n)
    except Exception:
        return "—"
    if n >= 1024 ** 3:
        return "%.1f GB" % (n / 1024.0 ** 3)
    if n >= 1024 ** 2:
        return "%.0f MB" % (n / 1024.0 ** 2)
    return "%.0f KB" % (n / 1024.0)


# ---------------------------------------------------------------------------
# 核心 1：启用权限
# ---------------------------------------------------------------------------
def _enable_privilege():
    """打开自身令牌的 SeProfileSingleProcessPrivilege；返回 (token, luid)，调用方负责 CloseHandle。
    失败抛 PermissionError(消息, win32_error)。"""
    token = wt.HANDLE()
    if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(),
                                     TOKEN_ADJUST_PRIVILEGES | TOKEN_QUERY,
                                     ctypes.byref(token)):
        raise PermissionError("OpenProcessToken 失败", ctypes.get_last_error())
    try:
        luid = LUID()
        if not advapi32.LookupPrivilegeValueW(None, PRIVILEGE_NAME, ctypes.byref(luid)):
            raise PermissionError("LookupPrivilegeValue 失败", ctypes.get_last_error())
        tp = TOKEN_PRIVILEGES()
        tp.PrivilegeCount = 1
        tp.Privileges[0].Luid = luid
        tp.Privileges[0].Attributes = SE_PRIVILEGE_ENABLED
        ctypes.set_last_error(0)
        ok = advapi32.AdjustTokenPrivileges(
            token, False, ctypes.byref(tp), ctypes.sizeof(TOKEN_PRIVILEGES), None, None)
        err = ctypes.get_last_error()
        # 该 API 即使权限没授予也会返回 TRUE，必须再看 GetLastError 是否 1300
        if not ok or err == ERROR_NOT_ALL_ASSIGNED:
            raise PermissionError("AdjustTokenPrivileges 未授予权限", err)
        return token, luid
    except Exception:
        kernel32.CloseHandle(token)
        raise


# ---------------------------------------------------------------------------
# 核心 2：依次发 2/3/4 三个内存列表命令
# ---------------------------------------------------------------------------
def optimize_in_process(progress=None):
    """在已提升的进程里执行优化；失败抛 OSError/PermissionError。
    progress(phase)：'enable' -> 'cmd:2' -> 'cmd:3' -> 'cmd:4'（仅用于界面显示阶段）。"""
    token, _luid = _enable_privilege()
    try:
        for command, _name in MEMORY_COMMANDS:
            if progress:
                try:
                    progress("cmd:%d" % command)
                except Exception:
                    pass
            # 命令值要按「指向 4 字节整数的指针」传给内核，不能直接传值
            value = wt.ULONG(command)
            status = int(ntdll.NtSetSystemInformation(
                SYSTEM_MEMORY_LIST_INFORMATION, ctypes.byref(value), ctypes.sizeof(value))) & 0xFFFFFFFF
            if status != 0:
                raise OSError("内存优化命令 %d 失败，NTSTATUS=0x%08X" % (command, status))
    finally:
        kernel32.CloseHandle(token)


# ---------------------------------------------------------------------------
# 核心 3：提权子进程
# ---------------------------------------------------------------------------
def _helper_command_line():
    """构造提权子进程命令行。
    打包后（PyInstaller）：同目录 exe + --memory-optimize；
    源码运行：当前 python + hd2lobby_app.py + --memory-optimize。"""
    flag = HELPER_FLAG
    if getattr(sys, "frozen", False):
        return sys.executable, flag
    app_entry = os.path.join(os.path.dirname(os.path.abspath(__file__)), "hd2lobby_app.py")
    return sys.executable, '"%s" %s' % (app_entry, flag)


def run_elevated_helper(timeout_ms=180000):
    """以 runas 拉起自身并等它退出，返回退出码（字节增量换算见调用方）。
    UAC 被拒：抛 PermissionError(..., 1223)；超时抛 TimeoutError。"""
    exe, params = _helper_command_line()
    sei = SHELLEXECUTEINFOW()
    sei.cbSize = ctypes.sizeof(SHELLEXECUTEINFOW)
    sei.fMask = SEE_MASK_NOCLOSEPROCESS | SEE_MASK_FLAG_NO_UI
    sei.lpVerb = "runas"
    sei.lpFile = exe
    sei.lpParameters = params
    sei.nShow = 1                              # SW_SHOWNORMAL
    ctypes.set_last_error(0)
    if not shell32.ShellExecuteExW(ctypes.byref(sei)):
        raise PermissionError("ShellExecuteEx(runas) 失败", ctypes.get_last_error())
    try:
        if kernel32.WaitForSingleObject(sei.hProcess, timeout_ms) != WAIT_OBJECT_0:
            raise TimeoutError("内存优化子进程超时")
        code = wt.DWORD()
        if not kernel32.GetExitCodeProcess(sei.hProcess, ctypes.byref(code)):
            raise OSError("GetExitCodeProcess 失败: %s" % ctypes.get_last_error())
        return int(code.value)
    finally:
        kernel32.CloseHandle(sei.hProcess)


# ---------------------------------------------------------------------------
# 对外：执行一次内存优化（阻塞；手动优化与启动前自动优化都走这里）
# ---------------------------------------------------------------------------
def run_memory_optimize(progress=None):
    """返回 {"ok": True, "delta": 字节, "mode": "self"|"elevated"}
    或 {"ok": False, "error": "canceled"|"failed", "detail": "..."}。
    progress(phase)：'work'（本进程直接优化）/ 'elevate'（正在请求管理员授权并等待子进程）。"""
    with _OPT_LOCK:
        before = available_bytes()
        if is_admin():
            if progress:
                try:
                    progress("work")
                except Exception:
                    pass
            try:
                optimize_in_process()
            except Exception as exc:
                return {"ok": False, "error": "failed", "detail": str(exc)[:160]}
            after = available_bytes()
            return {"ok": True, "delta": max(0, after - before), "mode": "self"}
        if progress:
            try:
                progress("elevate")
            except Exception:
                pass
        try:
            code = run_elevated_helper()
        except PermissionError as exc:
            err = exc.args[1] if len(exc.args) > 1 else None
            if err == ERROR_CANCELLED:
                return {"ok": False, "error": "canceled", "detail": "UAC canceled"}
            return {"ok": False, "error": "failed", "detail": str(exc)[:160]}
        except Exception as exc:
            return {"ok": False, "error": "failed", "detail": str(exc)[:160]}
        if code == 0xFFFFFFFF:                 # 子进程内部失败：exit(-1)
            return {"ok": False, "error": "failed", "detail": "helper failed"}
        # 子进程退出码 = 可用内存增量(KB)；0 表示没有增加
        return {"ok": True, "delta": int(code) * 1024, "mode": "elevated"}


def helper_main():
    """--memory-optimize 入口：静默优化，退出码 = 可用内存增量(KB)，失败返回 -1。"""
    try:
        before = available_bytes()
        optimize_in_process()
        after = available_bytes()
    except Exception as exc:
        try:
            base = os.path.dirname(os.path.abspath(sys.executable)) if getattr(sys, "frozen", False) \
                else os.path.dirname(os.path.abspath(__file__))
            with open(os.path.join(base, "memory_optimize.log"), "a", encoding="utf-8") as fh:
                fh.write("%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), exc))
        except Exception:
            pass
        return -1
    if after <= before:
        return 0
    return min(int(round((after - before) / 1024.0)), 0x7FFFFFFF)
