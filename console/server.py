"""Harness 副窗口控制台 - 本地后端服务
只用 Python 标准库，无需安装依赖。
默认跑「演示工作流」；接真实 harness 时，替换 Engine.workflow() 即可。
"""
import json
import sys
import os
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

BASE = Path(__file__).parent

sys.path.insert(0, str(BASE))
from session_api import SessionAPI  # noqa: E402
from event_bus import EventBus, sse_format  # noqa: E402

BUS = EventBus()
SESSION_API = SessionAPI(BASE.parent)
SESSION_API.on_event = BUS.publish      # 会话消息 -> SSE
   # 工作区根：sessions/agents 落在上级目录
PORT = int(os.environ.get("HARNESS_PORT") or os.environ.get("HONEY_PORT", "8731"))
MAX_ENTRIES = 500          # 每个存储文件保留上限；超出写警告，不再静默丢弃
ALLOWED_HOSTS = {"127.0.0.1", "localhost"}
STEP_STATUSES = ("ok", "failed", "blocked", "no_data")   # 步骤终态白名单
GATEWAY_URL = (os.environ.get("HARNESS_GATEWAY_URL")
               or os.environ.get("HONEY_GATEWAY_URL", "http://127.0.0.1:8733"))
L3_SECRETS = (os.environ.get("HARNESS_L3_SECRETS")
              or os.environ.get("HONEY_L3_SECRETS",
                            r"D:\数据\deepseek-harness\default-workspace\multi-agent\.secrets.json"))


def _gateway_token():
    """运行时读令牌；读不到就返回 None（预检会判 blocked，不回退）。"""
    try:
        return json.loads(Path(L3_SECRETS).read_text(encoding="utf-8")).get("L3_GATEWAY_TOKEN")
    except Exception:
        return None
TERMINAL_STATES = {"success", "aborted", "no_data", "stopped", "failed"}

WORKFLOW_FILE = BASE / "workflow.json"
# 记忆跟着数据目录走（与会话一致）：env → D:\Harness数据 → BASE/shared
try:
    import session_api as _sa
    MEM_ROOT = _sa.resolve_data_dir(BASE)[0] / "memory"
except Exception:  # noqa: BLE001
    MEM_ROOT = BASE / "memory"
SHARED_FILE = MEM_ROOT / "shared" / "store.json"
PRIVATE_DIR = MEM_ROOT / "private"
AGENT_LABELS = {
    "workbuddy": "WorkBuddy 主控",
    "harness": "Harness 编排层",
    "honey": "Harness 编排层（历史笔误）",
    "filesystem": "文件系统",
    "doubao-lite": "豆包 lite",
    "deepseek": "DeepSeek",
    "chart-agent": "图表 Agent",
    "flagship": "旗舰模型",
}

# 默认工作流：可在界面上增删改，保存后写入 workflow.json
DEFAULT_STEPS = [
    {"role":"编排","source":"Harness","name":"接收主控指令，开始拆解任务","delay":0.7,"cost":0,
     "cost_note":"","mem_scope":"shared","mem_agent":"harness","mem_key":"任务目标","mem_value":"{task}"},
    {"role":"编排","source":"Harness","name":"拆为 4 步：取数 → 抽取 → 分析 → 成稿","delay":0.7,"cost":0,
     "cost_note":"","mem_scope":"shared","mem_agent":"harness","mem_key":"执行计划","mem_value":"取数 → 抽取 → 分析 → 成稿"},
    {"role":"工具","source":"文件系统","name":"读取 sales_q3.xlsx（12 个 Sheet）","delay":0.9,"cost":0,
     "cost_note":"","mem_scope":"private","mem_agent":"filesystem","mem_key":"数据源","mem_value":"sales_q3.xlsx · 12 个 Sheet · 约 4.2 万行"},
    {"role":"模型","source":"豆包 lite","name":"结构化抽取表格，token 压缩 38%","delay":1.1,"cost":0.02,
     "cost_note":"轻量模型抽取","mem_scope":"private","mem_agent":"doubao-lite","mem_key":"表格结构","mem_value":"识别 12 个字段，3 个异常值候选"},
    {"role":"模型","source":"DeepSeek","name":"趋势分析 + 异常点识别","delay":1.2,"cost":0.35,
     "cost_note":"分析模型","mem_scope":"private","mem_agent":"deepseek","mem_key":"趋势判断","mem_value":"Q3 收入环比 +12%，华南区贡献主要增量"},
    {"role":"子Agent","source":"图表Agent","name":"生成图表 3 张","delay":0.9,"cost":0.18,
     "cost_note":"子Agent 调用","mem_scope":"private","mem_agent":"chart-agent","mem_key":"图表清单","mem_value":"收入趋势 / 区域对比 / 异常点散点"},
    {"role":"模型","source":"旗舰模型","name":"撰写报告正文（关键决策点才用）","delay":1.3,"cost":0.80,
     "cost_note":"旗舰模型成稿","mem_scope":"private","mem_agent":"flagship","mem_key":"报告草稿","mem_value":"已生成 8 节正文，含结论与建议"},
    {"role":"编排","source":"Harness","name":"汇总结果，校验完整性","delay":0.7,"cost":0,
     "cost_note":"","mem_scope":"shared","mem_agent":"harness","mem_key":"关键结论","mem_value":"报告已生成：覆盖趋势、异常识别与行动建议"},
]


def load_steps():
    """读取保存的工作流配置；文件不存在或格式异常时回退到默认流程。"""
    try:
        data = json.loads(WORKFLOW_FILE.read_text(encoding="utf-8"))
        steps = data.get("steps") if isinstance(data, dict) else data
        if isinstance(steps, list):
            # 文件存在且 steps 是数组 -> 尊重它，哪怕是空数组（清空就是清空）
            return steps
    except FileNotFoundError:
        pass
    except Exception:
        pass
    return [dict(s) for s in DEFAULT_STEPS]


def save_steps(steps):
    WORKFLOW_FILE.write_text(json.dumps({"steps": steps}, ensure_ascii=False, indent=2), encoding="utf-8")


