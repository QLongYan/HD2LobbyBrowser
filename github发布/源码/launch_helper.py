# -*- coding: utf-8 -*-
"""「启动游戏」中继进程（不加载 webview、不加载 SteamAPI、不开窗口）

为什么需要它（2026-12-30 日志定位）：
  同一进程里把 SteamAPI 从 553850 切到 480 再调 steam://rungameid/553850 时，
  Steam 仍把该 PID 记作 553850 的“上一游戏进程”（content_log 里 553850 一直 App Running），
  LaunchApp 会卡在 WaitingPrevProcess 约 5 秒后报 AppError_16（游戏正在运行）。
  只有主程序进程退出，Steam 才会真正放掉 553850；所以启动流程改为：

  主程序（先做可选内存优化）→ 起本中继 → 主程序退出
      → 中继等主程序进程消失
      → 中继等 Steam 的 Apps/553850/Running 标志变 0（退出后通常 ~2 秒）
      → 再用 steam://rungameid/553850 唤起 Steam 启动游戏
      → 等 helldivers2.exe 出现（上限 90 秒）
      → 检测到后再等 5 秒 → 重新打开搜索器

  任何一步失败：弹一个系统小提示（不阻塞搜索器重开），然后照样重新打开搜索器。
本模块只依赖标准库；由 hd2lobby_app.py 顶部在 import webview 之前调用。
"""
import ctypes
import ctypes.wintypes as wt
import os
import subprocess
import sys
import time

APP_ID = 553850
GAME_EXE = b"helldivers2.exe"
WAIT_GAME_SEC = 90.0            # 等 helldivers2.exe 的上限
SETTLE_SEC = 5.0                # 检测到游戏进程后再等 5 秒才重开搜索器
PARENT_WAIT_SEC = 20.0          # 等旧主程序进程退出的上限
STEAM_CLEAR_TIMEOUT = 20.0      # 等 Steam 清掉 553850 Running 标记的上限（实测退出后约 5 秒）
STEAM_SETTLE_SEC = 0.6          # Running 清零后再稳一下，确保 LaunchApp 看不到上一进程

FLAG_HELPER = "--launch-game-helper"
FLAG_WATCH = "--launch-game-watch"   # 启动时预启动的等待进程：看到触发文件后执行拉起

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
DETACHED = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
NEW_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
SYNCHRONIZE = 0x00100000
WAIT_OBJECT_0 = 0
INFINITE = 0xFFFFFFFF

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
user32 = ctypes.WinDLL("user32", use_last_error=True)

kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
kernel32.OpenProcess.restype = wt.HANDLE
kernel32.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
kernel32.WaitForSingleObject.restype = wt.DWORD
kernel32.CloseHandle.argtypes = [wt.HANDLE]
kernel32.CloseHandle.restype = wt.BOOL
kernel32.CreateToolhelp32Snapshot.argtypes = [wt.DWORD, wt.DWORD]
kernel32.CreateToolhelp32Snapshot.restype = wt.HANDLE
kernel32.Process32First.argtypes = [wt.HANDLE, ctypes.c_void_p]
kernel32.Process32First.restype = wt.BOOL
kernel32.Process32Next.argtypes = [wt.HANDLE, ctypes.c_void_p]
kernel32.Process32Next.restype = wt.BOOL


class _PROCESSENTRY32(ctypes.Structure):
    _fields_ = [
        ("dwSize", wt.DWORD), ("cntUsage", wt.DWORD), ("th32ProcessID", wt.DWORD),
        ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
        ("th32ModuleID", wt.DWORD), ("cntThreads", wt.DWORD),
        ("th32ParentProcessID", wt.DWORD), ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", wt.DWORD), ("szExeFile", ctypes.c_char * 260),
    ]


def message(text):
    """系统小提示框（带信息图标、置顶），只用于中继阶段的失败提醒。"""
    try:
        user32.MessageBoxW(None, str(text), "HD2 大厅搜索器", 0x00000040 | 0x00001000)
    except Exception:
        pass


