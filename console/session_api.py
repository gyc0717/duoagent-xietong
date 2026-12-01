#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""会话 API（P1）：把 SessionStore 暴露成 HTTP 接口，供三栏前端调用。

路由（都挂在 8731 控制台上）：
    GET    /api/sessions?q=&archived=0        会话列表
    POST   /api/sessions                      新建会话 {title, group}
    GET    /api/sessions/<sid>                会话详情（meta + state + 最近消息）
    POST   /api/sessions/<sid>                rename / archive / unarchive
    DELETE /api/sessions/<sid>?hard=0         软删（进 .trash）或硬删
    POST   /api/sessions/<sid>/message        追加一条消息
    POST   /api/sessions/<sid>/export         导出 markdown 到 outbox/
    GET    /api/artifacts?path=<rel>          安全读取工作区内的文件（白名单根）
    GET    /api/artifacts/tree?sid=<sid>      会话目录树

安全：所有文件访问都先 resolve，再校验必须在工作区根之内；越界一律 403。
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import parse_qs

from session_store import SessionStore

MAX_PREVIEW = 512 * 1024          # 单文件预览上限 512KB
TEXT_EXT = {".md", ".json", ".jsonl", ".txt", ".csv", ".svg", ".py", ".log", ".yaml", ".yml"}


_STOP_ZH = {
    "问题", "什么", "怎么", "怎样", "多少", "哪些", "哪个", "这个", "那个", "这些", "那些",
    "可以", "是否", "是不", "不是", "有没", "没有", "我们", "你们", "他们", "一下", "一个",
    "之前", "现在", "以前", "后来", "然后", "还是", "或者", "因为", "所以", "如果", "但是",
    "帮我", "请问", "告诉", "看看", "知道", "需要", "应该", "可能", "已经", "就是", "还是",
    "相关", "完全", "不相", "关的", "全不", "的问", "内容", "情况", "记录", "东西", "事情", "帮我看看", "告诉我",
}



def resolve_data_dir(workspace):
    """数据根解析：env → D:\\Harness数据 → <workspace>/shared。返回 (Path, 来源)。"""
    import os as _os
    env = (_os.environ.get("HARNESS_DATA_DIR") or "").strip()
    if env:
        p = Path(env)
        p.mkdir(parents=True, exist_ok=True)
        return p, "env"
    default = Path(r"D:\Harness数据")
    try:
        default.mkdir(parents=True, exist_ok=True)
        return default, "default"
    except OSError:
        fb = Path(workspace) / "shared"
        fb.mkdir(parents=True, exist_ok=True)
        return fb, "fallback"


class AttachmentResponse(Exception):
    """用异常把二进制响应交回上层 handler。"""

    def __init__(self, path):
        self.path = path


