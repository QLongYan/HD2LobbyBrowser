# -*- coding: utf-8 -*-
"""HD2 大厅搜索器 —— 独立窗口版入口

起本地 HTTP 服务（复用 hd2_lobby_browser 的全部接口与页面），
再用 WebView2 开一个独立窗口显示它；支持全局快捷键唤起。

不注入、不读游戏内存、不碰 EAC。
"""
import sys

# ---- 内存优化提权子进程：必须在 import webview 之前直接返回 ----
# （对应 PCL2 的 --memory 静默模式；import webview 会拖一大堆依赖，子进程不需要也不该加载）
if "--memory-optimize" in sys.argv[1:]:
    import memopt
    sys.exit(memopt.helper_main())

# ---- 启动游戏中继进程：等主程序退出 → 等 Steam 放掉 553850 → rungameid → 等游戏 → 重开搜索器 ----
# 同样必须在 import webview 之前执行（中继不加载界面/SteamAPI，只用标准库）。
if "--launch-game-helper" in sys.argv[1:] or "--launch-game-watch" in sys.argv[1:]:
    import launch_helper
    sys.exit(launch_helper.helper_main(sys.argv[1:]))

# ---- 轻量 helper：拉起游戏 ----
# 必须在 import webview 之前返回：webview 会拖 clr_loader → cffi_backend，
# PyInstaller 的 helper 进程里缺这个模块会直接崩（用户看到 "Failed to create a .NET runtime"）。
import ctypes
import ctypes.wintypes as wt
import json
import os
import socket
import subprocess
import threading
import time
import traceback

import webview

import hd2_lobby_browser as core

TITLE = "HD2 大厅搜索器"
HOTKEY_LABEL = "Ctrl+Alt+H"

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_NOREPEAT = 0x4000
WM_HOTKEY = 0x0312
VK_H = 0x48
SW_RESTORE = 9
SW_SHOW = 5
HWND_TOPMOST = -1
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_SHOWWINDOW = 0x0040
SWP_FRAMECHANGED = 0x0020

window_ref = {"w": None}


def _find_window(title, visible_only=True):
    """按标题枚举；visible_only=True 取可见窗口里面积最大的。"""
    found = []

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def enum_proc(h, lparam):
        n = user32.GetWindowTextLengthW(h)
        if n:
            buf = ctypes.create_unicode_buffer(n + 1)
            user32.GetWindowTextW(h, buf, n + 1)
            if buf.value == title and (not visible_only or user32.IsWindowVisible(h)):
                r = wt.RECT()
                user32.GetWindowRect(h, ctypes.byref(r))
                found.append(((r.right - r.left) * (r.bottom - r.top), h))
        return True

    user32.EnumWindows(enum_proc, 0)
    found.sort(reverse=True)
    return found[0][1] if found else 0


def find_hwnd():
    return _find_window(TITLE, True)


def bring_forward():
    """把窗口提到最前（对无边框全屏游戏也有效），并抢焦点。"""
    hwnd = find_hwnd()
    if not hwnd:
        return
    user32.ShowWindow(hwnd, SW_RESTORE)
    user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0,
                        SWP_NOSIZE | SWP_NOMOVE | SWP_SHOWWINDOW)
    fg = user32.GetForegroundWindow()
    if fg and fg != hwnd:
        tid_fg = user32.GetWindowThreadProcessId(fg, None)
        tid_me = kernel32.GetCurrentThreadId()
        tid_win = user32.GetWindowThreadProcessId(hwnd, None)
        for tid in (tid_win, tid_fg):
            if tid and tid != tid_me:
                user32.AttachThreadInput(tid_me, tid, True)
        user32.SetForegroundWindow(hwnd)
        user32.SetFocus(hwnd)
        for tid in (tid_win, tid_fg):
            if tid and tid != tid_me:
                user32.AttachThreadInput(tid_me, tid, False)
    else:
        user32.SetForegroundWindow(hwnd)
    user32.BringWindowToTop(hwnd)


def toggle_window():
    hwnd = find_hwnd()
    if not hwnd:
        return
    if user32.IsIconic(hwnd):
        bring_forward()
    elif user32.GetForegroundWindow() == hwnd:
        user32.ShowWindow(hwnd, 6)      # SW_MINIMIZE
    else:
        bring_forward()


def hotkey_thread():
    """线程级 RegisterHotKey（hwnd=None）+ 消息循环；Ctrl+Alt+H 全局生效。"""
    for _ in range(60):                 # 等窗口出现
        if find_hwnd():
            break
        time.sleep(0.2)
    ok = user32.RegisterHotKey(None, 1, MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, VK_H)
    try:
        base = os.path.dirname(os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__))
        with open(os.path.join(base, "hotkey.log"), "w", encoding="utf-8") as fh:
            fh.write("RegisterHotKey=%s\n" % ok)
    except Exception:
        pass
    if not ok:
        return
    msg = wt.MSG()
    while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
        if msg.message == WM_HOTKEY:
            try:
                toggle_window()
            except Exception:
                pass


_icon_keepalive = []                     # 防止 HICON 被回收（窗口 / 任务栏还要继续用）