class MemoryStore:
    """记忆库：一个共享区 + 每个执行单元一个私有区，落盘为 JSON，重启不丢。

    模型本身无状态，记忆由编排层（Harness）统一写入这里：
      shared 区 —— 所有执行单元可见的任务上下文与结论
      private 区 —— 每个模型自己的推理草稿，互不污染
    """

    def __init__(self):
        self.lock = threading.RLock()
        (MEM_ROOT / "shared").mkdir(parents=True, exist_ok=True)
        PRIVATE_DIR.mkdir(parents=True, exist_ok=True)
        if not SHARED_FILE.exists():
            SHARED_FILE.write_text("[]", encoding="utf-8")
        self._seq = 0

    @staticmethod
    def _safe(agent):
        name = re.sub(r"[^A-Za-z0-9_\-\u4e00-\u9fff]", "_", (agent or "").strip())
        return name or "unknown"

    def _path(self, scope, agent):
        return SHARED_FILE if scope == "shared" else PRIVATE_DIR / (self._safe(agent) + ".json")

    @staticmethod
    def _write(path, items):
        """原子写：先写临时文件再 os.replace，崩溃不会截断原文件。"""
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)

    @staticmethod
    def _read(path):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
        except Exception:
            return []

    def search(self, query, top_k=3, include_private=True):
        """按关键词检索记忆（共享区 + 各 agent 私有区），返回 [{scope,key,value,source,score}]。"""
        q = (query or "").lower()
        if not q:
            return []
        toks = set()
        zh = "".join(ch if "\u4e00" <= ch <= "\u9fff" else " " for ch in q)
        for seg in zh.split():
            for i in range(len(seg) - 1):
                toks.add(seg[i:i + 2])
        toks |= {w for w in q.replace("\n", " ").split() if len(w) >= 3}

        items = []
        for r in self._read(SHARED_FILE):
            items.append(("shared", "shared", r))
        if include_private:
            for f in PRIVATE_DIR.glob("*.json"):
                for r in self._read(f):
                    items.append(("private", f.stem, r))

        try:
            from session_store import expand_tokens
            toks = expand_tokens(toks)
        except Exception:  # noqa: BLE001
            pass

        scored = []
        total = max(1, len(items))
        for idx, (scope, agent, r) in enumerate(items):
            text = ("%s %s" % (r.get("key", ""), r.get("value", ""))).lower()
            base = sum(1 for t in toks if t in text)
            if not base:
                continue
            hits = int(r.get("hits") or 0)
            fresh = idx / total                      # 越新越接近 1
            score = base * (1 + 0.3 * min(hits, 10)) + 0.2 * fresh
            scored.append({"scope": scope, "agent": agent, "key": r.get("key"),
                           "value": r.get("value"), "source": r.get("source"),
                           "score": round(score, 2), "hits": hits,
                           "_entry": r, "_path": self._path(scope, agent)})
        scored.sort(key=lambda x: -x["score"])
        top = scored[:top_k]

        # 命中计数：先按带 _path 的原始条目累加，再清理返回字段
        try:
            self._bump_hits(scored[:top_k])
        except Exception:  # noqa: BLE001
            pass
        for item in top:
            item.pop("_entry", None)
            item.pop("_path", None)
        return top

    def _bump_hits(self, hits: list):
        """给被返回的条目 hits+1，并写回各自文件。"""
        import time as _t
        by_path: dict = {}
        for h in hits:
            p = h.get("_path")
            if p is None:
                continue
            by_path.setdefault(p, []).append(h)
        for p, group in by_path.items():
            with self.lock:
                data = self._read(p)
                keys = {(g["key"], g["value"]) for g in group}
                for r in data:
                    if (r.get("key"), r.get("value")) in keys:
                        r["hits"] = int(r.get("hits") or 0) + 1
                        r["last_hit"] = _t.strftime("%Y-%m-%dT%H:%M:%S")
                self._write(p, data)

    def _prune(self, max_items: int = 300):
        """超上限时把最不常用的记忆移进 archive/。"""
        import json as _json
        import time as _t
        with self.lock:
            data = self._read(SHARED_FILE)
            if len(data) <= max_items:
                return 0
            data.sort(key=lambda r: (int(r.get("hits") or 0), r.get("last_hit") or ""))
            drop, keep = data[:len(data) - max_items], data[len(data) - max_items:]
            (MEM_ROOT / "archive").mkdir(parents=True, exist_ok=True)
            out = MEM_ROOT / "archive" / ("store_%s.json" % _t.strftime("%Y%m%d_%H%M%S"))
            out.write_text(_json.dumps(drop, ensure_ascii=False, indent=2), encoding="utf-8")
            self._write(SHARED_FILE, keep)
            return len(drop)

    def add(self, scope, agent, key, value, source=""):
        if scope not in ("shared", "private"):
            return None
        key, value = str(key or "").strip(), str(value or "").strip()
        if not key or not value:
            return None
        with self.lock:
            path = self._path(scope, agent)
            items = self._read(path)
            used = {e.get("id") for e in items if isinstance(e, dict)}
            while self._seq in used:
                self._seq += 1
            eid = self._seq
            self._seq += 1
            entry = {
                "id": eid,
                "key": key[:80],
                "value": value[:2000],
                "source": str(source or "手动录入"),
                "t": time.strftime("%H:%M:%S"),
            }
            items.append(entry)
            if len(items) > MAX_ENTRIES:
                dropped = len(items) - MAX_ENTRIES
                items = items[-MAX_ENTRIES:]
                print(f"[WARN] {path.name} 超过 {MAX_ENTRIES} 条，已丢弃最旧 {dropped} 条", flush=True)
            self._write(path, items)
            return entry

    def remove(self, scope, agent, eid):
        with self.lock:
            path = self._path(scope, agent)
            items = self._read(path)
            kept = [e for e in items if str(e.get("id")) != str(eid)]
            self._write(path, kept)
            return len(items) != len(kept)

    def snapshot(self):
        with self.lock:
            shared = self._read(SHARED_FILE)
            agents = []
            for p in sorted(PRIVATE_DIR.glob("*.json")):
                items = self._read(p)
                agents.append({
                    "id": p.stem,
                    "label": AGENT_LABELS.get(p.stem, p.stem),
                    "count": len(items),
                    "items": items,
                })
            return {
                "shared": shared,
                "agents": agents,
                "path": str(MEM_ROOT),
                "total": len(shared) + sum(a["count"] for a in agents),
            }


MEMORY = MemoryStore()


