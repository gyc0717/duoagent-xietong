#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""极简事件总线（SSE 用，零依赖）

- subscribe() 拿一个 Queue，客户端断开时 unsubscribe()
- publish() 广播给所有订阅者；队列满就丢最旧的，绝不阻塞发布方
- 每个订阅者独立队列，慢客户端拖不垮别人
"""
from __future__ import annotations

import json
import queue
import threading
import time


class EventBus:
    def __init__(self, max_queue: int = 200):
        self._subs: list[queue.Queue] = []
        self._lock = threading.Lock()
        self._max = max_queue
        self._seq = 0

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=self._max)
        with self._lock:
            self._subs.append(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            if q in self._subs:
                self._subs.remove(q)

    def publish(self, event: str, data: dict | None = None) -> None:
        with self._lock:
            self._seq += 1
            payload = {"seq": self._seq, "event": event, "at": time.strftime("%H:%M:%S"),
                       "data": data or {}}
            for q in list(self._subs):
                try:
                    q.put_nowait(payload)
                except queue.Full:
                    try:
                        q.get_nowait()          # 丢最旧，保证发布方不卡
                        q.put_nowait(payload)
                    except Exception:  # noqa: BLE001
                        pass

    def count(self) -> int:
        with self._lock:
            return len(self._subs)


def sse_format(payload: dict) -> str:
    return "data: %s\n\n" % json.dumps(payload, ensure_ascii=False)