def _log(text):
    """仅当设置了环境变量 HD2_LAUNCH_HELPER_LOG 时写一行日志（用于排查/验证，不影响正常使用）。"""
    path = os.environ.get("HD2_LAUNCH_HELPER_LOG") or ""
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("%s %s\n" % (time.strftime("%H:%M:%S"), text))
    except Exception:
        pass


def _app_running_flag(appid=APP_ID):
    """Steam 的 HKCU\\Software\\Valve\\Steam\\Apps\\<id>\\Running：True/False，读不到返回 None。"""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Valve\Steam\Apps\%d" % int(appid)) as k:
            return bool(winreg.QueryValueEx(k, "Running")[0])
    except FileNotFoundError:
        return False
    except Exception:
        return None


def wait_pid_exit(pid, timeout=PARENT_WAIT_SEC):
    """等主程序进程彻底退出（WaitForSingleObject 挂内核等待，不占 CPU）。"""
    try:
        pid = int(pid)
    except Exception:
        return True
    if pid <= 0:
        return True
    handle = kernel32.OpenProcess(SYNCHRONIZE, False, pid)
    if not handle:
        return True                       # 进程已经没了
    try:
        kernel32.WaitForSingleObject(handle, int(timeout * 1000))
        return True
    except Exception:
        return True
    finally:
        kernel32.CloseHandle(handle)


def wait_steam_released(timeout=STEAM_CLEAR_TIMEOUT):
    """等 Steam 把 553850 的“运行中”清 0。返回 True=已释放/无法读取（按已释放处理）。"""
    t0 = time.time()
    unknown = 0
    while time.time() - t0 < timeout:
        flag = _app_running_flag(APP_ID)
        if flag is False:
            return True
        if flag is None:                  # 注册表读不到：不无限等，给固定等待兜底
            unknown += 1
            if unknown >= 4:
                return True
        time.sleep(0.12)
    return False


def _proc_names():
    """当前进程名集合（小写 bytes）。Toolhelp 快照，不起子进程、不弹黑框。"""
    names = set()
    try:
        snap = kernel32.CreateToolhelp32Snapshot(0x00000002, 0)
        if not snap or snap == ctypes.c_void_p(-1).value:
            return names
        entry = _PROCESSENTRY32()
        entry.dwSize = ctypes.sizeof(_PROCESSENTRY32)
        try:
            ok = kernel32.Process32First(snap, ctypes.byref(entry))
            while ok:
                names.add(bytes(entry.szExeFile).lower())
                ok = kernel32.Process32Next(snap, ctypes.byref(entry))
        finally:
            kernel32.CloseHandle(snap)
    except Exception:
        pass
    return names


def game_running():
    """helldivers2.exe 是否在运行。"""
    return GAME_EXE in _proc_names()


def fresh_child_env():
    """给新启动的 exe 一份干净的环境：清掉 PyInstaller onefile 注入的 _PYI_* 变量并
    设 PYINSTALLER_RESET_ENVIRONMENT=1，否则新进程会把自己当成当前进程的子进程复用 _MEI 目录而失败。"""
    env = os.environ.copy()
    for k in list(env.keys()):
        if k.startswith("_PYI_"):
            env.pop(k, None)
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    return env


def relaunch_app():
    """重新打开大厅搜索器（不经过中继参数）。"""
    try:
        if getattr(sys, "frozen", False):
            exe = os.path.abspath(sys.executable)
            cmd, cwd = [exe], os.path.dirname(exe)
        else:
            app = os.path.join(os.path.dirname(os.path.abspath(__file__)), "hd2lobby_app.py")
            cmd, cwd = [sys.executable, app], os.path.dirname(app)
        subprocess.Popen(cmd, cwd=cwd, close_fds=True, creationflags=NO_WINDOW,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         env=fresh_child_env())
        return True
    except Exception:
        return False


def _parse_pid(argv):
    try:
        i = list(argv).index(FLAG_HELPER)
        return int(argv[i + 1])
    except Exception:
        return 0