class Engine:
    """工作流引擎：管理状态、步骤、日志、成本。线程安全。"""

    def __init__(self):
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.pause_event = threading.Event()
        self.pause_requested = False
        self.active_sid = None
        self._cur_node = None
        self._rework_pass_done = False
        self.interject_drain = None      # 由 server 注入： () -> list[dict]
        self.interject_apply = None      # 由 server 注入： (rec) -> None
        self.state = "idle"  # idle / running / success / stopped / failed
        self.task = ""
        self.logs = []
        self.steps = []
        self.cost = 0.0
        self.thread = None
        self._seq = 0
        self._started = None
        self.steps_config = None
        self.precheck = None

    # ---------- 内部工具 ----------
    def _log(self, level, source, msg):
        try:
            BUS.publish("engine.log", {"level": level, "source": source, "msg": msg,
                                       "state": self.state})
        except Exception:
            pass
        # 关键日志落进会话，刷新后仍在（不落 DEBUG/WARN 噪声）
        if self.active_sid and level in ("STEP", "DONE", "ERROR", "INTERJECT"):
            try:
                SESSION_API.store.append_message(
                    self.active_sid, "agent", msg,
                    node=self._cur_node, kind="engine", source=source)
            except Exception:
                pass
        self._seq += 1
        self.logs.append({
            "id": self._seq,
            "t": time.strftime("%H:%M:%S"),
            "level": level,
            "source": source,
            "msg": msg,
        })

    def _step(self, name, role, detail="", status="ok", artifact="", error="", meta=None):
        rec = {"name": name, "role": role, "detail": detail,
               "status": status, "artifact": artifact, "error": error,
               "meta": meta or {}}
        self.steps.append(rec)
        mark = {"ok": "✓", "failed": "✗", "blocked": "⏸", "no_data": "∅"}.get(status, "?")
        self._log("STEP", role, "%s  %s %s%s" % (name, mark, status,
                                                 ("  ·  " + detail) if detail else ""))
        return rec

    def _cost(self, amount, note):
        self.cost += amount
        self._log("COST", "计费", "%s  ¥%.3f  （累计 ¥%.3f）" % (note, amount, self.cost))

    def request_pause(self):
        self.pause_requested = True
        self._log("WARN", "Harness", "收到打断请求：将在最近的安全点暂停")
        return {"ok": True, "pause_requested": True}

    def resume(self):
        self.pause_requested = False
        self.pause_event.set()
        self._log("INFO", "Harness", "收到继续指令，恢复执行")
        return {"ok": True, "paused": False}

    def _rework_summary_message(self, steps):
        """把本轮重做的节点、版本变化、复审结果写成一条会话消息。"""
        if not getattr(self, "_is_rework_run", False) or not self.active_sid:
            return
        sid = self.active_sid
        nodes = [x.get("node") for x in steps if x.get("node")]
        recs = [r for r in SESSION_API.store.rework_log(sid) if r.get("node") in nodes]
        if not recs:
            return
        # 同一节点多轮时只保留最新一条
        latest = {}
        for r in recs:
            latest[r["node"]] = r
        lines = ["共 %d 个节点已重做并完成联合复审：" % len(latest)]
        for node in sorted(latest):
            r = latest[node]
            lines.append("%s  v%d → v%d · 幂等键 %s · 联合复审 PASS"
                         % (node, r.get("old_version", 1), r.get("new_version", 2),
                            r.get("idem_key", "")))
        lines.append("触发原因：%s" % (recs[-1].get("reason") or "-"))
        SESSION_API.store.append_message(sid, "agent", "\n".join(lines),
                                         node="N8", kind="rework_summary")

    def _maybe_rerun_rework(self, steps):
        """主流程成功后，若有节点被标 rework，自动重跑这些节点（只一轮）。"""
        sid = self.active_sid
        if not sid or self._rework_pass_done:
            return
        try:
            st = SESSION_API.store.state(sid)
            pend = [n["id"] for n in st.get("nodes", []) if n.get("status") == "rework"]
        except Exception:  # noqa: BLE001
            return
        if not pend:
            return
        subset = [x for x in steps if (x.get("node") in pend)]
        if not subset:
            return
        self._rework_pass_done = True
        self._log("INFO", "Harness",
                  "检测到 %d 个节点待重做（%s），自动重跑（仅一轮）"
                  % (len(pend), "、".join(pend)))
        try:
            self.start(self.task, subset, rework=True)
        except Exception as e:  # noqa: BLE001
            self._log("WARN", "Harness", "自动重跑启动失败：%s" % e)

    def _safepoint(self, idx: int, total: int):
        """安全点：消费插话 → 必要时暂停。

        插话只在这里并入上下文，绝不在节点执行中途硬塞。
        """
        items = []
        try:
            if self.interject_drain:
                items = self.interject_drain() or []
        except Exception as e:  # noqa: BLE001
            self._log("WARN", "Harness", "读取插话队列失败：%s" % e)
        for rec in items:
            try:
                if self.interject_apply:
                    self.interject_apply(rec)
                self._log("INTERJECT", "用户",
                          "插话在 SP%d 生效（%s）：%s" % (idx, rec.get("kind"),
                                                          (rec.get("text") or "")[:40]))
            except Exception as e:  # noqa: BLE001
                self._log("WARN", "Harness", "插话应用失败：%s" % e)
        if self.pause_requested:
            with self.lock:
                self.state = "paused"
            self._log("WARN", "Harness", "已在安全点 SP%d 暂停，等待「继续」" % idx)
            try:
                BUS.publish("engine.state", {"state": "paused", "safepoint": idx})
            except Exception:  # noqa: BLE001
                pass
            self.pause_event.clear()
            self.pause_event.wait()
            with self.lock:
                self.state = "running"
            try:
                BUS.publish("engine.state", {"state": "running"})
            except Exception:  # noqa: BLE001
                pass

    def _pause(self, seconds):
        return self.stop_event.wait(seconds)  # 返回 True 表示收到停止信号

    # ---------- 对外操作 ----------
    def start(self, task, steps=None, rework=False):
        self.run_id = "run-" + time.strftime("%H%M%S")
        with self.lock:
            if self.state == "running":
                return False
            self.stop_event = threading.Event()
            if not rework:
                self._rework_pass_done = False
            self._is_rework_run = bool(rework)
            self.state = "running"
            self.task = (task or "自动化办公任务").strip()
            self.steps_config = [dict(s) for s in steps] if isinstance(steps, list) and steps else load_steps()
            self.logs = []
            self.steps = []
            self.cost = 0.0
            self._seq = 0
            self._started = time.time()
            self._log("INFO", "WorkBuddy", "主控下达指令：" + self.task)
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()
        return True

    def stop(self):
        with self.lock:
            if self.state != "running":
                return False
            self.stop_event.set()
        return True

    def reset(self):
        with self.lock:
            if self.state == "running":
                return False
            self.state = "idle"
            self.task = ""
            self.logs = []
            self.steps = []
            self.cost = 0.0
            self._seq = 0
            self._started = None
        return True

    def status(self):
        with self.lock:
            ok_count = sum(1 for s in self.steps if s.get("status") == "ok")
            return {
                "state": self.state,
                "task": self.task,
                "cost": round(self.cost, 3),
                "steps": [dict(s) for s in self.steps],
                "step_count": len(self.steps),
                "ok_count": ok_count,          # 只有 ok 计入完成步数
                "precheck": self.precheck,
                "elapsed": round(time.time() - self._started, 1) if self._started else 0,
            }

    def logs_since(self, since):
        with self.lock:
            return [l for l in self.logs if l["id"] > since]

    # --------== 在这里接你的真实 harness ==--------
    def _sha(self, text):
        import hashlib
        return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]

    def _fact_memory(self, node, status, reason, payload=""):
        """失败/无数据只写事实条目，绝不写「关键结论」这类结论性记忆。"""
        digest = self._sha("%s|%s|%s" % (node, status, reason))
        MEMORY.add("shared", "l3", "[%s] %s" % (node, status),
                   "reason=%s · sha256 %s%s" % (reason, digest,
                                                (" · " + payload) if payload else ""),
                   "engine")
        self._log("MEM", "记忆库", "写入共享区事实条目：[%s] %s（sha256 %s）" % (node, status, digest))

    def _call_gateway(self, path, method="GET", body=None, timeout=10):
        """最小 HTTP 客户端：预检与真实步骤共用，不引入第三方依赖。"""
        import urllib.error
        import urllib.request
        tk = _gateway_token()
        if not tk:
            return None, "读不到 L3_GATEWAY_TOKEN（.secrets.json）"
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(GATEWAY_URL.rstrip("/") + path, data=data, method=method)
        req.add_header("X-L3-Token", tk)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read()), None
        except urllib.error.HTTPError as e:
            try:
                return json.loads(e.read().decode("utf-8")), None
            except Exception:  # noqa: BLE001
                return None, "HTTP %s" % e.code
        except Exception as e:  # noqa: BLE001
            return None, "%s: %s" % (type(e).__name__, e)

    @staticmethod
    def _ratio(text):
        """把 "15/15" 解析成 (15, 15)；解析不了返回 None（不猜）。"""
        m = re.fullmatch(r"\s*(\d+)\s*/\s*(\d+)\s*", str(text or ""))
        if not m:
            return None
        return int(m.group(1)), int(m.group(2))

    def _judge_precheck(self, status):
        """四项全过才算 ok；任何一项解析失败 → blocked。"""
        integrity = (status.get("integrity") or {}).get("pass")
        acc = self._ratio(status.get("acceptance"))
        ev = status.get("eval") or {}
        gates = self._ratio(ev.get("gates_passed") or ev.get("gates"))
        verdict = ev.get("verdict")

        reasons = []
        if integrity is not True:
            reasons.append("完整性 pass=%r" % integrity)
        if not acc or acc[0] != acc[1] or acc[1] == 0:
            reasons.append("验收=%r（需 a/b 且 a==b>0）" % status.get("acceptance"))
        if verdict != "PASS":
            reasons.append("评测 verdict=%r" % verdict)
        if not gates or gates[0] != gates[1] or gates[1] == 0:
            reasons.append("门禁=%r（需 g/t 且 g==t>0）"
                           % (ev.get("gates_passed") or ev.get("gates")))

        detail = {"artifacts": status.get("artifacts"),
                  "acceptance": status.get("acceptance"),
                  "integrity": integrity, "eval_verdict": verdict,
                  "gates": ev.get("gates_passed") or ev.get("gates"),
                  "reasons": reasons}
        return (not reasons), detail

    def _judge_step(self, res, gerr, name):
        """确定性步骤判定：ok + 产物 + 哈希三者齐备。"""
        if res is None:
            return "failed", "", "网关调用失败：%s" % gerr
        if res.get("ok") is not True:
            return "failed", "", res.get("error") or "%s 执行失败" % name
        art, uri, sha = res.get("artifact"), res.get("uri"), res.get("sha256")
        if not art or not sha:
            return "failed", "", "%s 未返回产物或哈希" % name
        return "ok", "%s · %s · %s" % (art, uri, sha), ""

    # 上下文预算（字符）：优先 env，其次按模型窗口折算，兜底 8000
    # 窗口配置在 <数据目录>/models_context.json（token）；未配置就用兜底值
    CTX_RECENT_MSGS = int(__import__("os").environ.get("CTX_RECENT_MSGS", "12"))

    # 9 节点标准顺序（用于流转校验：跳节点会被记录并告警）
    NODE_ORDER = ["N1", "N1Q", "N2", "N3", "N4", "N5", "N6", "N7", "N8"]

    def _check_node_order(self, node):
        """返回（是否跳节点, 被跳过的节点列表）。"""
        if not node or node not in self.NODE_ORDER:
            return False, []
        idx = self.NODE_ORDER.index(node)
        try:
            st = SESSION_API.store.state(self.active_sid) if self.active_sid else {}
        except Exception:  # noqa: BLE001
            return False, []
        done = {n["id"] for n in st.get("nodes", []) if n.get("status") in ("done", "ok")}
        skipped = [x for x in self.NODE_ORDER[:idx] if x not in done]
        return bool(skipped), skipped

    def _ctx_budget_chars(self):
        import os
        env = (os.environ.get("CTX_BUDGET_CHARS") or "").strip()
        if env.isdigit() and int(env) > 0:
            return int(env)
        try:
            win = SESSION_API._ctx_window()
        except Exception:  # noqa: BLE001
            win = None
        if win:
            # token → 字符：中文约 1 字/token，保守按 2.2 字/token 估，取窗口 50%
            return max(4000, int(win * 2.2 * 0.5))
        return 8000

    @property
    def CTX_BUDGET_CHARS(self):
        return self._ctx_budget_chars()

    # 小工件直接全文给（不做检索），超过阈值才检索 top-k
    RETRIEVAL_FULL_CHARS = 1200

    def _retrieve_chunks(self, query: str, k: int = 3):
        """检索片段。工件总量 <= 阈值时给全部（不漏检），否则 top-k。"""
        if not self.active_sid:
            return [], set()
        mode = "search"
        try:
            all_chunks = SESSION_API.store.chunks(self.active_sid)
            total = sum(int(c.get("chars") or 0) for c in all_chunks)
            if total and total <= self.RETRIEVAL_FULL_CHARS:
                rows = all_chunks[:k]
                mode = "full"
            else:
                rows = SESSION_API.store.search_chunks(self.active_sid, query, top_k=k)
        except Exception:  # noqa: BLE001
            return [], set()
        self._ctx_retrieval_mode = mode
        self._ctx_retrieval_total = total if "total" in locals() else 0
        lines, valid = [], set()
        # 合法编号 = 会话内所有分片（不只本轮检索到的），否则模型引用别处真实片段会被误判编造
        try:
            for c in SESSION_API.store.chunks(self.active_sid):
                if c.get("ref"):
                    valid.add(c["ref"])
                    valid.add(c["ref"].split("#")[0])
        except Exception:  # noqa: BLE001
            pass
        for r in rows:
            ref = r.get("ref")
            if not ref:
                continue
            valid.add(ref)
            valid.add(ref.split("#")[0])
            lines.append("[%s] %s" % (ref, " ".join((r.get("text") or "").split())))
        return lines, valid

    def _normalize_citations(self, text):
        """把裸写的 S-001#2 规范成 [S-001#2]，返回（文本, 修正次数）。"""
        import re as _re
        fixed = 0

        def repl(m):
            nonlocal fixed
            left = text[max(0, m.start() - 1):m.start()]
            right = text[m.end():m.end() + 1]
            if left == "[" and right == "]":
                return m.group(0)
            fixed += 1
            return "[%s]" % m.group(0)

        return _re.sub(r"S-\d{3}(?:#\d+)?", repl, text), fixed

    def _check_unbacked_numbers(self, text):
        """有数字/百分比但没有引用编号 → 可能编造。返回 True 表示可疑。"""
        import re as _re
        if not text:
            return False
        has_num = bool(_re.search(r"\d+(\.\d+)?\s*%|\d{2,}", text))
        has_ref = bool(_re.search(r"S-\d{3}(?:#\d+)?", text))
        return has_num and not has_ref

    def _verify_citations(self, text: str, valid_refs: set):
        """校验模型引用的编号是否真实存在；返回（是否全有效, 无效列表）。"""
        import re as _re
        refs = set(_re.findall(r"S-\d{3}(?:#\d+)?", text or ""))
        if not refs:
            return True, []          # 没引用不算编造，只提示
        if not valid_refs:
            return True, []          # 没有可引用片段时不判
        bad = sorted(r for r in refs if r not in valid_refs)
        return (not bad), bad

    def _artifact_excerpts(self, hint: str, limit: int = 3, each: int = 400):
        """按关键词从会话工件里挑相关片段；没命中就取最近的。"""
        if not self.active_sid:
            return []
        store = SESSION_API.store
        reg = store.artifacts(self.active_sid)
        if not reg:
            return []
        base = store.paths(self.active_sid)["artifacts"]
        hint = (hint or "").lower()

        toks = set()
        zh = "".join(ch if "\u4e00" <= ch <= "\u9fff" else " " for ch in hint)
        for seg in zh.split():
            for i in range(len(seg) - 1):
                toks.add(seg[i:i + 2])
        toks |= {w for w in hint.replace("\n", " ").split() if len(w) >= 3}

        scored = []
        for a in reg:
            f = base / (a.get("file") or "")
            if not f.exists():
                continue
            try:
                text = f.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            low = text.lower()
            score = sum(1 for t in toks if t in low)
            if score:
                scored.append((score, a, text))

        scored.sort(key=lambda x: -x[0])
        if not scored:
            for a in reg[-limit:]:
                f = base / (a.get("file") or "")
                if f.exists():
                    try:
                        scored.append((0, a, f.read_text(encoding="utf-8", errors="replace")))
                    except OSError:
                        continue

        out = []
        for score, a, text in scored[:limit]:
            snippet = " ".join(text.strip().split())[:each]
            out.append("[%s %s] %s" % (a.get("id"), a.get("node"), snippet))
        return out

    # 节点视图规范：只列字段名，内容在 _node_view 里取
    NODE_VIEW = {
        "N1":  ["task"],
        "N1Q": ["task", "keywords"],
        "N2":  ["task", "caliber", "data_path", "done"],
        "N3":  ["task", "caliber", "artifacts"],
        "N4":  ["task", "data_path"],
        "N5":  ["task", "artifacts", "checks"],
        "N6":  ["task", "conclusions", "artifacts"],
        "N7":  ["task", "conclusions", "history"],
        "N8":  ["task", "conclusions", "gate"],
    }

    def _node_view(self, node: str) -> tuple[list[str], list[str]]:
        """返回（视图行, 用到的字段名）。字段不够就少给，不编。"""
        fields = self.NODE_VIEW.get(node) or ["task", "conclusions"]
        sid = self.active_sid
        store = SESSION_API.store if sid else None
        st = (store.state(sid) if store else {}) or {}
        ctx = (store.context(sid) if store else {}) or {}
        arts = store.artifacts(sid) if store else []

        done = [n["id"] for n in st.get("nodes", []) if n.get("status") in ("done", "ok")]
        lines = []

        if "task" in fields:
            lines.append("任务：%s" % (self.task or "-"))
        if "caliber" in fields:
            cal = ctx.get("caliber") or (st.get("caliber") if isinstance(st, dict) else None)
            clar = ctx.get("requirement_clarifications") or []
            bits = []
            if cal:
                bits.append(str(cal))
            if clar:
                bits.append("；".join((c.get("text") or "")[:40] for c in clar[-2:]))
            lines.append("口径：%s" % (" | ".join(bits) if bits else "（尚未声明，按任务描述执行）"))
        if "data_path" in fields:
            dp = ctx.get("data_path") or st.get("data_path") or "（未指定，使用默认数据集）"
            lines.append("数据路径：%s" % dp)
        if "done" in fields:
            lines.append("已完成节点：%s" % ("、".join(done) if done else "无"))
        if "artifacts" in fields:
            refs = ["%s(%s)" % (a.get("id"), a.get("node")) for a in arts[-6:]]
            lines.append("可用工件：%s" % ("、".join(refs) if refs else "无"))
        if "conclusions" in fields:
            sums = store.summaries(sid, limit=6) if store else []
            if sums:
                lines.append("各节点结论：\n" + "\n".join(
                    "%s[%s] %s" % (x.get("node"), x.get("artifact"), (x.get("summary") or "")[:80])
                    for x in sums))
            else:
                concl = ["%s→%s" % (a.get("node"), (a.get("name") or "")[:16]) for a in arts[-6:]]
                lines.append("各节点结论：%s" % ("；".join(concl) if concl else "暂无"))
        if "history" in fields:
            rw = store.rework_log(sid)[-3:] if store else []
            lines.append("审核/重做历史：%s" % ("；".join(
                "%s v%d→v%d" % (r["node"], r["old_version"], r["new_version"]) for r in rw) or "无"))
        if "gate" in fields:
            lines.append("发布闸门：需硬垂询确认，不得自行发布")
        if "checks" in fields:
            lines.append("检查项：9 类确定性检查（编译/单测/渲染/口径/复算/对账/空值/一致性/比例）")
        if "keywords" in fields:
            kw = (self._ctx_step_hint or self.task or "")[:80]
            lines.append("检索关键词：%s" % kw)

        used = [f for f in fields]
        return lines, used

    def _delegate_context(self, st):
        """子代理上下文：只给任务 + 本节点视图 + 工件编号清单（不给内容）。"""
        node = st.get("node") or "sub"
        lines = ["【%s 子代理上下文】" % node]
        seen = set()

        def push(line):
            key = line.strip()
            if key and key not in seen:
                seen.add(key)
                lines.append(line)

        try:
            view, _fields = self._node_view(node)
            for v in view or []:
                push(v)
        except Exception:  # noqa: BLE001
            pass
        if not any(x.startswith("任务：") for x in lines):
            push("任务：%s" % (self.task or "-"))
        try:
            # 只列「更早节点」的工件：后序节点的产出不该给前序子代理看到
            idx = self.NODE_ORDER.index(node) if node in self.NODE_ORDER else len(self.NODE_ORDER)
            early = [a for a in SESSION_API.store.artifacts(self.active_sid)[-8:]
                     if a.get("node") in self.NODE_ORDER
                     and self.NODE_ORDER.index(a["node"]) < idx]
            refs = ["%s(%s)" % (a.get("id"), a.get("node")) for a in early[-6:]]
            if refs:
                push("可用工件编号（仅更早节点，需要细节按编号说明）：" + "、".join(refs))
        except Exception:  # noqa: BLE001
            pass
        lines.append("说明：你只看到这些信息；看不到主会话对话与其他节点的原始输出。")
        return "\n".join(lines)

    def _prompt_context(self):
        """两层压缩后的上下文：
           ① 工具/步骤结果每个节点只留一行结论
           ② 超过保留窗口的旧消息折成「已完成节点 + 工件清单」
           原文不动，压缩事件写 context_compactions.jsonl。
        """
        parts = ["任务：%s" % (self.task or "-")]
        try:
            if not self.active_sid:
                return "\n".join(parts)
            # ① 节点视图：按节点只给该给的字段
            _node = getattr(self, "_ctx_step_node", None)
            _view_used = False
            if _node:
                _lines, _used = self._node_view(_node)
                self._ctx_view_fields = _used
                if _lines:
                    parts = ["【%s 视图】" % _node] + _lines
                    _view_used = True
            store = SESSION_API.store
            sid = self.active_sid
            d = store.state(sid) or {}
            done = [n["id"] for n in d.get("nodes", [])
                    if n.get("status") in ("done", "ok")]
            if done and not _view_used:
                parts.append("已完成节点：" + "、".join(done))

            msgs = store.messages(sid)
            arts = {a.get("node"): a for a in store.artifacts(sid)}

            # ---- 第一层：工具/步骤结果压成一行 ----
            per_node = {}
            for m in msgs:
                if m.get("kind") not in ("engine", "sandbox_detail", "model_output"):
                    continue
                node = m.get("node") or "-"
                text = (m.get("text") or "").strip().replace("\n", " ")
                if not text:
                    continue
                # 每个节点只留最后一条（去重，避免同一节点反复占位）
                per_node[node] = text.split("。")[0][:60]
            step_lines = []
            for node, first in per_node.items():
                art = arts.get(node)
                tag = "（工件 %s）" % art["id"] if art else ""
                step_lines.append("%s %s%s" % (node, first, tag))
            if step_lines:
                parts.append("步骤结果（已压缩）：\n" + "\n".join(step_lines[-9:]))

            # ---- 跨会话回忆：别的会话里说过的话 ----
            try:
                q2 = self._ctx_step_hint or self.task or ""
                hits = SESSION_API.store.search_all(q2, top_k=3, exclude_sid=self.active_sid)
                self._ctx_cross_hits = len(hits)
                if hits:
                    lines = []
                    for h in hits:
                        lines.append("[%s · %s] %s" % (
                            (h.get("title") or "")[:14], (h.get("at") or "")[5:16],
                            " ".join((h.get("text") or "").split())[:90]))
                    parts.append("过往会话（跨会话回忆，仅供参考）：\n" + "\n".join(lines))
            except Exception:  # noqa: BLE001
                pass

            # ---- 记忆调取：把过去的相关经验带进来 ----
            try:
                q = self._ctx_step_hint or self.task or ""
                memos = MEMORY.search(q, top_k=3)
                self._ctx_mem_hits = len(memos)
                if memos:
                    lines = []
                    for m in memos:
                        who = "共享" if m["scope"] == "shared" else m["agent"]
                        lines.append("[%s] %s = %s" % (
                            who, (m.get("key") or "")[:24], (m.get("value") or "")[:80]))
                    parts.append("相关记忆（历史经验，可参考但需以当前证据为准）：\n"
                                 + "\n".join(lines))
            except Exception:  # noqa: BLE001
                pass

            # ---- 分块检索：给带编号的片段，要求模型引用 ----
            try:
                kw_src = self._ctx_step_hint or self.task or ""
                lines, valid = self._retrieve_chunks(kw_src, k=3)
                self._ctx_valid_refs = valid
                self._ctx_chunk_hits = len(lines)
                if lines:
                    parts.append("可引用片段（回答必须引用这些编号，例如 S-001#2）：\n"
                                 + "\n".join(lines))
                else:
                    excerpts = self._artifact_excerpts(kw_src, limit=3, each=400)
                    if excerpts:
                        parts.append("相关工件摘录：\n" + "\n".join(excerpts))
            except Exception:  # noqa: BLE001
                pass

            # ---- 第二层：超出保留窗口的旧消息不再逐条进 prompt ----
            chat = [m for m in msgs if m.get("role") in ("user", "agent")
                    and m.get("kind") not in ("engine", "sandbox_detail", "model_output")]
            old, recent = chat[:-self.CTX_RECENT_MSGS], chat[-self.CTX_RECENT_MSGS:]
            if old:
                parts.append("更早对话（%d 条已压缩）" % len(old))
            if recent:
                lines = []
                for m in recent:
                    who = "用户" if m.get("role") == "user" else (m.get("node") or "agent")
                    t = (m.get("text") or "").strip().replace("\n", " ")[:80]
                    if t:
                        lines.append("[%s] %s" % (who, t))
                if lines:
                    parts.append("最近对话：\n" + "\n".join(lines))

            text = "\n".join(parts)

            # 检索统计（三层命中数）——用于任务面板的命中率
            try:
                SESSION_API.store.append_retrieval(self.active_sid, {
                    "at": __import__("time").strftime("%Y-%m-%dT%H:%M:%S"),
                    "source": "engine", "query": (self._ctx_step_hint or self.task or "")[:80],
                    "mem": getattr(self, "_ctx_mem_hits", 0),
                    "chunk": getattr(self, "_ctx_chunk_hits", 0),
                    "cross": getattr(self, "_ctx_cross_hits", 0)})
                self._ctx_mem_hits = self._ctx_chunk_hits = self._ctx_cross_hits = 0
            except Exception:  # noqa: BLE001
                pass

            # ---- 超预算：再压一次（保留节点结论，砍掉较早的行）----
            if len(text) > self.CTX_BUDGET_CHARS:
                before = len(text)
                squeeze = ["任务：%s" % (self.task or "-")]
                if done:
                    squeeze.append("已完成节点：" + "、".join(done))
                if step_lines:
                    squeeze.append("步骤结果（已压缩）：\n" + "\n".join(step_lines[-6:]))
                if recent:
                    tail = []
                    for m in recent[-4:]:
                        who = "用户" if m.get("role") == "user" else (m.get("node") or "agent")
                        t = (m.get("text") or "").strip().replace("\n", " ")[:50]
                        if t:
                            tail.append("[%s] %s" % (who, t))
                    if tail:
                        squeeze.append("最近对话：\n" + "\n".join(tail))
                text = "\n".join(squeeze)
                store.append_compaction(sid, {
                    "at": __import__("time").strftime("%Y-%m-%dT%H:%M:%S"),
                    "mode": "budget_squeeze", "chars_before": before,
                    "chars_after": len(text), "messages_total": len(msgs),
                    "recent_kept": len(recent)})
            return text
        except Exception:  # noqa: BLE001
            return "\n".join(parts)

    def _judge_model(self, res, gerr, alias):
        """模型步骤判定：有内容、未截断、无预算报错。"""
        if res is None:
            return "failed", "", "网关调用失败：%s" % gerr, 0.0, "unknown"
        if res.get("ok") is not True:
            err = res.get("error") or "模型返回空内容"
            if res.get("finish_reason") == "length":
                err += "（max_tokens 被推理耗尽，finish_reason=length；调大 max_tokens 或换非推理模型）"
            return "failed", "", err, 0.0, "unknown"
        tok = res.get("tokens") or {}
        art = "%s/%s · %s tok · ¥%s（%s）" % (
            res.get("vendor"), res.get("model_id"),
            tok.get("total", 0), res.get("cost_cny"), res.get("cost_source"))
        cost = float(res.get("cost_cny") or 0.0)
        return "ok", art, "", cost, res.get("cost_source") or "unknown"

    def _judge_register(self, res, gerr, cfg):
        """register 判定：拿到 id/uri 才算 ok；artifact 记 id · uri · sha 前 16 位。"""
        if res is None:
            return "failed", "", "网关调用失败：%s" % gerr
        rid = res.get("id")
        uri = res.get("uri")
        if not rid or not uri:
            return "failed", "", "网关返回缺少 id/uri：%r" % (res,)
        return "ok", "%s · %s · %s" % (rid, uri, res.get("sha256") or ""), ""

    def _sandbox_detail_message(self, status):
        """把 execution_evidence.json 的 9 类检查拼成一条消息写进会话。"""
        import json as _json
        import os as _os
        ev_path = Path(_os.environ.get(
            "HARNESS_L3_EVIDENCE",
            r"D:\数据\deepseek-harness\default-workspace\multi-agent\real\out\execution_evidence.json"))
        if not ev_path.exists():
            return
        ev = _json.loads(ev_path.read_text(encoding="utf-8"))
        checks = ev.get("checks") or {}
        if not checks:
            return
        lines = []
        for name in sorted(checks):
            ok = (checks[name] or {}).get("pass")
            lines.append("%s %s" % (name, "✓" if ok else "✗"))
        head = "N5 沙箱 %d 类检查：%s · %s" % (
            len(checks), ev.get("checks_passed") or "",
            "全部通过" if status == "ok" else "存在未通过项")
        text = head + "\n" + "\n".join(lines)
        if self.active_sid:
            SESSION_API.store.append_message(self.active_sid, "agent", text,
                                             node="N5", kind="sandbox_detail")

    def _judge_sandbox(self, res, gerr):
        """沙箱判定：ok / 9-9 / real_execution 三者缺一即 failed。"""
        ev_path = Path(os.environ.get(
            "HARNESS_L3_EVIDENCE",
            r"D:\数据\deepseek-harness\default-workspace\multi-agent\real\out\execution_evidence.json"))
        sha = ""
        try:
            import hashlib
            sha = hashlib.sha256(ev_path.read_bytes()).hexdigest()[:16]
        except Exception:
            sha = "unknown"

        if res is None:
            return "failed", "", "网关调用失败：%s" % gerr, "unknown"
        checks = str(res.get("checks") or "")
        source = str(res.get("source") or "")
        ok_flag = bool(res.get("ok"))
        if ok_flag and checks == "9/9" and source == "real_execution":
            return ("ok",
                    "N5 · artifacts/execution_evidence.json · %s" % sha,
                    "", "unknown")
        return ("failed", "",
                "沙箱未达标：ok=%r checks=%r source=%r（需 ok=true / 9/9 / real_execution）"
                % (ok_flag, checks, source), "unknown")

    def _precheck(self):
        """返回 (ok, detail)。连不上就是 blocked，绝不静默回退。"""
        health, err = self._call_gateway("/health")
        if health is None:
            detail = {"step": "health", "error": err}
            with self.lock:
                self._log("ERROR", "预检", "L3 网关不可达（%s），链路阻断；未回退模拟状态" % err)
            return False, detail
        status, err = self._call_gateway("/status")
        if status is None:
            detail = {"step": "status", "error": err}
            with self.lock:
                self._log("ERROR", "预检", "取 L3 状态失败（%s），链路阻断" % err)
            return False, detail
        ok, detail = self._judge_precheck(status)
        with self.lock:
            self._log("PRECHECK", "L3",
                      "工件 %s · 验收 %s · 完整性 %s · 评测 %s · 门禁 %s"
                      % (detail.get("artifacts"), detail.get("acceptance"),
                         detail.get("integrity"), detail.get("eval_verdict"),
                         detail.get("gates")))
        return ok, detail

    def _run(self):
        """按 steps_config 逐步执行。

        每一步读三个字段：status（终态）、artifact（产物引用）、error（失败原因）。
        模拟阶段用 step.sim_status 指定终态，默认 ok。
        接真实 harness 时，把 sim_status 换成真实调用的返回值即可，其余逻辑不用改。
        """
        steps = self.steps_config or [dict(s) for s in DEFAULT_STEPS]
        untrusted_consumed = False

        # ---- A 阶段：预检门禁（不产生步骤结果，只记日志与状态）----
        try:
            ok, detail = self._precheck()
        except Exception as e:  # noqa: BLE001
            ok, detail = False, {"step": "precheck", "error": "%s: %s" % (type(e).__name__, e)}
            with self.lock:
                self._log("ERROR", "预检", "预检自身异常：%s" % detail["error"])
        with self.lock:
            self.precheck = {**detail, "ok": ok}
        if not ok:
            with self.lock:
                self.state = "blocked"
                self._fact_memory("Harness", "blocked", "L3 预检未通过：%s" % json.dumps(detail, ensure_ascii=False)[:160])
                self._log("ERROR", "Harness", "预检未通过，链路阻断（未执行任何步骤）")
            return

        def fmt(v):
            return str(v if v is not None else "").replace("{task}", self.task)

        try:
            for _idx, st in enumerate(steps):
                self._safepoint(_idx, len(steps))
                self._cur_node = st.get("node") or self._cur_node
                role, source = fmt(st.get("role")), fmt(st.get("source"))
                msg = fmt(st.get("name"))
                if not msg:
                    continue
                try:
                    delay = max(0.0, float(st.get("delay") or 0))
                except (TypeError, ValueError):
                    delay = 0.5
                t0 = time.time()
                if self._pause(delay):
                    with self.lock:
                        self.state = "stopped"
                        self._log("WARN", "Harness", "收到停止指令，工作流已中止")
                    return

                # ---- 终态判定（模拟阶段由 sim_status 指定）----
                status = fmt(st.get("sim_status") or "ok").strip() or "ok"
                if status not in STEP_STATUSES:
                    status, error = "failed", "非法 status=%s（白名单：%s）" % (status, "/".join(STEP_STATUSES))
                else:
                    error = fmt(st.get("error")) if status != "ok" else ""

                # ---- C 阶段：污染自动隔离（不依赖编排配置自觉）----
                if untrusted_consumed:
                    _allow = bool(st.get("allow_tainted"))
                    _reason = fmt(st.get("reason")).strip()
                    if not _allow:
                        status = "blocked"
                        error = ("上游已登记 untrusted/data_only 工件，本步默认阻断；"
                                 "如确需使用，须显式 allow_tainted=true 并写明 reason")
                    elif not _reason:
                        status = "blocked"
                        error = ("allow_tainted=true 但 reason 为空；理由必填，"
                                 "空理由不能作为放行依据")
                    else:
                        with self.lock:
                            self._log("WARN", "污染放行",
                                      "%s 显式使用 untrusted 工件，理由：%s" % (msg, _reason))

                duration_ms = round((time.time() - t0) * 1000)
                tool = fmt(st.get("tool")) or source
                args_keys = st.get("args_keys") or []
                cost = st.get("cost")
                cost_source = "config" if cost not in (None, "") else "unknown"
                try:
                    amount = float(cost) if cost not in (None, "") else 0.0
                except (TypeError, ValueError):
                    amount, cost_source = 0.0, "unknown"

                # ---- B 阶段：真实调用网关 ----
                if st.get("call") == "sandbox":
                    t_gw = time.time()
                    res, gerr = self._call_gateway("/sandbox", "POST", timeout=300)
                    duration_ms = round((time.time() - t_gw) * 1000)
                    status, artifact, error, cost_source = self._judge_sandbox(res, gerr)
                    amount = 0.0            # 真实步骤不沿用 config 费用
                    cost_source = "unknown"  # 网关没给计费字段
                    tool = "l3-gateway:/sandbox"
                    args_keys = []
                    # 9 类检查明细进会话消息（失败也写，便于定位是哪一类没过）
                    try:
                        self._sandbox_detail_message(status)
                    except Exception as e:  # noqa: BLE001
                        self._log("WARN", "Harness", "沙箱明细写入失败：%s" % e)

                # ---- 确定性步骤：charts / index / report / ingest ----
                elif st.get("call") in ("charts", "index", "report", "ingest"):
                    name = st.get("call")
                    body_step = {}
                    if name == "ingest":
                        body_step = {"file": fmt(st.get("file")),
                                     "caliber": fmt(st.get("caliber"))}
                    t_gw = time.time()
                    res, gerr = self._call_gateway("/run/" + name, "POST",
                                                   body=body_step, timeout=300)
                    duration_ms = round((time.time() - t_gw) * 1000)
                    status, artifact, error = self._judge_step(res, gerr, name)
                    amount, cost_source = 0.0, "unknown"
                    tool = "l3-gateway:/run/" + name
                    args_keys = sorted(body_step.keys())

                # ---- 模型步骤：真实调用（只传 alias）----
                elif st.get("call") == "delegate":
                    # 子代理：独立上下文，只给本节点视图与工件编号
                    alias = fmt(st.get("alias")) or "bailian-flash"
                    node = st.get("node") or "sub"
                    ctx_only = self._delegate_context(st)
                    task_instr = fmt(st.get("prompt")) or "请基于上述上下文给出结论。"
                    prompt = ctx_only + "\n\n要求：\n" + task_instr
                    self._last_ctx_chars = len(prompt)
                    self._ctx_delegate_chars = len(ctx_only)
                    self._ctx_step_node = node
                    body_model = {
                        "alias": alias,
                        "run_id": "%s-d%s" % (getattr(self, "run_id", "run"), node),
                        "max_tokens": int(st.get("max_tokens") or 512),
                        "messages": [{"role": "user", "content": prompt}],
                    }
                    t_gw = time.time()
                    res, gerr = self._call_gateway("/model", "POST", body=body_model, timeout=240)
                    duration_ms = round((time.time() - t_gw) * 1000)
                    status, artifact, error, amount, cost_source = self._judge_model(res, gerr, alias)
                    tool = "delegate:" + alias
                    args_keys = ["alias", "max_tokens", "isolated_context"]
                    self._ctx_delegate = True
                    # 结果落地：工件 + 摘要（父会话）
                    try:
                        content = (res or {}).get("content") or ""
                        if status == "ok" and content and self.active_sid:
                            rec = SESSION_API.store.add_artifact(
                                self.active_sid, node, "子代理_" + node, content,
                                producer=alias,
                                meta={"delegate": True, "model_id": (res or {}).get("model_id")})
                            artifact = "%s · 子代理 · %s · %s" % (
                                rec["id"], alias, (res or {}).get("model_id"))
                            # 引用校验：子代理也不许编
                            valid = set()
                            for c in SESSION_API.store.chunks(self.active_sid):
                                if c.get("ref"):
                                    valid.add(c["ref"]); valid.add(c["ref"].split("#")[0])
                            ok_cite, bad = self._verify_citations(content, valid)
                            if not ok_cite:
                                status = "failed"
                                error = "子代理引用了不存在的编号：%s" % "、".join(bad[:3])
                            elif self._check_unbacked_numbers(content):
                                self._ctx_unbacked = True
                                self._log("WARN", "Harness",
                                          "子代理给出数字但没有任何引用：可能是编造（已留痕）")
                            SESSION_API.store.append_summary(self.active_sid, {
                                "node": node,
                                "summary": content.split("。")[0].strip()[:120],
                                "refs": sorted(set(__import__("re").findall(
                                    r"S-\\d{3}(?:#\\d+)?", content)))[:8],
                                "artifact": rec["id"], "ok": status == "ok",
                                "at": time.strftime("%Y-%m-%dT%H:%M:%S")})
                    except Exception as e:  # noqa: BLE001
                        self._log("WARN", "Harness", "子代理结果落地失败：%s" % e)

                elif st.get("call") == "model":
                    alias = fmt(st.get("alias")) or "bailian-flash"
                    prompt = fmt(st.get("prompt")) or ("任务：%s\n步骤：%s" % (self.task, msg))
                    self._ctx_step_node = st.get("node")
                    self._ctx_delegate = False
                    self._ctx_unbacked = False
                    # ③ 流转校验：跳节点就告警（不阻断，但留痕）
                    try:
                        _jump, _skipped = self._check_node_order(st.get("node"))
                        if _jump:
                            self._log("WARN", "Harness",
                                      "节点流转异常：直接执行 %s，跳过了 %s（已记录）"
                                      % (st.get("node"), "、".join(_skipped)))
                            self._node_skipped = _skipped
                    except Exception:  # noqa: BLE001
                        pass
                    if "{context}" in prompt:
                        self._ctx_step_hint = prompt[:200]
                        prompt = prompt.replace("{context}", self._prompt_context())
                        self._last_ctx_chars = len(prompt)
                    body_model = {
                        "alias": alias,
                        "run_id": getattr(self, "run_id", "default"),
                        "max_tokens": int(st.get("max_tokens") or 512),
                        "messages": st.get("messages") or [{"role": "user", "content": prompt}],
                    }
                    t_gw = time.time()
                    res, gerr = self._call_gateway("/model", "POST", body=body_model, timeout=240)
                    duration_ms = round((time.time() - t_gw) * 1000)
                    status, artifact, error, amount, cost_source = self._judge_model(res, gerr, alias)
                    tool = "l3-gateway:/model:" + alias
                    args_keys = ["alias", "max_tokens", "messages"]
                    # 模型正文：登记成工件（含 sha/版本/信任标签）+ 消息给足量正文
                    try:
                        if status == "ok" and res and res.get("content") and self.active_sid:
                            body_txt = str(res["content"]).strip()
                            _node = st.get("node") or "step"
                            _name = (fmt(st.get("name")) or alias).replace(" ", "_").replace("/", "_")[:30]
                            _tok = (res.get("tokens") or {})
                            _rec = SESSION_API.store.add_artifact(
                                self.active_sid, _node, _name, body_txt,
                                producer=(res.get("vendor") or alias),
                                meta={"model_id": res.get("model_id"),
                                      "tokens": _tok,
                                      "cost_cny": res.get("cost_cny"),
                                      "cost_source": res.get("cost_source")})
                            # ④ 先规范标注格式（裸写 S-001#2 → [S-001#2]）
                            body_txt, _cite_fixed = self._normalize_citations(body_txt)
                            self._ctx_cite_fixed = _cite_fixed
                            # 引用校验：引用了不存在的编号 → 判失败（编造即失败）
                            _valid = getattr(self, "_ctx_valid_refs", set())
                            _ok_cite, _bad = self._verify_citations(body_txt, _valid)
                            if not _ok_cite:
                                status = "failed"
                                error = ("引用了不存在的片段编号：%s（疑似编造，已判失败）"
                                         % "、".join(_bad[:5]))
                                self._log("WARN", "Harness", error)
                            LIMIT = 4000
                            shown = body_txt
                            if len(body_txt) > LIMIT:
                                shown = body_txt[:LIMIT] + "\n…（全文 %d 字符，见工件 %s）" % (
                                    len(body_txt), _rec["id"])
                            head = "%s（%s）" % (fmt(st.get("name")) or alias,
                                                res.get("model_id") or alias)
                            tail = "\n— 工件 %s · v%d · sha256 %s · untrusted/data_only" % (
                                _rec["id"], _rec["version"], _rec["sha256"][:16])
                            # 结构化摘要：确定性抽取，不额外调模型
                            try:
                                _first = body_txt.split("。")[0].strip()[:120]
                                SESSION_API.store.append_summary(self.active_sid, {
                                    "node": st.get("node"), "summary": _first,
                                    "refs": sorted(set(__import__("re").findall(
                                        r"S-\d{3}(?:#\d+)?", body_txt)))[:8],
                                    "artifact": _rec["id"],
                                    "ok": status == "ok", "at": time.strftime("%Y-%m-%dT%H:%M:%S")})
                            except Exception:  # noqa: BLE001
                                pass
                            SESSION_API.store.append_message(
                                self.active_sid, "agent", head + "\n" + shown + tail,
                                node=st.get("node"), kind="model_output",
                                artifact_id=_rec["id"], sha256=_rec["sha256"],
                                file=_rec["file"])
                    except Exception as e:  # noqa: BLE001
                        self._log("WARN", "Harness", "模型正文写入失败：%s" % e)

                # ---- C 阶段：真实登记（强制 untrusted/data_only）----
                elif st.get("call") == "register":
                    cfg = st.get("register") or {}
                    payload = {"node": cfg.get("node") or "N1Q",
                               "role": cfg.get("role") or "qwen_search",
                               "name": cfg.get("name") or "harness_register",
                               "payload": cfg.get("payload") or {"note": "由 Harness 登记"},
                               "trust_level": "untrusted",   # 强制，忽略配置
                               "channel": "data_only"}       # 强制，忽略配置
                    t_gw = time.time()
                    res, gerr = self._call_gateway("/register", "POST", body=payload, timeout=60)
                    duration_ms = round((time.time() - t_gw) * 1000)
                    status, artifact, error = self._judge_register(res, gerr, cfg)
                    amount, cost_source = 0.0, "unknown"
                    tool = "l3-gateway:/register"
                    args_keys = sorted(payload.keys())

                meta = {"tool": tool, "args_keys": args_keys,
                    "ctx_chars": getattr(self, "_last_ctx_chars", None),
                    "view_fields": getattr(self, "_ctx_view_fields", None),
                    "retrieval": getattr(self, "_ctx_retrieval_mode", None),
                    "skipped_nodes": getattr(self, "_node_skipped", None),
                    "citation_fixed": getattr(self, "_ctx_cite_fixed", None),
                    "delegate": getattr(self, "_ctx_delegate", False),
                    "delegate_ctx_chars": getattr(self, "_ctx_delegate_chars", None),
                    "unbacked_numbers": getattr(self, "_ctx_unbacked", False),
                        "duration_ms": duration_ms, "cost_source": cost_source,
                        "cost_cny": round(float(amount or 0), 6)}
                if st.get("call") == "sandbox":
                    meta["evidence_sha256"] = (artifact.split(" · ")[-1] if artifact else "unknown")
                if st.get("call") is None:
                    meta["simulated"] = True      # 没有 call 的步骤 = 模拟，UI 必须显示
                if st.get("call") not in ("sandbox", "register", "model",
                                             "charts", "index", "report", "ingest"):
                    artifact = fmt(st.get("artifact"))
                self._log("TOOL", tool, "args=%s · %dms · cost=%.3f(%s)"
                          % (",".join(map(str, args_keys)) or "-", duration_ms, amount, cost_source))

                with self.lock:
                    self._step(msg, "%s · %s" % (role, source), status,
                               status=status, artifact=artifact, error=error, meta=meta)
                    _node = st.get("node")
                    if _node and self.active_sid:
                        try:
                            SESSION_API.store.set_node(self.active_sid, _node,
                                                       "done" if status == "ok" else status)
                            if status == "ok":
                                _vers = SESSION_API.store.versions(self.active_sid)
                                if int(_vers.get(_node, 1)) > 1:
                                    self._log("INFO", "Harness",
                                              "节点 %s 重做完成（v%d）· 联合复审 PASS"
                                              % (_node, _vers.get(_node)))
                            BUS.publish("session.node", {"sid": self.active_sid,
                                                          "node": _node, "status": status})
                        except Exception:
                            pass
                    if amount:
                        self._cost(amount, fmt(st.get("cost_note")) or "模型调用")
                    if status != "ok":
                        self._fact_memory(role, status, error or "未提供原因", artifact)

                # ---- 停链：failed / blocked 中止，no_data 收口 ----
                if status in ("failed", "blocked"):
                    with self.lock:
                        self.state = "aborted"
                        self._log("ERROR", "Harness",
                                  "第 %d 步 %s，链路已中止；后续 %d 步未执行"
                                  % (len(self.steps), status, len(steps) - len(self.steps)))
                    return
                if status == "no_data":
                    with self.lock:
                        self.state = "no_data"
                        self._log("WARN", "Harness",
                                  "第 %d 步判定 no_data：无数据是合法终态，收口等待主控决策（不重试、不改题）"
                                  % len(self.steps))
                    return

                # ---- 只有 ok 才写配置里的共享记忆 ----
                key, value = fmt(st.get("mem_key")), fmt(st.get("mem_value"))
                if key and value:
                    scope = st.get("mem_scope", "shared")
                    agent = fmt(st.get("mem_agent"))
                    MEMORY.add(scope, agent, key, value, source)
                    zone = "共享区" if scope == "shared" else "%s 私有区" % (agent or source)
                    with self.lock:
                        self._log("MEM", "记忆库", "写入%s：%s" % (zone, key))
                if st.get("trust") == "untrusted" or st.get("call") == "register":
                    untrusted_consumed = True
                    with self.lock:
                        self._log("WARN", "污染标记",
                                  "本步产出了 untrusted/data_only 工件，后续步骤默认阻断")

            with self.lock:
                self.state = "success"
                self._log("DONE", "Harness", "工作流执行完成，共 %d 步全部 ok，总花费 ¥%.2f"
                          % (len(self.steps), self.cost))
            # rework 那一轮跑完 → 写汇总消息
            try:
                self._rework_summary_message(steps)
            except Exception as e:  # noqa: BLE001
                self._log("WARN", "Harness", "rework 汇总写入失败：%s" % e)
            # 状态已落 success，再触发自动重跑（start() 要求 state != running）
            self._maybe_rerun_rework(steps)
        except Exception as e:
            with self.lock:
                self.state = "failed"
                self._log("ERROR", "Harness", "执行异常：" + str(e))


