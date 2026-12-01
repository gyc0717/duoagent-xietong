#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Harness 控制台 · 看门人（纯标准库，无第三方依赖）

它解决的不是「服务会自己退出」——两个服务本来就是 serve_forever。
缺的是托管层：登录自启 + 挂了拉起 + 别乱杀别人的进程。

设计要点（对应方案 §3.1 / §6 风险节）：
  1. 单实例：.console.lock + msvcrt.locking 抢锁，抢不到直接退出；
  2. 健康 = 「自己 spawn 的 PID 还活着」且「端口能连上」，只看端口会把别人的进程当自己；
  3. 端口被非自家进程占用 → 告警，绝不强杀；
  4. 连续失败指数退避 5/10/30/60s，10 次后暂停重试并写告警；
  5. 拉起用 pythonw + DETACHED_PROCESS | CREATE_NO_WINDOW，无黑窗口；
  6. 日志 watchdog.log，超 5MB 轮转一次。

用法：
    pythonw.exe watchdog.py            # 常驻
    python  watchdog.py --once         # 检查并拉起一次后退出（排查用）
    python  watchdog.py --status       # 打印当前状态（只读）
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent          # default-workspace
LOG = ROOT / "watchdog.log"
LOCK = ROOT / ".console.lock"
PIDS = ROOT / ".pids.json"
LOG_MAX = 5 * 1024 * 1024

SERVICES = [
    {"name": "gateway",  "path": ROOT / "multi-agent" / "l3" / "gateway.py", "port": 8733},
    {"name": "console",  "path": ROOT / "harness-console" / "server.py",     "port": 8731},
]

DETACHED = 0x00000008
NO_WINDOW = 0x08000000


# ---------------------------------------------------------------- 日志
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
        try:
            print(line.rstrip())
        except Exception:  # noqa: BLE001
            pass


# ---------------------------------------------------------------- 端口 / PID
def port_open(port: int) -> bool:
    s = socket.socket()
    s.settimeout(0.5)
    try:
        return s.connect_ex(("127.0.0.1", port)) == 0
    finally:
        s.close()


def read_pids() -> dict:
    try:
        return json.loads(PIDS.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def write_pids(data: dict) -> None:
    try:
        PIDS.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


def pid_alive(pid: int | None) -> bool:
    """纯 Win32 API 判断进程是否存活。

    以前用 tasklist 子进程，每 5 秒×2 个服务就会闪一次黑窗口——这是用户反馈
    「一直弹黑窗口」的根因。改成 OpenProcess + WaitForSingleObject，无子进程。
    """
    if not pid:
        return False
    try:
        import ctypes
        from ctypes import wintypes
        SYNCHRONIZE = 0x00100000
        WAIT_TIMEOUT = 0x00000102
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = wintypes.HANDLE
        h = k32.OpenProcess(SYNCHRONIZE, False, int(pid))
        if not h:
            return False
        try:
            return k32.WaitForSingleObject(wintypes.HANDLE(h), 0) == WAIT_TIMEOUT
        finally:
            k32.CloseHandle(wintypes.HANDLE(h))
    except Exception:  # noqa: BLE001
        return False


def listening_pid(port: int) -> int | None:
    """谁在监听这个端口（用于识别「端口通但不是自家进程」）。"""
    try:
        out = subprocess.run(["netstat", "-ano", "-p", "TCP"],
                             capture_output=True, text=True, timeout=10,
                             creationflags=NO_WINDOW)
        for line in (out.stdout or "").splitlines():
            if ":%d " % port in line and "LISTENING" in line.upper():
                tail = line.split()
                if tail:
                    return int(tail[-1])
    except Exception:  # noqa: BLE001
        pass
    return None


# ---------------------------------------------------------------- 拉起
def pythonw() -> str:
    exe = Path(sys.executable)
    cand = exe.with_name("pythonw.exe")
    return str(cand if cand.exists() else exe)


def spawn(svc: dict) -> int | None:
    if not svc["path"].exists():
        log("[ERROR] %s 不存在：%s" % (svc["name"], svc["path"]))
        return None
    try:
        p = subprocess.Popen(
            [pythonw(), str(svc["path"])],
            cwd=str(svc["path"].parent),
            creationflags=DETACHED | NO_WINDOW,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        log("[START] %s pid=%d port=%d" % (svc["name"], p.pid, svc["port"]))
        return p.pid
    except Exception as e:  # noqa: BLE001
        log("[ERROR] 拉起 %s 失败：%s" % (svc["name"], e))
        return None


# ---------------------------------------------------------------- 单实例锁
def acquire_lock():
    try:
        f = LOCK.open("a+")
        import msvcrt
        msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        return f
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------- 主循环
def check_once(state: dict) -> dict:
    """检查一轮；返回更新后的 state。"""
    pids = read_pids()
    for svc in SERVICES:
        name, port = svc["name"], svc["port"]
        st = state.setdefault(name, {"fail": 0, "next_at": 0, "paused": False})
        pid = pids.get(name)
        own = pid_alive(pid)
        up = port_open(port)

        if own and up:
            if st["fail"]:
                log("[OK] %s 恢复（pid=%s）" % (name, pid))
            st.update(fail=0, next_at=0, paused=False)
            continue

        if not own and up:
            other = listening_pid(port)
            log("[WARN] 端口 %d 被 pid=%s 占用，但不是 watchdog 拉起的进程；不强杀，"
                "请改端口或手动处理" % (port, other))
            st["paused"] = True
            continue

        if st["paused"]:
            continue
        now = time.time()
        if now < st["next_at"]:
            continue

        log("[DOWN] %s 不可用（pid=%s alive=%s port=%s），准备拉起"
            % (name, pid, own, up))
        newpid = spawn(svc)
        if newpid:
            pids[name] = newpid
            write_pids(pids)
            st["fail"] = 0
            st["next_at"] = now + 5
        else:
            st["fail"] += 1
            wait = min(60, 5 * (2 ** min(st["fail"], 4)))
            st["next_at"] = now + wait
            log("[RETRY] %s 连续失败 %d 次，%ds 后重试" % (name, st["fail"], wait))
            if st["fail"] >= 10:
                st["paused"] = True
                log("[ALERT] %s 连续失败 10 次，暂停重试；请查看日志排查（缺 Key / 端口占用 / 代码错误）"
                    % name)
    return state


def main() -> int:
    if "--status" in sys.argv:
        pids = read_pids()
        for svc in SERVICES:
            print("%-8s port=%d open=%-5s pid=%s alive=%s"
                  % (svc["name"], svc["port"], port_open(svc["port"]),
                     pids.get(svc["name"]), pid_alive(pids.get(svc["name"]))))
        return 0

    once = "--once" in sys.argv
    lock = acquire_lock()
    if lock is None and not once:
        log("[EXIT] 已有 watchdog 在运行（.console.lock 被占用），本次退出")
        return 0

    try:
        (ROOT / ".watchdog.pid").write_text(str(os.getpid()), encoding="utf-8")
    except Exception:
        pass
    log("[BOOT] watchdog 启动 pid=%d python=%s" % (os.getpid(), pythonw()))
    state: dict = {}
    try:
        if once:
            check_once(state)
            return 0
        while True:
            try:
                check_once(state)
            except Exception as e:  # noqa: BLE001
                log("[ERROR] 检查异常：%s" % e)
            time.sleep(5)
    except KeyboardInterrupt:
        log("[EXIT] 收到中断，watchdog 退出")
    finally:
        if lock is not None:
            try:
                lock.close()
            except Exception:  # noqa: BLE001
                pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
