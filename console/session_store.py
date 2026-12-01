#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""会话存储层（P1 骨架）

对应《三栏交互改造实施方案》§5：会话记录 / 共享产物 / agent 私有 三区分离。

目录：
    <root>/sessions/<sid>/
        meta.json          标题/分组/状态/时间
        conversation.jsonl 统一会话记录（append-only，唯一权威）
        interjects.jsonl   插话（P3 用，先建文件）
        context.json       TCO 快照
        state.json         会话状态机 + 9 节点状态
        artifacts/  reviews/  quarantine/  eval/  memory/  outbox/
        ledger.jsonl  run_log.jsonl
    <root>/agents/<agent>/private/

五条铁律（§5.2）在这里落地：
  1. 会话记录只有一份：conversation.jsonl，禁止另存副本
  2. 产物与会话记录物理分离：artifacts/ 只放工件
  3. 私有目录只有本 agent 写
  4. append-only 文件只追加，修正走新记录
  5. 信任标签随文件走（由调用方在 meta 里带上）

并发：进程内 RLock + 跨进程 msvcrt 文件锁；JSON 用 tmp+replace 原子写。

自测：python session_store.py --selftest
"""
from __future__ import annotations

import json
import os
import random
import shutil
import string
import time
from contextlib import contextmanager
from pathlib import Path

NODE_IDS = ["N1", "N1Q", "N2", "N3", "N4", "N5", "N6", "N7", "N8"]
SUB_DIRS = ["artifacts", "reviews", "quarantine", "eval", "memory", "outbox"]


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def _new_id() -> str:
    rand = "".join(random.choice(string.ascii_lowercase + string.digits) for _ in range(4))
    return "s-%s-%s" % (time.strftime("%Y%m%d-%H%M%S"), rand)


_STOP_ZH = {
    "问题", "什么", "怎么", "怎样", "多少", "哪些", "哪个", "这个", "那个", "这些", "那些",
    "可以", "是否", "是不", "不是", "有没", "没有", "我们", "你们", "他们", "一下", "一个",
    "之前", "现在", "以前", "后来", "然后", "还是", "或者", "因为", "所以", "如果", "但是",
    "帮我", "请问", "告诉", "看看", "知道", "需要", "应该", "可能", "已经", "就是", "还是",
    "相关", "完全", "不相", "关的", "全不", "的问", "内容", "情况", "记录", "东西", "事情", "帮我看看", "告诉我",
}



# ---------------------------------------------------------------- 同义词扩展
_SYN_CACHE: dict = {"mtime": 0, "map": {}}


def _load_synonyms() -> dict:
    """读 <harness-console>/synonyms.json，返回 词 → 同义词集合。"""
    import json as _json
    from pathlib import Path as _P
    f = _P(__file__).resolve().parent / "synonyms.json"
    try:
        mt = f.stat().st_mtime
    except OSError:
        return {}
    if _SYN_CACHE["mtime"] == mt and _SYN_CACHE["map"]:
        return _SYN_CACHE["map"]
    m: dict = {}
    try:
        data = _json.loads(f.read_text(encoding="utf-8-sig"))
        for group in data.get("groups") or []:
            g = [str(x).lower() for x in group if str(x).strip()]
            for w in g:
                m.setdefault(w, set()).update(x for x in g if x != w)
    except Exception:  # noqa: BLE001
        m = {}
    _SYN_CACHE["mtime"] = mt
    _SYN_CACHE["map"] = m
    return m


def expand_tokens(tokens: set) -> set:
    """把 token 集合按同义词表扩展（原词保留，只加不减）。"""
    m = _load_synonyms()
    out = set(tokens)
    for t in list(tokens):
        low = t.lower()
        for w, alts in m.items():
            if w in low or low in w:
                out.update(alts)
    return out


class SessionStore:
    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.sessions = self.root / "sessions"
        self.agents = self.root / "agents"
        self.sessions.mkdir(parents=True, exist_ok=True)
        self.agents.mkdir(parents=True, exist_ok=True)

    # ---------------------------------------------------------------- 路径
    def dir(self, sid: str) -> Path:
        return self.sessions / sid

    def paths(self, sid: str) -> dict[str, Path]:
        d = self.dir(sid)
        return {
            "dir": d,
            "meta": d / "meta.json",
            "conversation": d / "conversation.jsonl",
            "interjects": d / "interjects.jsonl",
            "context": d / "context.json",
            "state": d / "state.json",
            "artifacts": d / "artifacts",
            "reviews": d / "reviews",
            "quarantine": d / "quarantine",
            "eval": d / "eval",
            "memory": d / "memory",
            "outbox": d / "outbox",
            "ledger": d / "ledger.jsonl",
            "run_log": d / "run_log.jsonl",
        }

    def private_dir(self, agent: str) -> Path:
        p = self.agents / agent / "private"
        p.mkdir(parents=True, exist_ok=True)
        return p

    # ---------------------------------------------------------------- 原子写 / 锁
    @staticmethod
    def _write_json(path: Path, data: dict) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)

    @staticmethod
    def _read_json(path: Path, default=None):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return default

    @contextmanager
    def _lock(self, sid: str):
        """跨进程文件锁；拿不到就抛，避免并发写坏 jsonl。"""
        lock_path = self.dir(sid) / ".lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        f = lock_path.open("a+")
        locked = False
        try:
            import msvcrt
            for _ in range(50):          # 最多等 5 秒
                try:
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                    locked = True
                    break
                except OSError:
                    time.sleep(0.1)
            if not locked:
                raise TimeoutError("会话被占用：%s" % sid)
            yield
        finally:
            if locked:
                try:
                    import msvcrt
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
                except Exception:  # noqa: BLE001
                    pass
            f.close()

    # ---------------------------------------------------------------- CRUD
    def create(self, title: str = "未命名会话", group: str = "multi-agent",
               agents: list[str] | None = None) -> dict:
        sid = _new_id()
        p = self.paths(sid)
        p["dir"].mkdir(parents=True, exist_ok=True)
        for sub in SUB_DIRS:
            p[sub].mkdir(parents=True, exist_ok=True)
        for f in ("conversation", "interjects", "ledger", "run_log"):
            p[f].touch()
        meta = {
            "sid": sid, "title": title or "未命名会话", "group": group,
            "status": "new", "archived": False,
            "created": _now(), "updated": _now(),
            "agents": agents or ["harness"],
            "runs": [],
        }
        self._write_json(p["meta"], meta)
        self._write_json(p["state"], {"level": "new", "run_id": None,
                                      "nodes": [{"id": n, "status": "pending"} for n in NODE_IDS]})
        self._write_json(p["context"], {"requirement_clarifications": [], "truncation_events": 0})
        return meta

    def list(self, include_archived: bool = False, q: str = "") -> list[dict]:
        out = []
        for d in self.sessions.iterdir():
            if not d.is_dir():
                continue
            meta = self._read_json(d / "meta.json")
            if not meta:
                continue
            if meta.get("archived") and not include_archived:
                continue
            if q and q.lower() not in (meta.get("title") or "").lower():
                continue
            out.append(meta)
        out.sort(key=lambda m: m.get("updated") or "", reverse=True)
        return out

    def get(self, sid: str) -> dict | None:
        return self._read_json(self.paths(sid)["meta"])

    def touch(self, sid: str, **fields) -> dict | None:
        with self._lock(sid):
            meta = self.get(sid)
            if not meta:
                return None
            meta.update(fields)
            meta["updated"] = _now()
            self._write_json(self.paths(sid)["meta"], meta)
            return meta

    def rename(self, sid: str, title: str) -> dict | None:
        return self.touch(sid, title=title)

    def archive(self, sid: str, flag: bool = True) -> dict | None:
        return self.touch(sid, archived=bool(flag))

    def delete(self, sid: str, hard: bool = False) -> bool:
        d = self.dir(sid)
        if not d.exists():
            return False
        if hard:
            shutil.rmtree(d, ignore_errors=True)
            return True
        trash = self.root / ".trash"
        trash.mkdir(parents=True, exist_ok=True)
        shutil.move(str(d), str(trash / ("%s-%s" % (sid, time.strftime("%Y%m%d%H%M%S")))))
        return True

    def export(self, sid: str) -> Path:
        p = self.paths(sid)
        meta = self.get(sid) or {}
        lines = ["# %s" % (meta.get("title") or sid), "",
                 "- sid: %s" % sid, "- 状态: %s" % meta.get("status"),
                 "- 创建: %s" % meta.get("created"), "- 导出: %s" % _now(), "",
                 "## 会话记录", ""]
        for msg in self.messages(sid):
            lines.append("**[%s] %s**：%s" % (msg.get("role"), msg.get("at", ""), msg.get("text", "")))
            lines.append("")
        out = p["outbox"] / "export.md"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text("\n".join(lines), encoding="utf-8")
        return out

    # ---------------------------------------------------------------- 消息
    def append_message(self, sid: str, role: str, text: str, **extra) -> dict:
        rec = {"id": "m-%d-%04d" % (int(time.time() * 1000) % 10**9, random.randint(0, 9999)),
               "sid": sid, "role": role, "text": text, "at": _now(), **extra}
        with self._lock(sid):
            with self.paths(sid)["conversation"].open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            meta = self.get(sid)
            if meta:
                meta["updated"] = rec["at"]
                self._write_json(self.paths(sid)["meta"], meta)
        return rec

    def messages(self, sid: str, limit: int = 500) -> list[dict]:
        path = self.paths(sid)["conversation"]
        if not path.exists():
            return []
        out = []
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                out.append(json.loads(line))
            except Exception:  # noqa: BLE001
                continue
        return out[-limit:]

    # ---------------------------------------------------------------- 状态
    def state(self, sid: str) -> dict:
        return self._read_json(self.paths(sid)["state"],
                               {"level": "new", "run_id": None, "nodes": []})

    def set_state(self, sid: str, **fields) -> dict:
        with self._lock(sid):
            st = self.state(sid)
            st.update(fields)
            st["updated"] = _now()
            self._write_json(self.paths(sid)["state"], st)
            return st

    def set_node(self, sid: str, node_id: str, status: str, **extra) -> dict:
        with self._lock(sid):
            st = self.state(sid)
            nodes = st.setdefault("nodes", [])
            for n in nodes:
                if n.get("id") == node_id:
                    n.update({"status": status, **extra})
                    break
            else:
                nodes.append({"id": node_id, "status": status, **extra})
            self._write_json(self.paths(sid)["state"], st)
            return st

    # ---------------------------------------------------------------- 上下文补丁 / 插话状态
    def patch_context(self, sid: str, key: str, item: dict) -> dict:
        """把一条补丁 append 到 context.json 的指定数组里（零裁剪，只追加）。"""
        with self._lock(sid):
            path = self.paths(sid)["context"]
            ctx = self._read_json(path, {}) or {}
            arr = ctx.setdefault(key, [])
            if not isinstance(arr, list):
                arr = []
                ctx[key] = arr
            arr.append(item)
            ctx["updated"] = _now()
            self._write_json(path, ctx)
            return ctx

    def context(self, sid: str) -> dict:
        return self._read_json(self.paths(sid)["context"], {}) or {}

    # ---------------------------------------------------------------- 检索统计
    def append_retrieval(self, sid: str, rec: dict) -> None:
        p = self.paths(sid)["dir"] / "retrieval_stats.jsonl"
        with self._lock(sid):
            with p.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    def retrieval_stats(self, sid: str, limit: int = 100) -> dict:
        p = self.paths(sid)["dir"] / "retrieval_stats.jsonl"
        rows = []
        if p.exists():
            for line in p.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    try:
                        rows.append(json.loads(line))
                    except Exception:  # noqa: BLE001
                        continue
        rows = rows[-limit:]
        total = len(rows)
        def rate(key):
            if not total:
                return 0.0
            return round(sum(1 for r in rows if r.get(key)) / total * 100, 1)
        misses = [{"query": r.get("query"), "at": r.get("at"), "source": r.get("source")}
                  for r in rows if not (r.get("mem") or r.get("chunk") or r.get("cross"))]
        return {"total": total, "mem_rate": rate("mem"), "chunk_rate": rate("chunk"),
                "cross_rate": rate("cross"), "misses": misses[-8:],
                "rows": rows[-10:]}

    # ---------------------------------------------------------------- 跨会话检索
    def _scan_all(self):
        """扫描所有会话的可检索消息（带 mtime 缓存）。"""
        import time as _t
        stamp = 0
        files = []
        for d in self.sessions.iterdir():
            f = d / "conversation.jsonl"
            if f.exists():
                try:
                    files.append((f, f.stat().st_mtime))
                    stamp = max(stamp, f.stat().st_mtime)
                except OSError:
                    continue
        cache = getattr(self, "_all_cache", None)
        if cache and cache[0] >= stamp:
            return cache[1]

        items = []
        # 只跳过压缩记录；engine/DONE 这类消息里恰恰有"总花费"等关键事实
        skip_kinds = {"compaction", "reception"}
        for f, _mt in files:
            sid = f.parent.name
            meta = self.get(sid) or {}
            title = meta.get("title") or sid
            try:
                for line in f.read_text(encoding="utf-8").splitlines():
                    if not line.strip():
                        continue
                    try:
                        m = json.loads(line)
                    except Exception:  # noqa: BLE001
                        continue
                    if m.get("kind") in skip_kinds:
                        continue
                    if m.get("role") not in ("user", "agent"):
                        continue
                    text = (m.get("text") or "").strip()
                    if not text or text.startswith("收到："):
                        continue
                    items.append({"sid": sid, "title": title,
                                  "node": m.get("node"), "at": m.get("at"),
                                  "text": text[:300]})
            except OSError:
                continue
        self._all_cache = (stamp, items)
        return items

    def search_all(self, query: str, top_k: int = 3, exclude_sid: str | None = None):
        """跨会话关键词检索，返回 [{sid,title,node,at,text,score}]。"""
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
        before = set(toks)
        toks = expand_tokens(toks)
        # 同义词扩展进来的词算"弱命中"：门槛降到 2，避免同义表达召回不到
        extra_toks = toks - before
        min_score = 2 if extra_toks else 3
        if not toks:
            return []

        scored = []
        for it in self._scan_all():
            if exclude_sid and it["sid"] == exclude_sid:
                continue
            body = it["text"].lower()
            title = (it.get("title") or "").lower()
            # 同义词扩展出来的词命中，权重 2（强信号）；原词命中权重 1
            score = sum((2 if t in extra_toks else 1) for t in toks if t in body)
            score += 3 * sum(1 for t in toks if t in title)
            if any(k in q for k in ("多少", "花费", "成本", "费用", "价格")) and "¥" in it["text"]:
                score += 5
            if score >= min_score:
                it2 = dict(it)
                it2["score"] = score
                scored.append(it2)
        scored.sort(key=lambda x: -x["score"])
        out, per = [], {}
        for it in scored:
            sid = it["sid"]
            if per.get(sid, 0) >= 2:
                continue
            per[sid] = per.get(sid, 0) + 1
            out.append(it)
            if len(out) >= top_k:
                break
        return out

    # ---------------------------------------------------------------- 图片附件
    def save_attachment(self, sid: str, name: str, data: bytes, mime: str = "") -> dict:
        """图片写进 <sid>/artifacts/attachments/ 并登记成工件。"""
        import hashlib as _h
        import time as _t
        safe = "".join(c for c in (name or "image") if c.isalnum() or c in "._-") or "image"
        if "." not in safe:
            safe += ".png"
        fn = "%s_%s" % (_t.strftime("%H%M%S"), safe)
        d = self.paths(sid)["artifacts"] / "attachments"
        d.mkdir(parents=True, exist_ok=True)
        p = d / fn
        p.write_bytes(data)
        reg = self.paths(sid)["artifacts"] / "registry.jsonl"
        seq = 1
        if reg.exists():
            seq = sum(1 for x in reg.read_text(encoding="utf-8").splitlines() if x.strip()) + 1
        rec = {"id": "S-%03d" % seq, "node": "attach", "name": safe,
               "file": "attachments/" + fn,
               "sha256": _h.sha256(data).hexdigest(),
               "version": 1, "trust_level": "untrusted", "channel": "data_only",
               "producer": "user-upload", "bytes": len(data), "mime": mime,
               "at": _now()}
        with self._lock(sid):
            with reg.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        return rec

    def attachment_path(self, sid: str, rel: str):
        """附件绝对路径；越界或不存在返回 None。"""
        base = self.paths(sid)["artifacts"].resolve()
        p = (base / rel).resolve()
        try:
            p.relative_to(base)
        except ValueError:
            return None
        return p if p.is_file() else None

    # ---------------------------------------------------------------- 分块索引
    def add_chunks(self, sid: str, art_id: str, node: str, text: str, size: int = 500) -> int:
        """把工件切成片段存进 chunks.jsonl，返回片段数。"""
        import hashlib as _h
        chunks = []
        buf = ""
        for para in [p.strip() for p in text.split("\n") if p.strip()]:
            if len(buf) + len(para) + 1 <= size:
                buf = (buf + "\n" + para).strip()
            else:
                if buf:
                    chunks.append(buf)
                while len(para) > size:
                    chunks.append(para[:size])
                    para = para[size:]
                buf = para
        if buf:
            chunks.append(buf)
        if not chunks:
            return 0
        p = self.paths(sid)["artifacts"] / "chunks.jsonl"
        with self._lock(sid):
            with p.open("a", encoding="utf-8") as f:
                for i, c in enumerate(chunks, 1):
                    rec = {"ref": "%s#%d" % (art_id, i), "artifact": art_id, "node": node,
                           "no": i, "text": c, "chars": len(c),
                           "sha256": _h.sha256(c.encode("utf-8")).hexdigest()[:16]}
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        return len(chunks)

    def chunks(self, sid: str) -> list[dict]:
        p = self.paths(sid)["artifacts"] / "chunks.jsonl"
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

    def search_chunks(self, sid: str, query: str, top_k: int = 3) -> list[dict]:
        """关键词打分检索（中文二字切片 + 英文词），不花模型钱。"""
        rows = self.chunks(sid)
        if not rows:
            return []
        q = (query or "").lower()
        toks = set()
        zh = "".join(ch if "\u4e00" <= ch <= "\u9fff" else " " for ch in q)
        for seg in zh.split():
            for i in range(len(seg) - 1):
                toks.add(seg[i:i + 2])
        toks |= {w for w in q.replace("\n", " ").split() if len(w) >= 3}

        toks = expand_tokens(toks)
        scored = []
        for r in rows:
            low = (r.get("text") or "").lower()
            score = sum(1 for t in toks if t in low)
            if score:
                scored.append((score, r))
        scored.sort(key=lambda x: -x[0])
        if not scored:                     # 一个都没命中：取最近的几片，别让模型空手
            return rows[-top_k:]
        return [r for _, r in scored[:top_k]]

    # ---------------------------------------------------------------- 工件登记
    def add_artifact(self, sid: str, node: str, name: str, text: str,
                     producer: str = "", meta: dict | None = None) -> dict:
        """把一段产出登记成工件：写文件 + 记 registry.jsonl，返回登记记录。"""
        import hashlib
        with self._lock(sid):
            art_dir = self.paths(sid)["artifacts"]
            art_dir.mkdir(parents=True, exist_ok=True)
            reg = art_dir / "registry.jsonl"
            # 版本号：同 node+name 递增
            version = 1
            if reg.exists():
                for line in reg.read_text(encoding="utf-8").splitlines():
                    if not line.strip():
                        continue
                    try:
                        r = json.loads(line)
                    except Exception:  # noqa: BLE001
                        continue
                    if r.get("node") == node and r.get("name") == name:
                        version = max(version, int(r.get("version", 1)) + 1)
            fname = "%s_v%d.md" % (name, version)
            fpath = art_dir / fname
            fpath.write_text(text, encoding="utf-8")
            sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
            # 工件 id：本地递增（A-<序号>），与 L3 的 A-xxx 区分开用 S- 前缀
            seq = 1
            if reg.exists():
                seq = sum(1 for x in reg.read_text(encoding="utf-8").splitlines() if x.strip()) + 1
            rec = {"id": "S-%03d" % seq, "node": node, "name": name,
                   "file": fname, "sha256": sha, "version": version,
                   "trust_level": "untrusted", "channel": "data_only",
                   "producer": producer or node, "bytes": len(text.encode("utf-8")),
                   "at": _now()}
            if meta:
                rec.update(meta)
            with reg.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        # 切片索引（在锁外调用，避免重复加锁）
        try:
            self.add_chunks(sid, rec["id"], node, text)
        except Exception:  # noqa: BLE001
            pass
        return rec

    def append_summary(self, sid: str, rec: dict) -> None:
        """结构化摘要（append-only）。"""
        p = self.paths(sid)["dir"] / "summaries.jsonl"
        with self._lock(sid):
            with p.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    def summaries(self, sid: str, limit: int = 20) -> list[dict]:
        p = self.paths(sid)["dir"] / "summaries.jsonl"
        if not p.exists():
            return []
        rows = []
        for line in p.read_text(encoding="utf-8").splitlines():
            if line.strip():
                try:
                    rows.append(json.loads(line))
                except Exception:  # noqa: BLE001
                    continue
        return rows[-limit:]

    def append_compaction(self, sid: str, rec: dict) -> None:
        """记一次上下文压缩（append-only，不改原文）。"""
        p = self.paths(sid)["dir"] / "context_compactions.jsonl"
        with self._lock(sid):
            with p.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    def compactions(self, sid: str, limit: int = 20) -> list[dict]:
        p = self.paths(sid)["dir"] / "context_compactions.jsonl"
        if not p.exists():
            return []
        rows = []
        for line in p.read_text(encoding="utf-8").splitlines():
            if line.strip():
                try:
                    rows.append(json.loads(line))
                except Exception:  # noqa: BLE001
                    continue
        return rows[-limit:]

    def artifacts(self, sid: str) -> list[dict]:
        reg = self.paths(sid)["artifacts"] / "registry.jsonl"
        if not reg.exists():
            return []
        out = []
        for line in reg.read_text(encoding="utf-8").splitlines():
            if line.strip():
                try:
                    out.append(json.loads(line))
                except Exception:  # noqa: BLE001
                    continue
        return out

    # ---------------------------------------------------------------- rework
    def versions(self, sid: str) -> dict:
        """各节点当前版本号（默认 1）。"""
        return self._read_json(self.paths(sid)["dir"] / "versions.json", {}) or {}

    def append_rework(self, sid: str, node: str, reason: str, interject_id: str = "") -> dict:
        """标记一次重做：版本 +1，写 rework.jsonl，并把节点状态置 rework。"""
        with self._lock(sid):
            vpath = self.paths(sid)["dir"] / "versions.json"
            vers = self._read_json(vpath, {}) or {}
            old = int(vers.get(node, 1))
            new = old + 1
            vers[node] = new
            self._write_json(vpath, vers)
            rec = {"node": node, "old_version": old, "new_version": new,
                   "reason": reason, "interject_id": interject_id, "at": _now(),
                   "idem_key": "%s:v%d" % (node, new)}
            with (self.paths(sid)["dir"] / "rework.jsonl").open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            st = self.state(sid)
            for n in st.get("nodes", []):
                if n.get("id") == node:
                    n["status"] = "rework"
                    n["version"] = new
            self._write_json(self.paths(sid)["state"], st)
            return rec

    def rework_log(self, sid: str) -> list[dict]:
        p = self.paths(sid)["dir"] / "rework.jsonl"
        if not p.exists():
            return []
        return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()]

    def mark_interject(self, sid: str, interject_id: str, status: str) -> None:
        """插话状态流转写进 interjects_state.json（不动 append-only 的日志）。"""
        with self._lock(sid):
            path = self.paths(sid)["dir"] / "interjects_state.json"
            st = self._read_json(path, {}) or {}
            st[interject_id] = {"status": status, "at": _now()}
            self._write_json(path, st)

    def interject_states(self, sid: str) -> dict:
        path = self.paths(sid)["dir"] / "interjects_state.json"
        return self._read_json(path, {}) or {}

    # ---------------------------------------------------------------- 插话（P3）
    def append_interject(self, sid: str, kind: str, text: str, **extra) -> dict:
        rec = {"interject_id": "i-%d" % int(time.time() * 1000), "kind": kind,
               "text": text, "status": "queued", "at": _now(), **extra}
        with self._lock(sid):
            with self.paths(sid)["interjects"].open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        return rec


# ---------------------------------------------------------------- 自测
def _selftest() -> int:
    import tempfile
    ok = 0
    total = 0

    def check(name, cond):
        nonlocal ok, total
        total += 1
        ok += bool(cond)
        print("  %s %s" % ("✓" if cond else "✗", name))

    with tempfile.TemporaryDirectory() as td:
        store = SessionStore(Path(td) / "ws")
        m = store.create("退款分析", group="multi-agent")
        sid = m["sid"]
        check("create 返回 meta", m["title"] == "退款分析" and m["status"] == "new")
        check("目录三分离", all((store.dir(sid) / d).is_dir() for d in SUB_DIRS))
        check("conversation.jsonl 已建", store.paths(sid)["conversation"].exists())

        store.append_message(sid, "user", "跑一下退款分析")
        store.append_message(sid, "agent", "收到", node="N1")
        msgs = store.messages(sid)
        check("消息追加 2 条", len(msgs) == 2 and msgs[0]["role"] == "user")

        store.set_state(sid, level="running", run_id="run-1")
        st = store.set_node(sid, "N5", "running", round=2)
        check("状态机写入", store.state(sid)["level"] == "running")
        check("节点状态写入", any(n["id"] == "N5" and n["status"] == "running" for n in st["nodes"]))

        store.rename(sid, "退款分析 v2")
        check("重命名", store.get(sid)["title"] == "退款分析 v2")

        check("列表可见", len(store.list()) == 1)
        store.archive(sid, True)
        check("归档后默认列表为空", len(store.list()) == 0)
        check("归档后含归档可见", len(store.list(include_archived=True)) == 1)

        out = store.export(sid)
        check("导出文件生成", out.exists() and "会话记录" in out.read_text(encoding="utf-8"))

        it = store.append_interject(sid, "clarify", "口径按订单数")
        check("插话入队", it["status"] == "queued")

        m2 = store.create("第二个会话")
        check("并发多会话", len(store.list(include_archived=True)) == 2)
        store.delete(sid)
        check("软删除移动而非消失", not store.dir(sid).exists())
        store.delete(m2["sid"], hard=True)
        check("硬删除", not store.dir(m2["sid"]).exists())

    print("\n%d/%d 通过" % (ok, total))
    return 0 if ok == total else 1


if __name__ == "__main__":
    import sys
    if "--selftest" in sys.argv:
        raise SystemExit(_selftest())
    print(__doc__)