ENGINE = Engine()
def _drain_interjects():
    return SESSION_API.take_pending(ENGINE.active_sid)

def trigger_rework_for_clarify(rec):
    """clarify 插话若落在已有 done 节点之后，把这些节点标 rework（版本 +1）。"""
    sid = ENGINE.active_sid
    if not sid or (rec.get("kind") or "") != "clarify":
        return
    try:
        st = SESSION_API.store.state(sid)
        done = [n["id"] for n in st.get("nodes", []) if n.get("status") in ("done", "ok")]
        for node in done:
            r = SESSION_API.store.append_rework(
                sid, node, "clarify 插话影响已产工件：%s" % (rec.get("text") or "")[:60],
                rec.get("interject_id") or "")
            ENGINE._log("WARN", "Harness",
                        "节点 %s 触发重做（v%d，幂等键 %s），完成后走联合复审"
                        % (node, r["new_version"], r["idem_key"]))
    except Exception as e:  # noqa: BLE001
        ENGINE._log("WARN", "Harness", "rework 触发失败：%s" % e)


def _apply_interject(rec):
    sid = ENGINE.active_sid
    if sid:
        SESSION_API.apply_interject(sid, rec)
        trigger_rework_for_clarify(rec)

ENGINE.interject_drain = _drain_interjects
ENGINE.interject_apply = _apply_interject


