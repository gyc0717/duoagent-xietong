#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Harness 控制台 · 全局热键守护（纯标准库，无第三方依赖）

按 Ctrl+Alt+H（被占用时自动换候选组合）→ 打开 Web 控制台 127.0.0.1:8731；
若 8731 / 8733 未在线，先调用 watchdog.py --once 拉起，再打开浏览器。

设计要点：
  1. 单实例：.hotkey.lock + msvcrt.locking，抢不到就退出，不重复注册热键；
  2. 热键候选：Ctrl+Alt+H → Ctrl+Alt+Shift+H → Ctrl+Alt+J → Ctrl+Alt+Shift+J，
     第一个注册成功的生效，实际组合写入 .hotkey.json；
  3. 只拉起自己的 watchdog，不碰别人进程；不强杀端口占用者；
  4. append-only 日志 hotkey.log，超 1MB 轮转一次；
  5. --install / --uninstall / --status 由 bat 调用，开机自启写用户 Startup 文件夹，
     不需要管理员权限。

用法：
    python  hotkey_daemon.py             # 前台运行（调试）
    pythonw hotkey_daemon.py             # 常驻（无黑窗口）
    python  hotkey_daemon.py --install   # 装开机自启 + 立即启动
    python  hotkey_daemon.py --uninstall # 卸自启 + 停守护
    python  hotkey_daemon.py --status    # 只读状态