class SessionAPI:
    def __init__(self, workspace: Path):
        self.workspace = Path(workspace).resolve()
        # 数据根解析：env → D:\Harness数据 → workspace/shared 兜底
        self.data_dir, self.data_dir_source = self._resolve_data_dir()
        self.store = SessionStore(self.data_dir)

    @staticmethod
    def _est_tokens(text: str) -> int:
        """粗估 token：CJK 约 1 字 1 token，ASCII 约 4 字符 1 token。"""
        if not text:
            return 0
        cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
        other = len(text) - cjk
        return int(cjk + other / 4) + 1

    def _ctx_window(self):
        """模型上下文窗口：读 models_context.json，未配置返回 None（不瞎猜）。"""
        import json as _json
        f = self.data_dir / "models_context.json"
        if not f.exists():
            return None
        try:
            cfg = _json.loads(f.read_text(encoding="utf-8-sig"))
            v = cfg.get("default")
            return int(v) if v else None
        except Exception:  # noqa: BLE001
            return None

    def _ctx_estimate(self, sid):
        """估算「下一轮真正会送给模型的上下文」token 数。"""
        meta = self.store.get(sid) or {}
        st = self.store.state(sid) or {}
        done = [n["id"] for n in st.get("nodes", [])
                if n.get("status") in ("done", "ok")]
        parts = ["任务：%s" % (meta.get("title") or "-")]
        if done:
            parts.append("已完成节点：" + "、".join(done))
        msgs = self.store.messages(sid, 8)
        recent = []
        for m in msgs:
            t = (m.get("text") or "").strip().replace("\n", " ")
            if t and m.get("role") != "user":
                recent.append("- " + t[:120])
        if recent:
            parts.append("最近进展：\n" + "\n".join(recent[-4:]))
        text = "\n".join(parts)
        return self._est_tokens(text), len(text)

    GROUPS = ["音乐管家", "小窝", "星海", "控制台", "其他"]
    WS_ROOT = Path(r"D:\数据\deepseek-harness\default-workspace")

    def _pick_alias(self, text):
        """按意图选模型：提到 Kimi/视觉/设计 → moonshot-lite，否则豆包。"""
        t = (text or "").lower()
        if any(k in t for k in ("kimi", "月之暗面", "视觉", "设计稿", "ui ", "ui设计", "图表风格")):
            return "moonshot-lite", "Kimi"
        if any(k in t for k in ("检索", "搜索", "查一下外部", "千问")):
            return "bailian-flash", "千问"
        if any(k in t for k in ("二审", "复审")):
            return "bailian-max", "千问-max"
        return "ark-lite", "豆包"

    def _list_dir_for(self, text):
        """识别问题里的文件夹并只读列目录；返回若干行说明，识别不到返回 []。"""
        import os as _os
        target = None
        m = re.search(r"([A-Za-z]:\\[^\s，。；：\"'\n]+)", text or "")
        if m:
            target = Path(m.group(1).strip().rstrip("。，、；"))
            if not target.is_dir():
                target = target.parent if target.parent.is_dir() else None
        if target is None:
            for g in self.GROUPS:
                if g in (text or ""):
                    cand = self.WS_ROOT / g
                    if cand.is_dir():
                        target = cand
                        break
        if target is None or not target.is_dir():
            return []
        # 只允许 D 盘与工作区内，避免被诱导读系统目录
        try:
            rp = target.resolve()
            allowed = (str(rp).upper().startswith("D:")) or str(rp).startswith(str(self.WS_ROOT))
            if not allowed:
                return []
            entries = sorted(_os.scandir(rp), key=lambda e: (not e.is_dir(), e.name.lower()))[:30]
        except OSError:
            return []
        lines = ["【本机目录（只读）】%s" % rp, "共列出 %d 项（最多 30）：" % len(entries)]
        for e in entries:
            try:
                tag = "目录" if e.is_dir() else "%d B" % e.stat().st_size
            except OSError:
                tag = "?"
            lines.append("  %s  %s" % (e.name, tag))
        return lines

    def chat(self, sid, text, images=None):
        """一次问答：调网关 /model，把回复写进会话。"""
        import json as _json
        import urllib.request
        import os as _os

        try:
            self.push_inbox(sid, text, kind="chat")
        except Exception:  # noqa: BLE001
            pass
        meta = self.store.get(sid) or {}
        msgs = self.store.messages(sid, 12)
        ctx_lines = ["会话：%s" % (meta.get("title") or "-")]
        for m in msgs[-8:]:
            role = "用户" if m.get("role") == "user" else (m.get("node") or "助手")
            t = (m.get("text") or "").strip().replace("\n", " ")[:120]
            if t:
                ctx_lines.append("[%s] %s" % (role, t))
        # 相关记忆（历史经验）——直接读记忆文件，避免和 server 循环导入
        mem_n = 0
        try:
            _mem_lines = self._recall_memory(text, top_k=3)
        except Exception:  # noqa: BLE001
            _mem_lines = []
        if _mem_lines:
            ctx_lines.extend(_mem_lines)
            mem_n = sum(1 for x in _mem_lines if x.startswith("  ["))

        # 跨会话回忆：别的会话里说过的话（只读，标注来源）
        mem_n = chunk_n = cross_n = 0
        try:
            for h in self.store.search_all(text, top_k=3, exclude_sid=sid):
                ctx_lines.append("[过往会话·%s·%s] %s" % ((h.get("title") or "")[:12], (h.get("at") or "")[5:16], " ".join((h.get("text") or "").split())[:100]))
                cross_n += 1
        except Exception:
            pass

        # 本机目录只读列举（提到文件夹名/路径时才触发）
        for _ln in self._list_dir_for(text):
            ctx_lines.append(_ln)

        # 只带真实存在的片段编号清单，不带内容（避免诱导模型编造引用）
        valid_refs = set()
        try:
            for c in self.store.chunks(sid):
                if c.get("ref"):
                    valid_refs.add(c["ref"])
            if valid_refs:
                ctx_lines.append("可用片段编号（仅这些存在）：" + "、".join(sorted(valid_refs)[:12]))
        except Exception:  # noqa: BLE001
            pass

        # 检索统计：三层各命中多少（给任务面板的命中率用）
        try:
            self.store.append_retrieval(sid, {
                "at": __import__("time").strftime("%Y-%m-%dT%H:%M:%S"),
                "source": "chat", "query": text[:80],
                "mem": mem_n, "chunk": 0, "cross": cross_n})
        except Exception:  # noqa: BLE001
            pass

        SYS = (
            "系统说明（你的固定知识，回答可基于此，不必说不知道）：\n"
            "- 这是「Harness 协同工作台」：左栏会话、中栏对话与 9 节点进度、右栏文件/浏览/任务/记忆/编排/资料。\n"
            "- 9 节点：N1 派单、N1Q 外部检索、N2 编程、N3 图表、N4 索引、N5 沙箱、N6 二审、N7 三审、N8 收口。\n"
            "- 你可用的模型：豆包（默认对话/三审）、Kimi（视觉/设计）、千问（检索）、千问-max（二审）。\n"
            "- 提到 Kimi 或视觉/设计需求时，系统会自动转给 Kimi 回答，不是没有入口。\n"
            "- 工作区有五个分组：音乐管家、小窝、星海、控制台、其他；提到这些名字会列出目录内容。\n"
            "- 你叫豆包，负责三审与总结；WorkBuddy 负责接待与收口。\n"
            "- 已知限制：只跑本机服务；没有用户登录；长材料靠分片检索而非全量塞入；模型输出必须引用真实片段编号。\n"
        )
        prompt = (SYS + "\\n" + "你在「Harness 协同工作台」里作为助手回答用户。\\n"
                  "回答规则：① 关于工作台自身（功能、限制、流程、节点、面板）的问题，直接用上面的系统说明回答，不需要证据；"
            "② 只有涉及具体数据/数字/文件内容时，才必须引用上面列出的片段编号，没有就明确说没有；"
            "③ 不要编造编号或事实。回答控制在 200 字内。"
            ""
                  
                  + "\n".join(ctx_lines) + "\n\n用户：" + text)

        tk = ""
        try:
            sec = Path(self.workspace) / "multi-agent" / ".secrets.json"
            tk = (_json.loads(sec.read_text(encoding="utf-8")).get("L3_TOKENS") or {}).get("harness", "")
        except Exception:  # noqa: BLE001
            pass
        # ① WorkBuddy 先接待（模板生成，不额外花模型钱，也不冒充模型输出）
        _brief = text if len(text) <= 40 else text[:40] + "…"
        self.store.append_message(
            sid, "agent", "收到：%s\n我安排豆包来回答，稍等。" % _brief,
            node="N1", kind="reception")

        alias, who = self._pick_alias(text)
        # 有图 → 走视觉模型（用户点名 Kimi 就用 Kimi 视觉）
        img_payload = []
        for rel in (images or [])[:4]:
            p = self.store.attachment_path(sid, rel)
            if not p:
                continue
            try:
                import base64 as _b
                mime = "image/png"
                low = str(p).lower()
                if low.endswith((".jpg", ".jpeg")):
                    mime = "image/jpeg"
                elif low.endswith(".webp"):
                    mime = "image/webp"
                elif low.endswith(".gif"):
                    mime = "image/gif"
                img_payload.append("data:%s;base64,%s" % (mime, _b.b64encode(p.read_bytes()).decode()))
            except OSError:
                continue
        if img_payload:
            alias = "moonshot-vl" if "kimi" in (text or "").lower() else "bailian-vl"
            who = "Kimi视觉" if alias == "moonshot-vl" else "千问视觉"
            ctx_lines.append("【本次附带 %d 张图片，请直接看图回答】" % len(img_payload))
        body = {"alias": alias, "max_tokens": 400,
                "messages": [{"role": "user", "content": prompt}]}
        if img_payload:
            body["images"] = img_payload
            body["max_tokens"] = 600
        req = urllib.request.Request("http://127.0.0.1:8733/model",
                                     data=_json.dumps(body).encode(), method="POST")
        req.add_header("Content-Type", "application/json")
        if tk:
            req.add_header("X-L3-Token", tk)
        with urllib.request.urlopen(req, timeout=120) as resp:
            data = _json.loads(resp.read())
        if not data.get("ok"):
            raise RuntimeError(data.get("error") or "模型返回失败")
        content = (data.get("content") or "").strip()
        # 引用校验：剔除不存在的编号，并如实标注（对话同样不许编）
        import re as _re
        if valid_refs:
            bad = [r for r in set(_re.findall(r"S-\\d{3}(?:#\\d+)?", content)) if r not in valid_refs]
            for b in bad:
                content = content.replace(b, "[编号不存在已剔除]")
            if bad:
                content += "\\n（注：回复中 %d 处引用不存在，已剔除并标记）" % len(bad)
        tok = data.get("tokens") or {}
        # 看图结果登记成工件，后续节点可引用（S-00x#n）
        vision_note = ""
        if img_payload and content:
            try:
                import time as _t
                rec = self.store.add_artifact(
                    sid, "vision", "图片识别_%s" % _t.strftime("%H%M%S"), content,
                    producer=(data.get("model_id") or alias),
                    meta={"source": "vision", "images": len(img_payload),
                          "vision_artifact": True, "tokens": tok.get("total")})
                vision_note = "\n— 已登记工件 %s（可引用，如 %s#1）" % (rec["id"], rec["id"])
            except Exception:  # noqa: BLE001
                pass

        self.store.append_message(sid, "agent",
                                  content + "\n— %s（%s）· %s tok · ¥%s" % (
                                      who, data.get("model_id") or "model",
                                      tok.get("total", 0), data.get("cost_cny"))
                                  + vision_note,
                                  node="N7", kind="chat_reply")
        # 通知前端「回复已写好」，否则页面要等自己下一次轮询/刷新
        if self.on_event:
            try:
                self.on_event("session.message", {"sid": sid, "kind": "chat_reply"})
            except Exception:  # noqa: BLE001
                pass
        return content

    def push_inbox(self, sid, text, kind="user"):
        """用户消息入收件箱（供外部监工拉取）。返回 ref。"""
        text = (text or "").strip()
        if not text:
            return None
        import time as _t
        rec = {"ref": "in-%d" % int(_t.time() * 1000), "sid": sid,
               "title": (self.store.get(sid) or {}).get("title"),
               "text": text[:500], "kind": kind,
               "at": _t.strftime("%Y-%m-%dT%H:%M:%S"), "handled": False}
        with (self.data_dir / "inbox.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        return rec["ref"]

    def _recall_memory(self, query, top_k=3):
        """从记忆库检索相关条目（共享 + 私有），返回可直接拼进 prompt 的行。"""
        import json as _json
        root = Path(self.workspace) / "harness-console" / "memory"
        shared = root / "shared" / "store.json"
        q = (query or "").lower()
        if not q:
            return []
        toks = set()
        zh = "".join(ch if "\u4e00" <= ch <= "\u9fff" else " " for ch in q)
        for seg in zh.split():
            for i in range(len(seg) - 1):
                toks.add(seg[i:i + 2])
        toks |= {w for w in q.replace("\n", " ").split() if len(w) >= 3}
        toks -= _STOP_ZH
        if not toks:
            return []

        items = []
        try:
            if shared.exists():
                for r in _json.loads(shared.read_text(encoding="utf-8")):
                    items.append(("shared", r))
        except Exception:  # noqa: BLE001
            pass
        try:
            for f in (root / "private").glob("*.json"):
                for r in _json.loads(f.read_text(encoding="utf-8")):
                    items.append((f.stem, r))
        except Exception:  # noqa: BLE001
            pass

        scored = []
        for who, r in items:
            text = ("%s %s" % (r.get("key", ""), r.get("value", ""))).lower()
            score = sum(1 for t in toks if t in text)
            if score:
                scored.append((score, who, r))
        scored.sort(key=lambda x: -x[0])
        if not scored:
            return []
        out = ["相关记忆（历史经验，可参考但以当前证据为准）："]
        for score, who, r in scored[:top_k]:
            out.append("  [%s] %s = %s" % (who, (r.get("key") or "")[:24],
                                           (r.get("value") or "")[:80]))
        return out

    def _resolve_data_dir(self):
        """返回 (路径, 来源)。实现见模块级 resolve_data_dir()。"""
        return resolve_data_dir(self.workspace)

        self.on_event = None      # 由 server 注入：BUS.publish(event, data)
        self.current_sid = None   # 当前正在跑的会话（Engine 拉起时设置）

    # ---------------- 插话队列（P3） ----------------
    def set_active(self, sid: str | None) -> None:
        self.current_sid = sid

    def read_interjects(self, sid: str) -> list[dict]:
        p = self.store.paths(sid)["interjects"]
        if not p.exists():
            return []
        out = []
        for line in p.read_text(encoding="utf-8").splitlines():
            if line.strip():
                try:
                    out.append(json.loads(line))
                except Exception:  # noqa: BLE001
                    continue
        return out

    def take_pending(self, sid: str | None) -> list[dict]:
        """取当前会话里尚未消费的插话（queued）。"""
        if not sid:
            return []
        states = self.store.interject_states(sid)
        return [r for r in self.read_interjects(sid)
                if states.get(r.get("interject_id"), {}).get("status", "queued") == "queued"]

    def apply_interject(self, sid: str, rec: dict) -> dict:
        """把插话并入上下文（append-only），并回写状态 applied -> reflected。"""
        kind = rec.get("kind") or "clarify"
        text = rec.get("text") or ""
        key = "requirement_clarifications" if kind == "clarify" else "supplements"
        patch = {"interject_id": rec.get("interject_id"), "kind": kind, "text": text,
                 "source": "user", "trust_level": "trusted",
                 "channel": "instruction" if kind == "clarify" else "data_only",
                 "at": rec.get("at")}
        self.store.patch_context(sid, key, patch)
        self.store.mark_interject(sid, rec.get("interject_id"), "applied")
        if self.on_event:
            try:
                self.on_event("session.interject",
                              {"sid": sid, "interject_id": rec.get("interject_id"),
                               "status": "applied", "key": key})
            except Exception:  # noqa: BLE001
                pass
        return patch

    # ------------------------------------------------------------ 工具
    def _safe_path(self, rel: str) -> Path | None:
        try:
            p = (self.workspace / rel).resolve()
        except Exception:  # noqa: BLE001
            return None
        try:
            p.relative_to(self.workspace)
        except ValueError:
            return None
        return p

    def _tree(self, path: Path, depth: int = 0, max_depth: int = 4) -> list[dict]:
        out = []
        if depth > max_depth or not path.exists():
            return out
        try:
            children = sorted(path.iterdir(), key=lambda x: (x.is_file(), x.name.lower()))
        except Exception:  # noqa: BLE001
            return out
        for c in children:
            if c.name.startswith(".") and c.name != ".trash":
                continue
            node = {"name": c.name, "path": str(c), "type": "dir" if c.is_dir() else "file"}
            if c.is_file():
                try:
                    node["size"] = c.stat().st_size
                except Exception:  # noqa: BLE001
                    node["size"] = 0
            else:
                node["children"] = self._tree(c, depth + 1, max_depth)
            out.append(node)
        return out

    # ------------------------------------------------------------ 路由
    def handle(self, method: str, path: str, query: str, body: dict):
        q = parse_qs(query or "")
        parts = [p for p in path.strip("/").split("/") if p]

        # /api/sessions...
        if parts[:2] == ["api", "sessions"]:
            rest = parts[2:]
            if not rest:
                if method == "GET":
                    return 200, {"ok": True, "sessions": self.store.list(
                        include_archived=q.get("archived", ["0"])[0] in ("1", "true"),
                        q=(q.get("q", [""])[0] or "").strip())}
                if method == "POST":
                    meta = self.store.create(body.get("title") or "未命名会话",
                                             body.get("group") or "multi-agent",
                                             body.get("agents"))
                    self.store.append_message(meta["sid"], "system",
                                              "会话已创建", kind="session_created")
                    if self.on_event:
                        try:
                            self.on_event("session.created", {"sid": meta["sid"]})
                        except Exception:  # noqa: BLE001
                            pass
                    return 200, {"ok": True, "session": meta}
                return 405, {"ok": False, "error": "method not allowed"}

            sid = rest[0]
            if len(rest) == 1:
                if method == "GET":
                    meta = self.store.get(sid)
                    if not meta:
                        return 404, {"ok": False, "error": "session not found"}
                    est, raw_len = self._ctx_estimate(sid)
                    total_chars = sum(len(m.get("text") or "") for m in self.store.messages(sid))
                    return 200, {"ok": True, "session": meta,
                                 "state": self.store.state(sid),
                                 "messages": self.store.messages(sid),
                                 "versions": self.store.versions(sid),
                                 "rework": self.store.rework_log(sid)[-20:],
                                 "ctx_est_tokens": est,
                                 "ctx_prompt_chars": raw_len,
                                 "ctx_history_chars": total_chars,
                                 "ctx_window": self._ctx_window()}
                if method == "POST":
                    act = (body.get("action") or "").strip()
                    if act == "rename":
                        meta = self.store.rename(sid, body.get("title") or "未命名会话")
                    elif act == "archive":
                        meta = self.store.archive(sid, True)
                    elif act == "unarchive":
                        meta = self.store.archive(sid, False)
                    else:
                        return 400, {"ok": False, "error": "unknown action: %s" % act}
                    return (200, {"ok": True, "session": meta}) if meta else \
                           (404, {"ok": False, "error": "session not found"})
                if method == "DELETE":
                    hard = q.get("hard", ["0"])[0] in ("1", "true")
                    return (200, {"ok": True}) if self.store.delete(sid, hard) else \
                           (404, {"ok": False, "error": "session not found"})

            if len(rest) == 2 and rest[1] == "message" and method == "POST":
                if not self.store.get(sid):
                    return 404, {"ok": False, "error": "session not found"}
                text = (body.get("text") or "").strip()
                if not text:
                    return 400, {"ok": False, "error": "text required"}
                extra = {}
                for k in ("node", "artifact", "trust", "kind", "agent"):
                    if body.get(k):
                        extra[k] = body.get(k)
                rec = self.store.append_message(sid, body.get("role") or "user", text, **extra)
                if (body.get("role") or "user") == "user":
                    try:
                        self.push_inbox(sid, text)
                    except Exception:  # noqa: BLE001
                        pass
                if self.on_event:
                    try:
                        self.on_event("session.message", {"sid": sid, "message": rec})
                    except Exception:  # noqa: BLE001
                        pass
                return 200, {"ok": True, "message": rec}

            if len(rest) == 2 and rest[1] == "interject" and method == "POST":
                if not self.store.get(sid):
                    return 404, {"ok": False, "error": "session not found"}
                kind = (body.get("type") or "clarify").strip()
                if kind not in ("clarify", "supplement", "interrupt", "stop"):
                    return 400, {"ok": False, "error": "type must be clarify/supplement/interrupt/stop"}
                text = (body.get("text") or "").strip()
                rec = self.store.append_interject(sid, kind, text)
                self.store.append_message(sid, "user", text or ("[%s]" % kind),
                                          kind="interject_" + kind)
                if self.on_event:
                    try:
                        self.on_event("session.interject",
                                      {"sid": sid, "interject_id": rec["interject_id"],
                                       "status": "queued", "kind": kind})
                    except Exception:  # noqa: BLE001
                        pass
                return 200, {"ok": True, "interject": rec}

            if len(rest) == 2 and rest[1] == "artifacts" and method == "GET":
                if not self.store.get(sid):
                    return 404, {"ok": False, "error": "session not found"}
                return 200, {"ok": True, "artifacts": self.store.artifacts(sid)}

            if len(rest) == 2 and rest[1] == "retrieval_stats" and method == "GET":
                if not self.store.get(sid):
                    return 404, {"ok": False, "error": "session not found"}
                return 200, {"ok": True, **self.store.retrieval_stats(sid)}

            if len(rest) == 2 and rest[1] == "attachment" and method == "GET":
                if not self.store.get(sid):
                    return 404, {"ok": False, "error": "session not found"}
                rel = (q.get("file", [""])[0] or "").strip()
                p = self.store.attachment_path(sid, rel)
                if p is None:
                    return 404, {"ok": False, "error": "attachment not found"}
                raise AttachmentResponse(p)

            if len(rest) == 2 and rest[1] == "upload" and method == "POST":
                if not self.store.get(sid):
                    return 404, {"ok": False, "error": "session not found"}
                import base64 as _b64
                raw = (body.get("data") or "").strip()
                if raw.startswith("data:") and "," in raw:
                    raw = raw.split(",", 1)[1]
                try:
                    data = _b64.b64decode(raw, validate=False)
                except Exception:
                    return 400, {"ok": False, "error": "bad base64"}
                if not data:
                    return 400, {"ok": False, "error": "empty file"}
                if len(data) > 6 * 1024 * 1024:
                    return 400, {"ok": False, "error": "图片超过 6MB"}
                rec = self.store.save_attachment(sid, body.get("name") or "image.png",
                                                 data, body.get("mime") or "")
                self.store.append_message(sid, "user", "【图片】%s" % rec["name"],
                                          kind="image", artifact=rec["file"],
                                          trust="untrusted")
                if self.on_event:
                    try:
                        self.on_event("session.message", {"sid": sid, "message": rec})
                    except Exception:  # noqa: BLE001
                        pass
                return 200, {"ok": True, "attachment": rec,
                             "url": "/api/sessions/%s/attachment?file=%s" % (sid, rec["file"])}

            if len(rest) == 2 and rest[1] == "chat" and method == "POST":
                if not self.store.get(sid):
                    return 404, {"ok": False, "error": "session not found"}
                text = (body.get("text") or "").strip()
                if not text:
                    return 400, {"ok": False, "error": "empty text"}
                try:
                    reply = self.chat(sid, text, images=body.get("images") or [])
                except Exception as e:  # noqa: BLE001
                    return 500, {"ok": False, "error": "chat failed: %s" % e}
                return 200, {"ok": True, "reply": reply}

            if len(rest) == 2 and rest[1] == "rework" and method == "POST":
                if not self.store.get(sid):
                    return 404, {"ok": False, "error": "session not found"}
                node = (body.get("node") or "").strip()
                if not node:
                    return 400, {"ok": False, "error": "node required"}
                rec = self.store.append_rework(sid, node, body.get("reason") or "手动触发",
                                               body.get("interject_id") or "")
                if self.on_event:
                    try:
                        self.on_event("session.rework", {"sid": sid, "node": node,
                                                         "version": rec["new_version"]})
                    except Exception:  # noqa: BLE001
                        pass
                return 200, {"ok": True, "rework": rec}

            if len(rest) == 2 and rest[1] == "export" and method == "POST":
                if not self.store.get(sid):
                    return 404, {"ok": False, "error": "session not found"}
                out = self.store.export(sid)
                return 200, {"ok": True, "path": str(out)}

            return 404, {"ok": False, "error": "not found"}

        # /api/memory/search?q=  跨会话检索（历史对话）
        if parts == ["api", "memory", "search"] and method == "GET":
            q = (q.get("q", [""])[0] or "").strip()
            hits = self.store.search_all(q, top_k=8) if q else []
            return 200, {"ok": True, "hits": hits}

        # ---------------- 收件箱（外部监工） ----------------
        if parts[:2] == ["api", "inbox"]:
            box = self.data_dir / "inbox.jsonl"

            def read_box():
                if not box.exists():
                    return []
                out = []
                for line in box.read_text(encoding="utf-8").splitlines():
                    if line.strip():
                        try:
                            out.append(json.loads(line))
                        except Exception:  # noqa: BLE001
                            continue
                return out

            if len(parts) == 3 and parts[2] == "pending" and method == "GET":
                return 200, {"ok": True,
                             "pending": [r for r in read_box() if not r.get("handled")][-50:]}

            if len(parts) == 3 and parts[2] == "handled" and method == "POST":
                refs = set(body.get("refs") or [])
                rows = read_box()
                n = 0
                for r in rows:
                    if r.get("ref") in refs and not r.get("handled"):
                        r["handled"] = True
                        r["handled_at"] = __import__("time").strftime("%Y-%m-%dT%H:%M:%S")
                        n += 1
                box.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
                               encoding="utf-8")
                return 200, {"ok": True, "handled": n}

            return 404, {"ok": False, "error": "unknown inbox action"}

        # ---------------- 资料库 ----------------
        if parts[:2] == ["api", "library"]:
            lib = (self.data_dir / "library").resolve()
            lib.mkdir(parents=True, exist_ok=True)

            def safe(rel: str) -> Path | None:
                """把相对路径解析到 library 内，越界返回 None。"""
                rel = (rel or "").replace("\\", "/").strip("/")
                p = (lib / rel).resolve() if rel else lib
                try:
                    p.relative_to(lib)
                except ValueError:
                    return None
                return p

            act = parts[2] if len(parts) > 2 else ""

            if act == "tree" and method == "GET":
                rel = q.get("path", [""])[0]
                base = safe(rel)
                if base is None:
                    return 403, {"ok": False, "error": "path outside library"}
                if not base.is_dir():
                    return 404, {"ok": False, "error": "not a folder"}

                def walk(d: Path, depth: int) -> list[dict]:
                    items = []
                    try:
                        entries = sorted(d.iterdir(), key=lambda x: (x.is_file(), x.name.lower()))
                    except OSError:
                        return items
                    for e in entries:
                        if e.name.startswith("."):
                            continue
                        rel_seg = str(e.relative_to(lib)).replace("\\", "/")
                        if e.is_dir():
                            items.append({"type": "dir", "name": e.name, "path": rel_seg,
                                          "children": walk(e, depth + 1) if depth < 6 else []})
                        else:
                            try:
                                size = e.stat().st_size
                            except OSError:
                                size = 0
                            items.append({"type": "file", "name": e.name, "path": rel_seg,
                                          "size": size})
                    return items

                return 200, {"ok": True, "root": str(lib), "path": rel, "tree": walk(base, 0)}

            if act == "file" and method == "GET":
                rel = q.get("path", [""])[0]
                p = safe(rel)
                if p is None or not p.is_file():
                    return 404, {"ok": False, "error": "file not found"}
                if p.stat().st_size > 512 * 1024:
                    return 200, {"ok": True, "path": rel, "text": p.read_text(encoding="utf-8", errors="replace")[:512 * 1024],
                                 "truncated": True, "size": p.stat().st_size}
                return 200, {"ok": True, "path": rel,
                             "text": p.read_text(encoding="utf-8", errors="replace"),
                             "size": p.stat().st_size}

            if act == "folder" and method == "POST":
                base = safe(body.get("path") or "")
                name = (body.get("name") or "").strip().strip("/\\")
                if base is None or not name or "/" in name or "\\" in name:
                    return 400, {"ok": False, "error": "bad name"}
                target = base / name
                target.mkdir(parents=True, exist_ok=True)
                return 200, {"ok": True, "path": str(target.relative_to(lib)).replace("\\", "/")}

            if act == "doc" and method == "POST":
                base = safe(body.get("path") or "")
                name = (body.get("name") or "").strip().strip("/\\")
                if base is None or not name:
                    return 400, {"ok": False, "error": "bad name"}
                if not name.endswith(".md"):
                    name += ".md"
                target = base / name
                if not str(target.resolve()).startswith(str(lib)):
                    return 403, {"ok": False, "error": "path outside library"}
                target.write_text(body.get("text") or "", encoding="utf-8")
                return 200, {"ok": True, "path": str(target.relative_to(lib)).replace("\\", "/")}

            if act == "delete" and method == "POST":
                p = safe(body.get("path") or "")
                if p is None or p == lib:
                    return 400, {"ok": False, "error": "bad path"}
                if not p.exists():
                    return 404, {"ok": False, "error": "not found"}
                if p.is_dir():
                    import shutil as _sh
                    _sh.rmtree(p)
                else:
                    p.unlink()
                return 200, {"ok": True}

            if act == "search" and method == "GET":
                kw = (q.get("q", [""])[0] or "").strip().lower()
                hits = []
                if kw:
                    for f in lib.rglob("*"):
                        if f.is_file() and kw in f.name.lower():
                            hits.append({"name": f.name,
                                         "path": str(f.relative_to(lib)).replace("\\", "/"),
                                         "size": f.stat().st_size})
                        if len(hits) >= 100:
                            break
                return 200, {"ok": True, "hits": hits}

            return 404, {"ok": False, "error": "unknown library action"}

        # /api/version  界面指纹（前端用它检测自己是不是旧代码）
        if parts == ["api", "version"] and method == "GET":
            import hashlib as _h
            f = self.workspace / "harness-console" / "desk.html"
            b = f.read_bytes() if f.exists() else b""
            return 200, {"ok": True, "build": _h.sha256(b).hexdigest()[:10]}

        # /api/health  控制台 + 网关存活（快速 socket 探活，0.3s 超时）
        if parts == ["api", "health"] and method == "GET":
            import socket
            def probe(port):
                sk = socket.socket(); sk.settimeout(0.3)
                try:
                    return sk.connect_ex(("127.0.0.1", port)) == 0
                finally:
                    sk.close()
            return 200, {"ok": True, "console": True,
                         "gateway": probe(8733),
                         "data_dir": str(self.data_dir),
                         "data_dir_source": self.data_dir_source,
                         "auth": "none", "bind": "127.0.0.1"}

        # /api/workflow/draft  9 节点编排草稿（只读）
        if parts == ["api", "workflow", "draft"] and method == "GET":
            f = self.workspace / "harness-console" / "workflow.9nodes.json"
            if not f.exists():
                return 404, {"ok": False, "error": "draft not found"}
            return 200, json.loads(f.read_text(encoding="utf-8"))

        # /api/audit?n=  最近网关审计（只读，令牌只指纹）
        if parts == ["api", "audit"] and method == "GET":
            n = int((q.get("n", ["10"])[0] or 10))
            f = self.workspace / "multi-agent" / "cohort_l3" / "gateway_calls.jsonl"
            rows = []
            if f.exists():
                for line in f.read_text(encoding="utf-8").splitlines()[-max(1, min(n, 100)):]:
                    try:
                        e = json.loads(line)
                    except Exception:
                        continue
                    rows.append({"ts": e.get("ts"), "path": e.get("path"),
                                 "code": e.get("code"), "caller": e.get("caller"),
                                 "fp": e.get("token_fp"), "ms": e.get("ms")})
            return 200, {"ok": True, "rows": rows}

        # /api/reconcile  成本对账末行（有效行）
        if parts == ["api", "reconcile"] and method == "GET":
            f = self.workspace / "multi-agent" / "cohort_l3" / "cost_reconcile.jsonl"
            rows = []
            if f.exists():
                for line in f.read_text(encoding="utf-8").splitlines():
                    try:
                        rows.append(json.loads(line))
                    except Exception:
                        continue
            retracted = {r.get("retracts") for r in rows if r.get("kind") == "retraction"}
            valid = [r for r in rows if r.get("kind") == "reconcile" and r.get("ts") not in retracted]
            last = valid[-1] if valid else {}
            return 200, {"ok": True, "period": last.get("period"),
                         "provider": last.get("matched_provider"),
                         "calls": last.get("matched_calls"),
                         "estimate_cny": last.get("estimate_cny"),
                         "balance_delta_cny": last.get("balance_delta_cny"),
                         "deviation_pct": last.get("deviation_pct"),
                         "calibration": last.get("calibration")}

        # /api/artifacts/tree
        if parts == ["api", "artifacts", "tree"] and method == "GET":
            sid = (q.get("sid", [""])[0] or "").strip()
            which = (q.get("root", ["session"])[0] or "session").strip()
            if which == "shared":
                root = self.workspace / "shared"
            elif which == "agents":
                root = self.workspace / "shared" / "agents"
            else:
                root = self.store.dir(sid) if sid else (self.workspace / "shared")
            if not root.exists():
                return 404, {"ok": False, "error": "no such dir: %s" % root}
            return 200, {"ok": True, "root": str(root), "kind": which,
                         "tree": self._tree(root)}

        # /api/artifacts?path=
        if parts == ["api", "artifacts"] and method == "GET":
            rel = (q.get("path", [""])[0] or "").strip()
            if not rel:
                return 400, {"ok": False, "error": "path required"}
            p = self._safe_path(rel)
            if not p or not p.exists() or not p.is_file():
                return 404, {"ok": False, "error": "file not found"}
            size = p.stat().st_size
            info = {"ok": True, "path": str(p), "size": size,
                    "ext": p.suffix.lower(), "truncated": size > MAX_PREVIEW}
            if p.suffix.lower() in TEXT_EXT:
                data = p.read_bytes()[:MAX_PREVIEW]
                info["text"] = data.decode("utf-8", "replace")
            elif p.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp", ".gif"):
                import base64
                info["mime"] = "image/" + p.suffix.lower().lstrip(".")
                info["base64"] = base64.b64encode(p.read_bytes()).decode()
            else:
                info["binary"] = True
            return 200, info

        return 404, {"ok": False, "error": "not found"}


def selftest() -> int:
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        ws = Path(td)
        (ws / "shared").mkdir()
        api = SessionAPI(ws)
        code, r = api.handle("POST", "/api/sessions", "", {"title": "冒烟"})
        assert code == 200 and r["ok"], r
        sid = r["session"]["sid"]
        code, r = api.handle("GET", "/api/sessions", "", {})
        assert code == 200 and len(r["sessions"]) == 1
        code, r = api.handle("POST", "/api/sessions/%s/message" % sid, "",
                             {"role": "user", "text": "你好"})
        assert code == 200
        code, r = api.handle("GET", "/api/sessions/%s" % sid, "", {})
        assert code == 200 and len(r["messages"]) >= 2
        f = ws / "shared" / "note.md"
        f.write_text("# hi", encoding="utf-8")
        code, r = api.handle("GET", "/api/artifacts", "path=shared/note.md", {})
        assert code == 200 and r["text"].startswith("# hi")
        code, r = api.handle("GET", "/api/artifacts", "path=../../etc/passwd", {})
        assert code in (403, 404), (code, r)
        print("session_api selftest: OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(selftest())
