#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""控制台回归测试：一套脚本覆盖会话 / 归档 / 收件箱 / SSE / CSP / 检索统计。

为什么需要：这些功能一直靠手测。改 A 坏 B 的情况已经出现过多次
（startRunFromChat 丢失、prompt 在 iframe 里不存在、POST 转发漏配置…）。

用法：
    python console_selftest.py        # 起独立实例（随机端口 + 临时数据目录）跑完自动清理
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

PROJECT = Path(__file__).resolve().parent
CONSOLE = PROJECT.parent / "harness-console" / "server.py"

results: list[tuple[str, bool, str]] = []


def check(name: str, cond: bool, detail: str = ""):
    results.append((name, bool(cond), detail))
    print(f"  {'✓' if cond else '✗'} {name}" + (f"  [{detail}]" if detail and not cond else ""))


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Client:
    def __init__(self, base):
        self.base = base

    def req(self, path, method="GET", body=None, timeout=20):
        data = json.dumps(body).encode() if body is not None else None
        r = urllib.request.Request(self.base + path, data=data, method=method)
        if data is not None:
            r.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(r, timeout=timeout) as resp:
                return resp.status, json.loads(resp.read() or b"{}"), dict(resp.headers)
        except urllib.error.HTTPError as e:
            try:
                return e.code, json.loads(e.read() or b"{}"), dict(e.headers)
            except Exception:  # noqa: BLE001
                return e.code, {}, dict(e.headers or {})

    def raw(self, path, timeout=15):
        with urllib.request.urlopen(self.base + path, timeout=timeout) as resp:
            return resp.status, resp.read(), dict(resp.headers)