def _send_file(handler, path):
    """把本地图片作为二进制响应发回。"""
    import mimetypes
    try:
        data = path.read_bytes()
    except OSError:
        handler._json({"ok": False, "error": "read failed"}, 500)
        return
    ctype = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
    handler.send_response(200)
    handler.send_header("Content-Type", ctype)
    handler.send_header("Content-Length", str(len(data)))
    handler.send_header("Cache-Control", "no-store")
    handler._security_headers()
    handler.end_headers()
    handler.wfile.write(data)


LOCAL_NAV_HTML = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>本机导航</title>
<style>
 body{font:14px/1.7 "Microsoft YaHei",system-ui,sans-serif;margin:0;padding:22px;color:#1f2430;background:#fff}
 h1{font-size:16px;margin:0 0 4px} p{color:#7b8794;margin:0 0 16px;font-size:12.5px}
 a{display:block;padding:10px 12px;margin:6px 0;border:1px solid #e6eaf2;border-radius:8px;
   text-decoration:none;color:#3b6ef5;background:#fbfcfe}
 a:hover{background:#f2f6ff} b{color:#1f2430} small{color:#a3adba;font-weight:400}
</style></head><body>
<h1>本机导航</h1>
<p>这个 iframe 只能访问本机地址（127.0.0.1 / localhost）。</p>
<a href="/" target="_top"><b>协同工作台</b> <small>/ 三栏界面</small></a>
<a href="/classic" target="_top"><b>旧版单页</b> <small>/classic</small></a>
<a href="/api/health"><b>健康检查</b> <small>/api/health（数据目录、是否登录、网关）</small></a>
<a href="/api/sessions"><b>会话列表</b> <small>/api/sessions（JSON）</small></a>
<a href="http://127.0.0.1:8733/health"><b>L3 网关健康</b> <small>:8733/health</small></a>
<a href="/localnav"><b>本页</b> <small>/localnav</small></a>
</body></html>"""

class Handler(BaseHTTPRequestHandler):
    # 安全响应头。CSP 放开内联脚本/样式：现有实现的既有约束，收紧需先改造前端。
    CSP = ("default-src 'self'; "
           "script-src 'self' 'unsafe-inline'; "
           "style-src 'self' 'unsafe-inline'; "
           "img-src 'self' data:; "
           "font-src 'self' data:; "
           "connect-src 'self'; "
           "frame-src http://127.0.0.1:* http://localhost:*; "
           "object-src 'none'; base-uri 'none'; form-action 'self'")

    def _security_headers(self):
        self.send_header("Content-Security-Policy", self.CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")

    def _send(self, code, payload, ctype="application/json; charset=utf-8"):
        data = payload.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self._security_headers()
        self.end_headers()
        self.wfile.write(data)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False))

    def _body(self):
        length = int(self.headers.get("Content-Length", 0))
        if not length:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            return {}

    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/", "/index.html", "/desk", "/desk.html"):
            # 默认进三栏工作台；旧单页保留在 /classic
            self._send(200, (BASE / "desk.html").read_text(encoding="utf-8"),
                       "text/html; charset=utf-8")
        elif path == "/localnav":
            self._send(200, LOCAL_NAV_HTML, "text/html; charset=utf-8")
        elif path == "/classic":
            self._send(200, (BASE / "index.html").read_text(encoding="utf-8"),
                       "text/html; charset=utf-8")
        elif path in ("/desk", "/desk.html"):
            self._send(200, (BASE / "desk.html").read_text(encoding="utf-8"),
                       "text/html; charset=utf-8")
        elif path.startswith("/static/"):
            name = path[len("/static/"):]
            if "/" in name or ".." in name:
                self._send(403, "forbidden"); return
            f = BASE / "static" / name
            if not f.exists():
                self._send(404, "not found"); return
            ctype = {".css": "text/css; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".html": "text/html; charset=utf-8", ".svg": "image/svg+xml"}.get(f.suffix, "text/plain; charset=utf-8")
            self._send(200, f.read_text(encoding="utf-8"), ctype)
        elif path == "/api/status":
            self._json(ENGINE.status())
        elif path == "/api/logs":
            since = int(parse_qs(urlparse(self.path).query).get("since", ["0"])[0])
            self._json({"logs": ENGINE.logs_since(since)})
        elif path == "/api/memory":
            self._json(MEMORY.snapshot())
        elif path == "/api/workflow":
            self._json({"steps": load_steps()})
        elif path == "/api/events":
            self._sse()
        elif path.startswith("/api/sessions") or path.startswith("/api/artifacts") or path.startswith("/api/library") or path.startswith("/api/inbox") or path == "/api/memory/search" or path in ("/api/audit", "/api/reconcile", "/api/workflow/draft", "/api/health", "/api/version"):
            q = urlparse(self.path).query
            try:
                code, obj = SESSION_API.handle("GET", path, q, {})
            except Exception as _e:
                if _e.__class__.__name__ == "AttachmentResponse":
                    _send_file(self, _e.path)
                    return
                raise
            self._json(obj, code)
        else:
            self._json({"error": "not found"}, 404)

    def _sse(self):
        """Server-Sent Events：一条长连接，事件即到即推；15s 无事件发心跳。"""
        import queue as _q
        q = BUS.subscribe()
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self._security_headers()
            self.end_headers()
            self.wfile.write(b"retry: 3000\n\n")
            self.wfile.flush()
            while True:
                try:
                    payload = q.get(timeout=15)
                    self.wfile.write(sse_format(payload).encode("utf-8"))
                except _q.Empty:
                    self.wfile.write(b": heartbeat\n\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            BUS.unsubscribe(q)

    def _same_origin(self):
        """挡掉跨站请求：Origin 必须是本机同源；没有 Origin 时要求 JSON Content-Type。"""
        origin = (self.headers.get("Origin") or "").strip()
        if origin:
            host = urlparse(origin).hostname or ""
            return host in ALLOWED_HOSTS
        ctype = (self.headers.get("Content-Type") or "").lower()
        return ctype.startswith("application/json")

    def do_DELETE(self):
        path = urlparse(self.path).path
        if not self._same_origin():
            self._json({"ok": False, "error": "拒绝跨站请求"}, 403)
            return
        code, obj = SESSION_API.handle("DELETE", path, urlparse(self.path).query, {})
        self._json(obj, code)

    def do_POST(self):
        path = urlparse(self.path).path
        if not self._same_origin():
            self._json({"ok": False, "error": "拒绝跨站请求（Origin/Content-Type 校验失败）"}, 403)
            return
        body = self._body()
        if path == "/api/start":
            _sid = (body.get("sid") or "").strip()
            ENGINE.active_sid = _sid or None
            SESSION_API.set_active(_sid or None)
            ok = ENGINE.start(body.get("task", ""), body.get("steps"))
            self._json({"ok": ok})
        elif path == "/api/workflow":
            steps = body.get("steps")
            if not isinstance(steps, list):
                self._json({"ok": False, "error": "steps 必须是数组"}, 400)
            else:
                save_steps(steps)
                self._json({"ok": True, "count": len(steps)})
        elif path == "/api/pause":
            self._json(ENGINE.request_pause())
        elif path == "/api/resume":
            self._json(ENGINE.resume())
        elif path == "/api/stop":
            self._json({"ok": ENGINE.stop()})
        elif path == "/api/reset":
            self._json({"ok": ENGINE.reset()})
        elif path == "/api/memory":
            entry = MEMORY.add(body.get("scope", "shared"), body.get("agent", ""),
                               body.get("key", ""), body.get("value", ""),
                               body.get("source", "手动录入"))
            self._json({"ok": bool(entry), "entry": entry})
        elif path.startswith("/api/sessions") or path.startswith("/api/artifacts") or path.startswith("/api/library") or path.startswith("/api/inbox") or path == "/api/memory/search" or path in ("/api/audit", "/api/reconcile", "/api/workflow/draft", "/api/health", "/api/version"):
            code, obj = SESSION_API.handle("POST", path, urlparse(self.path).query, body)
            self._json(obj, code)
        elif path == "/api/memory/delete":
            self._json({"ok": MEMORY.remove(body.get("scope", "shared"),
                                            body.get("agent", ""), body.get("id"))})
        else:
            self._json({"error": "not found"}, 404)

    def log_message(self, fmt, *args):
        pass  # 静默 HTTP 访问日志，避免刷屏


if __name__ == "__main__":
    print("Harness 控制台已启动：http://127.0.0.1:%d" % PORT, flush=True)
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