def apply_window_icon(hwnd):
    """把标题栏 / 任务栏 / Alt+Tab 的默认 Python 图标换成软件图标。
    打包运行：从自身 exe 的内嵌图标资源提取；源码运行：读同目录 app.ico。失败静默跳过。"""
    try:
        shell32 = ctypes.WinDLL("shell32")
        shell32.ExtractIconExW.argtypes = [wt.LPCWSTR, ctypes.c_int,
                                           ctypes.POINTER(ctypes.c_void_p),
                                           ctypes.POINTER(ctypes.c_void_p), wt.UINT]
        shell32.ExtractIconExW.restype = wt.UINT
        if getattr(sys, "frozen", False):
            src = sys.executable
        else:
            src = os.path.join(os.path.dirname(os.path.abspath(__file__)), "app.ico")
        big = ctypes.c_void_p()
        small = ctypes.c_void_p()
        shell32.ExtractIconExW(src, 0, ctypes.byref(big), ctypes.byref(small), 1)
        hbig = big.value or small.value or 0
        hsmall = small.value or big.value or 0
        if not hbig:
            return
        user32.SendMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
        user32.SendMessageW.restype = ctypes.c_ssize_t
        WM_SETICON = 0x0080
        user32.SendMessageW(hwnd, WM_SETICON, 0, hbig)      # ICON_BIG（任务栏 / Alt+Tab）
        user32.SendMessageW(hwnd, WM_SETICON, 1, hsmall)    # ICON_SMALL（标题栏）
        user32.SendMessageW(hwnd, WM_SETICON, 2, hsmall)    # ICON_SMALL2
        try:                                                 # 同步窗口类图标，避免某些场景回落到默认图标
            set_cls = getattr(user32, "SetClassLongPtrW", user32.SetClassLongW)
            set_cls.argtypes = [wt.HWND, ctypes.c_int, ctypes.c_ssize_t]
            set_cls.restype = ctypes.c_ssize_t
            set_cls(hwnd, -14, hbig)                         # GCLP_HICON
            set_cls(hwnd, -34, hsmall)                       # GCLP_HICONSM
        except Exception:
            pass
        _icon_keepalive.extend([hbig, hsmall])
    except Exception:
        pass


def dark_titlebar():
    """把系统标题栏改成深色（去掉白色标题栏）：Win10 1809+ 用 DWMWA_USE_IMMERSIVE_DARK_MODE，
    Win11 再设标题栏底色 = 界面深色 #27313e、文字白色；老系统不支持就静默跳过。
    顺带把窗口图标换成软件图标。"""
    hwnd = 0
    for _ in range(120):                 # 等窗口真正出现
        hwnd = find_hwnd()
        if hwnd:
            break
        time.sleep(0.25)
    if not hwnd:
        return
    apply_window_icon(hwnd)
    try:
        dwm = ctypes.WinDLL("dwmapi")
        one = ctypes.c_int(1)
        # 20 = DWMWA_USE_IMMERSIVE_DARK_MODE（Win10 2004+ / Win11），19 = 早期 Win10 的同一属性
        dwm.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(one), ctypes.sizeof(one))
        dwm.DwmSetWindowAttribute(hwnd, 19, ctypes.byref(one), ctypes.sizeof(one))
        # Win11：35 = DWMWA_CAPTION_COLOR（0x00BBGGRR = #27313e），36 = DWMWA_TEXT_COLOR（白）
        cap = ctypes.c_uint(0x003E3127)
        txt = ctypes.c_uint(0x00FFFFFF)
        dwm.DwmSetWindowAttribute(hwnd, 35, ctypes.byref(cap), ctypes.sizeof(cap))
        dwm.DwmSetWindowAttribute(hwnd, 36, ctypes.byref(txt), ctypes.sizeof(txt))
    except Exception:
        pass
    try:                                  # 让标题栏立刻重绘
        user32.SetWindowPos(hwnd, 0, 0, 0, 0, 0, SWP_NOSIZE | SWP_NOMOVE | SWP_FRAMECHANGED)
    except Exception:
        pass


def start_server():
    port = core.pick_port()
    srv = core.ThreadingHTTPServer(("127.0.0.1", port), core.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return port



def main():
    core.cleanup_old()                  # 清掉上次升级留下的 .old
    core.spawn_launch_watcher()         # 必须在 SteamAPI 初始化之前：等待型中继先出生，才不被 Steam 算作游戏子进程
    core.STEAM = core.SteamLobbies()
    core.LATENCY = core.Latency()
    core.STATS = core.PlanetStats()
    core.FAILS = core.JoinFailures()
    core.PLATFORM = core.PlatformIndex(core.STEAM)
    core.WAR = core.WarEffects()
    core.WAR.warm()                     # 星球变种（战争状态），后台每 5 分钟刷一次
    core.warm_effect_catalog()          # 行动变量/效果名称目录：启动拉一次，之后每 6 小时（不用重打 exe）
    if core.STEAM.ok:
        core.LATENCY.warm()
        core.STATS.warm()

    # 启动即查最新版（后台线程，不阻塞窗口）
    threading.Thread(target=core.check_update, daemon=True).start()

    port = start_server()
    url = "http://127.0.0.1:%d/" % port

    w = webview.create_window(
        TITLE, url,
        width=1360, height=820, min_size=(1000, 600),
        background_color="#12151a",
        text_select=True,
    )
    window_ref["w"] = w

    threading.Thread(target=hotkey_thread, daemon=True).start()
    threading.Thread(target=core.attach_quit_loop, daemon=True).start()   # 依附启动时：游戏退出 → 本软件退出
    threading.Timer(2.0, bring_forward).start()

    threading.Thread(target=dark_titlebar, daemon=True).start()   # 深色标题栏（白边→深色）
    webview.start(gui="edgechromium", debug=False)
    try:
        core.STEAM.shutdown()
    except Exception:
        pass


if __name__ == "__main__":
    try:
        main()
    except Exception:
        try:
            base = os.path.dirname(os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__))
            with open(os.path.join(base, "startup_error.log"), "w", encoding="utf-8") as fh:
                fh.write(traceback.format_exc())
        except Exception:
            pass
        raise