def main() -> int:
    port = free_port()
    tmp = Path(tempfile.mkdtemp(prefix="console_selftest_"))
    env = {**os.environ, "HARNESS_DATA_DIR": str(tmp), "HARNESS_PORT": str(port),
           "PYTHONIOENCODING": "utf-8"}
    proc = subprocess.Popen([sys.executable, str(CONSOLE)], cwd=str(CONSOLE.parent),
                            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    base = f"http://127.0.0.1:{port}"
    c = Client(base)

    try:
        # 等健康检查
        ok = False
        for _ in range(40):
            time.sleep(0.4)
            try:
                st, body, _ = c.req("/api/health", timeout=3)
                if st == 200 and body.get("ok"):
                    ok = True
                    break
            except Exception:  # noqa: BLE001
                continue
        if not ok:
            print("✗ 控制台未能启动")
            try:
                print(proc.stderr.read().decode("utf-8", "replace")[-800:])
            except Exception:  # noqa: BLE001
                pass
            return 1

        print("\n=== 1. 健康检查 / 数据目录 / 安全 ===")
        st, h, _ = c.req("/api/health")
        check("health 200 且 ok", st == 200 and h.get("ok"))
        check("数据目录走 env", h.get("data_dir_source") == "env", str(h.get("data_dir_source")))
        check("明示无登录", h.get("auth") == "none")

        st, html, hdrs = c.raw("/")
        check("首页是工作台（含 /api/sessions）", b"/api/sessions" in html)
        check("首页含 SSE 客户端", b"EventSource" in html)
        csp = hdrs.get("Content-Security-Policy") or hdrs.get("content-security-policy")
        check("CSP 头存在", bool(csp), str(csp)[:40])
        check("nosniff 存在", bool(hdrs.get("X-Content-Type-Options") or hdrs.get("x-content-type-options")))

        st, css, chdr = c.raw("/static/styles.css")
        ctype = (chdr.get("Content-Type") or chdr.get("content-type") or "")
        check("静态 CSS 200", st == 200 and len(css) > 100)
        check("CSS MIME 正确", "text/css" in ctype, ctype)

        print("\n=== 2. 会话 CRUD / 归档 / 软删 ===")
        st, r, _ = c.req("/api/sessions", "POST", {"title": "回归-A"})
        sid = (r.get("session") or {}).get("sid")
        check("新建会话", st == 200 and bool(sid))
        st, lst, _ = c.req("/api/sessions")
        check("列表含新会话", any(x["sid"] == sid for x in lst.get("sessions", [])))

        st, _, _ = c.req(f"/api/sessions/{sid}/message", "POST",
                         {"role": "user", "text": "回归用消息"})
        conv = tmp / "sessions" / sid / "conversation.jsonl"
        check("消息落盘", conv.exists() and "回归用消息" in conv.read_text(encoding="utf-8"))

        st, _, _ = c.req(f"/api/sessions/{sid}", "POST", {"action": "archive"})
        st, default_list, _ = c.req("/api/sessions")
        st, all_list, _ = c.req("/api/sessions?archived=1")
        check("归档后不在默认列表", not any(x["sid"] == sid for x in default_list.get("sessions", [])))
        check("归档后能查到", any(x["sid"] == sid for x in all_list.get("sessions", [])))

        c.req(f"/api/sessions/{sid}", "POST", {"action": "unarchive"})
        st, default_list, _ = c.req("/api/sessions")
        check("恢复后回到默认列表", any(x["sid"] == sid for x in default_list.get("sessions", [])))

        st, r, _ = c.req(f"/api/sessions/{sid}?hard=0", "DELETE", {})
        st, default_list, _ = c.req("/api/sessions?archived=1")
        check("软删后列表不可见", not any(x["sid"] == sid for x in default_list.get("sessions", [])))
        check("软删进 .trash", (tmp / ".trash").exists())

        print("\n=== 3. 收件箱 ===")
        st, r, _ = c.req("/api/sessions", "POST", {"title": "收件箱回归"})
        sid2 = (r.get("session") or {}).get("sid")
        c.req(f"/api/sessions/{sid2}/message", "POST", {"role": "user", "text": "收件箱消息"})
        st, pend, _ = c.req("/api/inbox/pending")
        items = pend.get("pending") or []
        mine = [x for x in items if x.get("sid") == sid2]
        check("用户消息进收件箱", len(mine) == 1)
        if mine:
            st, r, _ = c.req("/api/inbox/handled", "POST", {"refs": [mine[0]["ref"]]})
            st, pend2, _ = c.req("/api/inbox/pending")
            check("标记已处理后消失",
                  not any(x.get("ref") == mine[0]["ref"] for x in (pend2.get("pending") or [])))

        print("\n=== 4. 编排 / 工件 / 检索统计 ===")
        st, wf, _ = c.req("/api/workflow")
        check("编排返回 9 步", len(wf.get("steps") or []) == 9, str(len(wf.get("steps") or [])))
        st, arts, _ = c.req(f"/api/sessions/{sid2}/artifacts")
        check("工件列表接口可用", st == 200 and arts.get("ok"))
        st, rs, _ = c.req(f"/api/sessions/{sid2}/retrieval_stats")
        check("检索统计接口可用", st == 200 and rs.get("ok"))

        print("\n=== 5. rework ===")
        st, r, _ = c.req(f"/api/sessions/{sid2}/rework", "POST",
                         {"node": "N2", "reason": "回归触发"})
        check("rework 接口 ok", st == 200 and (r.get("rework") or {}).get("new_version") == 2)
        vers = json.loads((tmp / "sessions" / sid2 / "versions.json").read_text(encoding="utf-8"))
        check("版本号落盘为 2", vers.get("N2") == 2, str(vers))

        print("\n=== 6. 资料库 ===")
        st, r, _ = c.req("/api/library/folder", "POST", {"path": "", "name": "回归夹"})
        check("建文件夹", st == 200 and r.get("ok"))
        st, r, _ = c.req("/api/library/doc", "POST",
                         {"path": "回归夹", "name": "回归文档", "text": "# 回归\n内容"})
        check("建文档", st == 200 and r.get("ok"))
        q = urllib.parse.quote("回归夹/回归文档.md")
        st, r, _ = c.req(f"/api/library/file?path={q}")
        check("读回文档内容", st == 200 and "回归" in (r.get("text") or ""))
        st, r, _ = c.req("/api/library/tree")
        check("资料库树非空", st == 200 and len(r.get("tree") or []) >= 1)

        print("\n=== 7. SSE ===")
        got: list[str] = []

        def listen():
            try:
                with urllib.request.urlopen(base + "/api/events", timeout=12) as resp:
                    start = time.time()
                    for line in resp:
                        if time.time() - start > 8:
                            break
                        txt = line.decode("utf-8", "replace")
                        if txt.startswith("data:"):
                            got.append(txt)
                            if len(got) >= 2:
                                break
            except Exception:  # noqa: BLE001
                pass

        t = threading.Thread(target=listen, daemon=True)
        t.start()
        time.sleep(1.0)
        c.req("/api/sessions", "POST", {"title": "SSE 回归触发"})
        t.join(timeout=9)
        check("SSE 收到事件", len(got) >= 1, f"{len(got)} 条")

        print("\n=== 8. 错误处理 ===")
        st, r, _ = c.req("/api/sessions/nope-nope")
        check("不存在的会话返回 404", st == 404)
        st, r, _ = c.req("/api/definitely-not-a-route")
        check("未知接口返回 404", st == 404)

    finally:
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:  # noqa: BLE001
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass
        shutil.rmtree(tmp, ignore_errors=True)

    passed = sum(1 for _, ok, _ in results if ok)
    total = len(results)
    print(f"\n{'=' * 46}\n控制台回归：{passed}/{total} 通过")
    if passed != total:
        for name, ok, detail in results:
            if not ok:
                print(f"  ✗ {name}  {detail}")
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())