"""
from __future__ import annotations

import ctypes
import json
import msvcrt
import os
import subprocess
import sys
import time
import webbrowser
from ctypes import wintypes
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent          # .../控制台
SCRIPT = Path(__file__).resolve()
WATCHDOG = ROOT / "multi-agent" / "watchdog.py"
STATE = ROOT / ".hotkey.json"
LOG = ROOT / "hotkey.log"
LOCK = ROOT / ".hotkey.lock"
STARTUP = Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / \
    "Start Menu" / "Programs" / "Startup" / "HarnessHotkey.bat"
CONSOLE_PORT = 8731
GATEWAY_PORT = 8733
URL = "http://127.0.0.1:%d/" % CONSOLE_PORT
LOG_MAX = 1024 * 1024

DETACHED = 0x00000008
NO_WINDOW = 0x08000000

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_NOREPEAT = 0x4000
WM_HOTKEY = 0x0312
VK_H = 0x48
VK_J = 0x4A

CANDIDATES = [
    ("Ctrl+Alt+H", MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, VK_H),
    ("Ctrl+Alt+Shift+H", MOD_CONTROL | MOD_ALT | MOD_SHIFT | MOD_NOREPEAT, VK_H),
    ("Ctrl+Alt+J", MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, VK_J),
    ("Ctrl+Alt+Shift+J", MOD_CONTROL | MOD_ALT | MOD_SHIFT | MOD_NOREPEAT, VK_J),
]

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)


class MSG(ctypes.Structure):
    _fields_ = [
        ("hwnd", wintypes.HWND),
        ("message", wintypes.UINT),
        ("wParam", wintypes.WPARAM),
        ("lParam", wintypes.LPARAM),
        ("time", wintypes.DWORD),
        ("pt", wintypes.POINT),
    ]


# ---------------------------------------------------------------- 工具
def log(msg: str) -> None:
    line = "%s  %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    try:
        if LOG.exists() and LOG.stat().st_size > LOG_MAX:
            LOG.replace(LOG.with_suffix(".log.1"))
        with LOG.open("a", encoding="utf-8") as f:
            f.write(line)
    except Exception:  # noqa: BLE001
        pass
    if sys.stdout and sys.stdout.isatty():
        print(line.rstrip())


def pythonw() -> str:
    exe = Path(sys.executable)
    cand = exe.with_name("pythonw.exe")
    return str(cand if cand.exists() else exe)


def port_open(port: int) -> bool:
    import socket
    s = socket.socket()
    s.settimeout(0.4)
    try:
        return s.connect_ex(("127.0.0.1", port)) == 0
    finally:
        s.close()


def read_state() -> dict:
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def write_state(**kw) -> dict:
    st = read_state()
    st.update(kw)
    try:
        tmp = STATE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(STATE)
    except Exception:  # noqa: BLE001
        pass
    return st


def acquire_lock():
    try:
        f = LOCK.open("a+")
        msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        return f
    except Exception:  # noqa: BLE001
        return None


def pid_alive(pid) -> bool:
    if not pid:
        return False
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = wintypes.HANDLE
        h = k32.OpenProcess(0x00100000, False, int(pid))  # SYNCHRONIZE
        if not h:
            return False
        try:
            return k32.WaitForSingleObject(wintypes.HANDLE(h), 0) == 0x00000102
        finally:
            k32.CloseHandle(wintypes.HANDLE(h))
    except Exception:  # noqa: BLE001
        return False


def is_our_daemon(pid) -> bool:
    """确认 PID 确实是本脚本，避免误杀复用 PID 的无关进程。"""
    if not pid:
        return False
    try:
        ps = (
            "powershell -NoProfile -Command "
            "\"(Get-CimInstance Win32_Process -Filter 'ProcessId=%s').CommandLine\"" % pid
        )
        r = subprocess.run(ps, capture_output=True, text=True, timeout=8,
                           creationflags=NO_WINDOW)
        return "hotkey_daemon.py" in (r.stdout or "")
    except Exception:  # noqa: BLE001
        return False


# ---------------------------------------------------------------- 热键动作
def open_console() -> None:
    log("[HOTKEY] 触发，检查服务 8731/8733")
    up_console = port_open(CONSOLE_PORT)
    up_gateway = port_open(GATEWAY_PORT)
    if not (up_console and up_gateway):
        if WATCHDOG.exists():
            try:
                subprocess.Popen(
                    [pythonw(), str(WATCHDOG), "--once"],
                    cwd=str(WATCHDOG.parent),
                    creationflags=DETACHED | NO_WINDOW,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
                log("[START] watchdog --once 已发出")
            except Exception as e:  # noqa: BLE001
                log("[ERROR] 拉起 watchdog 失败：%s" % e)
        else:
            log("[ERROR] watchdog 不存在：%s" % WATCHDOG)
        for _ in range(30):  # 最多等 15 秒
            time.sleep(0.5)
            up_console = port_open(CONSOLE_PORT)
            up_gateway = port_open(GATEWAY_PORT)
            if up_console and up_gateway:
                break
    log("[CHECK] 8731=%s 8733=%s" % (
        "online" if up_console else "offline",
        "online" if up_gateway else "offline"))
    try:
        webbrowser.open(URL)
    except Exception:  # noqa: BLE001
        try:
            os.startfile(URL)  # noqa: S606
        except Exception as e2:  # noqa: BLE001
            log("[ERROR] 打开浏览器失败：%s" % e2)
    st = read_state()
    write_state(triggers=int(st.get("triggers", 0)) + 1,
                last_trigger=time.strftime("%Y-%m-%d %H:%M:%S"))
    log("[OPEN] %s" % URL)


# ---------------------------------------------------------------- 守护
def run_daemon() -> int:
    lock = acquire_lock()
    if lock is None:
        log("[EXIT] 已有热键守护在运行（.hotkey.lock 被占用）")
        return 0

    chosen = None
    for label, mods, vk in CANDIDATES:
        if user32.RegisterHotKey(None, 1, mods, vk):
            chosen = (label, mods, vk)
            break
        log("[WARN] 组合被占用：%s（GetLastError=%d）"
            % (label, ctypes.get_last_error()))
    if chosen is None:
        log("[ERROR] 所有候选热键均被占用，守护退出")
        write_state(status="error", combo=None, pid=None)
        return 1

    label, _mods, _vk = chosen
    write_state(status="running", combo=label, pid=os.getpid(),
                started=time.strftime("%Y-%m-%d %H:%M:%S"),
                triggers=int(read_state().get("triggers", 0)))
    log("[BOOT] 热键守护 pid=%d combo=%s python=%s"
        % (os.getpid(), label, pythonw()))

    msg = MSG()
    try:
        while True:
            ret = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
            if ret == 0:      # WM_QUIT
                break
            if ret == -1:     # error
                log("[ERROR] GetMessage 失败")
                break
            if msg.message == WM_HOTKEY and msg.wParam == 1:
                try:
                    open_console()
                except Exception as e:  # noqa: BLE001
                    log("[ERROR] 热键动作异常：%s" % e)
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
    finally:
        user32.UnregisterHotKey(None, 1)
        log("[EXIT] 热键守护退出，已释放 %s" % label)
        try:
            lock.close()
        except Exception:  # noqa: BLE001
            pass
    return 0


# ---------------------------------------------------------------- 安装/卸载
def install() -> int:
    if not STARTUP.parent.exists():
        print("[ERROR] Startup 文件夹不存在：%s" % STARTUP.parent)
        return 1
    # gbk 编码匹配中文 Windows 的 cmd 默认代码页，避免中文路径乱码
    content = '@echo off\r\nstart "" "%s" "%s"\r\n' % (pythonw(), SCRIPT)
    STARTUP.write_bytes(content.encode("gbk"))
    print("[OK] 开机自启已写入：%s" % STARTUP)

    try:
        subprocess.Popen(
            [pythonw(), str(SCRIPT)],
            cwd=str(ROOT), creationflags=DETACHED | NO_WINDOW,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        print("[OK] 守护已启动")
    except Exception as e:  # noqa: BLE001
        print("[ERROR] 启动失败：%s" % e)
        return 1
    for _ in range(20):
        time.sleep(0.2)
        st = read_state()
        if st.get("status") == "running":
            print("[OK] 热键：%s —— 在任意界面按下即可打开控制台" % st.get("combo"))
            return 0
    print("[WARN] 守护状态未就绪，查看 %s" % LOG)
    return 0


def uninstall() -> int:
    removed = False
    try:
        if STARTUP.exists():
            STARTUP.unlink()
            removed = True
    except Exception as e:  # noqa: BLE001
        print("[ERROR] 删除自启失败：%s" % e)
    print("[OK] 开机自启已移除" if removed else "[SKIP] 开机自启不存在")

    st = read_state()
    pid = st.get("pid")
    if is_our_daemon(pid):
        try:
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            h = k32.OpenProcess(0x0001, False, int(pid))  # PROCESS_TERMINATE
            if h:
                k32.TerminateProcess(wintypes.HANDLE(h), 0)
                k32.CloseHandle(wintypes.HANDLE(h))
            print("[OK] 已停止守护 pid=%s" % pid)
        except Exception as e:  # noqa: BLE001
            print("[ERROR] 停止失败：%s" % e)
    else:
        print("[SKIP] 未发现运行中的守护（或 PID 已复用，未动其他进程）")
    write_state(status="stopped", pid=None)
    return 0


def status() -> int:
    st = read_state()
    pid = st.get("pid")
    alive = pid_alive(pid)
    state = st.get("status") or "未启动"
    if state == "running" and not alive:
        state = "已停止（PID 失效，可重新双击 安装全局热键.bat）"
    print("热键      : %s" % (st.get("combo") or "未注册"))
    print("守护状态  : %s" % state)
    print("PID       : %s (alive=%s)" % (pid, alive))
    print("开机自启  : %s" % ("已安装" if STARTUP.exists() else "未安装"))
    print("8731 控制台: %s" % ("online" if port_open(CONSOLE_PORT) else "offline"))
    print("8733 网关  : %s" % ("online" if port_open(GATEWAY_PORT) else "offline"))
    print("触发次数  : %s" % st.get("triggers", 0))
    print("最近触发  : %s" % (st.get("last_trigger") or "-"))
    print("日志      : %s" % LOG)
    return 0


def main() -> int:
    if "--install" in sys.argv:
        return install()
    if "--uninstall" in sys.argv:
        return uninstall()
    if "--status" in sys.argv:
        return status()
    return run_daemon()


if __name__ == "__main__":
    raise SystemExit(main())