def watcher_wait(parent_pid, trigger_path, poll=0.12):
    """等待主程序写触发文件（返回 True），或主程序正常退出（返回 False）。
    本进程必须由主程序在 SteamAPI 初始化【之前】启动：Steam 只跟踪初始化之后出生的子进程，
    预启动的中继不会被算作游戏的子进程，所以主程序退出后 Steam 能正常清掉 553850 状态。"""
    handle = None
    try:
        handle = kernel32.OpenProcess(SYNCHRONIZE, False, int(parent_pid))
    except Exception:
        handle = None
    try:
        while True:
            if os.path.exists(trigger_path):
                try:
                    os.remove(trigger_path)
                except Exception:
                    pass
                return True
            if handle:
                if kernel32.WaitForSingleObject(handle, 0) == WAIT_OBJECT_0:
                    if os.path.exists(trigger_path):      # 退出前一刻刚写下的触发文件
                        try:
                            os.remove(trigger_path)
                        except Exception:
                            pass
                        return True
                    return False                           # 主程序正常退出，没有启动请求
            elif parent_pid:
                return False                               # 拿不到主程序句柄且没触发：直接退出
            time.sleep(poll)
    finally:
        if handle:
            kernel32.CloseHandle(handle)


def helper_main(argv=None):
    """中继入口：
      --launch-game-watch <parent_pid> <trigger_path>   启动时预启动的等待模式（主流程用这个）
      --launch-game-helper <parent_pid>                 直接执行模式（调试/兼容）
    """
    argv = list(sys.argv[1:] if argv is None else argv)
    if FLAG_WATCH in argv:
        try:
            i = argv.index(FLAG_WATCH)
            parent_pid = int(argv[i + 1])
            trigger_path = argv[i + 2]
        except Exception:
            return 0
        if not watcher_wait(parent_pid, trigger_path):
            return 0
        return _launch_sequence(parent_pid)
    if FLAG_HELPER in argv:
        return _launch_sequence(_parse_pid(argv))
    return 0


def _launch_sequence(parent_pid):
    """真正干活的流程：等主程序退出 → 等 Steam 放掉 553850 → rungameid → 等游戏 → 5 秒 → 重开搜索器。"""
    try:
        # 1) 等旧主程序退出（Steam 才会释放 553850 的进程记录）
        wait_pid_exit(parent_pid)
        # 2) 等 Steam 清掉 Running 标记；超时说明状态没释放，绝不能再调 rungameid（否则必报“游戏正在运行”）
        _log("parent exited, Steam Running=" + str(_app_running_flag(APP_ID)))
        if not wait_steam_released():
            _log("Steam not released -> abort")
            message("Steam 仍显示游戏正在运行，已取消启动。请稍后重试。")
            relaunch_app()
            return 0
        _log("Steam released")
        time.sleep(SETTLE_SEC)
        if os.environ.get("HD2_LAUNCH_DRY") == "1":     # 测试用：不真的唤起 Steam
            _log("dry-run: skip startfile/game wait")
            relaunch_app()
            return 0
        # 3) 通过官方协议唤起 Steam 启动《绝地潜兵2》
        try:
            _log("calling rungameid")
            os.startfile("steam://rungameid/%d" % APP_ID)
        except Exception:
            message("无法唤起 Steam，请从 Steam 手动启动游戏。")
            relaunch_app()
            return 0
        # 4) 等 helldivers2.exe 真正出现（Steam 正在启动/校验时这里会继续等）
        deadline = time.time() + WAIT_GAME_SEC
        while time.time() < deadline:
            if game_running():
                _log("helldivers2.exe detected")
                break
            time.sleep(0.25)
        else:
            _log("game not detected -> timeout")
            message("未检测到游戏启动，请从 Steam 手动启动游戏。")
            relaunch_app()
            return 0
        # 5) 检测到游戏进程后再等 5 秒，让游戏完成初始化，再重开搜索器
        time.sleep(SETTLE_SEC)
        relaunch_app()
        return 0
    except Exception:
        try:
            message("启动游戏时出现异常，请从 Steam 手动启动游戏。")
        except Exception:
            pass
        try:
            relaunch_app()
        except Exception:
            pass
        return 0
